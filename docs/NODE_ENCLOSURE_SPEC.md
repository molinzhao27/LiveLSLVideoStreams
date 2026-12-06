# 3D-printed node case and bracket: design spec

Brief for designing printable parts for the wireless camera nodes. Nothing here
has been designed or printed yet. Dimensions marked **verify** must be checked
against the official mechanical drawings or measured on the real parts before
printing.

## Context

Each camera node is a GoPro HERO13 Black, a small Raspberry Pi and a USB power
bank, placed around a clinical recording room for 3–5 hour sessions (see
[PI_NODE_SETUP.md](../PI_NODE_SETUP.md)). The Pi records the GoPro over one short
USB cable that also powers the camera. A patient walks around the room, so a
falling part is a safety risk, not just a broken part.

Board options (one design should support them through a parameter):

| Board | Use | Board size | Mounting holes |
| --- | --- | --- | --- |
| Raspberry Pi 3 Model A+ (preferred) | Nodes with live preview | 65 × 56 mm | 4 × M2.5, 58 × 49 mm rectangle, 3.5 mm in from the edges (**verify**) |
| Raspberry Pi 5 | Original plan | 85 × 56 mm | 4 × M2.5, 58 × 49 mm rectangle, 3.5 mm in from the edges (**verify**) |
| Raspberry Pi Zero 2 W | Nodes without live preview | 65 × 30 mm | 4 × M2.5, 58 × 23 mm rectangle, 3.5 mm in from the edges (**verify**) |

Get exact hole positions, port locations and component heights from Raspberry
Pi's official mechanical drawings (datasheets.raspberrypi.com, search
"mechanical drawing"). The Pi 5 needs the official Active Cooler: its height and
the airflow it needs must come from the drawings too.

## Parts to design

1. **Pi case** with vents, for the chosen board.
2. **Node bracket**: one rigid piece holding the GoPro, the Pi case and the power
   bank, mounted on a light stand or clamp. It must also work without the case
   (Pi on standoffs) if that turns out simpler.

## Requirements

**GoPro mount**
- 3-prong receiver that mates with the HERO13's built-in 2-prong folding fingers,
  locked with an M5 thumb screw (about 20–25 mm long) and nut. Copy the geometry
  from a proven open GoPro-mount model or measure a real GoPro mount; don't guess
  it (**verify**).
- Tilt adjustment of at least ±45° so the camera can aim down at the patient area.
- Leave clear access to the GoPro's USB-C port: the side door is open or removed
  because the battery is out. Allow a cable bend radius of at least 15 mm.
- HERO13 body is about 72 × 51 × 34 mm and about 150 g (**verify** on the camera).

**Pi case**
- Vents on at least two sides. For the Pi 5, keep the Active Cooler's intake and
  exhaust open.
- No tools needed to remove the microSD card: cards are pulled after sessions.
- Openings for the power input (micro-USB on the A+ and Zero 2 W, USB-C on the
  Pi 5), the USB port used for the GoPro (USB-A on the A+ and Pi 5, micro-USB on
  the Zero), and a window for the status LEDs. Other ports can be covered.
- Fix the board with M2.5 screws into heat-set inserts or printed standoffs.

**Power bank**
- Held by two 20 mm hook-and-loop straps through slots, so different banks fit.
  Typical 20,000–25,000 mAh banks are about 150–160 × 70–80 × 25–30 mm and
  400–600 g (**measure the chosen bank**).
- Its ports must stay reachable for charging without removing it.

**Mounting and strength**
- 1/4"-20 heat-set insert (or captive nut) in the base for light stands and
  clamps. A 3/8"-16 option is a bonus.
- Total node mass is roughly 0.6–0.9 kg. Design for at least 2 kg, with the
  centre of mass close to the 1/4"-20 mount so it does not tip the stand head.
- A tether hole for a safety cord to the stand. Printed parts must not be the only
  thing holding equipment above head height.

**Sync LED / optical fiber (main optical sync mechanism)**
- Internal 3 mm LED pocket inside the Pi case aligned with a **1 mm optical
  fiber** (PMMA, black-jacketed) ferrule/clamp, plus a small clip on the GoPro
  mount holding the fiber tip at the **top-left or top-right corner of the lens
  bezel** (same vertical row on all 4 nodes to keep rolling-shutter scanout
  consistent, zero stray light in the room).
- Access to Pi header Pins 9 (GND) and 11 (GPIO17) inside the case (a 2-pin
  DuPont header with inline 330 Ω resistor).
- Alternative if not using optical fiber: a short hooded 3 mm LED arm clipped
  to the GoPro mount aimed inward at a corner of the lens, shielded from the
  patient's view.

**Cables**
- Short cable runs: Pi to GoPro about 15–30 cm, bank to Pi about 15–30 cm.
- Clips or channels for both cables, with strain relief at the GoPro end.

**Environment and use**
- Material: **PETG** (or ASA). PLA softens around 55–60 °C, and a closed Pi case
  next to a warm GoPro can get close to that.
- Smooth, wipeable outer surfaces with few deep crevices (hospital cleaning).
  Check local infection-control rules.
- A recessed area for a node label ("cam1" … "cam4").

## Deliverables for the design session

- Parametric **OpenSCAD** source with a board parameter (A+, Pi 5, Zero 2 W) and
  all key dimensions as named variables at the top.
- Exported STLs for each board variant.
- A README with print settings (suggested: PETG, 0.2 mm layers, 4 perimeters,
  30–40% infill on the bracket, GoPro fingers printed flat so layer lines are not
  loaded in peel), the hardware list (M2.5 screws and inserts, M5 thumb screw and
  nut, 1/4"-20 insert, straps), and a test-fit checklist.
- First print a small test coupon of the GoPro fingers and the Pi hole pattern
  before printing full parts.

## Expected savings

Printing the case and bracket instead of buying them saves roughly $15–75 per
node (cases $5–25; mounts $35–70, partly replaced by a cheap stand or by fixing
brackets to existing furniture):

| Node | Bought parts | With printed case and bracket |
| --- | --- | --- |
| Pi 3 Model A+ | ~$155–280 | ~$140–225 |
| Pi 5 | ~$265–385 | ~$245–315 |

Prices are approximate (October 2026); see
[HARDWARE_SHOPPING_LIST.md](HARDWARE_SHOPPING_LIST.md).
