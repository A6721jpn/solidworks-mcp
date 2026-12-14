"""Check saved review artifacts without loading a CAD session or COM libraries."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re

from .design_intent import assess


def file_digest(path):
    digest = sha256()
    with Path(path).open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def folder_for(root, key):
    if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
        raise ValueError("Specify the ID from inspect_part_design.")
    path = root.resolve() / "design-reviews" / key
    if path.resolve() != path:
        raise ValueError("The design record must stay under the output root.")
    return path


def evaluate(root, source, key, snapshot=None):
    folder = folder_for(root, key)
    raw = (folder / "evidence.json").read_bytes()
    if sha256(raw).hexdigest()[:32] != key:
        raise ValueError("Inspection changed. Repeat the measurements.")
    data = json.loads(raw)
    if (Path(data["part"]) != source
            or file_digest(snapshot or source) != data["after_sha256"]
            or file_digest(data["baseline"]) != data["before_sha256"]):
        raise ValueError("The baseline or part changed. Inspect the current pair.")
    for label in ("before", "after"):
        if file_digest(folder / (label + ".png")) != data["visual"][label + "_sha256"]:
            raise ValueError("Visual evidence changed. Repeat inspection.")
    raw_intent = (folder / "intent.json").read_bytes()
    intent = json.loads(raw_intent.decode("utf-8-sig"))
    review = assess(data, intent)
    review["issues"].extend(data["failures"])
    if (not data["probes"] or len(data["probes"]) != len(data["request"]["probes"])
            or not all(probe["passed"] is True and probe["restored"] is True and probe["observed"]
                       and probe["observed"] == probe["moved"] for probe in data["probes"])):
        review["issues"].append({"code": "editability", "message": "Complete all required copy tests."})
    if (any(step["new"] and (step["added_mm3"] or step["removed_mm3"]) for step in data["history"])
            and isinstance(intent, dict) and isinstance(intent.get("plan"), dict)
            and intent["plan"].get("strategy") in ("sketch", "feature")):
        review["issues"].append({"code": "history", "message": "New material operations conflict with the stated upstream edit."})
    review.update(ok=not review["issues"], review_id=key, part=str(source),
                  configuration=data["configuration"], after_sha256=data["after_sha256"],
                  intent_sha256=sha256(raw_intent).hexdigest())
    return data, review


def verified_review(root, source, key, snapshot=None):
    data, report = evaluate(root, source, key, snapshot)
    if not report["ok"] or _read(folder_for(root, key) / "review.json") != report:
        raise ValueError("A current, passing review_part_design result is required.")
    return data, report
