# Raspberry Pi 5 / HERO13 camera node

The HERO13 pans on a **24-position, 15° deck rosette** and tilts continuously on a separate **M5 GoPro axle**. With the deck level, pan is about world vertical and pitch is about the camera's horizontal axle. The modeled range is **360° pan × −45° to +45° tilt**. The camera, USB lead and optical lead need a service loop for a finite sweep. Unwind to the starting position before another turn.

Start with the fit coupon, turret and knob. A finished node uses the base, lid, turret, knob, receiver and one of the two optical clips. The clip grips the exposed rim of the removable lens protector and follows both axes.

![Assembled node at 15° pan and −10° tilt with the fiber clip](preview_assembled.png)

## Files and verified print dimensions

Import at **100% in millimeters**. The XYZ bounds below were read from the Pi 5 binary exports in their supplied bed orientations.

| STL | Bed X × Y × Z (mm) | Print face and function |
| --- | --- | --- |
| [pi_case_base.stl](pi_case_base.stl) | 200 × 174 × 44.60 | Deck underside down. Houses the Pi, fixed pan rosette, side-loaded M5 nut, underside stop pocket and cable bridges. |
| [pi_case_lid.stl](pi_case_lid.stl) | 107 × 72 × 3.20 | Flat underside down. Vented cover with a 38 × 9.5 × 0.55 mm label recess. |
| [gopro_pan_turret.stl](gopro_pan_turret.stl) | 65.40 × 65.40 × 11.76 | Receiver mounting face down. Mating teeth, pilot socket and M4 nut recesses face up on the bed. |
| [pan_lock_knob.stl](pan_lock_knob.stl) | 26.40 × 26.40 × 9.00 | Washer side down. Eight-lobe knob captures an 8 mm AF hex bolt head. |
| [gopro_mount_prongs.stl](gopro_mount_prongs.stl) | 71.50 × 64 × 15.40 | Plain outer cheek down. Three-prong pitch receiver with a side-access arch over the knob. |
| [fiber_bezel_clip.stl](fiber_bezel_clip.stl) | 40.55 × 16.85 × 18.25 | Bezel-facing back down. Stepped fiber guide with radial jacket clamp. |
| [led_hood_arm.stl](led_hood_arm.stl) | 40.31 × 16.61 × 18.27 | Bezel-facing back down. Alternative inward-facing socket for a 3 mm LED. |
| [test_coupon.stl](test_coupon.stl) | 115.70 × 58 × 25.70 | Frame down. Full deck rosette, pilot, working-nut slot and stop pocket, plus Pi mounting pattern, short fork and optical gauges. |

The [Blender assembly](node_mount.blend) separates Printable Parts, Reference Hardware and Studio. The coupon and alternative hood are hidden in the assembly. The scene is posed at +15° pan and −10° tilt. The [open enclosure](preview_ports_open.png) shows the GPIO leads and internal ferrule. The [bed layout](preview_printable_parts.png) labels all eight exports.

## Pan joint and retention

![Exploded joint showing the tilt axle, hand knob and both faces of the rosette](preview_pan_tilt.png)

The turret carries the receiver on two M4 fasteners 52 mm apart. The opposed radial teeth run from radius 10 to 23 mm. An integral Ø14.0 mm pilot on the deck fits a Ø14.6 mm socket in the turret. Turn the knob through either side of the receiver arch. Its lobes project beyond the cheeks, so the camera, lid and bank can stay installed.

One **fully threaded M5 × 35 mm, 0.8 mm pitch hex-head bolt** runs down through the knob, washer, turret and fixed deck nut. A second, **nylon-insert stop nut** on the bolt tip sits inside the Ø14 mm underside access well. Set the locked axial gap between this nut and the well ceiling to **2.2 mm**. Loosening about 2½ turns gives 2.0 mm lift, enough to clear the 1.12 mm modeled peak-to-opposing-tip interference. At full release the pilot still overlaps its socket by **1.2 mm**. The working nut stays threaded and the stop limits further lift. Support the camera while adjusting. Stop turning when the travel ends.

