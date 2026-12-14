"""Bind engineering explanations to measured faces. The reviewer owns their technical truth."""

from __future__ import annotations

from collections import Counter
import re
from unicodedata import normalize


_STRATEGIES = ("sketch", "feature", "redesign", "independent")
_RATIONALE = ("purpose", "position", "shape", "extent", "if_removed")
_HASHES = ("before_sha256", "after_sha256")
_PLACEHOLDERS = {
    "ok", "true", "false", "pass", "passed", "yes", "no", "none", "na", "tbd", "todo",
    "unknown", "all", "other", "default", "inherited", "existing", "unchanged", "asis",
    "未定", "不明", "なし", "不要", "未確認", "問題なし", "該当なし", "既存", "既存形状", "そのまま",
    "同上", "その他", "全部", "すべて", "全体", "全ての面", "引継ぎ", "変更なし", "仕様通り", "確認済み",
}
_REPAIRS = {
    "patch", "fix", "repair", "refill", "workaround", "addmaterial", "increasewallthickness",
    "肉厚確保", "肉厚を確保", "肉盛り", "局所補強", "補強", "補修", "埋め戻し", "エラー回避", "段差を隠す",
}


def _key(value):
    if not isinstance(value, str):
        return ""
    return "".join(c for c in normalize("NFKC", value).casefold() if c.isalnum())


def _explained(row, *fields):
    words = [_key(row.get(k)) for k in fields]
    return (all(len(set(w)) > 1 and any(c.isalpha() for c in w) and w not in _PLACEHOLDERS for w in words)
            and len(set(words)) == len(fields))


def _object(value):
    return value if isinstance(value, dict) else {}


def _id(value):
    return isinstance(value, str) and bool(value.strip()) and "*" not in value


def _family(face):
    family = (face.get("body"), face["feature"], face["kind"], face["changed"])
    if face["kind"] == "plane" and "normal" in face:
        n = face["normal"]
        level = sum(x*y for x, y in zip(n, face["origin_mm"]))
        return family + (tuple(round(x, 9) for x in n), round(level, 7))
    if face["kind"] == "cylinder" and "axis" in face:
        v, point = face["axis"], face["origin_mm"]
        offset = sum(x*y for x, y in zip(v, point))
        center = tuple(round(x-offset*y, 7) for x, y in zip(point, v))
        return family + (tuple(v), center, face["radius_mm"], face["reversed"])
    return family + (face["id"],) if "body" in face else family


def draft_intent(evidence: dict) -> dict:
    """Seed references only. A blank or auto-grouped draft does not pass review."""
    families = {}
    for face in evidence["faces"]:
        families.setdefault(_family(face), []).append(face["id"])
    return {
        **{k: evidence[k] for k in (*_HASHES, "configuration")},
        "visual": {**{k: evidence["visual"][k] for k in _HASHES}, "observation": ""},
        "plan": {"strategy": "", "why_not": {}, "from_scratch": "", "consistency": ""},
        "constraints": {"R1": {"status": "", "requirement": "", "evidence": ""}},
        "groups": [{"faces": ids, "requirement": "R1", **dict.fromkeys(_RATIONALE, "")}
                   for ids in families.values()],
        "dispositions": {f["id"]: {"requirement": "R1", "reason": "", "evidence": ""}
                         for f in evidence["findings"]},
    }


def _bindings(evidence, intent, issue):
    config = evidence.get("configuration")
    if not _id(config) or intent.get("configuration") != config:
        issue("configuration", "Identify the configuration inspected.")
    for label, actual, reviewed in (("model", evidence, intent),
                                    ("visual", _object(evidence.get("visual")), _object(intent.get("visual")))):
        for key in _HASHES:
            value = actual.get(key)
            if not isinstance(value, str) or not re.fullmatch("[a-fA-F0-9]{64}", value) or reviewed.get(key) != value:
                issue("binding", f"Review the current {label} pair.", field=key)
    if not _explained(_object(intent.get("visual")), "observation"):
        issue("visual", "Describe the actual boundaries seen in the matched close-ups.")


def _review_plan(plan, issue):
    strategy = plan.get("strategy")
    if strategy not in _STRATEGIES or not _explained(plan, "from_scratch", "consistency"):
        issue("strategy", "Compare the proposed edit with a clean design under the same requirements.")
    if strategy not in _STRATEGIES:
        return
    earlier = _STRATEGIES[:_STRATEGIES.index(strategy)]
    reasons = plan.get("why_not")
    if not isinstance(reasons, dict) or set(reasons) != set(earlier) or not _explained(reasons, *earlier):
        issue("upstream", "Account for each earlier design option in order.", required=list(earlier))
    if strategy == "independent" and (
            not _explained(plan, "independent_function") or _key(plan["independent_function"]) in _REPAIRS):
        issue("independent_function", "Identify the new function beyond correcting a prior operation.")


