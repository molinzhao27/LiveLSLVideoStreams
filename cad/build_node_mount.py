"""Build in an empty Blender 5.2 scene. Units in this file and in every STL are mm.

blender --background --factory-startup --python build_node_mount.py
Set NODE_CAD_OUT to generate in another folder. NODE_RENDER=0 skips previews.
"""
import math
import os
import struct
from collections import Counter, defaultdict
from pathlib import Path

import bmesh
import bpy
from mathutils import Matrix, Vector

OUT = Path(os.environ.get("NODE_CAD_OUT", Path(__file__).resolve().parent))
BOARD = os.environ.get("NODE_BOARD", "Pi 5")
# width, depth, X/Y pitch, entry side(s) and nominal power-port X from SD end.
# Non-Pi-5 port positions are starting values. Measure before exporting a variant.
BOARDS = {"Pi 5": (85, 56, 58, 49, 11.2),
          "Pi 3 Model A+": (65, 56, 58, 49, 10.6),
          "Zero 2 W": (65, 30, 58, 23, 54)}
BW, BD, HX, HY, POWER_X = BOARDS[BOARD]
PCB_X, PCB_Y = 0, -77
HOLE_EDGE, PCB_THICK, STANDOFF, STAND_OD, M25_PILOT = 3.5, 1.6, 6.5, 7, 2.15
DECK_W, DECK_D, DECK_T = 200, 174, 9.5
WALL, LID_T, HEADER_CLEAR = 3, 3.2, 27
COOLER = (63.5, 42.5, 13.7)
COOLER_LIFT = 2.8  # allowance above PCB for processor/interface; verify installed height
BANK = (160, 80, 30)
BANK_Y, STRAP_X, STRAP_SLOT = 36, 52, (22, 4)
STAND_X, STAND_Y, STAND_AF, STAND_DEPTH = -7, 1, 11.35, 5.8
TETHER_X, TETHER_Y, TETHER_D = -88, 71, 6.5
CX, CY, PIVOT_Z = -57, -44, 96
PAN_TEETH, TOOTH_Z, TOOTH_RISE = 24, 20.0, 1.6
PAN_TOP, PAN_TRAVEL = 32.0, 2.2
KNOB_LO, KNOB_H, HEAD_FLOOR = PAN_TOP + 1, 9, 5
TIP_Z = KNOB_LO + HEAD_FLOOR - 35  # M5 x 35 fully threaded bolt
STOP_CEILING = 11.0
BANK_CLEAR = (164, 84, 53.1)  # includes pad, straps and 49.1 mm tall bank

CAM_W, CAM_H, CAM_D = 71.8, 50.8, 33.6
CAM_BOTTOM, CAM_BODY_D = 11, 28.2  # from pivot / excluding lens protector; measure
PRONG_T, GAP, EAR_D, PIVOT_D = 3, 3.2, 15, 5.2
PRONG_W = 3 * PRONG_T + 2 * GAP
FORK_RELIEF = 9.1
NUT_AF, NUT_SEAT = 8.25, 1.65  # shallow anti-rotation register in outer ear
FOOT_HALF, FOOT_H, FOOT_BOLT_Y, FOOT_BORE = 32, 8, 26, 4.5
LENS_W, LENS_H, LENS_RIGHT, LENS_TOP = 31.5, 31.5, 2.4, 2.2
JAW_GAP, JAW_WALL, JAW_D, JAW_DROP = 33.0, 3, 3.8, 12
LED_D, FIBER_D, JACKET_D, M2_PILOT = 3.25, 1.25, 2.25, 1.7
USB_BEND_R, TILT_DEG = 15, 45
POWER_WINDOW = (19, 12)
USB_A_WINDOW = (BD*.78, 20)   # spans both Pi 5 USB stacks
CARD_WINDOW = (30, 19)
STATUS_WINDOW = (12, 9)
LABEL_W, LABEL_D, LABEL_RECESS = 38, 9.5, .55
LED_SHOULDER, LED_POCKET_END, JACKET_SHOULDER = 9.25, 14.4, 5.3  # from left exterior
HOOD_LENGTH, HOOD_LED_DEPTH, HOOD_APERTURE = 13.1, 5.2, 2.45
FIBER_TIP_LENGTH, BARE_TIP_LENGTH = 14.5, 3.2
TIP_XZ, TIP_FORWARD = 9.5, 4.5     # from nominal lens centre / glass
TIP_BACK = Vector((.62,-.49,.62)).normalized()
PCB_Z = DECK_T + STANDOFF + PCB_THICK
LID_Z = PCB_Z + HEADER_CLEAR
LEFT, RIGHT = PCB_X - 14, PCB_X + BW + 8
FRONT, BACK = PCB_Y - 8, PCB_Y + BD + 8
CASE_CX, CASE_CY = (LEFT + RIGHT)/2, (FRONT + BACK)/2
CASE_W, CASE_D = RIGHT - LEFT, BACK - FRONT
PCB_HOLES = [(PCB_X + HOLE_EDGE + dx, PCB_Y + HOLE_EDGE + dy)
             for dx in (0, HX) for dy in (0, HY)]
LID_FIX = [(x, y) for x in (LEFT+4.8, RIGHT-4.8) for y in (FRONT+4.8, BACK-4.8)]
LED_Y, LED_Z = PCB_Y + BD - 3, PCB_Z + 8
LX = CX + CAM_W/2 - LENS_RIGHT - LENS_W/2
LZ = PIVOT_Z + CAM_BOTTOM + CAM_H - LENS_TOP - LENS_H/2
GLASS_Y = CY - CAM_D/2
# cross-section of the lens clamp in its fitted frame
JAW_Y = GLASS_Y + JAW_D/2
JAW_TOP = LZ + LENS_H/2 + 0.45
PRINT_ROT = {}
PARTS = {}
PAL = {}


def collection(name):
    c = bpy.data.collections.new(name)
    bpy.context.scene.collection.children.link(c)
    return c


def move(obj, coll):
    for old in list(obj.users_collection):
        old.objects.unlink(obj)
    coll.objects.link(obj)
    return obj


def material(name, rgb, metal=0, rough=.46):
    m = bpy.data.materials.new(name)
    m.diffuse_color = (*rgb, 1)
    m.use_nodes = True
    p = m.node_tree.nodes.get("Principled BSDF")
    p.inputs["Base Color"].default_value = (*rgb, 1)
    p.inputs["Metallic"].default_value = metal
    p.inputs["Roughness"].default_value = rough
    return m


def mesh_obj(name, verts, faces):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    obj = bpy.data.objects.new(name, mesh)
    WIP.objects.link(obj)
    return obj


def prism(points, lo, hi, axis="Z"):
    """Extrude a counter-clockwise XY, YZ or ZX outline; all mappings right-handed."""
    def xyz(a, b, t):
        return {"Z": (a, b, t), "X": (t, a, b), "Y": (b, t, a)}[axis]
    n = len(points)
    verts = [xyz(a, b, t) for t in (lo, hi) for a, b in points]
    faces = [tuple(reversed(range(n))), tuple(range(n, 2*n))]
    faces += [(i, (i+1) % n, n+(i+1) % n, n+i) for i in range(n)]
    return mesh_obj("profile", verts, faces)


