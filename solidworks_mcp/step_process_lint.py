"""Process-aware, full_nest-free STEP DFM and fixture-fit lint.

Checks:
1. Delegates surface-quality / duplicate-spline checks to step_size_lint (--simple-faces).
2. Single-part CNC DFM geometry checks (no mates or full_nest required):
   - R0 concave pin/boss roots on sloped or freeform surfaces.
   - Tight vertical concave pocket corner radii and high depth/diameter (L/D) ratios.
3. Optional mate/fit checks (--mate <STEP>...):
   - Exact boolean interference against each mate.
   - Actual contact support area (faces within --contact-tol of mates).
   - Pin-root seating consistency: the shallowest point around each protruding +Z pin root
     must coincide with the local mate underside (catches deep horizontal moats around pins
     without false-positiving on legitimate single-side reliefs like FPC pockets).

Exit codes:
  0 = pass (no failures for the declared process/construction/stage)
  1 = findings failed acceptance for the declared process/construction/stage
  2 = incomplete check (I/O, missing OCP dependency, or invalid STEP)
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import subprocess
import sys


PROCESS_CHOICES = ("cnc_milling", "additive_3dp", "sheet_metal", "injection_molding", "unspecified")
CONSTRUCTION_CHOICES = ("integral", "press_fit_pins", "fastened")
STAGE_CHOICES = ("concept", "production")


def _import_ocp():
    from OCP.Bnd import Bnd_Box
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Curve2d, BRepAdaptor_Surface
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepGProp import BRepGProp
    from OCP.BRepLProp import BRepLProp_SLProps
    from OCP.GeomAbs import (
        GeomAbs_BSplineSurface,
        GeomAbs_Cylinder,
        GeomAbs_Plane,
    )
    from OCP.gp import gp_Dir, gp_Lin, gp_Pnt, gp_Vec
    from OCP.GProp import GProp_GProps
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    return locals()


def _read_step(ocp, path: Path):
    reader = ocp["STEPControl_Reader"]()
    status = reader.ReadFile(str(path))
    if status != ocp["IFSelect_RetDone"]:
        raise RuntimeError(f"Failed to read STEP: {path}")
    reader.SetSystemLengthUnit(1.0)
    if not reader.TransferRoots():
        raise RuntimeError(f"No transferable geometry: {path}")
    return reader.OneShape()


def _iter_shapes(ocp, shape, shape_type):
    exp = ocp["TopExp_Explorer"](shape, shape_type)
    while exp.More():
        yield exp.Current()
        exp.Next()


def _bbox(ocp, shape) -> tuple[float, float, float, float, float, float]:
    b = ocp["Bnd_Box"]()
    ocp["BRepBndLib"].AddOptimal_s(shape, b)
    cmin = b.CornerMin().Coord()
    cmax = b.CornerMax().Coord()
    return (float(cmin[0]), float(cmin[1]), float(cmin[2]), float(cmax[0]), float(cmax[1]), float(cmax[2]))


def _face_area(ocp, face) -> float:
    g = ocp["GProp_GProps"]()
    ocp["BRepGProp"].SurfaceProperties_s(face, g)
    return float(g.Mass())


def _solid_volume(ocp, solid) -> float:
    g = ocp["GProp_GProps"]()
    ocp["BRepGProp"].VolumeProperties_s(solid, g)
    return float(g.Mass())


def _outward_normal_at_uv(ocp, face, u: float, v: float):
    surf = ocp["BRepAdaptor_Surface"](face)
    props = ocp["BRepLProp_SLProps"](surf, u, v, 1, 1e-6)
    if not props.IsNormalDefined():
        return None
    n = props.Normal()
    vx, vy, vz = n.X(), n.Y(), n.Z()
    if face.Orientation() == ocp["TopAbs_REVERSED"]:
        vx, vy, vz = -vx, -vy, -vz
    return (vx, vy, vz)


def _dot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _sub(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _norm(a: tuple[float, float, float]) -> float:
    return math.sqrt(_dot(a, a))


def _unit(a: tuple[float, float, float]) -> tuple[float, float, float]:
    n = _norm(a)
    return (a[0] / n, a[1] / n, a[2] / n) if n > 1e-12 else (0.0, 0.0, 0.0)


def _cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _cylinder_is_convex(ocp, face) -> tuple[bool, float, tuple[float, float, float], tuple[float, float, float]]:
    """Return (is_convex, radius, axis_origin, axis_dir) for a cylindrical face."""
    surf = ocp["BRepAdaptor_Surface"](face)
    cyl = surf.Cylinder()
    r = float(cyl.Radius())
    ax = cyl.Axis()
    o = ax.Location()
    d = ax.Direction()
    u0, u1, v0, v1 = surf.FirstUParameter(), surf.LastUParameter(), surf.FirstVParameter(), surf.LastVParameter()
    um, vm = 0.5 * (u0 + u1), 0.5 * (v0 + v1)
    pt = surf.Value(um, vm)
    n = _outward_normal_at_uv(ocp, face, um, vm)
    if n is None:
        return True, r, (o.X(), o.Y(), o.Z()), (d.X(), d.Y(), d.Z())
    # Vector from axis to surface point
    rel = (pt.X() - o.X(), pt.Y() - o.Y(), pt.Z() - o.Z())
    axis_d = (d.X(), d.Y(), d.Z())
    proj = _dot(rel, axis_d)
    radial = (rel[0] - proj * axis_d[0], rel[1] - proj * axis_d[1], rel[2] - proj * axis_d[2])
    is_convex = _dot(radial, n) > 0.0
    return is_convex, r, (o.X(), o.Y(), o.Z()), axis_d


def _edge_concavity_and_angle(ocp, edge, f1, f2) -> tuple[bool, float] | None:
    """Orientation-proof concavity test at the edge midpoint.

    Returns (is_concave, interior_angle_deg) or None if normals are undefined.
    """
    curve = ocp["BRepAdaptor_Curve"](edge)
    t0, t1 = curve.FirstParameter(), curve.LastParameter()
    tm = 0.5 * (t0 + t1)
    pm = curve.Value(tm)
    p = (pm.X(), pm.Y(), pm.Z())

    c2d_1 = ocp["BRepAdaptor_Curve2d"](edge, f1)
    c2d_2 = ocp["BRepAdaptor_Curve2d"](edge, f2)
    uv1 = c2d_1.Value(0.5 * (c2d_1.FirstParameter() + c2d_1.LastParameter()))
    uv2 = c2d_2.Value(0.5 * (c2d_2.FirstParameter() + c2d_2.LastParameter()))
    n1 = _outward_normal_at_uv(ocp, f1, uv1.X(), uv1.Y())
    n2 = _outward_normal_at_uv(ocp, f2, uv2.X(), uv2.Y())
    if n1 is None or n2 is None:
        return None

    # Find an actual interior point of f2 slightly off the edge using its UV box.
    s2 = ocp["BRepAdaptor_Surface"](f2)
    u2_min, u2_max = s2.FirstUParameter(), s2.LastUParameter()
    v2_min, v2_max = s2.FirstVParameter(), s2.LastVParameter()
    # Try stepping along edge's tangent cross n2 (in-plane normal on f2) by picking the
    # side that stays closest to f2's parameter center.
    d1 = ocp["gp_Vec"]()
    p_tmp = ocp["gp_Pnt"]()
    curve.D1(tm, p_tmp, d1)
    tang = _unit((d1.X(), d1.Y(), d1.Z()))
    inplane = _unit(_cross(n2, tang))
    if _norm(inplane) < 1e-6:
        return None

    # Determine which sign of `inplane` points into f2 by checking a point on f2's UV midpoint.
    c2_pt = s2.Value(0.5 * (u2_min + u2_max), 0.5 * (v2_min + v2_max))
    to_center = _sub((c2_pt.X(), c2_pt.Y(), c2_pt.Z()), p)
    # Remove component along n2 (for curved faces, use small UV step toward UV center instead).
    du = 0.5 * (u2_min + u2_max) - uv2.X()
    dv = 0.5 * (v2_min + v2_max) - uv2.Y()
    d_uv = math.hypot(du, dv)
    if d_uv > 1e-9:
        step = min(0.05, 0.1 * d_uv)
        q_pt = s2.Value(uv2.X() + du / d_uv * step, uv2.Y() + dv / d_uv * step)
        step_vec = _sub((q_pt.X(), q_pt.Y(), q_pt.Z()), p)
    else:
        step_vec = to_center

    dot_into_n1 = _dot(step_vec, n1)
    if abs(dot_into_n1) < 1e-7:
        return None
    is_concave = dot_into_n1 > 0.0
    cos_a = max(-1.0, min(1.0, _dot(n1, n2)))
    angle_between_normals = math.degrees(math.acos(cos_a))
    interior_angle = (180.0 - angle_between_normals) if is_concave else (180.0 + angle_between_normals)
    return is_concave, interior_angle


def _run_step_size_lint(step_path: Path) -> tuple[int, str]:
    script = Path(__file__).with_name("step_size_lint.py")
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), str(step_path), "--simple-faces"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    out = (proc.stdout + "\n" + proc.stderr).strip()
    return proc.returncode, out


def _edge_face_adjacency(ocp, shape) -> list[tuple]:
    """Return list of (edge, [face, ...]) without relying on OCCT version-specific map wrappers."""
    buckets: dict[tuple[float, float, float], list[tuple]] = {}
    for f_raw in _iter_shapes(ocp, shape, ocp["TopAbs_FACE"]):
        face = ocp["TopoDS"].Face(f_raw)
        for e_raw in _iter_shapes(ocp, face, ocp["TopAbs_EDGE"]):
            edge = ocp["TopoDS"].Edge(e_raw)
            # Group by midpoint, then confirm shared edges with IsSame.
            curve = ocp["BRepAdaptor_Curve"](edge)
            pm = curve.Value(0.5 * (curve.FirstParameter() + curve.LastParameter()))
            bkey = (round(pm.X(), 3), round(pm.Y(), 3), round(pm.Z(), 3))
            entries = buckets.setdefault(bkey, [])
            matched = None
            for e_stored, flist in entries:
                if e_stored.IsSame(edge):
                    matched = flist
                    break
            if matched is None:
                entries.append((edge, [face]))
            elif not any(f.IsSame(face) for f in matched):
                matched.append(face)
    out = []
    for entries in buckets.values():
        out.extend(entries)
    return out


def _check_single_part_cnc(
    ocp,
    shape,
    tool_radius: float,
    max_ld: float,
    pin_max_radius: float,
) -> dict:
    """Single-part, full_nest-free CNC geometry telemetry."""
    r0_curved_pin_roots = []
    concave_r0_count = 0

    for edge, flist in _edge_face_adjacency(ocp, shape):
        if len(flist) != 2:
            continue
        f1, f2 = flist[0], flist[1]
        res = _edge_concavity_and_angle(ocp, edge, f1, f2)
        if res is None:
            continue
        is_concave, interior_angle = res
        if not is_concave or interior_angle > 175.0:
            continue
        concave_r0_count += 1

        t1 = ocp["BRepAdaptor_Surface"](f1).GetType()
        t2 = ocp["BRepAdaptor_Surface"](f2).GetType()
        pair = [(f1, t1), (f2, t2)]
        cyl_faces = [f for f, t in pair if t == ocp["GeomAbs_Cylinder"]]
        other_faces = [(f, t) for f, t in pair if t != ocp["GeomAbs_Cylinder"]]
        if len(cyl_faces) == 1 and len(other_faces) == 1:
            is_convex, r, _, ax_d = _cylinder_is_convex(ocp, cyl_faces[0])
            of, ot = other_faces[0]
            if is_convex and abs(ax_d[2]) > 0.98 and r <= pin_max_radius:
                is_curved_or_sloped = ot == ocp["GeomAbs_BSplineSurface"]
                if not is_curved_or_sloped and ot == ocp["GeomAbs_Plane"]:
                    pn = ocp["BRepAdaptor_Surface"](of).Plane().Axis().Direction()
                    is_curved_or_sloped = abs(pn.Z()) < 0.995
                if is_curved_or_sloped:
                    bb = _bbox(ocp, edge)
                    r0_curved_pin_roots.append({
                        "pin_radius_mm": round(r, 3),
                        "interior_angle_deg": round(interior_angle, 1),
                        "bbox": [round(v, 3) for v in bb],
                    })

    # Vertical concave pocket corner fillets (tight radius or excessive L/D)
    tight_corners = []
    for f_raw in _iter_shapes(ocp, shape, ocp["TopAbs_FACE"]):
        face = ocp["TopoDS"].Face(f_raw)
        surf = ocp["BRepAdaptor_Surface"](face)
        if surf.GetType() != ocp["GeomAbs_Cylinder"]:
            continue
        is_convex, r, _, ax_d = _cylinder_is_convex(ocp, face)
        if is_convex or abs(ax_d[2]) < 0.98:
            continue
        # Ignore small drilled holes (full 360 deg cylinders with small radius)
        u_span = abs(surf.LastUParameter() - surf.FirstUParameter())
        if u_span > 1.95 * math.pi:
            continue
        bb = _bbox(ocp, face)
        h = bb[5] - bb[2]
        if h < 1.0:
            continue
        ld = h / (2.0 * r) if r > 1e-6 else 999.0
        if r < tool_radius - 1e-3 or ld > max_ld:
            tight_corners.append({
                "corner_radius_mm": round(r, 3),
                "wall_height_mm": round(h, 3),
                "ld_ratio": round(ld, 2),
                "bbox": [round(v, 3) for v in bb],
            })

    return {
        "concave_r0_edge_count": concave_r0_count,
        "r0_curved_pin_roots": r0_curved_pin_roots,
        "tight_or_high_ld_corners": tight_corners,
    }


def _detect_protruding_pins(ocp, shape, pin_max_radius: float) -> list[dict]:
    """Group coaxial convex vertical cylinders into alignment pin candidates."""
    cyls = []
    for f_raw in _iter_shapes(ocp, shape, ocp["TopAbs_FACE"]):
        face = ocp["TopoDS"].Face(f_raw)
        surf = ocp["BRepAdaptor_Surface"](face)
        if surf.GetType() != ocp["GeomAbs_Cylinder"]:
            continue
        is_convex, r, orig, ax_d = _cylinder_is_convex(ocp, face)
        if not is_convex or abs(ax_d[2]) < 0.98 or r > pin_max_radius:
            continue
        # Ignore 90-deg outer-wall corner fillets; alignment pins span >= ~180 deg (handles D-cuts)
        if abs(surf.LastUParameter() - surf.FirstUParameter()) < math.pi * 0.9:
            continue
        bb = _bbox(ocp, face)
        if bb[5] - bb[2] < 1.0:
            continue
        cyls.append((orig[0], orig[1], r, bb[2], bb[5]))

    # Cluster coaxial cylinders (handles stepped pins)
    groups: list[dict] = []
    for cx, cy, r, z0, z1 in cyls:
        matched = None
        for g in groups:
            if math.hypot(cx - g["x"], cy - g["y"]) < 0.25:
                matched = g
                break
        if matched is None:
            groups.append({"x": cx, "y": cy, "r_max": r, "z_min": z0, "z_max": z1})
        else:
            matched["r_max"] = max(matched["r_max"], r)
            matched["z_min"] = min(matched["z_min"], z0)
            matched["z_max"] = max(matched["z_max"], z1)
    return groups


def _check_mates(
    ocp,
    part,
    mate_paths: list[Path],
    contact_tol: float,
    pin_max_radius: float,
    pin_root_drop_tol: float,
    skip_interference: bool,
) -> dict:
    mates = [(p, _read_step(ocp, p)) for p in mate_paths]
    part_bb = _bbox(ocp, part)

    # 1. Exact boolean interference check
    interferences = []
    if not skip_interference:
        for mp, ms in mates:
            c = ocp["BRepAlgoAPI_Common"](part, ms)
            if not c.IsDone():
                raise RuntimeError(f"Interference check failed: {mp}")
            ov_solids = list(_iter_shapes(ocp, c.Shape(), ocp["TopAbs_SOLID"]))
            total_vol = sum(_solid_volume(ocp, o) for o in ov_solids)
            if total_vol > 1e-3:
                interferences.append({
                    "mate": mp.name,
                    "overlap_solids": len(ov_solids),
                    "overlap_volume_mm3": round(total_vol, 4),
                })

    # 2. Prepare fast raycast intersectors once per mate
    part_ray = ocp["IntCurvesFace_ShapeIntersector"]()
    part_ray.Load(part, 1e-5)
    mate_rays = []
    for mp, ms in mates:
        ir = ocp["IntCurvesFace_ShapeIntersector"]()
        ir.Load(ms, 1e-5)
        mate_rays.append((mp.name, ir, _bbox(ocp, ms)))

    # Contact support area (upward/curved faces of part whose surface lies within contact_tol of a mate)
    contact_area = 0.0
    contact_faces = 0
    for f_raw in _iter_shapes(ocp, part, ocp["TopAbs_FACE"]):
        face = ocp["TopoDS"].Face(f_raw)
        surf = ocp["BRepAdaptor_Surface"](face)
        st = surf.GetType()
        if st not in (ocp["GeomAbs_BSplineSurface"], ocp["GeomAbs_Plane"]):
            continue
        u0, u1 = surf.FirstUParameter(), surf.LastUParameter()
        v0, v1 = surf.FirstVParameter(), surf.LastVParameter()
        um, vm = 0.5 * (u0 + u1), 0.5 * (v0 + v1)
        n = _outward_normal_at_uv(ocp, face, um, vm)
        if n is None or abs(n[2]) < 0.5:
            continue
        fbb = _bbox(ocp, face)
        # Check if any mate intersects a short normal ray from sampled interior points on this face
        matched = False
        for _, mray, mbb in mate_rays:
            if (
                fbb[3] < mbb[0] - 0.5 or fbb[0] > mbb[3] + 0.5
                or fbb[4] < mbb[1] - 0.5 or fbb[1] > mbb[4] + 0.5
                or fbb[5] < mbb[2] - 0.5 or fbb[2] > mbb[5] + 0.5
            ):
                continue
            for fu, fv in ((0.5, 0.5), (0.25, 0.25), (0.75, 0.75), (0.25, 0.75), (0.75, 0.25)):
                pu = u0 + fu * (u1 - u0)
                pv = v0 + fv * (v1 - v0)
                pt = surf.Value(pu, pv)
                nv = _outward_normal_at_uv(ocp, face, pu, pv) or n
                lin = ocp["gp_Lin"](
                    ocp["gp_Pnt"](pt.X() - nv[0] * contact_tol, pt.Y() - nv[1] * contact_tol, pt.Z() - nv[2] * contact_tol),
                    ocp["gp_Dir"](nv[0], nv[1], nv[2]),
                )
                mray.Perform(lin, 0.0, 2.0 * contact_tol)
                if mray.NbPnt() > 0:
                    matched = True
                    break
            if matched:
                break
        if matched:
            contact_area += _face_area(ocp, face)
            contact_faces += 1

    # 3. Pin-root seating check (shallowest point around each pin root vs local mate underside)
    pins = _detect_protruding_pins(ocp, part, pin_max_radius)
    z_ray_lo = part_bb[2] - 5.0
    z_ray_hi = part_bb[5] + 20.0
    recessed_pins = []
    checked_pins = 0

    for pin in pins:
        cx, cy, r_pin, z_top = pin["x"], pin["y"], pin["r_max"], pin["z_max"]
        # Auto-detect whether pin protrudes +Z (bottom-up nest) or -Z (top-down comb)
        pin_center_lin = ocp["gp_Lin"](ocp["gp_Pnt"](cx, cy, z_ray_lo), ocp["gp_Dir"](0, 0, 1))
        part_ray.Perform(pin_center_lin, 0.0, z_ray_hi - z_ray_lo)
        # If pin tip z_max is near highest Z of part at (cx,cy), it points +Z; if z_min is lowest, it points -Z
        part_zs_center = [part_ray.Pnt(k).Z() for k in range(1, part_ray.NbPnt() + 1)]
        z_pin_lo, z_pin_hi = pin["z_min"], pin["z_max"]
        points_down = bool(part_zs_center) and (max(part_zs_center) - z_pin_hi > z_pin_lo - min(part_zs_center) + 0.5)

        drops = []
        # Sample just outside the pin root and outside typical hole counterbores/chamfers
        for dr in (0.45, 1.35):
            for ang_deg in range(0, 360, 45):
                ang = math.radians(ang_deg)
                px = cx + (r_pin + dr) * math.cos(ang)
                py = cy + (r_pin + dr) * math.sin(ang)
                lin = ocp["gp_Lin"](ocp["gp_Pnt"](px, py, z_ray_lo), ocp["gp_Dir"](0, 0, 1))
                part_ray.Perform(lin, 0.0, z_ray_hi - z_ray_lo)
                if part_ray.NbPnt() == 0:
                    continue
                z_part = (
                    min(part_ray.Pnt(k).Z() for k in range(1, part_ray.NbPnt() + 1))
                    if points_down
                    else max(part_ray.Pnt(k).Z() for k in range(1, part_ray.NbPnt() + 1))
                )

                mate_zs = []
                for _, mray, _ in mate_rays:
                    mray.Perform(lin, 0.0, z_ray_hi - z_ray_lo)
                    for k in range(1, mray.NbPnt() + 1):
                        zm = mray.Pnt(k).Z()
                        if points_down:
                            if zm >= z_pin_lo - 0.5:
                                mate_zs.append(zm)
                        else:
                            if zm <= z_pin_hi + 0.5:
                                mate_zs.append(zm)
                if not mate_zs:
                    continue
                if points_down:
                    z_mate_face = max(mate_zs)
                    drops.append(z_part - z_mate_face)
                else:
                    z_mate_face = min(mate_zs)
                    drops.append(z_mate_face - z_part)

        if not drops:
            continue
        checked_pins += 1
        min_drop = min(drops)
        max_drop = max(drops)
        if min_drop > pin_root_drop_tol:
            recessed_pins.append({
                "pin_xy": [round(cx, 2), round(cy, 2)],
                "pin_r_mm": round(r_pin, 3),
                "min_root_drop_mm": round(min_drop, 3),
                "max_root_drop_mm": round(max_drop, 3),
            })

    return {
        "interferences": interferences,
        "contact_area_mm2": round(contact_area, 2),
        "contact_face_count": contact_faces,
        "checked_pin_count": checked_pins,
        "recessed_pin_roots": recessed_pins,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Process-aware, full_nest-free STEP DFM and fixture-fit lint.")
    ap.add_argument("step", type=Path, help="Path to the part STEP file.")
    ap.add_argument("--process", choices=PROCESS_CHOICES, default="unspecified")
    ap.add_argument("--construction", choices=CONSTRUCTION_CHOICES, default="integral")
    ap.add_argument("--stage", choices=STAGE_CHOICES, default="concept")
    ap.add_argument("--mate", type=Path, action="append", default=[], help="Mating part STEP (repeatable).")
    ap.add_argument("--tool-radius", type=float, default=1.5, help="Nominal CNC endmill radius in mm (default 1.5).")
    ap.add_argument("--max-ld", type=float, default=5.0, help="Max vertical corner depth/(2*R) ratio (default 5.0).")
    ap.add_argument("--contact-tol", type=float, default=0.05, help="Mate contact tolerance in mm (default 0.05).")
    ap.add_argument("--pin-max-radius", type=float, default=3.0, help="Max +Z pin radius in mm (default 3.0).")
    ap.add_argument("--pin-root-drop-tol", type=float, default=0.5, help="Max allowed min drop of pin root below mate underside in mm (default 0.5).")
    ap.add_argument("--skip-interference", action="store_true", help="Skip exact boolean interference check.")
    ap.add_argument("--json", action="store_true", help="Print JSON report.")
    args = ap.parse_args(argv)

    if not args.step.exists():
        print(f"ERROR: STEP file not found: {args.step}", file=sys.stderr)
        return 2
    for mp in args.mate:
        if not mp.exists():
            print(f"ERROR: Mate STEP file not found: {mp}", file=sys.stderr)
            return 2

    try:
        ocp = _import_ocp()
        part = _read_step(ocp, args.step)
        solids = list(_iter_shapes(ocp, part, ocp["TopAbs_SOLID"]))
        valid = bool(ocp["BRepCheck_Analyzer"](part).IsValid())
        size_rc, size_out = _run_step_size_lint(args.step)
        cnc = _check_single_part_cnc(ocp, part, args.tool_radius, args.max_ld, args.pin_max_radius)
        fit = (
            _check_mates(
                ocp,
                part,
                args.mate,
                args.contact_tol,
                args.pin_max_radius,
                args.pin_root_drop_tol,
                args.skip_interference,
            )
            if args.mate
            else None
        )
    except Exception as exc:
        print(f"ERROR: STEP inspection could not complete: {exc}", file=sys.stderr)
        return 2

    failures: list[str] = []
    warnings: list[str] = []

    if not valid or len(solids) != 1:
        failures.append(f"invalid_solid: valid={valid}, solids={len(solids)}")

    if size_rc not in (0, 1):
        print(f"ERROR: step_size_lint failed to complete:\n{size_out}", file=sys.stderr)
        return 2
    if size_rc == 1:
        failures.append(f"step_size_lint_failed: {size_out.splitlines()[-1] if size_out else 'findings'}")

    # Process-aware CNC production gates
    strict_cnc_integral = (
        args.process == "cnc_milling"
        and args.construction == "integral"
        and args.stage == "production"
    )
    strict_cnc_prod = args.process == "cnc_milling" and args.stage == "production"

    if cnc["r0_curved_pin_roots"]:
        msg = (
            f"r0_concave_pin_root: {len(cnc['r0_curved_pin_roots'])} R0 concave pin-root edges on "
            f"sloped/freeform surface (min interior angle {min(x['interior_angle_deg'] for x in cnc['r0_curved_pin_roots'])} deg)"
        )
        if strict_cnc_integral:
            failures.append(msg)
        else:
            warnings.append(f"[info for {args.process}/{args.construction}/{args.stage}] {msg}")

    if cnc["tight_or_high_ld_corners"]:
        worst = max(cnc["tight_or_high_ld_corners"], key=lambda x: x["ld_ratio"])
        msg = (
            f"tight_or_high_ld_corner: {len(cnc['tight_or_high_ld_corners'])} vertical concave corners "
            f"exceed limits (worst R={worst['corner_radius_mm']}mm, H={worst['wall_height_mm']}mm, L/D={worst['ld_ratio']})"
        )
        if strict_cnc_prod:
            failures.append(msg)
        else:
            warnings.append(f"[info for {args.process}/{args.construction}/{args.stage}] {msg}")

    if fit is not None:
        if fit["interferences"]:
            failures.append(f"mate_interference: {fit['interferences']}")
        if fit["recessed_pin_roots"]:
            drops = [p["min_root_drop_mm"] for p in fit["recessed_pin_roots"]]
            failures.append(
                f"recessed_pin_root: {len(fit['recessed_pin_roots'])}/{fit['checked_pin_count']} pins recessed "
                f"below local mate contact surface (min drops {min(drops):.2f}..{max(drops):.2f} mm > {args.pin_root_drop_tol} mm)"
            )

    report = {
        "step": str(args.step),
        "declaration": {
            "process": args.process,
            "construction": args.construction,
            "stage": args.stage,
        },
        "valid": valid,
        "solids": len(solids),
        "step_size_lint_rc": size_rc,
        "cnc_geometry": cnc,
        "mate_fit": fit,
        "failures": failures,
        "warnings": warnings,
        "passed": len(failures) == 0,
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"{args.step}: process={args.process} construction={args.construction} stage={args.stage} "
            f"valid={valid} solids={len(solids)}"
        )
        if fit is not None:
            print(
                f"  fit: contact_area={fit['contact_area_mm2']} mm^2 ({fit['contact_face_count']} faces), "
                f"pins_checked={fit['checked_pin_count']}, interferences={len(fit['interferences'])}"
            )
        for w in warnings:
            print(f"  WARN: {w}")
        if failures:
            for f in failures:
                print(f"  FAIL: {f}")
        else:
            print("  PASS: No failures.")

    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
