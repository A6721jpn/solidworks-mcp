"""Check required seams in a fresh, read-only copy of a saved SolidWorks part."""

from __future__ import annotations

from itertools import combinations
from math import isfinite
from os import link
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import NamedTuple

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


class InteriorCheck(NamedTuple):
    direction: np.ndarray
    offsets: np.ndarray
    peak_limit: float
    waviness_limit: float


def _unit(vector):
    length = np.linalg.norm(vector)
    if not isfinite(length) or length <= 1e-10:
        raise ValueError("Cannot determine a surface section direction.")
    return vector / length


def _interior_request(spec, position):
    fields = {"direction", "offsets_mm", "peak_curvature_limit_per_mm", "waviness_limit_per_mm"}
    if not isinstance(spec, dict) or spec.keys() != fields:
        raise ValueError("Interior checks require direction, offsets_mm, peak_curvature_limit_per_mm and waviness_limit_per_mm.")
    direction, offsets = spec["direction"], spec["offsets_mm"]
    if not isinstance(direction, list) or len(direction) != 3:
        raise ValueError("Interior direction must be a 3D vector pointing into the face to inspect.")
    if not isinstance(offsets, list) or len(offsets) < 2:
        raise ValueError("Specify at least two interior offsets.")
    direction = _unit(np.array([_number(x, "direction component") for x in direction]))
    offsets = np.array([_positive(x, "interior offset") for x in offsets])
    if np.any(np.diff(offsets, prepend=0.) <= 2 * position):
        raise ValueError("Interior offsets must increase by more than twice the position tolerance.")
    return InteriorCheck(direction, offsets, _positive(spec["peak_curvature_limit_per_mm"], "peak curvature limit"),
                         _positive(spec["waviness_limit_per_mm"], "waviness limit"))


def _requests(spec):
    if not isinstance(spec, dict) or set(spec) != {"seams"}:
        raise ValueError("The arguments file must contain a seams array.")
    seams = spec["seams"]
    if not isinstance(seams, list) or not seams:
        raise ValueError("Specify at least one required seam.")
    names = set()
    allowed = {"name", "points_mm", "continuity", "position_tolerance_mm", "angle_tolerance_deg",
               "curvature_tolerance_per_mm", "interior"}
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
        interior = _interior_request(seam["interior"], position) if "interior" in seam else None
        yield name, points, continuity, position, angle, curvature, interior


def _match_face(app, face, requests, matches_by_name):
    box = np.array(value(face, "GetBox"))*1000
    candidates = []
    for name, points, _, tolerance, *_ in requests:
        # Face boxes are approximate. The final match is against the edge itself.
        if np.any(points < box[:3] - tolerance - 1.) or np.any(points > box[3:] + tolerance + 1.):
            continue
        candidates.append((points, tolerance, matches_by_name[name]))
    if not candidates:
        return
    for edge in as_list(value(face, "GetEdges")):
        closest = flag_methods(edge, "GetClosestPointOn").GetClosestPointOn
        for points, tolerance, matches in candidates:
            locations = []
            for point in points:
                snap = closest(*map(float, point/1000))
                if snap is None or len(snap) < 3:
                    break
                location = np.array(snap[:3])*1000
                if not np.all(np.isfinite(location)) or np.linalg.norm(location-point) > tolerance:
                    break
                locations.append(location)
            if len(locations) != len(points):
                continue
            if not any(app.IsSame(edge, accepted) == 1 for accepted, _ in matches):
                matches.append((edge, locations))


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


def _closest_mm(entity, query):
    closest = flag_methods(entity, "GetClosestPointOn").GetClosestPointOn(*map(float, query/1000))
    if closest is None or len(closest) < 3 or not np.all(np.isfinite(closest[:3])):
        raise ValueError("SolidWorks returned an invalid closest point.")
    return np.array(closest[:3])*1000


