"""Geometric review signals. A signal asks for a design reason, never grants a tolerance."""

from collections import defaultdict
from itertools import combinations
from math import acos, asin, degrees, dist, isfinite, sqrt


def _unit(v):
    length = sqrt(sum(x*x for x in v))
    if len(v) != 3 or not isfinite(length) or length <= 1e-12:
        raise ValueError("Invalid surface direction.")
    return [x/length for x in v]


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b))


def angle(a, b):
    return degrees(acos(min(1., abs(_dot(_unit(a), _unit(b))))))


def _same_surface(a, b):
    if a["kind"] != b["kind"]:
        return False
    if a["kind"] == "plane":
        return angle(a["normal"], b["normal"]) < 1e-5
    if a["kind"] == "cylinder":
        delta = [x-y for x, y in zip(a["origin_mm"], b["origin_mm"])]
        v = _unit(a["axis"])
        return (angle(v, b["axis"]) < 1e-5
                and abs(a["radius_mm"] - b["radius_mm"]) < 1e-6
                and dist(delta, [_dot(delta, v)*x for x in v]) < 1e-6)
    return False


def inspect_geometry(faces, joints, history, axis):
    """Screen new geometry, and inspect legacy narrow faces without exempting them from coverage."""
    findings = []

    def flag(code, affected, detail):
        findings.append({"id": f"{code}-{len(findings)+1}", "code": code,
                         "faces": sorted(affected), "detail": detail})

    direction = _unit(axis)
    by_id = {f["id"]: f for f in faces}
    neighbors = defaultdict(set)
    for join in joints:
        i, j = join["faces"]
        a, b = by_id[i], by_id[j]
        neighbors[i].add(j)
        neighbors[j].add(i)
        if not (a["changed"] or b["changed"]):
            continue
        if _same_surface(a, b):
            flag("split_surface", [i, j], "One supporting surface. Explain the shared boundary.")
        elif 1e-4 < join["angle_deg"] < 5:
            flag("broken_tangent", [i, j], f"Near-tangent break {join['angle_deg']:.6g} degrees.")

    for f in faces:
        name = f["id"]
        width = f["width_mm"]
        if width < .01 or f["area_mm2"] < .001:
            flag("thin_face", [name], f"Effective width {width:.6g} mm, area {f['area_mm2']:.6g} mm².")
        if not f["changed"]:
            continue
        if f["kind"] == "plane":
            tilt = degrees(asin(min(1., abs(_dot(direction, _unit(f["normal"]))))))
        elif f["kind"] == "cylinder":
            tilt = angle(direction, f["axis"])
        elif f["kind"] == "cone":
            tilt = abs(f["half_angle_deg"])
        else:
            continue
        if 1e-5 < tilt < 1.:
            flag("draft", [name], f"Small slope {tilt:.6g} degrees. Give its functional basis.")
        planes = [by_id[k] for k in neighbors[name] if by_id[k]["kind"] == "plane"]
        for a, b in combinations(planes, 2):
            if angle(a["normal"], b["normal"]) > 1e-5:
                continue
            gap = abs(_dot(a["normal"], [x-y for x, y in zip(a["origin_mm"], b["origin_mm"])]))
            if 1e-6 < gap < .1:
                flag("tiny_step", [name, a["id"], b["id"]], f"Short step between lands: {gap:.6g} mm.")

    for step in history:
        affected = [f["id"] for f in faces if f["feature"] == step["feature"]]
        if step["refill_mm3"] > 1e-8:
            flag("refill", affected, f"{step['feature']} puts {step['refill_mm3']:.8g} mm³ back into a previous cut.")
        if step["local_addition"]:
            flag("local_pad", affected, f"{step['feature']}: justify the full footprint of the added material.")
        if "fillet" in step["type"].lower():
            flag("fillet_mask", affected, f"{step['feature']}: explain the underlying transition without the round.")
        if step["type"].lower().startswith("draft"):
            flag("draft", affected, f"{step['feature']}: why is a tapered wall necessary?")
    return findings
