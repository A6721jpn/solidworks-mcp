from math import dist
from pathlib import Path

from OCP.Bnd import Bnd_Box
from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
from OCP.BRepBndLib import BRepBndLib
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepGProp import BRepGProp
from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Cylinder, GeomAbs_Plane
from OCP.GProp import GProp_GProps
from OCP.IFSelect import IFSelect_RetDone
from OCP.OCP.collections import IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher as ShapeMap
from OCP.STEPControl import STEPControl_Reader
from OCP.TopAbs import (TopAbs_EDGE, TopAbs_FACE, TopAbs_SHELL, TopAbs_SOLID,
                        TopAbs_VERTEX, TopAbs_WIRE)
from OCP.TopExp import TopExp
from OCP.TopoDS import TopoDS

from .memory import Memory, Rejected, Revision


def _parts(shape, kind):
    mapped = ShapeMap()
    TopExp.MapShapes_s(shape, kind, mapped)
    return [mapped.FindKey(i) for i in range(1, mapped.Extent() + 1)]


def _bounds(shape):
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, box, False, False)
    return (*box.CornerMin().Coord(), *box.CornerMax().Coord())


def _flat_profile(planes, edges, bbox, memory, request):
    pitch = memory.dimensions["BAND_PITCH"]
    length = memory.dimensions["TOTAL_LENGTH"]
    bottom = -(memory.dimensions["TOP_Y"] + length)
    width = 2 * pitch + request.sides
    expected = (-width / 2, bottom, -memory.thickness, width / 2, bottom + length, 0)
    if dist(bbox, expected) > 0.002:
        raise Rejected("Incorrect developed length, width, datum or sheet thickness")

    tips = set()
    for edge in edges:
        curve = BRepAdaptor_Curve(TopoDS.Edge(edge))
        if curve.GetType() == GeomAbs_Circle:
            arc = curve.Circle()
            x, y, _ = arc.Location().Coord()
            if abs(y - arc.Radius() - bottom) < 0.001:
                tips.add((round(x, 5), round(2 * arc.Radius(), 5)))
    if sorted(tips) != [(-pitch, request.sides), (0, request.center), (pitch, request.sides)]:
        raise Rejected("The three arm widths or their pitch did not follow the controls")

    skins = [wires for wires in planes if len(wires) == 13]
    if len(skins) != 2:
        raise Rejected("Sheet skins do not both contain twelve openings")
    for skin in skins:
        loops = [_bounds(wire) for wire in skin]
        loops.remove(max(loops, key=lambda b: b[3] - b[0]))
        centers = [((a + d) / 2, (b + e) / 2) for a, b, _, d, e, _ in loops]
        for target in memory.holes(request):
            match = min(centers, key=lambda c: dist(c, target))
            if dist(match, target) > 0.01:
                raise Rejected("Opening placement changed unexpectedly on a sheet skin")
            centers.remove(match)
    return sorted(tips)


def inspect_step(path: Path, memory: Memory, request: Revision, *, folded, native_volume):
    reader = STEPControl_Reader()
    if (reader.ReadFile(str(path)) != IFSelect_RetDone or reader.TransferRoots() != 1):
        raise Rejected("STEP readback failed")
    shape = reader.OneShape()
    if (shape.IsNull() or len(_parts(shape, TopAbs_SOLID)) != 1 or
            len(_parts(shape, TopAbs_SHELL)) != 1 or not BRepCheck_Analyzer(shape).IsValid()):
        raise Rejected("Expected one valid, single-shell solid")

    faces = _parts(shape, TopAbs_FACE)
    edges = _parts(shape, TopAbs_EDGE)
    vertices = _parts(shape, TopAbs_VERTEX)
    planes, radii = [], []
    euler = len(vertices) - len(edges)
    for face in faces:
        wires = _parts(face, TopAbs_WIRE)
        euler += 2 - len(wires)
        surf = BRepAdaptor_Surface(TopoDS.Face(face))
        if surf.GetType() == GeomAbs_Plane:
            planes.append(wires)
        if surf.GetType() == GeomAbs_Cylinder and surf.Cylinder().Radius() > 10:
            radii.append(round(surf.Cylinder().Radius(), 5))
    if euler != 2 - 2 * 12:
        raise Rejected("Expected twelve through holes")
    if len(radii) != (2 * len(memory.bends) if folded else 0):
        raise Rejected("Wrong number of inner and outer cylindrical bend faces")

    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props, 1e-7)
    volume = props.Mass()
    if volume <= 0 or abs(volume - native_volume) > 0.03:
        raise Rejected("STEP volume disagrees with SOLIDWORKS")
    box = _bounds(shape)
    tips = [] if folded else _flat_profile(planes, edges, box, memory, request)
    return dict(faces=len(faces), holes=1 - euler // 2, bends=sorted(radii), tips=tips,
                volume=round(volume, 5), bounds=[round(x, 5) for x in box],
                centroid=[round(x, 5) for x in props.CentreOfMass().Coord()])


def equivalent(left, right):
    if set(left) != {"flat", "folded"} or left.keys() != right.keys():
        return False
    for key in left:
        a, b = left[key], right[key]
        if any(a[k] != b[k] for k in ("faces", "holes", "bends", "tips")):
            return False
        if abs(a["volume"] - b["volume"]) > 0.001:
            return False
        if any(dist(a[k], b[k]) > 0.0001 for k in ("bounds", "centroid")):
            return False
    return True
