//! Virtual shifting: turn the app's road simulation into what the trainer needs for the selected
//! gear. Two ways, as in BikeControl:
//! - [`VirtualShifter::trainer_simulation`] (default): a road for the trainer's own simulation,
//!   with the grade and air resistance scaled by the gear. The trainer's brake follows the
//!   flywheel speed by itself, so a shift is felt as soon as the trainer takes one command.
//! - [`VirtualShifter::update`]: a power target (ERG) for trainers that refuse simulation. The
//!   trainer's ERG loop then ramps to the new power, which takes noticeably longer.
//!
//! Pure; the caller supplies time steps.
use crate::{Drivetrain, Gear};

const G: f64 = 9.80665;
/// Gear ratio the rider's real chain is assumed to sit in on the trainer (34x17), as in
/// BikeControl. The trainer measures speed through this real ratio.
pub const DEFAULT_REAL_RATIO: f64 = 2.0;
/// Largest wind resistance coefficient FTMS can carry (uint8, 0.01 kg/m).
const MAX_CW: f64 = 2.55;
/// Largest change of the power target per second, so cadence spikes ramp smoothly. Shifts are
/// not limited: the new gear's power applies at once.
const MAX_SLEW_W_PER_S: f64 = 250.0;

/// FTMS "Set Indoor Bike Simulation Parameters" (op 0x11), in SI units.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Simulation {
    pub wind_mps: f64,
    pub grade_percent: f64,
    pub crr: f64,
    /// Wind resistance coefficient in kg/m (= CdA·ρ, as in FTMS/FE-C; MyWhoosh sends 0.51).
    pub cw: f64,
}

impl Simulation {
    /// Parse the full control-point command, including the op code.
    pub fn from_ftms(command: &[u8]) -> Option<Self> {
        let [0x11, w0, w1, g0, g1, crr, cw] = *command else {
            return None;
        };
        Some(Self {
            wind_mps: f64::from(i16::from_le_bytes([w0, w1])) * 0.001,
            grade_percent: f64::from(i16::from_le_bytes([g0, g1])) * 0.01,
            crr: f64::from(crr) * 0.0001,
            cw: f64::from(cw) * 0.01,
        })
    }

    /// The full control-point command, rounded and clamped to the FTMS field ranges.
    #[expect(
        clippy::cast_possible_truncation,
        reason = "clamped to the field range first"
    )]
    pub fn to_ftms(&self) -> [u8; 7] {
        let i16_field = |v: f64| v.round().clamp(f64::from(i16::MIN), f64::from(i16::MAX)) as i16;
        let u8_field = |v: f64| v.round().clamp(0.0, 255.0) as u8;
        let [w0, w1] = i16_field(self.wind_mps * 1000.0).to_le_bytes();
        let [g0, g1] = i16_field(self.grade_percent * 100.0).to_le_bytes();
        [
            0x11,
            w0,
            w1,
            g0,
            g1,
            u8_field(self.crr * 10_000.0),
            u8_field(self.cw * 100.0),
        ]
    }

    /// Climbing plus rolling force per unit of weight (m·g) on this grade.
    fn slope_factor(grade_percent: f64, crr: f64) -> f64 {
        let theta = (grade_percent / 100.0).atan();
        theta.sin() + crr * theta.cos()
    }

    /// The grade whose climbing plus rolling force per unit of weight is `factor`.
    fn grade_for(factor: f64, crr: f64) -> f64 {
        let norm = crr.hypot(1.0);
        let theta = (factor / norm).clamp(-1.0, 1.0).asin() - crr.atan();
        theta.tan() * 100.0
    }

    /// Power needed to hold `speed_mps` on this road with total mass `mass_kg`. Never negative:
    /// descending is free-wheeling, the trainer cannot push the rider.
    pub fn power_w(&self, speed_mps: f64, mass_kg: f64) -> f64 {
        let theta = (self.grade_percent / 100.0).atan();
        let gravity = mass_kg * G * theta.sin();
        let rolling = mass_kg * G * self.crr * theta.cos();
        let air = speed_mps + self.wind_mps;
        let aero = 0.5 * self.cw * air * air.abs();
        ((gravity + rolling + aero) * speed_mps).max(0.0)
    }
}

#[derive(Debug, Clone)]
pub struct VirtualShifter {
    drivetrain: Drivetrain,
    gears: Vec<Gear>,
    /// 0-based index into `gears`.
    index: usize,
    mass_kg: f64,
    /// Multiplier for the app's grade; apps may send a fraction of the road grade (trainer
    /// difficulty), 2.0 restores the full grade from a 50 % setting.
    grade_scale: f64,
    /// Ratio of the real chain on the trainer (chainring / cog).
    real_ratio: f64,
    simulation: Option<Simulation>,
    target_w: Option<f64>,
}

