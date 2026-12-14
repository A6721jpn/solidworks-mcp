"""Native measurements made only on private, disposable part copies."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
from math import degrees, dist, isfinite, radians
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from uuid import uuid4

import numpy as np
from PIL import Image

from .design_geometry import angle, inspect_geometry
from .design_record import file_digest
from .sw_core import (SURFACE_TYPES, as_list, byref_long, document_path_key,
                      empty_variant, flag_methods, running_app, value, whats_wrong)
from .sw_inspect import _apply_camera, _checked_camera, _read_camera
from .sw_sketch_edit import _active_dimension_values, _dimension
from .sw_snapshot import _HIDDEN_TYPES, _REFERENCE_TYPES


_NON_MATERIAL = _HIDDEN_TYPES | _REFERENCE_TYPES | {"ProfileFeature", "3DProfileFeature", "ConfigTableFolder"}


@contextmanager
def _private_part(app, source, config):
    with TemporaryDirectory(prefix="sw-review-") as folder:
        path = Path(folder) / f"part-{uuid4().hex}.SLDPRT"
        copyfile(source, path)
        digest = file_digest(path)
        errors, warnings = byref_long(), byref_long()
        doc = app.OpenDoc6(str(path), 1, 1, config, errors, warnings)
        if doc is None or document_path_key(value(doc, "GetPathName")) != document_path_key(str(path)):
            raise RuntimeError(f"Could not isolate a copy of {source.name} ({errors.value}).")
        try:
            if errors.value or warnings.value:
                raise RuntimeError(f"Unsafe part load: errors={errors.value}, warnings={warnings.value}.")
            active = value(value(doc, "ConfigurationManager").ActiveConfiguration, "Name")
            if active != config:
                raise ValueError(f"Expected configuration {config!r}, got {active!r}.")
            flag_methods(doc, "GetBodies2", "SaveBMP", "Parameter", "EditRebuild3")
            yield doc, digest
        finally:
            app.CloseDoc(value(doc, "GetTitle"))
            if app.GetOpenDocumentByName(str(path)) is not None:
                raise RuntimeError("Temporary inspection copy did not close.")


def _features(doc):
    features = []
    f = value(doc, "FirstFeature")
    while f is not None:
        name = str(value(f, "Name"))
        kind = value(f, "GetTypeName2")
        if kind == "ICE":
            kind = value(f, "GetTypeName")
        if kind not in _NON_MATERIAL and not value(f, "IsSuppressed"):
            features.append((int(value(f, "GetID")), name, kind))
        f = value(f, "GetNextFeature")
    return features


def _mm(points):
    return [round(float(x)*1000, 7) for x in points]


def _bodies(doc, kind=0):
    return as_list(doc.GetBodies2(kind, False))


def _inventory(doc):
    ext = flag_methods(value(doc, "Extension"), "GetPersistReference3")
    records = {}
    handles = {}
    for body_type in (0, 1):
        for body_index, body in enumerate(_bodies(doc, body_type)):
            faces = as_list(value(body, "GetFaces"))
            if not faces or len(faces) != value(body, "GetFaceCount"):
                raise ValueError("Incomplete face inventory.")
            for face in faces:
                fid = _ref(ext, face, "F")
                owner = value(face, "GetFeature")
                surf = value(face, "GetSurface")
                kind = value(surf, "Identity")
                area = float(value(face, "GetArea")) * 1e6
                box = _mm(value(face, "GetBox"))
                if fid in records or not area > 0 or not isfinite(area) or len(box) != 6:
                    raise ValueError("Ambiguous native face or invalid measurements.")
                row = {"id": fid, "kind": SURFACE_TYPES.get(kind, f"surface-{kind}"),
                       "body": f"{'sheet' if body_type else 'solid'}-{body_index+1}",
                       "feature": str(value(owner, "Name")) if owner is not None else "(body)",
                       "area_mm2": round(area, 10), "box_mm": box}
                if kind in (4001, 4002, 4003):
                    params = value(surf, {4001: "PlaneParams", 4002: "CylinderParams", 4003: "ConeParams"}[kind])
                    if kind == 4001:
                        row.update(normal=list(value(face, "Normal")), origin_mm=_mm(params[3:6]))
                    else:
                        row.update(axis=list(params[3:6]), origin_mm=_mm(params[:3]))
                        if kind == 4002:
                            row.update(radius_mm=params[6]*1000, reversed=bool(value(face, "FaceInSurfaceSense")))
                        else:
                            row["half_angle_deg"] = degrees(params[-1])
                records[fid] = row
                handles[fid] = face
    if not records:
        raise ValueError("No solid or surface bodies in this configuration.")
    return records, handles


def _ref(ext, obj, prefix):
    raw = ext.GetPersistReference3(obj)
    if not raw:
        raise ValueError("Missing persistent entity reference.")
    return prefix + sha256(bytes(raw)).hexdigest()[:20]


def _signature(row):
    return (row["kind"], row["body"], round(row["area_mm2"], 6), tuple(row["box_mm"]),
            tuple(row.get("normal", row.get("axis", ()))), row.get("radius_mm"), row.get("reversed"))


def _normal_at(row, face, point):
    if row["kind"] == "plane":
        return row["normal"]
    if row["kind"] == "cylinder":
        radial = np.asarray(point)*1000 - row["origin_mm"]
        axis = np.asarray(row["axis"])
        return radial - axis * (radial @ axis)
    surf = flag_methods(value(face, "GetSurface"), "GetClosestPointOn", "Evaluate")
    closest = surf.GetClosestPointOn(*point)
    if not closest or len(closest) < 5 or dist(point, closest[:3]) > 1e-7:
        raise ValueError(f"Edge point is not on surface {row['id']}.")
    return surf.Evaluate(*closest[3:5], 0, 0)[-3:]


def _topology(doc, faces, handles):
    ext = flag_methods(value(doc, "Extension"), "GetPersistReference3")
    lengths_mm = {}
    joints = []
    for fid, face in handles.items():
        row = faces[fid]
        span = dist(row["box_mm"][:3], row["box_mm"][3:])
        estimate = row["area_mm2"]/span if span else 0.
        if not row["changed"] and estimate >= .1:
            row.update(width_mm=estimate, width_method="area/box_diagonal")
            continue
        perimeter = 0.
        for edge in as_list(value(face, "GetEdges")):
            key = _ref(ext, edge, "E") if row["changed"] else None
            if key in lengths_mm:
                perimeter += lengths_mm[key]
                continue
            params = value(edge, "GetCurveParams3")
            curve = flag_methods(value(edge, "GetCurve"), "GetLength3")
            length = abs(float(curve.GetLength3(params.UMinValue, params.UMaxValue))) * 1000
            perimeter += length
            if key is None:
                continue
            lengths_mm[key] = length
            adjacent = as_list(value(edge, "GetTwoAdjacentFaces2"))
            if len(adjacent) != 2:
                if row["body"].startswith("sheet-") and len(adjacent) == 1:
                    continue
                raise ValueError(f"Incomplete edge adjacency for {fid}.")
            ids = {_ref(ext, f, "F") for f in adjacent}
            if fid not in ids or not ids <= faces.keys():
                raise ValueError(f"Unresolved adjacent faces at {fid}.")
            if len(ids) == 1:
                continue
            other = (ids - {fid}).pop()
            query = [(a+b)*.5 for a, b in zip(params.StartPoint, params.EndPoint)]
            point = tuple(flag_methods(edge, "GetClosestPointOn").GetClosestPointOn(*query)[:3])
            tilt = angle(_normal_at(row, face, point), _normal_at(faces[other], handles[other], point))
            joints.append({"faces": [fid, other], "point_mm": _mm(point), "angle_deg": tilt})
        row.update(width_mm=2*row["area_mm2"]/perimeter if perimeter > 0 else span,
                   width_method="2*area/perimeter" if perimeter else "box_diagonal")
    return joints


def _volume(bodies):
    return sum(abs(flag_methods(b, "GetMassProperties").GetMassProperties(1.)[3])*1e9 for b in bodies)


def _solids(doc):
    return [value(b, "Copy") for b in _bodies(doc)]


def _subtract(targets, tools):
    pieces = targets
    for cutter in tools:
        result = []
        for solid in pieces:
            status = byref_long()
            lhs = flag_methods(value(solid, "Copy"), "Operations2")
            parts = as_list(lhs.Operations2(15902, value(cutter, "Copy"), status))
            if status.value in (5, 1067):
                result.append(solid)
            elif status.value not in (0, 6):
                raise RuntimeError(f"Cannot measure the feature difference (SW error {status.value}).")
            else:
                result.extend(parts)
        pieces = result
        if not pieces:
            break
    return pieces


def _replay_start(baseline, features, changed):
    prefix = 0
    for old, new in zip(baseline, features):
        if (old[0], old[2]) != (new[0], new[2]):
            break
        prefix += 1
    if prefix == len(features) and changed:
        for i, (_, name, _) in enumerate(features):
            if name in changed:
                return i
        raise ValueError("Cannot locate the source of changed geometry in the model history.")
    return prefix


def _stock(before, after, kind):
    if kind == "CombineBodies" and len(before) > 1 and len(after) == 1:
        # At a subtractive combine, tool bodies occupy the void and are not part of the stock.
        containing = [b for b in before if not _subtract(after, [b])]
        if len(containing) == 1:
            return containing
    return before


def _same_remainder(stock, after, plus, minus):
    # Subtracting mass-property estimates of large curved bodies can obscure a small change.
    left, right = _subtract(stock, minus), _subtract(after, plus)
    return not _subtract(left, right) and not _subtract(right, left)


def _history(doc, baseline, features, changed):
    """Replay the affected operations, including the cut before an addition."""
    prefix = _replay_start(baseline, features, changed)
    if prefix == len(features):
        return []
    original_ids = {(i, kind) for i, _, kind in baseline}
    steps = features[max(0, prefix-1):]
    manager = flag_methods(value(doc, "FeatureManager"), "EditRollback")
    after = _solids(doc)
    original = _volume(after)
    deltas = []
    prior_stock = []
    try:
        for feature_id, name, kind in reversed(steps):
            if not manager.EditRollback(3, name):
                raise RuntimeError(f"Cannot inspect the history before {name}.")
            before = _solids(doc)
            stock = _stock(before, after, kind)
            if prefix and feature_id == steps[0][0]:
                # Only the old stock matters here. Each later addition is already outside
                # its immediate predecessor, so its overlap with old stock is a refill.
                prior_stock = stock
                break
            plus = _subtract(after, stock)
            minus = _subtract(stock, after)
            gain, loss = _volume(plus), _volume(minus)
            residual = _volume(after)-_volume(stock)-gain+loss
            if (abs(residual) > max(1e-6, original*1e-7)
                    and not _same_remainder(stock, after, plus, minus)):
                raise ValueError(f"Inconsistent solid difference at {name}: {residual:.8g} mm³.")
            deltas.append((name, kind, plus, loss, stock, (feature_id, kind) not in original_ids))
            after = before
    finally:
        if not manager.EditRollback(1, "") or not value(doc, "EditRebuild3"):
            raise RuntimeError("Could not restore the review copy after rollback.")
    if abs(_volume(_bodies(doc))-original) > max(1e-7, original*1e-8):
        raise ValueError("Model changed after rolling forward.")
    history = []
    for name, kind, plus, loss, stock, new in reversed(deltas):
        added = _volume(plus)
        refill = max(0., added - _volume(_subtract(plus, prior_stock)))
        history.append({"feature": name, "type": kind, "new": new, "added_mm3": added,
                        "removed_mm3": loss, "refill_mm3": refill,
                        "local_addition": new and bool(stock) and added > 1e-8 and
                        kind.lower() in {"boss", "extrusion", "ice", "bossbase", "revolution", "boss-thin"}})
        if loss > 0:
            prior_stock.extend(stock)
    return history


def _shape(doc):
    values = []
    for kind in (0, 1):
        for body in _bodies(doc, kind):
            values.append((kind, int(value(body, "GetFaceCount")),
                           *[round(n*1e9, 4) for n in flag_methods(body, "GetMassProperties").GetMassProperties(1.)[:5]],
                           *_mm(value(body, "GetBodyBox"))))
    if not values:
        raise ValueError("No geometry left after rebuild.")
    return sorted(values)


def _witness(doc, name):
    feat = flag_methods(doc, "FeatureByName").FeatureByName(name)
    if feat is None:
        raise ValueError(f"Observation feature not found: {name}")
    seen = sorted((round(value(f, "GetArea")*1e6, 7), _mm(value(f, "GetBox")))
                  for f in as_list(value(feat, "GetFaces")))
    if not seen:
        raise ValueError(f"No measured geometry for {name}.")
    return seen


def _edit_test(doc, spec):
    name = spec["dimension"]
    watch = spec["observe"]
    dim, info = _dimension(doc, name)
    if info["driven"] or info["kind"] not in {"linear", "angular"}:
        raise ValueError("Select a driving length or angle.")
    delta = _delta(spec, info["kind"])
    flag_methods(dim, "GetSystemValue3", "SetSystemValue3")
    old = _active_dimension_values(dim)[0]
    initial = _shape(doc)
    start = {item: _witness(doc, item) for item in watch}

    def set_value(v):
        if (dim.SetSystemValue3(v, 1, empty_variant()) != 0 or not value(doc, "EditRebuild3")
                or abs(_active_dimension_values(dim)[0] - v) > 1e-9 or whats_wrong(doc)):
            raise ValueError("Dimension edit or rebuild failed.")

    try:
        set_value(old+delta)
        changed = _shape(doc)
        moved = [item for item in watch if _witness(doc, item) != start[item]]
    finally:
        set_value(old)
    restored = _shape(doc) == initial and all(_witness(doc, item) == start[item] for item in watch)
    counts_before, counts_during = ([x[:2] for x in state] for state in (initial, changed))
    return {"dimension": name, "observed": watch, "moved": moved, "restored": restored,
            "body_face_counts_before": counts_before, "body_face_counts_during": counts_during,
            "shape_changed": changed != initial,
            "passed": restored and moved == watch and changed != initial and counts_during == counts_before}


def _delta(spec, kind):
    field = "delta_mm" if kind == "linear" else "delta_deg"
    x = spec.get(field)
    if type(x) not in (int, float) or not isfinite(x) or x == 0 or len(spec) != 3:
        raise ValueError(f"Provide dimension, observe and a finite, non-zero {field}.")
    return x / 1000 if kind == "linear" else radians(x)


def _photo(app, doc, folder, label, args, camera=None):
    view = value(doc, "ActiveView")
    mu = flag_methods(value(flag_methods(app, "GetMathUtility"), "GetMathUtility"), "CreateTransform", "CreateVector")
    if camera is None:
        value(doc, "ViewZoomtofit2")
        cam = _read_camera(view)
        rotation = args.get("rotation", cam["rotation"])
        scale = cam["scale"] * args["zoom"]
        center = np.asarray(args["center_mm"]) @ np.asarray(rotation).reshape(3, 3)
        camera = _checked_camera({"rotation": rotation, "scale": scale,
                                  "translation_mm": (-scale * center).tolist()})
    _apply_camera(view, doc, mu, camera)
    with TemporaryDirectory(prefix="sw-detail-") as work:
        bmp = Path(work) / "detail.bmp"
        if not doc.SaveBMP(str(bmp), 1024, 720):
            raise RuntimeError("Unable to render matched view.")
        with Image.open(bmp) as image:
            if image.size != (1024, 720) or image.convert("L").getextrema()[1] - image.convert("L").getextrema()[0] < 8:
                raise ValueError("Blank or mismatched close-up. Check center, rotation and zoom.")
            image.save(folder / (label + ".png"))
    return camera


def collect(before, part, folder, args):
    app = flag_methods(running_app(), "OpenDoc6", "CloseDoc", "GetOpenDocumentByName", "ActivateDoc3")
    previous = value(app, "ActiveDoc")
    title = value(previous, "GetTitle") if previous is not None else None
    busy = app.CommandInProgress
    try:
        app.CommandInProgress = True
        cfg = args["configuration"]
        for path in (before, part):
            opened = app.GetOpenDocumentByName(str(path))
            if opened is not None and value(opened, "GetSaveFlag"):
                raise ValueError(f"Unsaved changes in {path.name}. Inspect a separately saved revision.")
        with _private_part(app, before, cfg) as (doc, before_hash):
            baseline = _features(doc)
            old_faces = _inventory(doc)[0]
            camera = _photo(app, doc, folder, "before", args)
        with _private_part(app, part, cfg) as (doc, after_hash):
            _photo(app, doc, folder, "after", args, camera)
            tree = _features(doc)
            faces, handles = _inventory(doc)
            old_geometry = Counter(map(_signature, old_faces.values()))
            for face in faces.values():
                key = _signature(face)
                face["changed"] = old_geometry[key] <= 0
                old_geometry[key] -= 1
            joints = _topology(doc, faces, handles)
            del handles
            initial = _shape(doc)
            problems = []
            try:
                history = _history(doc, baseline, tree, {f["feature"] for f in faces.values() if f["changed"]})
                if _shape(doc) != initial:
                    raise ValueError("Rollback did not restore the measured shape.")
            except Exception as exc:
                problems.append({"code": "history_unmeasured", "message": str(exc)})
                history = []
            tests = []
            if not problems:
                for probe in args["probes"]:
                    try:
                        test = _edit_test(doc, probe)
                        tests.append(test)
                        if not test["passed"]:
                            if not test["restored"]:
                                raise ValueError("Geometry did not return to its initial state.")
                            if test["body_face_counts_before"] != test["body_face_counts_during"]:
                                raise ValueError(f"Body types or face counts changed during the edit: "
                                                 f"{test['body_face_counts_before']} -> {test['body_face_counts_during']}.")
                            raise ValueError("The specified geometry did not respond to the dimension edit.")
                    except Exception as exc:
                        problems.append({"code": "editability", "message": str(exc), "dimension": probe["dimension"]})
                        break
        findings = inspect_geometry(list(faces.values()), joints, history, args["axis"])
        return {"part": str(part), "baseline": str(before), "configuration": cfg, "before_sha256": before_hash,
                "after_sha256": after_hash, "request": args, "faces": list(faces.values()), "joints": joints,
                "history": history, "findings": findings, "probes": tests, "failures": problems,
                "visual": {"camera": camera, "before_sha256": file_digest(folder / "before.png"),
                           "after_sha256": file_digest(folder / "after.png")}}
    finally:
        app.CommandInProgress = busy
        current = value(app, "ActiveDoc")
        if title and (current is None or value(current, "GetTitle") != title):
            errors = byref_long()
            if app.ActivateDoc3(title, False, 0, errors) is None or errors.value:
                raise RuntimeError("Could not restore the original active document.")
