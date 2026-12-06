# Hardware shopping list (wireless camera nodes)

Researched mid-October 2026 from retailer and spec pages via search results; the
pages themselves could not be opened. **Treat every price as approximate and
check stock and price before buying.** Raspberry Pi, microSD and laptop prices
rose during 2026. The four GoPro HERO13s are already owned.

## Per camera node (×4)

| Item | Pick | Alternatives | Approx. price |
| --- | --- | --- | --- |
| Raspberry Pi | **Pi 5, 2 GB**: the node only copies a ~6 Mbps stream, so more RAM buys nothing | Pi 5 4 GB ($110); 1 GB ($45) probably works, little headroom | $77.50 (official list price after the Oct 1, 2026 increase) |
| Cooler | **Official Active Cooler** | Waveshare clone | $5–15 |
| Case | **KKSB aluminium Pi 5 case** (fits the cooler, wall-mount keyholes) | Vilros cooler-compatible acrylic case ($10); Pimoroni Pibow Coupe 5 ($20) | ~$20–30 (US price unconfirmed) |
| microSD | **SanDisk High Endurance 128 GB** | Samsung PRO Endurance 128 GB (~$77) | $37 on sale, ~$61 usual |
| Battery | **Anker Power Bank 25K 165 W, built-in cables (A1695)**: 90 Wh, 4 outputs, pass-through charging documented | Anker 737 24K ($88–95); UGREEN Nexode 25,000 mAh 200 W | ~$105–135 |
| GoPro power | **Measure first** (power meter below): if the Pi's USB with `usb_max_current_enable=1` (1.6 A total) runs the GoPro for 5 hours, nothing extra is needed | **Waveshare USB3.2-Gen1-HUB-4U** (states up to 2 A per port; its wiki also says 1.2 A, so verify) plus a USB-C PD trigger cable to power it; official Raspberry Pi USB 3 hub ($12, per-port limit unpublished) | $0 / ~$30 |
| Cables | Short USB-A to USB-C data cable (Pi to GoPro), short USB-C to USB-C power cable (bank to Pi) | Anker or Cable Matters short packs | ~$10–20 |
| Sync LED | **3 mm visible red or green LED + 330 Ω resistor + 2-pin DuPont jumper** on Pi GPIO17 (Pin 11) / GND (Pin 9), plus **1 mm black-jacketed PMMA optical fiber** routed to the GoPro lens bezel corner | Direct hooded 3 mm LED on a short printed arm | ~$1–5 |
| Mounting | Light stand + clamp; GoPro-to-1/4"-20 adapter; Velcro One-Wrap straps for Pi and bank | Neewer 7 ft stands (2-pack ~$41); Manfrotto 035 super clamp (~$47) | ~$35–70 |

Estimated node draw: Pi 5 about 3–4 W plus GoPro about 3–5 W (calculated from
GoPro's 1080p30 battery-life figure; no measured webcam-mode value was found).
That is 6–9 W, so a 90 Wh bank (about 65–75 Wh usable at 5 V) gives roughly
7–10 hours. A power-bank glitch while plugging/unplugging its charger can reboot
the Pi, and a GoPro without its battery stays off after a power dropout:
don't change cables mid-session.

Optional: a 3D-printed Pi case and node bracket saves roughly $15–75 per node.
Design brief: [NODE_ENCLOSURE_SPEC.md](NODE_ENCLOSURE_SPEC.md).

## Shared items

| Item | Pick | Alternatives | Approx. price |
| --- | --- | --- | --- |
| Laptop | **Lenovo LOQ 15 (15AHP11), Ryzen 7 250, 32 GB / 1 TB**: 8 cores, Ethernet, 3× USB-A, strong cooling | Budget: LOQ 15 (2026) i5-13450HX, 16 GB / 512 GB ($900; replace the SSD). Business: ThinkPad E16 Gen 3, Core Ultra 7 255H, 32 GB / 1 TB, Windows 11 Pro ($1,650) if hospital IT requires it | $1,249 (Best Buy Marketplace listing; check warranty) |
| Wi-Fi router | **GL.iNet Flint 2 (GL-MT6000)**: Wi-Fi 6, fully offline web setup, fixed channel, isolation toggle, DHCP reservations, 4 LAN ports | GL.iNet Beryl AX travel router (~$70–85, USB-C powered); ASUS RT-BE58U (~$109–130; offline first-run setup unconfirmed) | ~$113–160 |
| Ethernet | Cat6, 10 ft (laptop to router) | — | ~$7–12 |
| Power meter | **FNIRSI FNB58** (buy the FNIRSI-branded one): logs V/A/W, shows the power bank's PD profiles | ChargerLAB POWER-Z KM003C (~$82–110) | ~$35–45 |
| Event keypad | **Keychron K0 Max**: 2.4 GHz dongle, remap keys to F13–F24 in Keychron Launcher | Epomaker EK21 ($32–40, VIA); Keychron Q0 Max ($109–115, stock uncertain) | ~$49–65 |
| Bench supplies | Official Raspberry Pi 27 W USB-C supply (for setup at a desk) | — | ~$14 each |
| microSD reader | Kingston MobileLite Plus (for `--from-dir` collection) | — | ~$16 |

Keypads sleep when idle: set a long sleep timeout and in Windows Device Manager
turn off "Allow the computer to turn off this device to save power" for the dongle.

## Patient pouch

| Item | Pick | Alternatives | Approx. price |
| --- | --- | --- | --- |
| Neon phone power | The Neon phone lasts about **4 hours at 200 Hz**, so 3–5 hour sessions need charging while recording: use **the USB-C hub with power delivery that Pupil Labs tested** ("Using a USB hub" page in their docs) | UGREEN 5-in-1 USB-C hub with 100 W PD ($34–46); Anker 555 8-in-1 ($40–75). Not Pupil-tested: try with Neon first | — |
| Pouch power bank | **Anker Zolo 10K 30 W with built-in USB-C** | Anker Nano 10K 30 W ($42–65) | ~$30 |
| Cyton battery | Nothing required: the kit LiPo or 4×AA covers 5 hours (~70 mA draw). For back-to-back sessions, a spare 1,000 mAh+ LiPo and charger (e.g. Adafruit 2000 mAh #2011). **Check polarity** on non-OpenBCI batteries; don't use lithium AAs | — | ~$12–20 |

## Rough total (4 nodes + shared + pouch)

About **$2,300** at the low end and **$3,400** for the picks above (about $3,800
with the ThinkPad). Of that, the four nodes are about $1,100–1,700.

## Not verified

All prices and stock; US prices for the KKSB and Vilros cases; pass-through
support on the Anker 737 and UGREEN banks; the Waveshare hub's per-port current
(2 A vs 1.2 A); the model of the Pupil-tested hub; the GoPro HERO13's real draw
in webcam mode; whether the ASUS router finishes setup without internet; sleep
timeout support on the K0 Max and EK21.