impl VirtualShifter {
    pub fn new(drivetrain: Drivetrain, mass_kg: f64) -> Self {
        let gears = drivetrain.gears();
        let index = drivetrain.default_gear().saturating_sub(1);
        Self {
            drivetrain,
            gears,
            index,
            mass_kg,
            grade_scale: 1.0,
            real_ratio: DEFAULT_REAL_RATIO,
            simulation: None,
            target_w: None,
        }
    }

    pub fn with_grade_scale(mut self, grade_scale: f64) -> Self {
        self.grade_scale = grade_scale;
        self
    }

    /// Where the real chain sits on the trainer; out-of-range values keep the default.
    pub fn with_real_ratio(mut self, real_ratio: f64) -> Self {
        if real_ratio.is_finite() && (0.5..=6.0).contains(&real_ratio) {
            self.real_ratio = real_ratio;
        }
        self
    }

    /// The grade the physics uses, i.e. after scaling.
    pub fn grade_percent(&self) -> Option<f64> {
        self.simulation.map(|s| s.grade_percent)
    }

    pub fn gear(&self) -> Gear {
        self.gears[self.index]
    }

    pub fn gear_count(&self) -> usize {
        self.gears.len()
    }

    /// `harder` moves to a higher ratio. Returns false at either end of the range.
    pub fn shift(&mut self, harder: bool) -> bool {
        let next = if harder {
            (self.index + 1).min(self.gears.len() - 1)
        } else {
            self.index.saturating_sub(1)
        };
        let moved = next != self.index;
        self.index = next;
        if moved {
            // Skip the slew limit so the shift is felt immediately.
            self.target_w = None;
        }
        moved
    }

    pub fn set_simulation(&mut self, simulation: Simulation) {
        self.simulation = Some(Simulation {
            grade_percent: simulation.grade_percent * self.grade_scale,
            ..simulation
        });
    }

    /// Forget the road, e.g. after the app switched to ERG or reset the trainer.
    pub fn clear_simulation(&mut self) {
        self.simulation = None;
        self.target_w = None;
    }

    pub fn virtual_speed_kmh(&self, cadence_rpm: f64) -> f64 {
        self.drivetrain.speed_kmh(&self.gear(), cadence_rpm)
    }

    /// The road to send to the trainer for the current gear, or `None` without a road.
    ///
    /// The trainer applies its simulation to the speed it measures through the real chain, so
    /// the pedal force of the virtual gear needs the road's force scaled by
    /// `q = virtual ratio / real ratio` at a speed `q` times lower. Grade and rolling scale by
    /// `q`, air resistance by `q³`, wind by `1/q`; none of that depends on cadence, so one
    /// command per shift or road change is enough. Only when the scaled air coefficient exceeds
    /// what FTMS can carry is the rest added to the grade at the current `cadence_rpm`.
    pub fn trainer_simulation(&self, cadence_rpm: Option<f64>) -> Option<Simulation> {
        let road = self.simulation?;
        let q = self.gear().ratio / self.real_ratio;
        let wind_mps = road.wind_mps / q;
        let wanted_cw = road.cw * q.powi(3);
        let cw = wanted_cw.min(MAX_CW);
        let mut factor = q * Simulation::slope_factor(road.grade_percent, road.crr);
        if wanted_cw > cw {
            let real_mps = self.virtual_speed_kmh(cadence_rpm.unwrap_or(0.0).max(0.0)) / 3.6 / q;
            let air = real_mps + wind_mps;
            factor += 0.5 * (wanted_cw - cw) * air * air.abs() / (self.mass_kg * G);
        }
        Some(Simulation {
            wind_mps,
            grade_percent: Simulation::grade_for(factor, road.crr),
            crr: road.crr,
            cw,
        })
    }