def rounded(x, y, w, d, r):
    if not r:
        return [(x-w/2,y-d/2), (x+w/2,y-d/2), (x+w/2,y+d/2), (x-w/2,y+d/2)]
    r = min(r, w/2-.005, d/2-.005)
    pts = []
    for i, (sx, sy) in enumerate(((1,1),(-1,1),(-1,-1),(1,-1))):
        for k in range(9):
            angle = math.radians(i*90 + k*90/8)
            pts.append((x+sx*(w/2-r)+r*math.cos(angle), y+sy*(d/2-r)+r*math.sin(angle)))
    return pts


def slab(x, y, w, d, lo, hi, r=0, axis="Z"):
    return prism(rounded(x, y, w, d, r), lo, hi, axis)


def bore(x, y, dia, lo, hi, axis="Z", sides=64):
    # For a hexagon, x/y here are the radial plane coordinates; dia is across corners.
    return prism([(x+dia/2*math.cos(i*math.tau/sides), y+dia/2*math.sin(i*math.tau/sides))
                  for i in range(sides)], lo, hi, axis)


def hexseat(x, y, af, lo, hi, axis="Z"):
    return bore(x, y, af/math.cos(math.pi/6), lo, hi, axis, 6)


def along(start, end, dia):
    a, b = Vector(start), Vector(end)
    length = (b-a).length
    obj = bore(0, 0, dia, 0, length)
    mat = Matrix.Translation(a) @ (b-a).to_track_quat("Z", "Y").to_matrix().to_4x4()
    obj.data.transform(mat)
    return obj


def boolean(target, tool, mode):
    mod = target.modifiers.new(mode.title(), "BOOLEAN")
    mod.operation = mode
    mod.solver = "EXACT"
    mod.object = tool
    deps = bpy.context.evaluated_depsgraph_get()
    new = bpy.data.meshes.new_from_object(target.evaluated_get(deps))
    old = target.data
    target.modifiers.clear()
    target.data = new
    bpy.data.meshes.remove(old)
    waste = tool.data
    bpy.data.objects.remove(tool, do_unlink=True)
    bpy.data.meshes.remove(waste)
    return target


def add(obj, tool):
    return boolean(obj, tool, "UNION")


def cut(obj, tool):
    return boolean(obj, tool, "DIFFERENCE")


def paint(obj, name, coll, color):
    obj.name = name
    obj.data.materials.clear()
    obj.data.materials.append(PAL[color])
    move(obj, coll)
    return obj


def part(obj, name, color, rot=None):
    # The export and dimensional checks use the same explicitly triangulated mesh.
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bmesh.ops.remove_doubles(bm, verts=list(bm.verts), dist=.00006)
    bmesh.ops.dissolve_degenerate(bm, edges=list(bm.edges), dist=.00006)
    bmesh.ops.triangulate(bm, faces=list(bm.faces))
    bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
    if (any(not e.is_manifold for e in bm.edges) or any(not v.is_manifold for v in bm.verts)
            or bm.calc_volume(signed=True) <= 0):
        raise ValueError(f"{name} has invalid topology")
    bm.to_mesh(obj.data)
    bm.free()
    paint(obj, name, PRINT, color)
    PARTS[name] = obj
    PRINT_ROT[name] = rot or Matrix.Identity(4)
    return obj


def tie_bridge(base, x, y):
    # A reusable cable tie passes sideways below a 3.4 mm bridge.
    bridge = slab(x,y,12,9,DECK_T-.4,DECK_T+7,2)
    cut(bridge, slab(x,y,5.2,13,DECK_T-.9,DECK_T+3.6))
    add(base,bridge)


def pan_face(x, y, turret=False):
    """Matched radial facets. Both parts use the same diagonal across each flank."""
    # Crest/root flats relieve the tips. The intervening sloped faces carry the load.
    angles = [math.tau*(i+f)/PAN_TEETH for i in range(PAN_TEETH)
              for f in (0, .075, .425, .5, .575, .925)]
    verts = []
    for a in angles:
        phase = (a*PAN_TEETH/math.tau) % 1
        h = 2*min(phase, 1-phase)*TOOTH_RISE
        face = TOOTH_Z + (max(h, .24) if turret else min(h, TOOTH_RISE-.24))
        if turret:
            profile = [(2.75,PAN_TOP),(32.7,PAN_TOP),(32.7,22.3),(23,22.3),
                       (23,face),(10,face),(10,22.3),(7.3,22.3),
                       (7.3,26.2),(2.75,26.2)]
        else:
            profile = [(2.75,9.1),(23,9.1),(23,face),(10,face),
                       (10,19.6),(7,19.6),(7,25.7),(2.75,25.7)]
        verts.extend((x+r*math.cos(a),y+r*math.sin(a),z) for r,z in profile)
    faces = []
    n = len(profile)
    for i in range(len(angles)):
        j = (i+1) % len(angles)
        for k in range(n):
            m = (k+1) % n
            a, b, c, d = i*n+k, j*n+k, j*n+m, i*n+m
            faces.extend([(a,c,b),(a,d,c)] if turret else [(a,b,c),(a,c,d)])
    return mesh_obj("Indexed pan face",verts,faces)


def make_turret():
    o = pan_face(CX,CY,True)
    for dy in (-FOOT_BOLT_Y,FOOT_BOLT_Y):
        cut(o,bore(CX,CY+dy,FOOT_BORE,20,PAN_TOP+1))
        cut(o,hexseat(CX,CY+dy,7.3,20,26.0))
    # Broad receiver mounting face on bed, teeth and recessed pilot socket facing up.
    return part(o,"gopro_pan_turret","mist",Matrix.Rotation(math.pi,4,"X"))


def make_knob():
    pts = []
    for i in range(120):
        a = i*math.tau/120
        r = 12 + 1.2*math.cos(8*a)
        pts.append((CX+r*math.cos(a),CY+r*math.sin(a)))
    o = prism(pts,KNOB_LO,KNOB_LO+KNOB_H)
    cut(o,bore(CX,CY,5.5,KNOB_LO-1,KNOB_LO+KNOB_H+1))
    cut(o,hexseat(CX,CY,8.3,KNOB_LO+HEAD_FLOOR,KNOB_LO+KNOB_H+1))
    return part(o,"pan_lock_knob","amber")


def seat_fasteners(o,x,y,zoff=0):
    # Side-load the working nut. The separate underside cavity admits a thin socket
    # for the stop nut. A solid web between the two pockets provides the hard stop.
    cut(o,bore(x,y,5.5,zoff-1,zoff+26))
    cut(o,bore(x,y,14,zoff-1,zoff+STOP_CEILING))
    cut(o,hexseat(x,y,8.3,zoff+14,zoff+18.25))
    cut(o,slab(x-13,y,26,8.3,zoff+14,zoff+18.25))


