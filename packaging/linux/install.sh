#!/usr/bin/env bash
# OsmolControl + MyWhoosh for Linux: the one script to run.
#
#   ./install.sh            installs everything; asks nothing
#   ./install.sh --hd       MyWhoosh HD instead (nicer graphics, needs a strong graphics card)
#
# There is nothing to choose about the trainer either: each start of MyWhoosh picks the
# connection by itself (a trainer on the network, else OsmolControl over Bluetooth).
#
# It installs the few system packages it needs (apt, dnf or pacman; asks for your password once),
# installs OsmolControl, downloads MyWhoosh and prepares it to ride with OsmolControl. Run it as
# your normal user, not with sudo. Run it again to update: OsmolControl and the launcher scripts
# are replaced, an installed MyWhoosh (which updates itself) is kept.
set -euo pipefail

HERE="$(dirname "$(realpath "$0")")"
OSMOL="$HOME/.local/bin/osmolcontrol"

bold() { printf '\n\033[1m%s\033[0m\n' "$*"; }
say() { printf '  %s\n' "$*"; }
die() { printf '\n\033[31mProblem: %s\033[0m\n' "$*" >&2; exit 1; }

[[ $EUID -ne 0 ]] || die "run this as your normal user, without sudo (it asks for the password itself)"
[[ "$(uname -m)" == x86_64 ]] || die "only 64-bit PCs (x86_64) are supported"

bold "OsmolControl + MyWhoosh installer"

# --- which MyWhoosh -------------------------------------------------------------------------
edition=""
for arg in "$@"; do
    case "$arg" in
        --hd) edition=hd ;;
        --standard) edition=standard ;;
        *) die "unknown option $arg" ;;
    esac
done
# Same locations as mywhoosh.sh.
root_of() {
    case "$1" in
        hd) echo "${MYWHOOSH_ROOT:-$HOME/Games/mywhoosh-hd-linux}" ;;
        *) echo "${MYWHOOSH_ROOT:-$HOME/Games/mywhoosh-linux}" ;;
    esac
}
installed() { [[ -f "$(root_of "$1")/edition" && -e "$(root_of "$1")/game" ]]; }
updating=()
for e in standard hd; do
    installed "$e" && updating+=("$e")