    /// Next power target after `dt_s` seconds, or `None` without a road simulation.
    /// Unknown cadence (`None`) or zero cadence aims for 0 W, i.e. the trainer's minimum.
    pub fn update(&mut self, cadence_rpm: Option<f64>, dt_s: f64) -> Option<f64> {
        let simulation = self.simulation?;
        let speed = self.virtual_speed_kmh(cadence_rpm.unwrap_or(0.0).max(0.0)) / 3.6;
        let wanted = simulation.power_w(speed, self.mass_kg);
        let step = MAX_SLEW_W_PER_S * dt_s.max(0.0);
        let next = match self.target_w {
            Some(previous) => previous + (wanted - previous).clamp(-step, step),
            None => wanted,
        };
        self.target_w = Some(next);
        Some(next)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn flat() -> Simulation {
        Simulation {
            wind_mps: 0.0,
            grade_percent: 0.0,
            crr: 0.004,
            cw: 0.51,
        }
    }
    fn shifter() -> VirtualShifter {
        let d = Drivetrain::new(
            &[50, 34],
            &[11, 12, 13, 14, 15, 17, 19, 21, 23, 25, 28],
            2136,
        )
        .unwrap_or_else(|e| panic!("{e}"));
        VirtualShifter::new(d, 84.0)
    }

    #[test]
    fn parses_captured_mywhoosh_command() {
        // From the live bridge log: grade 1.79 %, Crr 0x35, Cw 0x33.
        let s = Simulation::from_ftms(&[0x11, 0, 0, 0xb3, 0, 0x35, 0x33])
            .unwrap_or_else(|| panic!("parse"));
        assert!((s.grade_percent - 1.79).abs() < 1e-9);
        assert!((s.crr - 0.0053).abs() < 1e-12);
        assert!((s.cw - 0.51).abs() < 1e-12);
        assert_eq!(Simulation::from_ftms(&[0x11, 0]), None);
    }

    #[test]
    fn physics_is_plausible() {
        // 84 kg at 30 km/h on the flat with Crr 0.004 and CdA·ρ 0.51: about 175 W.
        let p = flat().power_w(30.0 / 3.6, 84.0);
        assert!((165.0..185.0).contains(&p), "{p}");
        let climb = Simulation {
            grade_percent: 6.0,
            ..flat()
        };
        assert!(climb.power_w(3.0, 84.0) > 150.0);
        let descent = Simulation {
            grade_percent: -8.0,
            ..flat()
        };
        assert_eq!(descent.power_w(5.0, 84.0), 0.0);
        let headwind = Simulation {
            wind_mps: 3.0,
            ..flat()
        };
        assert!(headwind.power_w(8.0, 84.0) > flat().power_w(8.0, 84.0));
    }

    #[test]
    fn harder_gear_needs_more_power_at_same_cadence() {
        let mut s = shifter();
        s.set_simulation(Simulation {
            grade_percent: 3.0,
            ..flat()
        });
        let low = s.update(Some(85.0), 100.0).unwrap_or_default();
        assert!(s.shift(true));
        assert!(s.shift(true));
        let high = s.update(Some(85.0), 100.0).unwrap_or_default();
        assert!(high > low, "{high} <= {low}");
    }

    #[test]
    fn grade_scale_multiplies_app_grade() {
        let mut s = shifter().with_grade_scale(2.0);
        s.set_simulation(Simulation {
            grade_percent: 2.5,
            ..flat()
        });
        assert_eq!(s.grade_percent(), Some(5.0));
        let scaled = s.update(Some(85.0), 100.0).unwrap_or_default();
        let mut plain = shifter();
        plain.set_simulation(Simulation {
            grade_percent: 5.0,
            ..flat()
        });
        assert_eq!(plain.update(Some(85.0), 100.0), Some(scaled));
    }

    #[test]
    fn no_target_without_road_and_slew_is_limited() {
        let mut s = shifter();
        assert_eq!(s.update(Some(90.0), 1.0), None);
        s.set_simulation(flat());
        let first = s.update(Some(60.0), 0.5).unwrap_or_default();
        let jump = s.update(Some(120.0), 0.5).unwrap_or_default();
        assert!(jump - first <= MAX_SLEW_W_PER_S * 0.5 + 1e-9);
        // A shift jumps straight to the new gear's power.
        assert!(s.shift(true));
        let shifted = s.update(Some(120.0), 0.01).unwrap_or_default();
        let wanted = s
            .simulation
            .map(|road| road.power_w(s.virtual_speed_kmh(120.0) / 3.6, 84.0));
        assert_eq!(Some(shifted), wanted);
        let stopped = s.update(None, 100.0).unwrap_or_default();
        assert_eq!(stopped, 0.0);
        s.clear_simulation();
        assert_eq!(s.update(Some(90.0), 1.0), None);
    }

    /// Force at the trainer's wheel for `road` at `speed_mps`, as the trainer computes it.
    fn force(road: &Simulation, speed_mps: f64, mass_kg: f64) -> f64 {
        let air = speed_mps + road.wind_mps;
        mass_kg * G * Simulation::slope_factor(road.grade_percent, road.crr)
            + 0.5 * road.cw * air * air.abs()
    }

    #[test]
    fn trainer_road_reproduces_the_virtual_gear() {
        let mut s = shifter();
        assert_eq!(s.trainer_simulation(Some(90.0)), None, "no road yet");
        let road = Simulation {
            wind_mps: 1.0,
            grade_percent: 4.0,
            ..flat()
        };
        s.set_simulation(road);
        while s.shift(false) {}
        // Gear 1 (34x28) is below the real 2.0 ratio, so it gets easier than the road.
        let easy = s
            .trainer_simulation(Some(90.0))
            .unwrap_or_else(|| panic!("road"));
        assert!(easy.grade_percent < 4.0, "{easy:?}");
        for _ in 0..8 {
            assert!(s.shift(true));
        }
        let q = s.gear().ratio / DEFAULT_REAL_RATIO;
        assert!(
            q.powi(3) * 0.51 <= MAX_CW,
            "this gear must not hit the cw limit"
        );
        let t = s.trainer_simulation(None).unwrap_or_else(|| panic!("road"));
        assert_eq!(
            t,
            s.trainer_simulation(Some(60.0))
                .unwrap_or_else(|| panic!("road"))
        );
        // Same pedal force: the trainer's wheel force at the real speed is q times the road's
        // force at the virtual speed, at any speed.
        for virtual_mps in [3.0, 8.0, 12.0] {
            let real_mps = virtual_mps / q;
            let wanted = q * force(&road, virtual_mps, 84.0);
            let got = force(&t, real_mps, 84.0);
            assert!(
                (got - wanted).abs() < 1e-6 * wanted.abs(),
                "{got} vs {wanted}"
            );
        }
        // Each harder gear is a steeper road for the trainer.
        let mut last = t.grade_percent;
        while s.shift(true) {
            let g = s
                .trainer_simulation(Some(90.0))
                .unwrap_or_else(|| panic!("road"));
            assert!(g.grade_percent > last, "{g:?}");
            last = g.grade_percent;
        }
    }

    #[test]
    fn cw_beyond_ftms_range_moves_into_the_grade() {
        let mut s = shifter();
        s.set_simulation(flat());
        while s.shift(true) {}
        let q = s.gear().ratio / DEFAULT_REAL_RATIO;
        let t = s
            .trainer_simulation(Some(90.0))
            .unwrap_or_else(|| panic!("road"));
        assert!((t.cw - MAX_CW).abs() < 1e-12);
        let virtual_mps = s.virtual_speed_kmh(90.0) / 3.6;
        let wanted = q * force(&flat(), virtual_mps, 84.0);
        let got = force(&t, virtual_mps / q, 84.0);
        assert!((got - wanted).abs() < 1e-6 * wanted, "{got} vs {wanted}");
    }

    #[test]
    fn real_chain_ratio_changes_the_scale_and_rejects_nonsense() {
        let mut road = shifter();
        road.set_simulation(flat());
        let mut big = shifter().with_real_ratio(4.0);
        big.set_simulation(flat());
        let default = road
            .trainer_simulation(None)
            .unwrap_or_else(|| panic!("road"));
        let on_big = big
            .trainer_simulation(None)
            .unwrap_or_else(|| panic!("road"));
        assert!(on_big.grade_percent < default.grade_percent);
        let mut odd = shifter().with_real_ratio(f64::NAN).with_real_ratio(0.0);
        odd.set_simulation(flat());
        assert_eq!(odd.trainer_simulation(None), Some(default));
    }

    #[test]
    fn ftms_encoding_round_trips() {
        let s = Simulation::from_ftms(&[0x11, 0x10, 0x00, 0xb3, 0, 0x35, 0x33])
            .unwrap_or_else(|| panic!("parse"));
        assert_eq!(s.to_ftms(), [0x11, 0x10, 0x00, 0xb3, 0, 0x35, 0x33]);
        let steep = Simulation {
            grade_percent: -400.0,
            cw: 9.0,
            ..s
        };
        let bytes = steep.to_ftms();
        assert_eq!(i16::from_le_bytes([bytes[3], bytes[4]]), -32768);
        assert_eq!(bytes[6], 255);
    }

    #[test]
    fn shifting_stops_at_the_ends() {
        let mut s = shifter();
        while s.shift(false) {}
        assert_eq!(s.gear().number, 1);
        assert!(!s.shift(false));
        while s.shift(true) {}
        assert_eq!(s.gear().number, s.gear_count());
        assert_eq!((s.gear().chainring, s.gear().cog), (50, 11));
    }
}