def make_base():
    base = slab(0,0,DECK_W,DECK_D,0,DECK_T,9)
    # Open webs under the bank shorten the print and admit a finger to lift the bank.
    for x in (-28,27):
        cut(base,slab(x,BANK_Y+8,27,60,-1,DECK_T+1,7))
    for x in (-STRAP_X,STRAP_X):
        for y in (BANK_Y-43,BANK_Y+43):
            cut(base,slab(x,y,*STRAP_SLOT,-1,DECK_T+1,1.4))
    cut(base,bore(STAND_X,STAND_Y,6.9,-1,DECK_T+1))
    cut(base,hexseat(STAND_X,STAND_Y,STAND_AF,DECK_T-STAND_DEPTH,DECK_T+1))
    cut(base,bore(TETHER_X,TETHER_Y,TETHER_D,-1,DECK_T+1))
    add(base,pan_face(CX,CY))
    seat_fasteners(base,CX,CY)
    # The integrated wall is hollow throughout, including its lower vent openings.
    wall = slab(CASE_CX,CASE_CY,CASE_W,CASE_D,DECK_T-.45,LID_Z,5)
    cut(wall,slab(CASE_CX,CASE_CY,CASE_W-2*WALL,CASE_D-2*WALL,DECK_T-1,LID_Z+1,2))
    for x,y in LID_FIX:
        add(wall,bore(x,y,8.4,DECK_T-.3,LID_Z))
        cut(wall,bore(x,y,M25_PILOT,LID_Z-8,LID_Z+1))
    # Front (ZX plane), right and left (YZ plane) panels.
    cut(wall,slab(PCB_Z+3.2, PCB_X+POWER_X, POWER_WINDOW[1],POWER_WINDOW[0], FRONT-1,FRONT+WALL+1,2,"Y"))
    if BOARD == "Zero 2 W":
        cut(wall,slab(PCB_Z+3,PCB_X+41,11,15,FRONT-1,FRONT+WALL+1,1.5,"Y"))
    else:
        cut(wall,slab(PCB_Y+BD*.59, PCB_Z+7.3, *USB_A_WINDOW, RIGHT-WALL-1,RIGHT+1,2,"X"))
    # Left-end finger notch reaches the card BELOW the PCB. Scoop the deck too.
    cut(wall,slab(PCB_Y+BD/2,DECK_T+7,*CARD_WINDOW,LEFT-1,LEFT+WALL+1,4,"X"))
    cut(base,slab(LEFT-3,PCB_Y+BD/2,24,26,DECK_T-4,DECK_T+1,5))
    # Status light/power-button opening on SD end, field-trimmable.
    cut(wall,slab(PCB_Y+11,PCB_Z+1.3,*STATUS_WINDOW,LEFT-1,LEFT+WALL+1,1.6,"X"))
    for x in range(28, int(BW-4), 8):
        cut(wall,slab(LID_Z-12,PCB_X+x,15,4.4,FRONT-1,FRONT+WALL+1,1.9,"Y"))
    for x in range(7, int(BW-4), 8):
        cut(wall,slab(LID_Z-13,PCB_X+x,17,4.4,BACK-WALL-1,BACK+1,1.9,"Y"))
    # Coaxial ferrule: jacket seats at shoulder, 1 mm bare tip meets LED dome.
    # LED slips in from the board side, two leads exit into the open GPIO bay.
    add(wall,slab(LEFT+7,LED_Y,14.8,10,LED_Z-4.7,LED_Z+4.7,1.5))
    cut(wall,bore(LED_Y,LED_Z,FIBER_D,LEFT-1,LEFT+16,"X"))
    cut(wall,bore(LED_Y,LED_Z,JACKET_D,LEFT-1,LEFT+JACKET_SHOULDER,"X"))
    cut(wall,bore(LED_Y,LED_Z,LED_D,LEFT+LED_SHOULDER,LEFT+16,"X"))
    cut(wall,bore(LEFT+3.9,LED_Y,M2_PILOT,LED_Z,LED_Z+6))
    cut(wall,slab(LED_Y-7,LED_Z+6,5.5,6,LEFT-1,LEFT+WALL+1,1.7,"X"))
    add(base,wall)
    for x,y in PCB_HOLES:
        add(base,bore(x,y,STAND_OD,DECK_T-.3,DECK_T+STANDOFF))
        cut(base,bore(x,y,M25_PILOT,DECK_T-.8,DECK_T+STANDOFF+.5))
    tie_bridge(base,-88,-17)
    tie_bridge(base,90,4)
    return part(base,"pi_case_base","marine")


def make_lid():
    lid = slab(CASE_CX,CASE_CY,CASE_W,CASE_D,LID_Z,LID_Z+LID_T,5)
    for x,y in LID_FIX:
        cut(lid,bore(x,y,2.85,LID_Z-1,LID_Z+LID_T+1))
    # Round-ended slots across fan and exhaust; land at the rear accepts a wipeable label.
    for x in range(1, int(BW-4), 7):
        cut(lid,slab(PCB_X+x,PCB_Y+BD*.45,4,BD*.59,LID_Z-.5,LID_Z+LID_T+.5,1.9))
    cut(lid,slab(CASE_CX, BACK-8,LABEL_W,LABEL_D,LID_Z+LID_T-LABEL_RECESS,LID_Z+LID_T+1,1.6))
    return part(lid,"pi_case_lid","mist")


def receiver(x, y, pivot, floor, coupon=False):
    # Extruded YZ silhouette: the unbroken outer cheek is a broad first layer.
    t = PRONG_W/2
    spread = 12 if coupon else FOOT_HALF
    root = 3 if coupon else FOOT_H
    shoulder = pivot-9
    contour = [(y-spread,floor),(y+spread,floor),(y+spread,floor+root),
               (y+(9 if coupon else 13),floor+root),
               (y+EAR_D/2,shoulder),(y+EAR_D/2,pivot)]
    contour.extend((y+EAR_D/2*math.cos(i*math.pi/40),pivot+EAR_D/2*math.sin(i*math.pi/40))
                   for i in range(1,41))
    contour.extend([(y-EAR_D/2,shoulder),(y-(9 if coupon else 13),floor+root),
                    (y-spread,floor+root)])
    if not coupon:
        # The side-access arch leaves the knob and both M4 heads reachable.
        contour = [(y+a,floor+b) for a,b in
                   [(-32,0),(-15,0),(-15,13),(-12,16),(12,16),(15,13),(15,0),
                    (32,0),(32,8),(21,8),(20,20),(10,33)]]
        contour += [(y+EAR_D/2,shoulder),(y+EAR_D/2,pivot)]
        contour += [(y+EAR_D/2*math.cos(i*math.pi/40),pivot+EAR_D/2*math.sin(i*math.pi/40))
                    for i in range(1,41)]
        contour += [(y-EAR_D/2,shoulder),(y-10,floor+33),(y-20,floor+20),
                    (y-21,floor+8),(y-32,floor+8)]
    obj = prism(contour,x-t,x+t,"X")
    for dx in (-(PRONG_T+GAP)/2,(PRONG_T+GAP)/2):
        cut(obj,slab(x+dx,y,GAP,EAR_D+8,pivot-FORK_RELIEF,pivot+EAR_D))
    cut(obj,bore(y,pivot,PIVOT_D,x-t-1,x+t+1,"X"))
    cut(obj,hexseat(y,pivot,NUT_AF,x+t-NUT_SEAT,x+t+1,"X"))
    if not coupon:
        for dy in (-FOOT_BOLT_Y,FOOT_BOLT_Y):
            cut(obj,bore(x,y+dy,FOOT_BORE,floor-1,floor+root+1))
        cut(obj,slab(y,pivot-18,5.4,3.7,x-t-1,x+t+1,1.3,"X"))
    return obj