def _constraints(rows, issue):
    if not rows:
        issue("constraints", "Specify the functional requirements and evidence.")
    verified = {}
    for name, entry in rows.items():
        row = _object(entry)
        if not _id(name) or not _explained(row, "requirement", "evidence"):
            issue("constraint", "Provide a requirement with supporting evidence.", requirement=name)
        elif row.get("status") == "met":
            verified[name] = row
        elif row.get("status") == "conflict":
            options = row.get("alternatives")
            if not isinstance(options, list) or not options or not all(_explained({"x": x}, "x") for x in options):
                issue("alternatives", "Give a redesign option for the conflicting constraint.", requirement=name)
            issue("conflict", "Resolve the constraint before proceeding.", requirement=name)
        else:
            issue("unverified", "Constraint has not been verified.", requirement=name)
    return verified


def _assign(faces, groups, requirements, issue):
    if not isinstance(groups, list):
        issue("groups", "Provide explicit face groups.")
        return {}
    coverage = Counter()
    assigned = {}
    for index, entry in enumerate(groups):
        group = _object(entry)
        ids, key = group.get("faces"), group.get("requirement")
        if not isinstance(ids, list) or not ids or not all(_id(fid) and fid in faces for fid in ids):
            issue("face_ids", "List current face IDs without wildcards.", group=index)
            continue
        coverage.update(ids)
        if len({_family(faces[fid]) for fid in ids}) != 1:
            issue("mixed_group", "Separate different bodies, supports, directions, features and changed faces.", group=index)
        elif not _id(key) or key not in requirements or not _explained(group, *_RATIONALE):
            issue("rationale", "Explain purpose, position, shape, extent and loss on removal against a verified requirement.",
                  group=index)
        else:
            for fid in ids:
                assigned[fid] = {"face": fid, "group": index, "constraint": key,
                                 **{k: group[k] for k in _RATIONALE},
                                 **{k: requirements[key][k] for k in ("requirement", "evidence")}}
    for fid in faces:
        if coverage[fid] != 1:
            assigned.pop(fid, None)
            issue("duplicate_face" if coverage[fid] else "missing_face", "Explain this face exactly once.", face=fid)
    return assigned


def _review_findings(findings, assigned, requirements, strategy, dispositions, issue):
    if not isinstance(dispositions, dict):
        issue("dispositions", "Specify the disposition of each finding.")
        dispositions = {}
    for fid in dispositions.keys() - findings.keys():
        issue("obsolete_finding", "Reconcile a stale finding.", finding=fid)
    for fid, finding in findings.items():
        row = _object(dispositions.get(fid))
        key = row.get("requirement")
        affected = finding["faces"]
        if finding["code"] == "local_pad" and strategy != "independent":
            issue("local_pad", "Rework the source or justify a genuinely independent feature.", finding=fid)
        if (not _id(key) or key not in requirements or not _explained(row, "reason", "evidence")
                or _key(row.get("reason")) in _REPAIRS
                or (affected and not any(assigned.get(face, {}).get("constraint") == key for face in affected))):
            issue("finding", "Explain why the flagged geometry is necessary, with evidence tied to the affected faces.",
                  finding=fid)


def assess(evidence: dict, intent: dict) -> dict:
    """Evaluate a review against measured facts independent of the author's claims."""
    issues = []

    def issue(code, message, **context):
        issues.append({"code": code, "message": message, **context})

    evidence, intent = _object(evidence), _object(intent)
    faces, findings = {}, {}
    records = evidence.get("faces")
    if not isinstance(records, list) or not records:
        issue("inventory", "A complete final face inventory is required.")
    else:
        for face in records:
            if (not isinstance(face, dict) or not _id(face.get("id")) or face["id"] in faces
                    or not isinstance(face.get("feature"), str) or not _id(face.get("kind"))
                    or not isinstance(face.get("changed"), bool)):
                issue("inventory", "Face inventory contains an invalid or repeated record.")
                continue
            faces[face["id"]] = face
    records = evidence.get("findings")
    if not isinstance(records, list):
        issue("findings", "Measured findings are missing.")
    else:
        for row in records:
            if (not isinstance(row, dict) or not _id(row.get("id")) or row["id"] in findings
                    or not _id(row.get("code")) or not isinstance(row.get("faces"), list)
                    or not all(_id(k) and k in faces for k in row["faces"])):
                issue("findings", "Invalid finding or unknown measured face.")
                continue
            findings[row["id"]] = row
    _bindings(evidence, intent, issue)
    plan = _object(intent.get("plan"))
    _review_plan(plan, issue)
    requirements = _constraints(_object(intent.get("constraints")), issue)
    assigned = _assign(faces, intent.get("groups"), requirements, issue)
    _review_findings(findings, assigned, requirements, plan.get("strategy"), intent.get("dispositions"), issue)
    return {"ok": not issues, "issues": issues, "face_count": len(faces), "covered_count": len(assigned),
            "explanations": list(assigned.values())}