def _edge_tangent(edge, point, locations, tolerance):
    nearby = sorted((p-point for p in locations if np.any(p != point)), key=np.linalg.norm)
    for delta in nearby:
        direction = _unit(delta)
        tangents = []
        for step in (tolerance, tolerance/2):
            a = _closest_mm(edge, point-step*direction)-point
            b = _closest_mm(edge, point+step*direction)-point
            if min(np.linalg.norm(a), np.linalg.norm(b)) < step/100 or a @ b >= 0:
                break
            if max(np.linalg.norm(a), np.linalg.norm(b)) > 2*step:
                break
            tangents.append(_unit(b-a))
        if len(tangents) == 2 and np.linalg.norm(tangents[0]-tangents[1]) < 1e-4:
            return tangents[-1]
    raise ValueError("Could not determine a stable local tangent on the trimmed shared edge.")


def _face_profile(face, point, tangent, spec, tolerance):
    normal, curvature = _surface_curvature(face, point, True)
    direction = _unit(np.cross(tangent, normal))
    alignment = float(direction @ spec.direction)
    if abs(alignment) <= 1e-8:
        return None
    direction *= np.sign(alignment)
    surface = value(face, "GetSurface")
    boundaries = as_list(value(face, "GetEdges"))
    locations = [point]
    progress = 0.
    for offset in spec.offsets:
        query = point + offset * direction
        support = _closest_mm(surface, query)
        trimmed = _closest_mm(face, query)
        advance = float((trimmed-point) @ direction)
        # A projection onto the underlying surface is only valid for this
        # section if it lies inside the trimmed face and advances from the seam.
        if (np.linalg.norm(support-trimmed) > tolerance or advance <= progress + tolerance or
                any(np.linalg.norm(_closest_mm(edge, trimmed)-trimmed) <= tolerance for edge in boundaries)):
            break
        locations.append(trimmed)
        progress = advance
    if len(locations) == 1:
        return None
    values = [float(direction @ curvature @ direction)]
    for location in locations[1:]:
        normal, curvature = _surface_curvature(face, location, True)
        section = _unit(direction - (direction @ normal)*normal)
        values.append(float(section @ curvature @ section))
    return locations, values


def _interior_profile(edge, faces, point, locations, spec, tolerance):
    tangent = _edge_tangent(edge, point, locations, tolerance)
    profiles = [(index, profile) for index, face in enumerate(faces)
                if (profile := _face_profile(face, point, tangent, spec, tolerance)) is not None]
    if len(profiles) != 1:
        raise ValueError("Interior samples must resolve inside exactly one of the two trimmed faces.")
    face_index, (locations, values) = profiles[0]
    if len(locations) != len(spec.offsets)+1:
        raise ValueError(f"Offset {spec.offsets[len(locations)-1]:g} mm leaves the trimmed face or stops advancing.")
    peak = float(np.max(np.abs(values)))
    waviness = float(max(0., (np.abs(np.diff(values)).sum() - abs(values[-1]-values[0])) / 2))
    samples = [{"offset_mm": float(offset), "point_mm": location.tolist(), "normal_curvature_per_mm": k}
               for offset, location, k in zip(np.insert(spec.offsets, 0, 0.), locations, values)]
    return face_index, {"samples": samples, "peak_curvature_per_mm": peak, "waviness_per_mm": waviness,
                        "peak_curvature_limit_per_mm": spec.peak_limit, "waviness_limit_per_mm": spec.waviness_limit,
                        "passed": peak <= spec.peak_limit and waviness <= spec.waviness_limit}