def make_optic(hood):
    # A shallow inverted U grips the exposed lip of the removable protector.
    # Both alternatives locate on the same top edge and tilt with the GoPro.
    w = JAW_GAP + 2*JAW_WALL
    top = JAW_TOP+JAW_WALL
    obj = slab(LX,JAW_Y,w,JAW_D,JAW_TOP-JAW_DROP,top,.7)
    cut(obj,slab(LX,JAW_Y,JAW_GAP,JAW_D+2,JAW_TOP-JAW_DROP-1,JAW_TOP,.2))
    # Left side nylon screw tightens against a thin elastomer pad on the bezel.
    cut(obj,bore(JAW_Y,JAW_TOP-6,M2_PILOT,LX-w/2-1,LX-JAW_GAP/2+1,"X"))
    tip = Vector((LX+TIP_XZ,GLASS_Y-TIP_FORWARD,LZ+TIP_XZ))
    direction = TIP_BACK  # from lens-facing tip to cable
    end = tip + direction*(HOOD_LENGTH if hood else FIBER_TIP_LENGTH)
    attach = Vector((LX+14.5,JAW_Y,top-1.3))
    # Rigid cantilever under the barrel, rooted in the top crossbar.
    add(obj,along(attach,tip+direction*9.5,5.6))
    add(obj,along(tip,end,8.2 if hood else 6.6))
    if hood:
        cut(obj,along(tip-direction*.5,end+direction*1.5,HOOD_APERTURE))
        cut(obj,along(tip+direction*(HOOD_LENGTH-HOOD_LED_DEPTH),end+direction*1.5,LED_D))
    else:
        cut(obj,along(tip-direction*.5,end+direction*.5,FIBER_D))
        cut(obj,along(tip+direction*BARE_TIP_LENGTH,end+direction*.5,JACKET_D))
        # Jacket retention screw normal to the oblique axis.
        clamp = tip+direction*9.3
        normal = direction.cross(Vector((0,1,0))).normalized()
        cut(obj,along(clamp,clamp+normal*5,M2_PILOT))
    name = "led_hood_arm" if hood else "fiber_bezel_clip"
    # Put the camera-facing flat back on the bed; barrel grows up away from bed.
    return part(obj,name,"charcoal",Matrix.Rotation(math.radians(-90),4,"X"))


def make_coupon():
    # Full Pi pattern on a thin, open gauge plus a short copy of the working fork.
    w, d = HX+9, HY+9
    o = slab(0,0,w,d,0,3,4)
    cut(o,slab(0,0,w-14,d-14,-1,4,4))
    for x in (-HX/2,HX/2):
        for y in (-HY/2,HY/2):
            cut(o,bore(x,y,M25_PILOT,-1,4))
    add(o,receiver(-w/2+3,0,14.5,.9,True))
    cut(o,bore(10,-d/2+3.5,LED_D,-1,4))
    cut(o,bore(18,-d/2+3.5,FIBER_D,-1,4))
    # Full mate for the actual turret plus both M5 pockets and the pilot.
    gx = w/2+21
    add(o,slab(w/2+8,0,26,14,0,3,2))
    add(o,bore(gx,0,46,0,9.5))
    add(o,pan_face(gx,0))
    seat_fasteners(o,gx,0)
    return part(o,"test_coupon","amber")


def bounds(points):
    axes = list(zip(*points))
    return Vector([min(v) for v in axes]), Vector([max(v) for v in axes])


def export_and_verify(name, obj):
    """Read the actual binary file back; test winding, welded edge use, shells and scale."""
    orient = PRINT_ROT[name]
    verts = [orient @ v.co for v in obj.data.vertices]
    low, high = bounds(verts)
    # Binary STL has no unit metadata. Write triangulated Blender vertices in mm.
    # Avoid UI-context-dependent exporter operators when running in the MCP timer.
    path = OUT / (name+".stl")
    with path.open("wb") as out:
        out.write(name.encode("ascii").ljust(80,b" "))
        out.write(struct.pack("<I",len(obj.data.polygons)))
        for face in obj.data.polygons:
            a,b,c = [verts[i]-low for i in face.vertices]
            normal = (b-a).cross(c-a).normalized()
            out.write(struct.pack("<12fH",*normal,*a,*b,*c,0))
    raw = path.read_bytes()
    n, = struct.unpack_from("<I",raw,80)
    assert len(raw) == 84 + 50*n
    edges, signed_edges, neighbors = Counter(), Counter(), defaultdict(set)
    for row in struct.iter_unpack("<12fH",raw[84:]):
        a,b,c = (tuple(row[i:i+3]) for i in (3,6,9))
        if (Vector(b)-Vector(a)).cross(Vector(c)-Vector(a)).length < 1e-8:
            raise ValueError(f"{name}: degenerate triangle")
        for u,v in ((a,b),(b,c),(c,a)):
            key = tuple(sorted((u,v)))
            edges[key] += 1
            signed_edges[key] += 1 if u<v else -1
            neighbors[u].add(v)
            neighbors[v].add(u)
    if set(edges.values()) != {2} or set(signed_edges.values()) != {0}:
        raise ValueError(f"{name}: STL has open, nonmanifold or misoriented edges")
    seen, pending = set(), [next(iter(neighbors))]
    while pending:
        vertex = pending.pop()
        if vertex not in seen:
            seen.add(vertex)
            pending.extend(neighbors[vertex]-seen)
    if len(seen) != len(neighbors):
        raise ValueError(f"{name}: STL contains disconnected shells")
    scan_lo, scan_hi = bounds(neighbors)
    if scan_lo.length > .001 or (scan_hi-(high-low)).length > .001:
        raise ValueError(f"{name}: STL bounds differ from Blender")
    obj["STL bed XYZ (mm)"] = list(scan_hi)
    obj["STL triangles"] = n
    return (tuple(round(v,2) for v in scan_hi), n)


def about(point, axis, degree):
    pt = Vector(point)
    return Matrix.Translation(pt) @ Matrix.Rotation(math.radians(degree),4,axis) @ Matrix.Translation(-pt)


