# MyWhoosh on Linux with OsmolControl

Run `packaging/linux/install.sh` as your normal user; it asks nothing (`--hd` installs MyWhoosh
HD instead). It installs system packages (apt, dnf or pacman), builds and installs OsmolControl,
and installs the game in a pinned Proton prefix, with shortcuts and automatic game updates.

`mywhoosh.sh` and `ble-bridge.py` are shared with the public, OsmolControl-independent installer
[Parapeth962/mywhoosh-linux-installer](https://github.com/Parapeth962/mywhoosh-linux-installer),
whose README documents the design, commands and troubleshooting. Keep both copies in sync.

Ride: switch the trainer on (pedal a few strokes) and start **MyWhoosh** from the desktop or menu.
How MyWhoosh reaches the trainer is chosen at every start, with nothing to set up:

1. **A trainer on your network** (Wi-Fi or cable, any brand that speaks DirCon). `ble-bridge.py`
   lists every service the network announces (mDNS / DNS-SD), asks each one in DirCon which
   Bluetooth services it has, and keeps one that offers a trainer. In MyWhoosh choose **Device
   Connection → BLE → Power Source →** the trainer's own name; a heart rate strap the trainer
   forwards appears as **(name) HR**. OsmolControl is not started.
2. **Otherwise OsmolControl** opens by itself: press **Start ride** in it, then choose **Power
   Source → OsmolControl** (and **Heart Rate → OsmolControl HR** with a strap). Turn MyWhoosh's
   Virtual Shifting off and ride the big chainring.
3. **Without OsmolControl**, MyWhoosh uses its own Bluetooth.

`mywhoosh.sh doctor` shows which one the next start would use. Only special setups need
`mywhoosh.sh trainer` (pin an address, `network`, `this-pc` or `bluetooth`; `auto` undoes it).

If the trainer is still not found, riders have succeeded with a phone as the bridge: switch on
the trainer's bridge mode, pair the heart rate strap to the trainer, connect the trainer in the
**MyWhoosh Link** phone app, and choose MyWhoosh Link in MyWhoosh on the PC. Shifting with a Zwift
Click then works through BikeControl in local mode.
