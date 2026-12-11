"""Check required seams in a fresh, read-only copy of a saved SolidWorks part."""

from __future__ import annotations

from itertools import combinations
from math import isfinite
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

import numpy as np
from pywintypes import com_error

from .sw_core import as_list, byref_long, document_path_key, flag_methods, running_app, value


def _number(number, label):
    if type(number) not in (int, float) or not isfinite(number):
        raise ValueError(f"{label} must be finite.")
    return float(number)


def _positive(number, label):
    result = _number(number, label)
    if result <= 0:
        raise ValueError(f"{label} must be positive.")
    return result


def _requests(spec):
    if not isinstance(spec, dict) or set(spec) != {"seams"}:
        raise ValueError("The arguments file must contain a seams array.")
    seams = spec["seams"]
    if not isinstance(seams, list) or not seams:
        raise ValueError("Specify at least one required seam.")
    names = set()
    allowed = {"name", "points_mm", "continuity", "position_tolerance_mm", "angle_tolerance_deg", "curvature_tolerance_per_mm"}
    for seam in seams:
        if not isinstance(seam, dict) or seam.keys() - allowed:
            raise ValueError("Each seam must specify its name, points, continuity and tolerances.")
        name = seam.get("name")
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("Seam names must be nonempty and unique.")
        names.add(name)
        continuity = seam.get("continuity")
        if continuity not in ("G1", "G2"):
            raise ValueError(f"{name}: continuity must be G1 or G2.")
        position = _positive(seam.get("position_tolerance_mm"), "position_tolerance_mm")
        angle = _positive(seam.get("angle_tolerance_deg"), "angle_tolerance_deg")
        if angle >= 90:
            raise ValueError(f"{name}: angle tolerance must be less than 90 degrees.")
        curvature = None
        if continuity == "G2" or "curvature_tolerance_per_mm" in seam:
            curvature = _positive(seam.get("curvature_tolerance_per_mm"), "curvature_tolerance_per_mm")
        points = seam.get("points_mm")
        if not isinstance(points, list) or len(points) < 3 or any(not isinstance(p, list) or len(p) != 3 for p in points):
            raise ValueError(f"{name}: specify at least three 3D points along the same edge.")
        points = np.array([[_number(x, "point coordinate") for x in p] for p in points])
        if any(np.linalg.norm(a-b) <= position*2 for a, b in combinations(points, 2)):
            raise ValueError(f"{name}: sample points must be more than twice the position tolerance apart.")
        yield name, points, continuity, position, angle, curvature


def _match(app, candidates, points, tolerance):
    matches = []
    for face, box in candidates:
        # Face boxes are approximate. The final match is against the edge itself.
        if np.any(points < box[:3] - tolerance - 1.) or np.any(points > box[3:] + tolerance + 1.):
            continue
        for edge in as_list(value(face, "GetEdges")):
            if any(app.IsSame(edge, accepted) == 1 for accepted, _ in matches):
                continue
            closest = flag_methods(edge, "GetClosestPointOn").GetClosestPointOn
            locations = []
            for point in points:
                snap = closest(*map(float, point/1000))
                if snap is None or len(snap) < 3:
                    break
                location = np.array(snap[:3])*1000
                if not np.all(np.isfinite(location)) or np.linalg.norm(location-point) > tolerance:
                    break
                locations.append(location)
            if len(locations) == len(points):
                matches.append((edge, locations))
    return matches


def _surface_curvature(face, point, need_curvature):
    surface = flag_methods(value(face, "GetSurface"), "EvaluateAtPoint")
    sample = np.array(surface.EvaluateAtPoint(*map(float, point/1000)))
    if sample.shape != (11,) or not np.all(np.isfinite(sample[:3])) or np.linalg.norm(sample[:3]) < .99:
        raise ValueError("SolidWorks returned invalid surface derivatives.")
    sign = -1 if value(face, "FaceInSurfaceSense") else 1
    normal = sign * sample[:3] / np.linalg.norm(sample[:3])
    if not need_curvature:
        return normal, None
    if not np.all(np.isfinite(sample[3:])):
        raise ValueError("SolidWorks returned invalid principal curvature data.")
    directions = sample[3:9].reshape(2, 3)
    for k, direction in zip(sample[9:], directions):
        if abs(k) > 1e-9 and (abs(np.linalg.norm(direction)-1.) > 1e-5 or abs(direction @ normal) > 1e-5):
            raise ValueError("SolidWorks returned an invalid principal direction.")
    operator = sign * (directions.T * (sample[9:]/1000)) @ directions
    return normal, operator