def check_motion():
    """Conservative solid bounds for external obstacles, local mesh checks for the fork."""
    from mathutils.bvhtree import BVHTree
    from itertools import product

    def tree(obj, mat):
        return BVHTree.FromPolygons([mat @ v.co for v in obj.data.vertices],
                                    [p.vertices[:] for p in obj.data.polygons])

    identity = Matrix.Identity(4)
    z = PIVOT_Z+CAM_BOTTOM
    samples = [slab(CX,CY,CAM_W,CAM_D,z,z+CAM_H)]
    # Whole side wall, any exit height, 18 mm plug, 15 mm bend and 3 mm cable radius.
    bend = USB_BEND_R+3
    reach = 18+bend
    for sign in (-1,1):
        samples.append(slab(CX+sign*(CAM_W+reach)/2,CY,reach,CAM_D+2*bend,
                            z-bend,z+CAM_H+bend))
    samples += [PARTS["fiber_bezel_clip"],PARTS["led_hood_arm"]]
    def box_corners(obj):
        lo,hi = bounds(v.co for v in obj.data.vertices)
        return [Vector(p) for p in product(*zip(lo,hi))]
    corners = [box_corners(o) for o in samples]
    # Either top-side hinge, door <=51 mm long and <=32 mm wide. Sphere covers
    # any opening angle and includes a 2 mm allowance for hinge offset/thickness.
    hinges = [Vector((CX+sign*CAM_W/2,CY,z+CAM_H)) for sign in (-1,1)]
    door_r = math.hypot(51,16)+2
    pivot = (CX,CY,PIVOT_Z)
    fork = tree(PARTS["gopro_mount_prongs"],identity)
    bank_top = DECK_T+BANK_CLEAR[2]
    obstacles = [
        ((LEFT,FRONT,0),(RIGHT,BACK,LID_Z+LID_T+1.6)),
        ((-BANK_CLEAR[0]/2,BANK_Y-BANK_CLEAR[1]/2,DECK_T),
         (BANK_CLEAR[0]/2,BANK_Y+BANK_CLEAR[1]/2,bank_top)),
        ((-100,-87,0),(100,87,DECK_T))]
    scan = [about((CX,CY,0),"Z",yaw) for yaw in range(360)]
    lowest = float("inf")
    # Matrix order is world Z pan after local X pitch. Yaw cannot change height.
    for pitch in range(-TILT_DEG,TILT_DEG+1):
        tilt = about(pivot,"X",pitch)
        for obj in samples:
            if fork.overlap(tree(obj,tilt)):
                raise ValueError(f"{obj.name} strikes the receiver at pitch {pitch}")
        tipped_hinges = [tilt @ pt for pt in hinges]
        for pt in tipped_hinges:
            if fork.find_nearest(pt)[3] <= door_r:
                raise ValueError(f"Open door strikes the receiver at pitch {pitch}")
        tipped = [tilt @ pt for group in corners for pt in group]
        min_z = min(min(v.z for v in tipped),min(v.z for v in tipped_hinges)-door_r)
        lowest = min(lowest,min_z)
        # This enclosing box includes the spaces between separate items; a pass
        # guarantees separation even if an obstacle would be wholly inside one.
        lo,hi = bounds(tipped+[pt+Vector((d,d,d))*door_r
                              for pt in tipped_hinges for d in (-1,1)])
        for yaw,pan in enumerate(scan):
            corners_xy = [pan @ Vector((x,y,0)) for x,y in product((lo.x,hi.x),(lo.y,hi.y))]
            xylo,xyhi = bounds(corners_xy)
            for (x0,y0,z0),(x1,y1,z1) in obstacles:
                if (lo.z<=z1 and hi.z>=z0 and xylo.x<=x1 and xyhi.x>=x0
                        and xylo.y<=y1 and xyhi.y>=y0):
                    raise ValueError(f"Camera envelope meets an obstacle at {yaw}, {pitch}")

    # Exact meshes of the released rotor and the whole base incl. pilot, ties
    # and case. The seated rosette and clamped contact faces intentionally touch.
    base = tree(PARTS["pi_case_base"],identity)
    lift = Matrix.Translation((0,0,PAN_TRAVEL))
    for yaw,pan in enumerate(scan):
        for key in ("gopro_pan_turret","gopro_mount_prongs","pan_lock_knob"):
            if base.overlap(tree(PARTS[key],lift @ pan)):
                raise ValueError(f"Released {key} intersects base at yaw {yaw}")
    # Vertical separation also covers the rotating knob/turret below the body.
    # Entire yawing foot and turret clear the bank at every angle by radial bound.
    swivel_r = max(math.hypot(v.co.x-CX,v.co.y-CY)
                   for k in ("gopro_pan_turret","gopro_mount_prongs","pan_lock_knob")
                   for v in PARTS[k].data.vertices)
    bank_gap = BANK_Y-BANK_CLEAR[1]/2-CY-swivel_r
    if bank_gap <= 0 or lowest <= PAN_TOP+16+PAN_TRAVEL:
        raise ValueError("Insufficient moving assembly clearance")
    for obj in samples[:3]:
        bpy.data.objects.remove(obj,do_unlink=True)
    return {"pan_pitch_samples":len(scan)*(2*TILT_DEG+1),
            "camera_above_bank_mm":round(lowest-bank_top,2),
            "rotor_to_bank_xy_mm":round(bank_gap,2)}


def check_fits():
    """Ray-test through passages and paired faces on the finished triangulated parts."""
    def clear(key,origin,direction,length):
        if PARTS[key].ray_cast(Vector(origin),Vector(direction),distance=length)[0]:
            raise ValueError(f"{key} passage obstruction at {origin}")
    clear("pi_case_base",(LEFT-1,LED_Y,LED_Z),(1,0,0),17)
    clear("gopro_mount_prongs",(CX-10,CY,PIVOT_Z),(1,0,0),20)
    tip = Vector((LX+TIP_XZ,GLASS_Y-TIP_FORWARD,LZ+TIP_XZ))
    for key in ("led_hood_arm","fiber_bezel_clip"):
        clear(key,tip-TIP_BACK,TIP_BACK,18)
    for key in ("pi_case_base","gopro_pan_turret","pan_lock_knob"):
        clear(key,(CX,CY,-1),(0,0,1),48)
    for dy in (-FOOT_BOLT_Y,FOOT_BOLT_Y):
        for key in ("gopro_pan_turret","gopro_mount_prongs"):
            clear(key,(CX,CY+dy,19),(0,0,1),25)
    # At all 24 lock angles a tooth flank must seat, tips must have relief, and
    # the worst half-step must interfere while locked and clear when released.
    def hit(key,phase,top):
        a = math.tau*phase/PAN_TEETH
        pos = (CX+16.5*math.cos(a),CY+16.5*math.sin(a),30 if top else 15)
        ok,pt,_,_ = PARTS[key].ray_cast(Vector(pos),Vector((0,0,-1 if top else 1)),distance=15)
        if not ok:
            raise ValueError(f"Missing tooth surface in {key}")
        return pt.z
    for i in range(PAN_TEETH):
        gaps = [hit("gopro_pan_turret",f,False)-hit("pi_case_base",i+f,True)
                for f in (0,.075,.25,.425,.5,.75)]
        block = hit("pi_case_base",i+.5,True)-hit("gopro_pan_turret",0,False)
        if min(gaps)<-.001 or min(gaps)>.001 or max(gaps)<.23 or not (1<block<PAN_TRAVEL):
            raise ValueError(f"Rosette contact error at index {i}: {gaps}, {block}")


def ref(obj,name,color):
    return paint(obj,name,REF,color)


def tube(name,points,dia,color):
    curve = bpy.data.curves.new(name,"CURVE")
    curve.dimensions = "3D"
    curve.resolution_u = 18
    curve.bevel_depth = dia/2
    curve.bevel_resolution = 3
    spline = curve.splines.new("BEZIER")
    spline.bezier_points.add(len(points)-1)
    for b,pt in zip(spline.bezier_points,points):
        b.co = pt
        b.handle_left_type = b.handle_right_type = "AUTO"
    ob = bpy.data.objects.new(name,curve)
    REF.objects.link(ob)
    curve.materials.append(PAL[color])
    return ob


