"""Find smooth, contiguous extrusion profiles that fit one circular arc.

Only cylinder and linear-extrusion supports are examined. The residual is
sampled over each face's trimmed U interval; it is not a CAD tolerance proof.
"""
from collections import defaultdict
from dataclasses import dataclass
from math import cos, radians

import numpy as np
from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
from OCP.BRepTools import BRepTools
from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_SurfaceOfExtrusion
from OCP.OCP.collections import IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher as ShapeMap
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SHELL
from OCP.TopExp import TopExp, TopExp_Explorer
from OCP.TopoDS import TopoDS
from OCP.gp import gp_Pnt, gp_Vec


@dataclass
class Profile:
    axis: np.ndarray
    points: np.ndarray
    tangents: np.ndarray
    cylinder: object


def _profile(face):
    surface = BRepAdaptor_Surface(face)
    kind = surface.GetType()
    cylinder = None
    if kind == GeomAbs_Cylinder:
        cylinder = surface.Cylinder()
        direction = cylinder.Axis().Direction()
    elif kind == GeomAbs_SurfaceOfExtrusion:
        direction = surface.Direction()
    else:
        return None
    axis = np.array(direction.Coord())
    u0, u1, v0, v1 = BRepTools.UVBounds_s(face)
    if not np.isfinite([u0, u1, v0, v1]).all() or u1 <= u0:
        return None
    params = np.linspace(u0, u1, 65)
    v = (v0 + v1) / 2
    points = np.array([surface.Value(u, v).Coord() for u in params])
    tangents = []
    for u in [u0, u1]:
        du, dv = gp_Vec(), gp_Vec()
        surface.D1(u, v, gp_Pnt(), du, dv)
        tangent = np.array(du.Coord())
        tangent -= tangent.dot(axis) * axis
        length = np.linalg.norm(tangent)
        if length < 1e-10:
            return None
        tangents.append(tangent / length)
    return Profile(axis, points, np.array(tangents), cylinder)


def _touch_along_axis(first, second, edge):
    axis = first.axis
    if np.linalg.norm(np.cross(axis, second.axis)) > 1e-7:
        return False
    edge_curve = BRepAdaptor_Curve(TopoDS.Edge(edge))
    a, b = edge_curve.FirstParameter(), edge_curve.LastParameter()
    samples = np.array([edge_curve.Value(t).Coord() for t in np.linspace(a, b, 5)])
    steps = samples - samples[0]
    if np.ptp(steps @ axis) < 1e-7 or np.max(np.linalg.norm(np.cross(steps, axis), axis=1)) > 1e-6:
        return False
    # Tangents must depart on opposite sides of the common seam. A cusp or a
    # deliberately sharp junction must not be turned into a radius suggestion.
    outgoing = []
    for profile in [first, second]:
        ends = profile.points[[0, -1]] - samples[0]
        distances = np.linalg.norm(np.cross(ends, axis), axis=1)
        index = np.argmin(distances)
        if distances[index] > 1e-5:
            return False
        outgoing.append(profile.tangents[index] * (1 if index == 0 else -1))
    return np.dot(*outgoing) < -cos(radians(2))