def _measure(faces, point, need_curvature):
    (a, first), (b, second) = [_surface_curvature(f, point, need_curvature) for f in faces]
    cross = np.cross(b, a)
    dot = float(np.clip(b @ a, -1., 1.))
    angle = np.degrees(np.arctan2(np.linalg.norm(cross), dot))
    if not need_curvature or dot <= -1 + 1e-12:
        # The tangent test already fails. There is no unique normal alignment.
        return float(angle), None
    x, y, z = cross
    skew = np.array([[0., -z, y], [z, 0., -x], [-y, x, 0.]])
    rotation = np.eye(3) + skew + skew @ skew / (1 + dot)
    delta = first - rotation @ second @ rotation.T
    return float(angle), float(max(abs(np.linalg.eigvalsh(delta))))


def _report(app, doc, requests):
    candidates = []
    for body in as_list(flag_methods(doc, "GetBodies2").GetBodies2(0, False)):
        for face in as_list(value(body, "GetFaces")):
            candidates.append((face, np.array(value(face, "GetBox"))*1000))
    rows = []
    for name, points, continuity, position, angle_limit, curvature_limit in requests:
        row = {"name": name, "continuity": continuity, "status": "unmeasured",
               "angle_tolerance_deg": angle_limit, "curvature_tolerance_per_mm": curvature_limit,
               "position_tolerance_mm": position, "requested_points_mm": points.tolist(), "samples": []}
        rows.append(row)
        matches = _match(app, candidates, points, position)
        if len(matches) != 1:
            row["reason"] = "edge missing" if not matches else "edge ambiguous"
            continue
        edge, locations = matches[0]
        faces = as_list(value(edge, "GetTwoAdjacentFaces2"))
        if len(faces) != 2 or any(f is None for f in faces) or app.IsSame(*faces) == 1:
            row["reason"] = "edge does not have two distinct incident faces"
            continue
        for point in locations:
            try:
                angle, curvature = _measure(faces, point, continuity == "G2")
                passed = angle <= angle_limit and (continuity == "G1" or
                         (curvature is not None and curvature <= curvature_limit))
                row["samples"].append({"point_mm": point.tolist(), "angle_deg": angle,
                                       "curvature_jump_per_mm": curvature, "passed": passed})
            except (ValueError, np.linalg.LinAlgError, com_error) as exc:
                row["samples"].append({"point_mm": point.tolist(), "error": str(exc), "passed": False})
        samples = row["samples"]
        row["status"] = ("unmeasured" if any("error" in s for s in samples) else
                         "pass" if all(s["passed"] for s in samples) else "fail")
    return rows


def check_saved_seams(path: Path, spec: dict) -> dict:
    path = path.expanduser().resolve()
    if path.suffix.lower() != ".sldprt" or not path.is_file():
        raise ValueError("Supply a saved .SLDPRT file.")
    requests = list(_requests(spec))
    from .server import _dispatch_mutex

    with TemporaryDirectory(prefix="sw-seams-") as directory:
        staged = Path(directory) / f"{Path(directory).name}.SLDPRT"
        copyfile(path, staged)
        with _dispatch_mutex():
            app = flag_methods(running_app(), "OpenDoc6", "CloseDoc", "GetOpenDocumentByName", "IsSame")
            errors, warnings = byref_long(), byref_long()
            doc = app.OpenDoc6(str(staged), 1, 3, "", errors, warnings)  # Silent | ReadOnly
            if doc is None or document_path_key(value(doc, "GetPathName")) != document_path_key(str(staged)):
                raise RuntimeError(f"Could not open the verification copy (error {errors.value}).")
            try:
                if errors.value or not value(doc, "IsOpenedReadOnly"):
                    raise RuntimeError(f"Could not read the verification copy safely (error {errors.value}).")
                configuration = str(value(value(doc, "ConfigurationManager").ActiveConfiguration, "Name"))
                rows = _report(app, doc, requests)
            finally:
                app.CloseDoc(value(doc, "GetTitle"))
                if app.GetOpenDocumentByName(str(staged)) is not None:
                    raise RuntimeError("The verification copy did not close.")
    return {"ok": all(row["status"] == "pass" for row in rows), "model": str(path),
            "configuration": configuration, "seams": rows}