def reference_hardware():
    # Components, bank, straps and fiber are illustrative clearance/assembly references.
    bottom = PIVOT_Z+CAM_BOTTOM
    z = bottom+CAM_H/2
    front = CY+CAM_D/2-CAM_BODY_D
    yaw = about((CX,CY,0),"Z",15)
    tilt = about((CX,CY,PIVOT_Z),"X",-10)
    pose = yaw @ tilt
    cam = ref(slab(z,CX,CAM_H,CAM_W,front,CY+CAM_D/2,5,"Y"),"HERO13 body","slate")
    ref(slab(LZ,LX,LENS_H,LENS_W,GLASS_Y,front+.1,3.5,"Y"),"Removable lens protector","charcoal")
    ref(bore(LZ,LX,25.6,GLASS_Y-.12,GLASS_Y+.2,"Y"),"Lens ring","silver")
    ref(bore(LZ,LX,23.3,GLASS_Y-.34,GLASS_Y-.11,"Y"),"Lens glass","glass")
    ref(bore(LZ,LX,14,GLASS_Y-.42,GLASS_Y-.32,"Y"),"Optics","slate")
    ref(slab(z+3,CX-18,24,24,front-.4,front+.1,3,"Y"),"Front display","glass")
    for dx in (-(PRONG_T+GAP)/2,(PRONG_T+GAP)/2):
        x = CX+dx
        finger = bore(CY,PIVOT_Z,13,x-1.5,x+1.5,"X")
        add(finger,slab(CY,PIVOT_Z+7,13,14,x-1.5,x+1.5,0,"X"))
        cut(finger,bore(CY,PIVOT_Z,PIVOT_D,x-2,x+2,"X"))
        ref(finger,"Folding finger","slate")
    for obj in list(REF.objects)+[PARTS["fiber_bezel_clip"],PARTS["led_hood_arm"]]:
        obj.matrix_world = pose
    ref(bore(CY,PIVOT_Z,4.95,CX-11,CX+13,"X"),"M5 axle","silver")
    nut = hexseat(CY,PIVOT_Z,8,CX+PRONG_W/2-NUT_SEAT,CX+PRONG_W/2-NUT_SEAT+4,"X")
    cut(nut,bore(CY,PIVOT_Z,5,CX,CX+15,"X"))
    ref(nut,"M5 nut","silver")
    ref(bore(CY,PIVOT_Z,13,CX-18,CX-PRONG_W/2,"X",12),"Thumb screw","slate")
    ref(hexseat(CX,CY,8,KNOB_LO+HEAD_FLOOR,KNOB_LO+HEAD_FLOOR+3.5),"Pan hex head","silver")
    ref(bore(CX,CY,5,TIP_Z,KNOB_LO+HEAD_FLOOR),"Pan M5 bolt","silver")
    washer = bore(CX,CY,11,PAN_TOP,KNOB_LO)
    cut(washer,bore(CX,CY,5.4,PAN_TOP-1,KNOB_LO+1))
    ref(washer,"Pan washer","silver")
    for label,lo,hi in (("Pan working nut",14.25,18.25),("Pan travel stop",STOP_CEILING-PAN_TRAVEL-5,STOP_CEILING-PAN_TRAVEL)):
        nut = hexseat(CX,CY,8,lo,hi)
        cut(nut,bore(CX,CY,5,lo-1,hi+1))
        ref(nut,label,"silver")
    for dy in (-FOOT_BOLT_Y,FOOT_BOLT_Y):
        ref(bore(CX,CY+dy,7.2,PAN_TOP+FOOT_H,PAN_TOP+FOOT_H+4),"Receiver M4 head","silver")
    for obj in list(REF.objects):
        if obj.name.startswith(("Thumb screw","M5 axle","M5 nut","Receiver M4 head")):
            obj.matrix_world = yaw
    for key in ("gopro_pan_turret","gopro_mount_prongs"):
        PARTS[key].matrix_world = yaw
    bank = ref(slab(0,BANK_Y,BANK[0],BANK[1],DECK_T,DECK_T+BANK[2],6),"Power bank envelope","bank")
    for x in (-STRAP_X,STRAP_X):
        strap = slab(BANK_Y,DECK_T+BANK[2]/2-2,BANK[1]+6,BANK[2]+6,x-10,x+10,3,"X")
        cut(strap,slab(BANK_Y,DECK_T+BANK[2]/2-2,BANK[1]+3,BANK[2]+3,x-11,x+11,2.5,"X"))
        ref(strap,"20 mm strap above deck","webbing")
    pcb = slab(PCB_X+BW/2,PCB_Y+BD/2,BW,BD,PCB_Z-PCB_THICK,PCB_Z,3)
    for x,y in PCB_HOLES:
        cut(pcb,bore(x,y,2.75,PCB_Z-3,PCB_Z+1))
    ref(pcb,BOARD+" PCB","pcb")
    for x,y in PCB_HOLES:
        ref(bore(x,y,4.5,PCB_Z,PCB_Z+1.7),"PCB fixing","silver")
    if BOARD == "Pi 5":
        c_x, c_y = PCB_X+34, PCB_Y+26
        ref(slab(c_x,c_y,*COOLER[:2],PCB_Z+COOLER_LIFT,PCB_Z+COOLER_LIFT+3,3),"Active Cooler spreader","silver")
        for k in range(10):
            ref(slab(PCB_X+5+k*3, c_y,1.1,32,PCB_Z+COOLER_LIFT+3,
                     PCB_Z+COOLER_LIFT+COOLER[2],.5),"Cooler fin","silver")
        fan_z = PCB_Z+COOLER_LIFT+COOLER[2]
        ref(bore(PCB_X+49,c_y,28,fan_z-7,fan_z),"Blower","slate")
        ref(bore(PCB_X+49,c_y,9,fan_z,fan_z+.3),"Fan hub","charcoal")
        for k in range(11):
            angle = k*math.tau/11
            a = Vector((PCB_X+49,c_y,fan_z+.08))
            ref(along(a+Vector((5*math.cos(angle),5*math.sin(angle),0)),
                      a+Vector((11*math.cos(angle+.32),11*math.sin(angle+.32),0)),1.1),"Fan blade","bank")
        for y in (PCB_Y+29.1,PCB_Y+47):
            ref(slab(PCB_X+BW-5.5,y,17,14.1,PCB_Z,PCB_Z+15.5,1),"USB-A housing","silver")
            for h in (4.5,11.5):
                ref(slab(y,PCB_Z+h,11.5,4,PCB_X+BW+3,PCB_X+BW+3.15,.6,"X"),"USB-A socket","glass")
    ref(slab(PCB_X+POWER_X,PCB_Y+2,9,8,PCB_Z,PCB_Z+3.4,1.2),"Power socket","silver")
    ref(slab(PCB_X+32,PCB_Y+BD-3.6,50.8,5,PCB_Z,PCB_Z+6,1),"GPIO","slate")
    hdr_x,hdr_y = PCB_X+20.1, PCB_Y+BD-4.8
    ref(slab(hdr_x,hdr_y,5.08,2.54,PCB_Z+6,PCB_Z+19,.45),"Pins 9 and 11 jumper","charcoal")
    ref(bore(LED_Y,LED_Z,3,LEFT+LED_SHOULDER+.1,LEFT+LED_POCKET_END,"X"),"Internal LED","red")
    ref(bore(LEFT+3.9,LED_Y,1.98,LED_Z+1.2,LED_Z+6),"Ferrule jacket clamp","slate")
    ref(bore(LEFT+3.9,LED_Y,3.6,LED_Z+4.7,LED_Z+6),"Ferrule screw head","slate")
    jaw_out = LX-(JAW_GAP+2*JAW_WALL)/2
    ref(bore(JAW_Y,JAW_TOP-6,2,jaw_out-1,jaw_out+3.7,"X"),"Bezel grip screw","slate")
    ref(bore(JAW_Y,JAW_TOP-6,3.8,jaw_out-2.3,jaw_out,"X"),"Bezel screw head","slate")
    for obj in REF.objects:
        if obj.name.startswith(("Bezel grip screw","Bezel screw head")):
            obj.matrix_world = pose
    ref(bore(LED_Y,LED_Z,3.7,LEFT+LED_POCKET_END,LEFT+15,"X"),"LED flange","red")
    ref(bore(LED_Y+1,LED_Z+5,2.6,4,11,"X"),"330 ohm resistor, sleeved in use","amber")
    for k in (-1,1):
        tube("GPIO lead",[(hdr_x+k*1.27,hdr_y,PCB_Z+19),(hdr_x+k*1.27,hdr_y,PCB_Z+22),
             (10,LED_Y+k,LED_Z+6),(2.5,LED_Y+k,LED_Z+3),(LEFT+15,LED_Y+k,LED_Z)],.9,"red" if k>0 else "charcoal")
    direction = TIP_BACK
    tip = Vector((LX+TIP_XZ,GLASS_Y-TIP_FORWARD,LZ+TIP_XZ))
    tube("Jacketed PMMA service loop",[(LEFT,LED_Y,LED_Z),(LEFT-5,LED_Y,LED_Z),
         (-23,-13,20),(-37,-9,18),(-58,-9,17),(-77,-10,20),(-85,-14.6,18.2),(-88,-17,17.7),(-91,-20,18.5),
         (-98,-34,37),
         yaw @ Vector((CX-11,CY,PIVOT_Z-18)),yaw @ Vector((CX-17,CY+14,PIVOT_Z-9)),
         pose @ Vector((CX-30,CY+29,PIVOT_Z+19)),pose @ Vector((CX-30,CY+29,LZ+13)),
         pose @ Vector((CX+8,CY+26,LZ+30)),
         pose @ (tip+direction*22),pose @ (tip+direction*14)],2,"webbing")
    for x,y in LID_FIX:
        ref(bore(x,y,4.6,LID_Z+LID_T,LID_Z+LID_T+1.6),"Lid screw","slate")
    ref(slab(CASE_CX,BACK-8,37.3,8.8,LID_Z+LID_T-.54,LID_Z+LID_T-.35,1.3),"Lid label","mist")
    label = floor_text("cam1",CASE_CX,BACK-9.9)
    move(label,REF)
    label.name = "Lid label text"
    label.location.z = LID_Z+LID_T-.30
    label.data.size = 5.7
    for dy in (-12,12):
        ref(slab(BANK_Y+dy,DECK_T+15,11.6,4,BANK[0]/2,BANK[0]/2+.15,1.6,"X"),"Bank end port","slate")
    return cam,bank