def _circle(profiles, tolerance):
    axis = profiles[0].axis
    cylinders = [p.cylinder for p in profiles if p.cylinder is not None]
    if cylinders:
        first = cylinders[0]
        center = np.array(first.Location().Coord())
        for other in cylinders[1:]:
            offset = center - other.Location().Coord()
            if abs(first.Radius() - other.Radius()) > 1e-6 or np.linalg.norm(np.cross(offset, axis)) > 1e-6:
                return None
    points = np.concatenate([p.points for p in profiles])
    origin = points.mean(axis=0)
    u = np.cross(axis, np.eye(3)[np.argmin(abs(axis))])
    u /= np.linalg.norm(u)
    basis = np.array([u, np.cross(axis, u)])
    xy = (points - origin) @ basis.T
    # Centred algebraic seed followed by radial least squares.
    matrix = np.column_stack([2 * xy, np.ones(len(xy))])
    seed, _, rank, _ = np.linalg.lstsq(matrix, np.sum(xy * xy, axis=1), rcond=None)
    if rank < 3:
        return None
    center = seed[:2]
    radius = np.mean(np.linalg.norm(xy - center, axis=1))
    for _ in range(4):
        offsets = center - xy
        distances = np.linalg.norm(offsets, axis=1)
        if np.min(distances) < 1e-9:
            return None
        jacobian = np.column_stack([offsets / distances[:, None], -np.ones(len(xy))])
        correction = np.linalg.lstsq(jacobian, radius - distances, rcond=None)[0]
        center += correction[:2]
        radius += correction[2]
    offsets = xy - center
    residual = float(np.max(np.abs(np.linalg.norm(offsets, axis=1) - radius)))
    if radius <= 0 or residual > tolerance:
        return None
    angles = np.sort(np.mod(np.arctan2(offsets[:, 1], offsets[:, 0]), 2 * np.pi))
    sweep = float(2 * np.pi - np.diff(np.r_[angles, angles[0] + 2 * np.pi]).max())
    return radius, origin + center @ basis, residual, sweep


def _runs(profiles, pairs, tolerance):
    # Extend across seams only while the combined run fits; pairwise agreement
    # alone can drift away from any single circle along a long chain.
    groups = {i: {i} for i in profiles}
    owner = {i: i for i in profiles}
    ranked = []
    for a, b in sorted(pairs):
        result = _circle([profiles[a], profiles[b]], tolerance)
        if result is not None:
            ranked.append((result[2], a, b))
    for _, a, b in sorted(ranked):
        i, j = owner[a], owner[b]
        if i == j:
            continue
        combined = groups[i] | groups[j]
        if _circle([profiles[k] for k in sorted(combined)], tolerance) is None:
            continue
        for k in groups.pop(j):
            owner[k] = i
        groups[i] = combined
    for ids in groups.values():
        if len(ids) < 2 or all(profiles[i].cylinder is not None for i in ids):
            continue
        ids = sorted(ids)
        radius, center, error, sweep = _circle([profiles[i] for i in ids], tolerance)
        # A near-line sampled over a tiny angle does not establish a radius.
        if sweep < radians(8) or radius * (1 - np.cos(sweep / 2)) < 3 * tolerance:
            continue
        yield dict(code="constant_radius_run", face_ids=ids, detail=dict(radius_mm=float(radius),
                   axis_direction=profiles[ids[0]].axis.tolist(), axis_point_mm=center.tolist(),
                   max_sample_deviation_mm=error, sweep_deg=float(np.degrees(sweep))))


def lint_radius_runs(shape, tolerance_mm):
    """Report same-shell runs with one sampled radius within the given mm tolerance."""
    if not np.isfinite(tolerance_mm) or tolerance_mm <= 0:
        raise ValueError("radius tolerance must be finite and positive")
    faces = ShapeMap()
    TopExp.MapShapes_s(shape, TopAbs_FACE, faces)
    reports = []
    shells = TopExp_Explorer(shape, TopAbs_SHELL)
    while shells.More():
        shell = shells.Current()
        shells.Next()
        profiles, edge_faces, edges = {}, defaultdict(set), ShapeMap()
        it = TopExp_Explorer(shell, TopAbs_FACE)
        while it.More():
            face = TopoDS.Face(it.Current())
            it.Next()
            fid = faces.FindIndex(face)
            profile = _profile(face)
            if profile is not None:
                profiles[fid] = profile
            # Include all incident faces to exclude non-manifold connections.
            eit = TopExp_Explorer(face, TopAbs_EDGE)
            while eit.More():
                edge_faces[edges.Add(eit.Current())].add(fid)
                eit.Next()
        pairs = set()
        for edge_id, attached in edge_faces.items():
            if len(attached) != 2 or not attached.issubset(profiles):
                continue
            a, b = sorted(attached)
            if _touch_along_axis(profiles[a], profiles[b], edges.FindKey(edge_id)):
                pairs.add((a, b))
        reports.extend(_runs(profiles, pairs, tolerance_mm))
    return sorted(reports, key=lambda r: r["face_ids"])
