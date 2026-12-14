"""Inspect once on copies, then review and explain the exact saved geometry."""
from __future__ import annotations

from collections import Counter
from hashlib import sha256
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .design_intent import draft_intent
from .design_record import evaluate, file_digest, folder_for, verified_review
from .sw_core import OUTPUT_ROOT, result, tool
from .sw_design_probe import collect


def _write(path, payload):
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
    tmp = path.with_suffix(f".{uuid4().hex}.tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return sha256(data).hexdigest()


def _part(name):
    path = Path(name).expanduser().resolve(strict=True)
    if path.suffix.lower() != ".sldprt" or not path.is_file():
        raise ValueError("Specify a saved SOLIDWORKS part.")
    return path


def _request(args):
    for field in ("center_mm", "axis"):
        vector = args.get(field)
        if (not isinstance(vector, list) or len(vector) != 3 or
                not all(type(x) in (int, float) and math.isfinite(x) for x in vector)):
            raise ValueError(f"Specify three finite coordinates for {field}.")
    zoom = args.get("zoom")
    if not any(args["axis"]) or type(zoom) not in (int, float) or not math.isfinite(zoom) or zoom <= 1:
        raise ValueError("Provide a machining direction and a close-up zoom greater than one.")
    if not isinstance(args.get("configuration"), str) or not args["configuration"].strip():
        raise ValueError("Specify the configuration to verify.")
    probes = args.get("probes")
    if not isinstance(probes, list) or not probes:
        raise ValueError("Specify at least one driving dimension and its affected features.")
    for probe in probes:
        if (not isinstance(probe, dict) or not isinstance(probe.get("dimension"), str)
                or not isinstance(probe.get("observe"), list) or not probe["observe"]
                or not all(isinstance(x, str) and x.strip() for x in probe["observe"])):
            raise ValueError("Each probe needs a driving dimension and observed feature names.")


_FILE = {"type": "string", "minLength": 1}
_VECTOR = {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3}
_REVIEW = {"part": _FILE, "review_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"}}


@tool(
    "inspect_part_design",
    "Inspect saved baseline and revised SLDPRT copies. Inventory faces and count shared edges at changed faces, compare a matched "
    "close-up, replay material changes and perturb driving dimensions on disposable copies. Edit the resulting "
    "intent.json, accounting for every face and finding. Inspection alone is never design acceptance.",
    {"baseline": _FILE, "part": _FILE, "configuration": _FILE,
     "center_mm": _VECTOR, "axis": _VECTOR, "zoom": {"type": "number", "exclusiveMinimum": 1},
     "rotation": {"type": "array", "items": {"type": "number"}, "minItems": 9, "maxItems": 9},
     "probes": {"type": "array", "minItems": 1, "items": {
         "type": "object", "properties": {"dimension": _FILE, "delta_mm": {"type": "number"},
         "delta_deg": {"type": "number"}, "observe": {"type": "array", "items": _FILE, "minItems": 1}},
         "required": ["dimension", "observe"]}}},
    ["baseline", "part", "configuration", "center_mm", "axis", "zoom", "probes"],
)
def inspect_part_design(args):
    _request(args)
    before, part = _part(args["baseline"]), _part(args["part"])
    if before.samefile(part) or file_digest(before) == file_digest(part):
        raise ValueError("A distinct saved baseline is required.")
    parent = OUTPUT_ROOT.resolve() / "design-reviews"
    parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=parent) as stage:
        folder = Path(stage) / "inspection"
        folder.mkdir()
        data = collect(before, part, folder, args)
        data["nonce"] = uuid4().hex
        key = _write(folder / "evidence.json", data)[:32]
        _write(folder / "intent.json", draft_intent(data))
        destination = folder_for(OUTPUT_ROOT, key)
        folder.rename(destination)
    return result(not data["failures"], "Inspection only. Resolve the issues and review the design.",
                  review_id=key, folder=str(destination), face_count=len(data["faces"]),
                  changed_count=sum(row["changed"] for row in data["faces"]), joint_count=len(data["joints"]),
                  findings=dict(Counter(item["code"] for item in data["findings"])), failures=data["failures"])


@tool(
    "review_part_design",
    "Check intent.json against every measured face, actual history, visual evidence and probes. "
    "A missing reason or a constraint conflict prevents acceptance. Reinspect after a model change.",
    _REVIEW, list(_REVIEW),
)
def review_part_design(args):
    key = args["review_id"]
    folder = folder_for(OUTPUT_ROOT, key)
    _, report = evaluate(OUTPUT_ROOT, _part(args["part"]), key)
    _write(folder / "review.json", report)
    return result(report["ok"], "Design accepted." if report["ok"] else "Rework or explain the listed issues.",
                  review_id=key, face_count=report["face_count"], covered_count=report["covered_count"],
                  issues=report["issues"][:15], issue_count=len(report["issues"]), report=str(folder / "review.json"))


@tool(
    "explain_part_face",
    "Return a reviewed face's location, shape, role, driving requirement, verification and loss on removal. "
    "Use the face ID from this inspection's evidence.json.",
    {**_REVIEW, "face": _FILE}, [*_REVIEW, "face"],
)
def explain_part_face(args):
    data, report = verified_review(OUTPUT_ROOT, _part(args["part"]), args["review_id"])
    face = args["face"]
    row = next((f for f in data["faces"] if f["id"] == face), None)
    if row is None:
        return result(False, "Unknown face for this inspection.")
    explanation = next(r for r in report["explanations"] if r["face"] == face)
    return result(True, "Reviewed design intent.", geometry=row, explanation=explanation)