def aim(obj,pt):
    obj.rotation_euler = (Vector(pt)-obj.location).to_track_quat("-Z","Y").to_euler()


def framing(camera,offset,target,scale):
    camera.location = Vector(target)+Vector(offset)
    aim(camera,target)
    camera.data.ortho_scale = scale
    bpy.context.view_layer.update()


def add_studio():
    sc = bpy.context.scene
    floor = paint(slab(0,0,1800,1800,-4,-.12),"Studio surface",STUDIO,"ground")
    floor.hide_set(True)
    for name,position,energy,size in [
        ("Softbox · key",(-140,-175,285),1550000,195),
        ("Softbox · fill",(210,-45,170),900000,150),
        ("Softbox · rim",(10,200,230),1800000,145)]:
        light = bpy.data.lights.new(name,"AREA")
        light.energy, light.shape, light.size = energy*.46,"DISK",size
        obj = bpy.data.objects.new(name,light)
        STUDIO.objects.link(obj)
        obj.location = position
        aim(obj,(0,0,24))
        obj.hide_set(True)
    sc.world = bpy.data.worlds.new("Soft ambient")
    sc.world.use_nodes = True
    sc.world.node_tree.nodes["Background"].inputs[0].default_value = (.68,.76,.83,1)
    sc.world.node_tree.nodes["Background"].inputs[1].default_value = .24
    data = bpy.data.cameras.new("Orthographic")
    camera = bpy.data.objects.new("Assembly camera",data)
    STUDIO.objects.link(camera)
    data.type, data.clip_end = "ORTHO", 3000
    sc.camera = camera
    framing(camera,(-196,-340,215),(0,-3,54),345)
    sc.render.engine = "CYCLES"
    sc.view_settings.look = "AgX - Medium High Contrast"
    sc.cycles.samples = 28
    sc.cycles.use_denoising = True
    sc.render.resolution_x,sc.render.resolution_y = 1440,960
    sc.render.resolution_percentage = 100
    sc.render.image_settings.file_format = "PNG"
    return camera


def floor_text(body,x,y):
    curve = bpy.data.curves.new(body,"FONT")
    curve.body = body
    curve.align_x = "CENTER"
    curve.size = 6.3
    curve.materials.append(PAL["slate"])
    obj = bpy.data.objects.new(body,curve)
    STUDIO.objects.link(obj)
    obj.location = (x,y,.08)
    return obj


def diagram_label(camera,caption,x,y,width,target):
    # Film-plane annotations use explicit backgrounds and world-space endpoints.
    def flat_material(name,color):
        m = bpy.data.materials.get(name)
        if m is None:
            m = bpy.data.materials.new(name)
            m.use_nodes = True
            node = m.node_tree.nodes.new("ShaderNodeEmission")
            node.inputs[0].default_value = (*color,1)
            m.node_tree.links.new(node.outputs[0],m.node_tree.nodes["Material Output"].inputs[0])
        return m
    ink = flat_material("Figure ink",(.018,.048,.063))
    white = flat_material("Figure lettering",(.94,.99,1))
    def panel(name,points,z):
        mesh = bpy.data.meshes.new(name)
        mesh.from_pydata([(a,b,z) for a,b in points],[],[(0,1,2,3)])
        obj = bpy.data.objects.new(name,mesh)
        STUDIO.objects.link(obj)
        mesh.materials.append(ink)
        obj.matrix_world = camera.matrix_world
        obj.visible_shadow = False
        return obj
    anchor = camera.matrix_world.inverted() @ Vector(target)
    edge = Vector((x if anchor.x<x else x+width,y))
    end = Vector((anchor.x,anchor.y))
    delta = end-edge
    normal = Vector((-delta.y,delta.x)).normalized()*.22
    line = panel("Leader",[edge+normal,edge-normal,end-normal,end+normal],-162)
    box = panel("Legend",[(x,y-3.6),(x+width,y-3.6),(x+width,y+3.6),(x,y+3.6)],-161)
    label = floor_text(caption,0,0)
    label.data.size = 3.7
    label.data.align_x = "LEFT"
    label.data.materials.clear()
    label.data.materials.append(white)
    label.visible_shadow = False
    label.matrix_world = camera.matrix_world @ Matrix.Translation((x+1.8,y-1.25,-160))
    return [line,box,label]