done
if [[ -z "$edition" && ${#updating[@]} -gt 0 ]]; then
    edition="${updating[0]}"
    say "Found an installed MyWhoosh: updating OsmolControl and keeping the game."
fi
[[ -n "$edition" ]] || edition=standard
need_gb=8
[[ "$edition" == hd ]] && need_gb=20
installed "$edition" && need_gb=1
free_gb=$(( $(df -Pk "$HOME" | awk 'NR==2 {print $4}') / 1024 / 1024 ))
((free_gb >= need_gb)) || die "not enough disk space: $need_gb GB needed in your home folder, $free_gb GB free"

# --- system packages ------------------------------------------------------------------------
bold "Step 1/3: system packages"
if command -v apt-get >/dev/null; then
    packages=(python3 curl ca-certificates tar libnotify-bin bluez mesa-vulkan-drivers xdg-user-dirs
        xwayland libxkbcommon-x11-0 libxcursor1 libxi6)
    install_cmd=(sudo apt-get install -y)
    refresh=(sudo apt-get update)
elif command -v dnf >/dev/null; then
    packages=(python3 curl ca-certificates tar libnotify bluez mesa-vulkan-drivers xdg-user-dirs
        xorg-x11-server-Xwayland libxkbcommon-x11 libXcursor libXi)
    install_cmd=(sudo dnf install -y)
    refresh=()
elif command -v pacman >/dev/null; then
    packages=(python curl ca-certificates tar libnotify bluez bluez-utils xdg-user-dirs
        xorg-xwayland libxkbcommon-x11 libxcursor libxi)
    install_cmd=(sudo pacman -S --needed --noconfirm)
    refresh=()
else
    die "this Linux has neither apt, dnf nor pacman; install python3, curl, tar and bluez yourself and rerun"
fi
# The X11 ones let the overlay stay above MyWhoosh, which runs on X11 too.
say "Installing: ${packages[*]}"
say "Your password may be asked for (this is sudo, the normal way to install software)."
((${#refresh[@]} == 0)) || "${refresh[@]}"
"${install_cmd[@]}" "${packages[@]}" || die "installing system packages failed"
if ! systemctl is-active --quiet bluetooth; then
    say "Turning on the Bluetooth service"
    sudo systemctl enable --now bluetooth || say "Could not start Bluetooth; check that your PC has it switched on"
fi

# --- OsmolControl ---------------------------------------------------------------------------
bold "Step 2/3: OsmolControl"
mkdir -p "$HOME/.local/bin"
if [[ -x "$HERE/osmolcontrol" ]]; then
    install -m 755 "$HERE/osmolcontrol" "$OSMOL"
    say "Installed from this package"
else
    repo="$(cd "$HERE/../.." && pwd)"
    [[ -f "$repo/Cargo.toml" ]] || die "osmolcontrol is missing from this folder; download the complete package again"
    say "No ready-made OsmolControl here: building it from the source code (5-10 minutes)."
    if command -v apt-get >/dev/null; then
        sudo apt-get install -y build-essential pkg-config libdbus-1-dev
    elif command -v dnf >/dev/null; then
        sudo dnf install -y gcc pkgconf-pkg-config dbus-devel
    else
        sudo pacman -S --needed --noconfirm base-devel pkgconf dbus
    fi
    if ! command -v cargo >/dev/null && [[ ! -x "$HOME/.cargo/bin/cargo" ]]; then
        say "Installing the Rust compiler (rustup.rs, the official installer)"
        curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal
    fi
    PATH="$HOME/.cargo/bin:$PATH"
    (cd "$repo" && cargo build --locked --release -p bikecontrol) || die "building OsmolControl failed"
    install -m 755 "$repo/target/release/osmolcontrol" "$OSMOL"
    say "Built and installed"
fi

# The menu entry (written by mywhoosh.sh) and GNOME's dock find the icon by name.
icon="$HERE/osmolcontrol.svg"
[[ -f "$icon" ]] || icon="$HERE/../../apps/bikecontrol/assets/osmolcontrol.svg"
if [[ -f "$icon" ]]; then
    install -Dm644 "$icon" "$HOME/.local/share/icons/hicolor/scalable/apps/osmolcontrol.svg"
    command -v gtk-update-icon-cache >/dev/null &&
        gtk-update-icon-cache -q -t "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
fi

# --- MyWhoosh -------------------------------------------------------------------------------
bold "Step 3/3: MyWhoosh (the longest part)"
for e in "${updating[@]}"; do
    # Newer launcher and Bluetooth bridge; the game, its login and the Bluetooth mode stay.
    install -m 755 "$HERE/mywhoosh/mywhoosh.sh" "$HERE/mywhoosh/ble-bridge.py" "$(root_of "$e")/bin/"
    say "Updated the launcher in $(root_of "$e")"
done
if installed "$edition"; then
    say "MyWhoosh is already installed and updates itself when it starts."
else
    flags=()
    [[ "$edition" == hd ]] && flags+=(--hd)
    "$HERE/mywhoosh/mywhoosh.sh" install ${flags[@]+"${flags[@]}"}
fi
if pgrep -x osmolcontrol >/dev/null; then
    say "OsmolControl is running: close it and start it again to use the new version."
fi

title="MyWhoosh"
[[ "$edition" == hd ]] && title="MyWhoosh HD"
bold "Done!"
root="$(root_of "$edition")"
cat <<EOF
  How to ride:
   1. Switch on the trainer (pedal a few strokes) and the controller.
   2. Start "$title" from the desktop or the application menu.
   3. In MyWhoosh: Device Connection -> BLE -> Power Source -> the name you see there:
      - a trainer on your network (Wi-Fi or cable) appears under its own name;
      - otherwise OsmolControl opens by itself: press "Start ride" in it and choose
        OsmolControl. Turn off Virtual Shifting in MyWhoosh and ride the big chainring.

  MyWhoosh updates itself: when a new version is out, the next start downloads it first.
  Something wrong? Run:  $root/bin/mywhoosh.sh doctor
EOF
