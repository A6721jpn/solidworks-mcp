"""Identify redundant shared boundaries on plane, cylinder and extrusion walls."""
from collections import defaultdict
from functools import lru_cache

import numpy as np
from OCP.BRep import BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Curve2d, BRepAdaptor_Surface
from OCP.BRepGProp import BRepGProp_Face
from OCP.GeomAbs import (
    GeomAbs_BezierSurface, GeomAbs_BSplineCurve, GeomAbs_BSplineSurface,
    GeomAbs_Cylinder, GeomAbs_Plane, GeomAbs_SurfaceOfExtrusion,
)
from OCP.OCP.collections import IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher as ShapeMap
from OCP.ShapeAnalysis import ShapeAnalysis_CanonicalRecognition
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SHELL
from OCP.TopExp import TopExp, TopExp_Explorer
from OCP.TopoDS import TopoDS
from OCP.gp import gp_Cylinder, gp_Lin, gp_Pln, gp_Pnt, gp_Vec


# Numerical identity for models read in mm, independent of design tolerances.
_LINEAR = 1e-6
_ANGULAR = 1e-10


def _analytic_support(face):
    surface = BRepAdaptor_Surface(face)
    kind = surface.GetType()
    if kind == GeomAbs_Plane:
        return "plane", surface.Plane()
    if kind == GeomAbs_Cylinder:
        return "cylinder", surface.Cylinder()
    if kind in (GeomAbs_BSplineSurface, GeomAbs_BezierSurface, GeomAbs_SurfaceOfExtrusion):
        finder = ShapeAnalysis_CanonicalRecognition(face)
        plane = gp_Pln()
        if finder.IsPlane(_LINEAR, plane):
            return "plane", plane
        cylinder = gp_Cylinder()
        if finder.IsCylinder(_LINEAR, cylinder):
            return "cylinder", cylinder
    return None


def _same_analytic(a, b):
    if a is None or b is None or a[0] != b[0]:
        return None
    kind, first = a
    second = b[1]
    if not first.Axis().Direction().IsParallel(second.Axis().Direction(), _ANGULAR):
        return None
    if kind == "plane":
        if first.Distance(second.Location()) <= _LINEAR:
            return "split_plane", {}
    elif (abs(first.Radius() - second.Radius()) <= _LINEAR
          and gp_Lin(first.Axis()).Distance(second.Location()) <= _LINEAR):
        return "split_cylinder", {"radius_mm": first.Radius()}
    return None


def _extruded_profile(face):
    surface = BRepAdaptor_Surface(face)
    if surface.GetType() != GeomAbs_SurfaceOfExtrusion:
        return None
    basis = surface.BasisCurve()
    if basis.GetType() != GeomAbs_BSplineCurve:
        return None
    curve = basis.BSpline()
    poles = np.array([curve.Pole(i).Coord() for i in range(1, curve.NbPoles() + 1)])
    weights = np.array([curve.Weight(i) for i in range(1, curve.NbPoles() + 1)])
    knots = np.array([curve.Knot(i) for i in range(1, curve.NbKnots() + 1)])
    mults = [curve.Multiplicity(i) for i in range(1, curve.NbKnots() + 1)]
    return (surface.Direction(), curve.Degree(), curve.IsPeriodic(), poles, weights,
            (knots - knots[0]) / (knots[-1] - knots[0]), mults)


def _same_extrusion(a, b):
    if a is None or b is None:
        return False
    axis, degree, periodic, poles, weights, knots, mults = a
    if (not axis.IsParallel(b[0], _ANGULAR) or degree != b[1] or periodic != b[2]
            or poles.shape != b[3].shape or knots.shape != b[5].shape):
        return False
    # Identical projected rational splines define the same infinite swept wall.
    # Reversal and affine reparameterization do not change the underlying curve.
    for order in (1, -1):
        knot_sequence = b[5] if order == 1 else 1 - b[5][::-1]
        bw = b[4][::order]
        if (mults == b[6][::order] and np.allclose(knots, knot_sequence, rtol=0, atol=1e-13)
                and np.allclose(weights / weights[0], bw / bw[0], rtol=1e-13, atol=0)):
            offsets = np.cross(poles - b[3][::order], axis.Coord())
            if np.max(np.linalg.norm(offsets, axis=1)) <= _LINEAR:
                return True
    return False


def _outward_normal(edge, face):
    curve = BRepAdaptor_Curve2d(edge, face)
    uv = curve.Value((curve.FirstParameter() + curve.LastParameter()) / 2)
    normal = gp_Vec()
    BRepGProp_Face(face).Normal(uv.X(), uv.Y(), gp_Pnt(), normal)
    return normal


def lint_simple_faces(shape):
    """Return candidates by one-based TopExp face ID within each shell."""
    faces = ShapeMap()
    TopExp.MapShapes_s(shape, TopAbs_FACE, faces)
    face = lambda index: TopoDS.Face(faces.FindKey(index))

    @lru_cache(maxsize=None)
    def analytic(index):
        return _analytic_support(face(index))

    @lru_cache(maxsize=None)
    def profile(index):
        return _extruded_profile(face(index))

    findings = []
    seen = set()
    shells = TopExp_Explorer(shape, TopAbs_SHELL)
    if not shells.More():
        raise ValueError("No shell in the transferred STEP; face-split checks could not be performed.")
    while shells.More():
        edges = ShapeMap()
        owners = defaultdict(set)
        shell_faces = TopExp_Explorer(shells.Current(), TopAbs_FACE)
        while shell_faces.More():
            index = faces.FindIndex(shell_faces.Current())
            boundary = TopExp_Explorer(shell_faces.Current(), TopAbs_EDGE)
            while boundary.More():
                owners[edges.Add(boundary.Current())].add(index)
                boundary.Next()
            shell_faces.Next()
        for key, adjacent in owners.items():
            if len(adjacent) != 2:
                continue
            left, right = sorted(adjacent)
            if (left, right) in seen:
                continue
            edge = TopoDS.Edge(edges.FindKey(key))
            if BRep_Tool.Degenerated_s(edge):
                continue
            match = _same_analytic(analytic(left), analytic(right))
            if not match and _same_extrusion(profile(left), profile(right)):
                match = "split_extrusion", {}
            if not match:
                continue
            n1 = _outward_normal(edge, face(left))
            n2 = _outward_normal(edge, face(right))
            if n1.Dot(n2) <= 0:
                continue
            seen.add((left, right))
            code, detail = match
            findings.append(dict(code=code, face_ids=[left, right], detail=detail))
        shells.Next()
    return sorted(findings, key=lambda item: item["face_ids"])