def render_view(kind):
    sc = bpy.context.scene
    camera = sc.camera
    bpy.context.view_layer.update()
    states = [(o,o.hide_render,o.matrix_world.copy()) for o in list(sc.objects)]
    scale = camera.data.ortho_scale
    labels = []
    try:
        if kind == "ports_open":
            # Lift off the lid and omit the bank to reveal the header and optical bay.
            PARTS["pi_case_lid"].hide_render = True
            for o in REF.objects:
                if o.name.startswith(("Power bank","20 mm strap","Bank end port","Lid screw","Lid label")):
                    o.hide_render = True
            framing(camera,(90,-95,400),(33,-44,22),171)
        if kind == "pan_tilt":
            # Explode the actual parts on their pan axis. Omit the camera so the
            # fasteners, side-access window and opposed rosettes can be inspected.
            for o in REF.objects:
                if o.name.startswith(("M5 axle","M5 nut","Thumb screw","Receiver M4 head")):
                    o.location.z += 30
                elif o.name.startswith(("Pan M5 bolt","Pan hex head","Pan washer")):
                    o.location.z += 20
                else:
                    o.hide_render = True
            for key,dz in (("gopro_pan_turret",11),("pan_lock_knob",20),("gopro_mount_prongs",30)):
                PARTS[key].location.z += dz
            framing(camera,(-250,-115,122),(CX,CY,66),210)
            # Turn the actual rotor over beside the stack to expose the mating face.
            rotor = PARTS["gopro_pan_turret"]
            centre = Vector((CX,CY,27))
            right = camera.matrix_world.to_3x3().col[0]
            toward = camera.matrix_world.to_3x3().col[2].normalized()
            turn = Vector((0,0,-1)).rotation_difference(toward).to_matrix().to_4x4()
            display = centre-right*57+Vector((0,0,39))
            rotor.matrix_world = (Matrix.Translation(display) @ turn @
                                  Matrix.Translation(-centre) @ about((CX,CY,0),"Z",15))
            for caption,x,y,w,target in (
                ("Tilt / M5 axle",45,47,35,(CX-9,CY,PIVOT_Z+30)),
                ("Pan / M5 knob",45,0,36,(CX+3,CY,KNOB_LO+24)),
                ("Deck rosette",45,-45,34,(CX-10,CY,21)),
                ("Turret underside",-92,-42,39,display-right*6)):
                labels.extend(diagram_label(camera,caption,x,y,w,target))
        if kind == "printable_parts":
            for o in REF.objects:
                o.hide_render = True
            layout = [("pi_case_base",-110,35,"Base and bank deck",-66),
                      ("pi_case_lid",63,83,"Pi lid",36),
                      ("gopro_mount_prongs",171,83,"Tilt receiver",36),
                      ("gopro_pan_turret",46,-12,"Pan turret",-56),
                      ("test_coupon",159,-8,"Fit coupon",-56),
                      ("pan_lock_knob",-125,-91,"Pan knob",-113),
                      ("fiber_bezel_clip",-8,-91,"Fiber clip",-113),
                      ("led_hood_arm",111,-91,"Direct LED hood",-113)]
            for key,x,y,label,lab_y in layout:
                obj = PARTS[key]
                obj.hide_render = False
                rot = PRINT_ROT[key]
                low,high = bounds([rot @ v.co for v in obj.data.vertices])
                offset = Vector((x-(low.x+high.x)/2,y-(low.y+high.y)/2,-low.z))
                obj.matrix_world = Matrix.Translation(offset) @ rot
                labels.append(floor_text(label,x,lab_y))
            framing(camera,(0,-140,400),(0,3,8),474)
        sc.render.filepath = str(OUT/("preview_"+kind+".png"))
        bpy.ops.render.render(write_still=True)
    finally:
        for o in labels:
            bpy.data.objects.remove(o,do_unlink=True)
        for o,hidden,mat in states:
            o.hide_render = hidden
            o.matrix_world = mat
        camera.data.ortho_scale = scale


def build():
    global WIP, PRINT, REF, STUDIO
    OUT.mkdir(parents=True,exist_ok=True)
    sc = bpy.context.scene
    if not sc.name.startswith("Camera node | ") and (bpy.data.filepath or
            set(bpy.data.objects.keys()) - {"Camera","Light","Cube"}):
        raise RuntimeError("Start the generator in a new Blender file.")
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj,do_unlink=True)
    for coll in list(bpy.data.collections):
        bpy.data.collections.remove(coll)
    bpy.data.orphans_purge(do_recursive=True)
    sc.name = "Camera node | "+BOARD
    sc.unit_settings.system = "METRIC"
    sc.unit_settings.scale_length = .001
    sc.unit_settings.length_unit = "MILLIMETERS"
    WIP = collection("Construction")
    PRINT = collection("Printable Parts")
    REF = collection("Reference Hardware")
    STUDIO = collection("Studio")
    for name, rgb,metal,rough in [
        ("marine",(.035,.165,.195),0,.42),("mist",(.54,.72,.73),0,.4),
        ("amber",(.85,.36,.095),0,.43),("charcoal",(.038,.051,.057),0,.52),
        ("slate",(.083,.112,.132),.18,.4),("glass",(.018,.047,.060),.48,.18),
        ("silver",(.52,.58,.60),.65,.33),("bank",(.35,.41,.43),.22,.42),
        ("webbing",(.087,.24,.215),0,.8),("pcb",(.04,.32,.14),0,.47),
        ("red",(.78,.075,.045),0,.45),("ground",(.74,.78,.77),0,.72)]:
        PAL[name] = material(name,rgb,metal,rough)
    PARTS.clear()
    PRINT_ROT.clear()
    make_base()
    make_lid()
    make_turret()
    make_knob()
    part(receiver(CX,CY,PIVOT_Z,PAN_TOP),"gopro_mount_prongs","amber",Matrix.Rotation(-math.pi/2,4,"Y"))
    make_optic(False)
    make_optic(True)
    make_coupon()
    report = {name:export_and_verify(name,obj) for name,obj in PARTS.items()}
    check_fits()
    motion = check_motion()
    for name in ("led_hood_arm","test_coupon"):
        PARTS[name].hide_render = True
        PARTS[name].hide_set(True)
    reference_hardware()
    camera = add_studio()
    bpy.data.collections.remove(WIP)
    bpy.ops.object.select_all(action="DESELECT")
    bpy.context.view_layer.objects.active = PARTS["pi_case_base"]
    for screen in bpy.data.screens:
        for area in screen.areas:
            if area.type == "VIEW_3D":
                space = area.spaces.active
                space.clip_end = 5000
                space.overlay.show_floor = False
                space.overlay.show_axis_x = space.overlay.show_axis_y = False
                space.overlay.show_extras = False
                space.shading.color_type = "MATERIAL"
                space.region_3d.view_distance = 330
                space.region_3d.view_location = (0,-3,54)
                space.region_3d.view_rotation = camera.rotation_euler.to_quaternion()
                space.region_3d.view_perspective = "ORTHO"
    sc["Pan and tilt clearance"] = motion
    prefs = bpy.context.preferences.filepaths
    previous_versions = prefs.save_version
    try:
        prefs.save_version = 0
        bpy.ops.wm.save_as_mainfile(filepath=str(OUT/"node_mount.blend"),compress=True)
    finally:
        prefs.save_version = previous_versions
    return report


if __name__ == "__main__":
    print(build())
    if os.environ.get("NODE_RENDER","1") != "0":
        for view in ("assembled","pan_tilt","ports_open","printable_parts"):
            render_view(view)
