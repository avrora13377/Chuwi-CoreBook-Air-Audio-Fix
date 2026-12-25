# Chuwi CoreBook Air Plus | X — Internal Speaker Fix for Linux

![laptop](https://img.shields.io/badge/laptop-Chuwi%20CoreBook%20Air%20Plus-blue)
![audio](https://img.shields.io/badge/audio-SN6180%20%2B%20SmartPA-orange)
![works](https://img.shields.io/badge/status-WORKING-brightgreen)

Makes the **internal speakers work on Linux** on the Chuwi CoreBook Air Plus
(AMD Ryzen 5 6600H / Conexant Synaptics SN6180 codec) and Chuwi CoreBook X (AMD Ryzen 7 7430U / Conexant Synaptics SN6180 codec).
It may also help on other machines that use an SN61xx-class codec driving an external SmartPA through the same hidden vendor
interface (firmware/init data may differ — see *Scope*).

Out of the box Linux plays audio to headphones and HDMI, but the built-in speakers stay
silent. This is not a volume setting and not a kernel bug — it is a missing vendor driver.

---

## Supported machines

| Machine | Codec subsystem |
| ------- | --------------- |
| CoreBook **Air Plus** (Ryzen 5 6600H) | `0x20147054` |
| CoreBook **X** (Ryzen 5 7430U) | `0x27821221` |

`sudo ./install.sh` detects the machine from the codec's subsystem id and installs the matching
fix. Unknown machines are refused (override with `FORCE=1 PROFILE=...` at your own risk).
The CoreBook X profile was tested on one unit (Linux Mint 22.3, kernel 7.0.0-42): left speaker,
headphone mute and suspend/resume work. More reports from other units are welcome.
Details for the X are in [corebook-x/README.md](corebook-x/README.md).

## TL;DR

```
# Air Plus needs Python 3.8+ and the libgpiod tools (gpioset)
#   Arch/CachyOS: sudo pacman -S libgpiod      Debian/Ubuntu: sudo apt install gpiod
#   Fedora:       sudo dnf install libgpiod-utils
git clone https://github.com/avrora13377/Chuwi-CoreBook-Air-Audio-Fix
cd Chuwi-CoreBook-Air-Audio-Fix
sudo ./install.sh
```

On the Air Plus, one systemd service initializes the amplifier at boot and after
resume. A second service keeps the speaker DACs bound to the live audio stream.
The [CoreBook X](corebook-x/README.md) uses its own service. Run
`sudo ./uninstall.sh` to remove the installed fix.

## Updating an existing Air Plus installation

If you used the temporary test from [issue #3](https://github.com/avrora13377/Chuwi-CoreBook-Air-Audio-Fix/issues/3),
reboot first to clear the trial. Save any local edits to `maintain-stream.py`
before updating. If you have a modified checkout, keep it and use a fresh clone
as shown above.

Pause all audio and lower the volume. The installer restarts the speaker services
and can unmute the output. From a clean checkout on `main`, run

```bash
git pull --ff-only && sudo ./install.sh
```

The installer keeps your existing `/etc/default/corebook-audio`. No manual DAC
selection is needed on the tested Fedora setup. Play something quietly and
[check the selected route](#verify). If audio distorts, stop playback and mute.

---

## Why are the speakers silent?

The speakers have no analog connection to the sound chip. The codec sends I²S digital audio
to a SmartPA ("PA8022"-class chip) — a small computer of its own. It needs firmware
downloaded and dozens of registers configured before it passes sound. On Windows that is
done by Conexant's vendor driver (`CHDRT64ISST.sys`). Linux has no such driver, so nothing
initializes the amp and it sits there, healthy but mute.

Three more things must be right at the same time:

1. **GPIO4** (the PA enable line, INF `GpioNumberForPA=4`) must be held high — for as long
   as the system runs, not just during bring-up.
2. **The sound server must not mute the speaker path.** WirePlumber/PipeWire can hold a stale
   mute that maps onto the speaker DACs while the mixer UI shows "unmuted".
3. **The I²S outputs must follow the live PCM stream.** The Air Plus keep-alive checks
   the speaker mixer controls and PCM playback state to select the source DAC.

## What this fix does

`bin/pa-bringup.py` talks to the codec's hidden vendor bridge (node 0x1B) through the HDA
hwdep interface and replays the Windows driver boot sequence: preamble, link configuration,
**PA firmware download** (`firmware/pa8022_fw.hex`), amp init table, power tail, DAC plumbing.

`bin/speaker-restore.sh` waits for the codec, holds GPIO4 high, runs the bring-up (up to 3
attempts), then toggles WirePlumber mute so the DACs receive the mixer state.

`bin/maintain-stream.py` (Air Plus only) follows the speaker DAC. With `0x11` as source
it mirrors to `0x22` and `0x23`. With `0x22` as source it writes only to `0x23`, including
on stop. If the route is ambiguous, the service waits for more information.
See [the read-only check](#verify) to identify the route on your laptop.

| Unit | Role |
| ---- | ---- |
| `corebook-speakers.service` | oneshot, `RemainAfterExit=yes`, `KillMode=process`: bring-up; keeps the `gpioset` daemon alive |
| `corebook-speakers-keepalive.service` | runs `maintain-stream.py`, restarts on failure, restarted together with the first unit |
| `/usr/lib/systemd/system-sleep/corebook-audio` | restarts the first unit after resume |

Everything was obtained by reverse-engineering the Windows driver; no proprietary code is
included, only the raw register/firmware data it sends to the hardware.

## Configuration

`/etc/default/corebook-audio` (created by the installer):

| Variable | Default | Meaning |
| -------- | ------- | ------- |
| `COREBOOK_WIRE` | `0` | `1` converts the "wire format" verb tables (nid in bits 27:20) to the hwdep ioctl format (nid in bits 31:24). Without it the kernel rejects those words (`out of range cmd` in `dmesg`) and they never reach the codec. **Experimental** — speakers work without it on tested machines. |
| `COREBOOK_SINK_VOLUME` | empty | e.g. `0.4`: set the default sink volume after each restore. Empty = do not touch. |
| `COREBOOK_GPIO_CHIP` / `COREBOOK_GPIO_LINE` | `0` / `4` | GPIO chip and line of the PA enable |
| `ALLOW_NO_GPIO` | unset | `1` = continue even if GPIO4 cannot be held (not recommended) |
| `COREBOOK_DAC_SOURCE` | `auto` | Air Plus keep-alive only. Use `0x11` or `0x22` only after checking the route. An override cannot make an ALSA-managed DAC a follower. |

For a source-only change, pause and mute first, then run `sudo systemctl restart corebook-speakers-keepalive`.
Other settings take effect on the next full speaker restore.

## Verify

On an Air Plus, run this from the checkout with your installed service left as it is.
Start with the player paused, play quietly, toggle mute, then stop and wait for idle.
Skip playback if you already hear clipping. No HDA device is opened by this check.

```bash
python3 bin/maintain-stream.py --watch 30
```

The report shows `stream/channel`, the two amp bytes and mixer controls for each
DAC. It also shows a candidate source for that snapshot. Without arguments or
with `--probe`, the script prints a single read-only snapshot. The systemd unit
passes a polling interval to enable writes. Check its journal during playback
for `source=0x22 followers=0x23` or `source=0x11 followers=0x22,0x23`.

```
systemctl status corebook-speakers corebook-speakers-keepalive
journalctl -u corebook-speakers -u corebook-speakers-keepalive -b
pgrep -a gpioset                      # must show the process holding GPIO4
```

During playback, `0x22` and `0x23` should share the same nonzero tag on channels 0 and 1.
On the `0x22` route, `0x11` may stay at stream 0. The boot script also seeds tag 5 in
silence. Check the PCM state and volume response too. `0x4a` is maximum gain.

## Troubleshooting

See [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md). Quick list:

- **Silent after boot / sound disappears after a while** — check `pgrep -a gpioset`. If
  nothing runs, GPIO4 is not held (missing `libgpiod` tools, or an old unit file where the
  `gpioset` daemon was killed when the oneshot service ended).
- **Clipping or unexpectedly loud audio** — pause and mute immediately. Leave playback
  stopped and check [the Air Plus routing notes](docs/TROUBLESHOOTING.md#air-plus-routing).
- **`journalctl -b | grep -i "ordering cycle"`** — a unit ordered `After=multi-user.target`
  while being `WantedBy=` it makes systemd drop a job. The shipped units avoid this.
- **Anything else** — `sudo ./diagnose.sh`.

## Technical deep-dive

- [docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md) — audio architecture and vendor bridge protocol.
- [docs/REVERSE-ENGINEERING.md](docs/REVERSE-ENGINEERING.md) — how the protocol was reconstructed.

## Scope & compatibility

The original Air Plus fix was tested on two Ryzen 5 6600H units with CachyOS
and PipeWire. On Fedora 45 COSMIC (kernel `7.3.9-300.fc45.x86_64`), an
[Air Plus owner verified the automatic `0x22` route](https://github.com/avrora13377/Chuwi-CoreBook-Air-Audio-Fix/issues/3#issuecomment-7996748323)
with playback, volume changes, mute and stop/start. The updated `0x11` route
has offline test coverage. Hardware reports for that route are welcome.

The installer refuses to run if no Conexant codec is
found and requires `FORCE=1` on an unknown codec subsystem, because it writes raw vendor
commands to the hardware. Other boards may need their own firmware (`8022Register` in the
Windows driver's `ext-OEM-common.inf`), PA I²C address (`AMP_ADDR`) and init tables.

The Air Plus keep-alive requires SN6180 `0x14f120d1:0x20147054` and checks
analog playback on PCM device 0. Forcing an installer profile does not bypass
these checks.

## CoreBook X (experimental)

On the X only the right speaker works out of the box. The left one is an AW88298 amplifier fed
over I2S by the Conexant codec, and nothing in Linux sets it up. `corebook-x/aw88298-daemon.py`
configures the amp over I2C, routes the left channel to the codec's extra DAC and keeps both
volumes in sync. Related kernel work: thesofproject/linux#5687. Read-only self-check:
`sudo python3 /usr/local/lib/corebook-audio/aw88298-daemon.py --probe`.
Start with a low volume and read [corebook-x/README.md](corebook-x/README.md) first.

## Tests

`python3 tests/test_maintain_stream.py` exercises both Air Plus routes, malformed
snapshots, pause, recovery and shutdown against a fake HDA codec. No root required.

`python3 tests/test_corebook_x.py` checks the CoreBook X daemon against a fake codec and a fake
amplifier (same registers, values and order as the original daemon). It does not replace testing
on the real machine.

## Credits

- Thanks to [me-ra-n](https://github.com/me-ra-n) for tracking down the
  `0x22 → 0x23` workaround, sharing before/after logs and
  [testing the automatic fix on a Fedora Air Plus](https://github.com/avrora13377/Chuwi-CoreBook-Air-Audio-Fix/issues/3#issuecomment-7996748323).
- Reverse-engineered from the vendor driver with lots of framed-I²C packet capturing,
  disassembly and stubbornness.
- [calyx01](https://github.com/calyx01/Chuwi-CoreBook-Air-Audio-Fix) - fork for the 14"
  CoreBook Air: the DAC stream keep-alive idea, the HDA wire-format vs ioctl packing finding
  and libgpiod v2 handling.
- [pacomont/chuwi-corebook-x-left-speaker](https://github.com/pacomont/chuwi-corebook-x-left-speaker) -
  CoreBook X: audio path, AW88298 register values, Force Boost finding and the original daemon
  that `corebook-x/` is a port of (GPL-2.0-or-later).

## Thanks for testing:
Corebook X:
[BenoitAmauryHage](https://github.com/avrora13377/Chuwi-CoreBook-Air-Audio-Fix/issues/2)

Corebook Air:
[calyx01](https://github.com/calyx01/Chuwi-CoreBook-Air-Audio-Fix)
[me-ra-n](https://github.com/avrora13377/Chuwi-CoreBook-Air-Audio-Fix/issues/3)

## License

MIT — see [LICENSE](LICENSE), **except** `corebook-x/`, which is a derivative of a
GPL-2.0-or-later work and stays under GPL-2.0-or-later (see [corebook-x/COPYING](corebook-x/COPYING)).