## Mechanical interfaces

| Interface | Design dimensions and access |
| --- | --- |
| Pi 5 | 85 × 56 mm board. Relative to its SD-end / power-edge corner, hole centers are X = 3.5, 61.5 and Y = 3.5, 52.5 mm. Four Ø7 × 6.5 mm posts have Ø2.15 mm pilots for M2.5 screws. |
| Active Cooler and GPIO | Lid underside is 27 mm above PCB top. The cooler reference is 63.5 × 42.5 × 13.7 mm. Allowing 2.8 mm for the mounting stack gives 10.5 mm headroom above that envelope. Lid slots admit air and opposite long walls provide crossflow. Route the jumper along the header edge, clear of the fan. |
| Ports and SD card | 19 × 12 mm USB-C opening and 43.68 × 20 mm opening for the USB-A stacks. A 30 × 19 mm opening and a finger scoop let the SD card slide straight out with the lid installed. A 12 × 9 mm window serves the status light on the SD end. |
| Camera receiver | Three 3.0 mm ears with two 3.2 mm gaps. Ø15 mm tips, Ø5.2 mm axle bore, 8.25 mm across-flats × 1.65 mm anti-rotation recess. A full M5 nut projects beyond the recess. The M5 axle clamps pitch independently of the pan joint. |
| Camera envelope | 71.8 × 50.8 × 33.6 mm. Pivot is 96 mm above the underside at deck coordinates (−57, −44) mm. The assumed body bottom is 11 mm above the pivot. Cable and door assumptions are listed with the sweep below. |
| Stand and tether | Top-loaded 1/4″-20 hex nut pocket, 11.35 mm across flats × 5.8 mm deep, with a Ø6.9 mm bore from below. Bearing floor is 3.7 mm thick. Axis is 7 mm toward the camera side and 1 mm toward the bank from deck center, 67.3 mm from the pan axis. A separate Ø6.5 mm tether hole sits at the rear corner. |
| Power bank | Four 22 × 4 mm slots for two 20 mm straps. Slot-pair centers are 86 mm apart across the bank and straps are 104 mm apart along it. The pictured bank is 160 × 80 × 30 mm. Anker lists the shopping-list A1695 at approximately 157 × 54 × 49 mm. Use a nonslip pad, select strap length for the actual cross-section and check the retractable cable exit. [Anker A1695 specifications](https://www.anker.com/products/a1695-anker-power-bank-25000mah-165w?variant=46386686591126) |

The Pi port and hole locations and the cooler envelope use the manufacturer's reference drawings. The camera body follows GoPro's published envelope. The pivot offset, lens protector, DuPont height, optical fit and open-door sweep need measurements on the installed hardware. [Pi 5 drawing](https://datasheets.raspberrypi.com/rpi5/raspberry-pi-5-mechanical-drawing.pdf) · [Active Cooler drawing](https://pip-assets.raspberrypi.com/categories/993-raspberry-pi-active-cooler/documents/RP-008187-DS-1-raspberry-pi-active-cooler-mechanical-drawing.pdf) · [GoPro HERO13 specifications](https://gopro.com/en/us/shop/cameras/buy/hero13black/CHDHX-131-master.html?tab=tech-specs)

### Balance and combined clearance

The stand position uses a provisional Pi 5 mass estimate. A centered 500 g bank, 160 g camera, 90 g Pi/cooler and printed parts at an effective 0.70 g/cm³ put the level assembly's projected center at approximately (−6.5, +1.4) mm. With a 400–650 g bank its estimated Y position spans −2.3 to +5.7 mm. Pitching the camera 45° can shift the projection about another 4 mm in the pan direction. Small hardware, cables and strap placement affect balance. Verify it with the actual node and stand plate.

Blender sampled **360 yaw angles × 91 pitch angles = 32,760 poses per board**, in 1° increments. Every sampled pose cleared the enclosure, lid and bank. Pitch was applied around the local M5 axle before world-Z pan. The conservative camera-side envelope stayed at least **3.84 mm above the bank top**. The rotating turret/receiver footprint stayed at least **5.09 mm from the bank's front face**.

| Item checked | Modeled bound or method |
| --- | --- |
| Camera and optics | Full 71.8 × 33.6 × 50.8 mm body box, bottom 11 mm above the axle; both actual clip meshes against the fork and enclosing boxes against external obstacles. |
| USB-C exits | Both side faces, full body height, 18 mm straight plug, 15 mm bend radius and 3 mm cable radius. The envelope extends 36 mm sideways and 18 mm beyond the front, rear, top and bottom of the body. |
| Open or removed door | Removed-door case is covered by the body. For an attached door, the sweep encloses any opening angle in a sphere around either modeled upper side hinge, centered fore/aft. Assumed leaf length ≤51 mm, half-width ≤16 mm, plus 2 mm hinge/thickness allowance. Measure the actual leaf and hinge location before relying on this result. |
| Fixed equipment | Full enclosure and lid including 1.6 mm screw-head allowance. Bank obstacle is 164 × 84 × 53.1 mm above the deck, allowing for pad and straps. |
| Released joint | The turret, knob and receiver were lifted 2.2 mm and swept past the complete base, including its pilot and tie bridges, in 360 steps. Surface probes checked seating/relief at all 24 indexes. The available **locking** orientations are 0°, 15°, …, 345°. |

The sweep covers the rigid parts and the bend next to the camera plug. The fitted fiber route also cleared the base, lid, turret, receiver, bank, thumbscrew, camera and protector in the saved pose. Actual loop length, fiber bend radius, cable torsion, hardware strength and door dimensions need bench verification.

## PETG print and hardware

Use PETG, a 0.4 mm nozzle, 0.20 mm layers, at least four perimeters and five top/bottom layers. Start with 35–40% infill on the plate and receiver. Use solid local infill around the stand nut, tether and fork roots. Print both optical parts in opaque black. The main walls and lid are 3.0 and 3.2 mm respectively.

- **Base and lid.** Print flat as supplied. Allow at least 200 × 174 mm usable bed area plus any brim. Inspect the slicer preview at the port roofs, tie bridges and internal LED shelf. Add removable supports under the longer spans if your PETG bridge test calls for them. Keep the small optical bores and screw pilots free of support.
- **Turret and knob.** Print both exactly as supplied, with the teeth, M4 pockets and knob hex recess facing up. Use at least five perimeters and solid local infill around the tooth ring, pilot, bolt-head land and nut pockets. Keep support out of both mating faces. Inspect for elephant foot, loose strands and first-layer flare at the turret mounting face.
- **Receiver.** Print on its broad outer cheek as exported. This places the ear outlines and their roots in the layer plane. Use removable support in both inter-ear gaps and under elevated islands. Clean the gaps, axle bore and shallow nut register before assembly.
- **Optical clips and coupon.** The clips sit on their flat bezel-facing backs. Support the cantilever locally, mask the bores from support and clean the tip by hand. The coupon prints on its thin frame. Match final nozzle, material and extrusion compensation. Check the receiver again after printing it in its final orientation.

| Quantity | Hardware per node |
| --- | --- |
| 1 each | Raspberry Pi 5, Official Active Cooler, microSD, HERO13 Black with folding fingers and removable lens protector, suitable USB power bank |
| 4 + 4 | M2.5 × 6 mm pan-head board screws and M2.5 × 8 mm lid screws for printed pilots. Tap or form the threads on the coupon first. |
| 2 sets | M4 × 18 mm receiver foot screws, 0.8 mm washers and standard M4 hex nuts, nominal 7 mm AF × 3.2 mm high, in the turret underside recesses. Verify full nut engagement and free pan. |
| 1 pan set | Fully threaded M5 × 35 mm hex-head bolt (8 mm AF), one 1.0 mm-thick washer (about 11 mm OD), one standard M5 nut (8 mm AF × 4 mm), one M5 nylon-insert stop nut (8 mm AF × 5 mm). Use a thin-wall 8 mm socket with OD below 14 mm for setup. |
| 1 set each | M5 GoPro thumbscrew with approximately 20–25 mm usable shank and standard 8 mm across-flats nut. Standard 1/4″-20 UNC nut, nominal 7/16″ across flats, plus a stand stud or removable adapter with sufficient reach. |
| 2 + 2 | 20 mm hook-and-loop bank straps, typically 300 mm or longer depending on overlap, and small releasable cable ties for the deck bridges. Use a nonslip bank pad and an independent equipment safety tether rated for the installed load. |
| 1 circuit | Visible 3 mm red or green LED, 330 Ω inline resistor, two-position 2.54 mm DuPont connector, flexible insulated wire and opaque heat-shrink |
| Fiber option | 1 mm PMMA core with a measured jacket OD that fits Ø2.25 mm, two short M2 nylon-tipped or nylon grub screws for jacket retention, and a removable opaque sleeve for the LED entrance |
| Either bezel clip | One M2 nylon screw for the side jaw, a thin non-marking pad and a small retaining sleeve for the direct LED if selected. Size screw lengths on the print. |
| Cabling | Short USB-A to USB-C data lead, USB-C power lead, and the powered hub if required by the node's power test. The optional hub needs its own support. |

## Assembly and optical alignment

### Assemble and set the pan lock

1. Slide the standard M5 working nut into the deck seat's side slot. On the separate turret, put the washer and knob on the flat upper face. Drop the M5 × 35 bolt through them and seat its hex head in the knob.
2. Lower the receiver over the knob. With the turret underside still accessible, hold both M4 nuts in their hex recesses and fasten the receiver with the M4 screws and washers.
3. Place the assembled turret on the deck pilot. Mesh the teeth and turn the knob to thread the bolt into the fixed nut. Hand-tighten with the teeth seated.
4. From below, fit the nylon-insert nut with its metal bearing face **toward the pocket ceiling**. With the specified 5 mm nut and 11 mm well, set its lowest face **3.8 mm above the deck underside** while locked. This gives 2.2 mm travel and approximately one thread past the insert. Measure on the print, mark the nut and bolt, and test release and retention before adding the camera.

### Install equipment and route the leads

1. Secure the GoPro with its M5 tilt thumbscrew. Seat the 1/4″-20 stand nut from above before strapping down the bank. Measure stud projection through the 3.7 mm floor and check full nut engagement and tip clearance.
2. Fit the cooler, fasten the board and connect **physical Pin 11 (GPIO17) → 330 Ω → LED anode**, with the cathode returning to **Pin 9 (GND)**. Sleeve the resistor and leads. Lay both wires along the header edge. The [node setup guide](../docs/PI_NODE_SETUP.md) gives the blink and recording commands.
3. **Fiber option.** Push the LED dome into the internal Ø3.25 mm pocket from the GPIO side. Retain the flange with an opaque removable sleeve or a small dab of removable, electronics-compatible silicone. Feed the fiber through the left end of the case. The jacket seats 5.3 mm in, then the Ø1.25 mm core passage leads to the LED pocket at 9.25 mm. Start with approximately 4 mm of bare polished core and trim for dome contact. Tap the Ø1.7 mm radial pilot M2 and clamp the jacket gently with a headless screw. At the camera, feed the fiber into the black clip, strip about 3.2 mm at its tip and set it flush or slightly proud. Secure the jacket at the second radial pilot.
4. **Direct LED option.** Route the two insulated leads through the 5.5 × 6 mm opening beside the internal ferrule and protect them from abrasion. Insert the LED into the back of the arm's Ø3.25 × 5.2 mm socket. Retain and light-seal the flange with an opaque sleeve. The remaining 7.9 mm hood has a Ø2.45 mm inward-facing aperture.
5. Lower the selected clip over the **top edge of the lens protector** with its barrel forward. Nominal jaw gap is 33.0 mm, grip depth is 3.8 mm and the legs descend 12 mm. Pad the opposing jaw and snug the M2 nylon screw against the protector's edge. Keep the screw and pad clear of the glass. The tip sits 9.5 mm across and up from the modeled optical center and 4.5 mm forward of the nominal glass plane. Adjust core protrusion or edit the tip offsets to bring the flash into the recorded corner.
6. Use a releasable tie on the fixed bridge near (−88, −17) mm, just outside the turret, and another through the transverse receiver slot below the tilt axle. Route the free USB and optical loops on the outboard side with slack for pitch at both pan limits. Leave the knob, SD path and fan clear. Respect the fiber supplier's minimum bend radius. Strap in the bank with its ports exposed and apply the label.

## Test-fit and commissioning checklist

- [ ] **Coupon first.** Lay the real Pi over all four pilots. Check screw engagement, free movement of both folding fingers, M5 insertion and nut seating. Test the Ø3.25 LED and Ø1.25 core gauges. Pair the coupon with the turret and knob, fit both M5 nuts, and set the stop. Check all 24 engagements, free release, residual pilot overlap and the ability to turn the knob with the receiver installed. Mark the stop nut and bolt so movement is visible. Tune hole compensation on these parts first.
- [ ] Measure the real protector width, lip projection and LED flange. Print one clip before the full base. Confirm it stays seated through tilt, does not turn the protector, clears the glass and leaves the camera controls accessible.
- [ ] Fit all connectors with their actual overmolds. Remove/reinsert the SD card with the lid on. Verify status-light visibility, GPIO jumper headroom and unobstructed cooler intake/exhaust.
- [ ] With the node supported, exercise **all 24 pan indexes** at −45°, 0° and +45° pitch and sweep between them with the door in its intended position and USB connected. Lift the turret before rotating and re-seat the teeth before tightening. Verify the stop nut retains the released camera and its witness mark stays aligned. Confirm at least **15 mm cable bend radius**, slack at both endpoints and no snag, connector load or optical clip movement.
- [ ] Record a blink in the actual webcam mode/FOV at both tilt limits. Locate the flash in a small corner ROI, compare its vertical image row across all four nodes and check for room-visible spill. Record the chosen position or ROI. If the emitter misses the frame, adjust and repeat before printing the other nodes.
- [ ] Bench-test retention, balance, stand engagement and bank slip with the real mass. The project load target is **2 kg**. Printed strength, cyclic pan/tilt retention, PETG creep and tether capacity still require a controlled load test away from people. For an elevated installation, independently tether the equipment to the support and use the site's mounting and cleaning approval process.
- [ ] Run a full **5-hour** powered recording with the intended power bank, cables and door configuration. Check for thermal throttling, cable dropouts, loss of sync flashes and any need for the powered hub.

## Rebuild and verification

Run the [parametric Blender script](build_node_mount.py) from this directory with Blender 5.2.2. Use a fresh Blender file. Give each variant its own output directory because the filenames are shared.

```sh
blender --background --factory-startup --python-exit-code 1 --python build_node_mount.py
NODE_BOARD='Zero 2 W' NODE_CAD_OUT=/tmp/node-zero NODE_RENDER=0 \
  blender --background --factory-startup --python-exit-code 1 --python build_node_mount.py
```

The three board presets are `Pi 5`, `Pi 3 Model A+` and `Zero 2 W`. All three built successfully. The supplied STLs and detailed hardware references use the **Pi 5**. Check alternate-board ports, LEDs, card access and installed electronics against the target board before printing. Blender models one numerical unit per millimeter and uses metric display scale 0.001.

For each binary STL the generator checks triangle area, welded edge pairing and winding, shell connectivity, bed origin and bounds within 0.001 mm of the rotated Blender mesh. All eight Pi 5 exports passed, as did the eight exports for each alternate preset. Center rays also checked the pan and tilt bores, M4 mounting holes, internal ferrule and both optical tip passages. The generator saves the combined sweep counts and clearance figures as scene properties.