def _report(app, doc, requests):
    requests = tuple(requests)
    matches_by_name = {name: [] for name, *_ in requests}
    for body in as_list(flag_methods(doc, "GetBodies2").GetBodies2(0, False)):
        for face in as_list(value(body, "GetFaces")):
            _match_face(app, face, requests, matches_by_name)
    rows = []
    for name, points, continuity, position, angle_limit, curvature_limit, interior in requests:
        row = {"name": name, "continuity": continuity, "status": "unmeasured",
               "angle_tolerance_deg": angle_limit, "curvature_tolerance_per_mm": curvature_limit,
               "position_tolerance_mm": position, "requested_points_mm": points.tolist(), "samples": []}
        rows.append(row)
        matches = matches_by_name[name]
        if len(matches) != 1:
            row["reason"] = "edge missing" if not matches else "edge ambiguous"
            continue
        edge, locations = matches[0]
        faces = as_list(value(edge, "GetTwoAdjacentFaces2"))
        if len(faces) != 2 or any(f is None for f in faces) or app.IsSame(*faces) == 1:
            row["reason"] = "edge does not have two distinct incident faces"
            continue
        profile_face = None
        for point in locations:
            try:
                angle, curvature = _measure(faces, point, continuity == "G2")
                passed = angle <= angle_limit and (continuity == "G1" or
                         (curvature is not None and curvature <= curvature_limit))
                sample = {"point_mm": point.tolist(), "angle_deg": angle,
                          "curvature_jump_per_mm": curvature, "passed": passed}
                if interior is not None:
                    try:
                        index, profile = _interior_profile(edge, faces, point, locations, interior, position)
                        if profile_face is not None and index != profile_face:
                            raise ValueError("Interior sampling switches faces along the seam.")
                        profile_face = index
                    except (ValueError, np.linalg.LinAlgError, com_error) as exc:
                        profile = {"error": str(exc), "passed": False}
                    sample["interior"] = profile
                    sample["passed"] = passed and profile["passed"]
                row["samples"].append(sample)
            except (ValueError, np.linalg.LinAlgError, com_error) as exc:
                row["samples"].append({"point_mm": point.tolist(), "error": str(exc), "passed": False})
        samples = row["samples"]
        row["status"] = ("unmeasured" if any("error" in s or "error" in s.get("interior", {}) for s in samples) else
                         "pass" if all(s["passed"] for s in samples) else "fail")
    return rows


def check_saved_seams(path: Path, spec: dict) -> dict:
    path = path.expanduser().resolve()
    if path.suffix.lower() != ".sldprt" or not path.is_file():
        raise ValueError("Supply a saved .SLDPRT file.")
    requests = tuple(_requests(spec))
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
                busy = app.CommandInProgress
                try:
                    app.CommandInProgress = True
                    rows = _report(app, doc, requests)
                finally:
                    app.CommandInProgress = busy
            finally:
                app.CloseDoc(value(doc, "GetTitle"))
                if app.GetOpenDocumentByName(str(staged)) is not None:
                    raise RuntimeError("The verification copy did not close.")
    return {"ok": all(row["status"] == "pass" for row in rows), "model": str(path),
            "configuration": configuration, "seams": rows}


def deliver_part(source: Path, destination: Path, spec: dict) -> dict:
    from .sw_core import OUTPUT_ROOT
    from .design_record import verified_review

    source = source.expanduser().resolve()
    destination = destination.expanduser()
    destination = destination.parent.resolve() / destination.name
    if source.suffix.lower() != ".sldprt" or not source.is_file() or destination.suffix.lower() != ".sldprt":
        raise ValueError("Supply a saved .SLDPRT source and a .SLDPRT delivery path.")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Delivery path already exists: {destination}")
    with TemporaryDirectory(prefix="sw-delivery-", dir=destination.parent) as directory:
        staged = Path(directory) / destination.name
        copyfile(source, staged)
        review_id = spec.get("review_id")
        seams = {k: v for k, v in spec.items() if k != "review_id"}
        _, design = verified_review(OUTPUT_ROOT, source, review_id, snapshot=staged)
        report = check_saved_seams(staged, seams)
        if report["ok"]:
            if design["configuration"] != report["configuration"]:
                raise ValueError("Design and seam checks refer to different configurations.")
            verified_review(OUTPUT_ROOT, source, review_id, snapshot=staged)
            link(staged, destination)
    return {**report, "review_id": review_id, "model": str(source),
            "destination": str(destination), "delivered": report["ok"]}
