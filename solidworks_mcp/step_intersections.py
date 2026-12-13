"""Read-only comparison of STEP spline self_intersect attributes and geometry."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import re

import numpy as np

from .spline_geometry import check_spline


_STRING_OR_COMMENT = re.compile(rb"'(?:[^']|'')*'|/\*.*?\*/", re.S)
_COMPONENT = re.compile(rb"([A-Z][A-Z0-9_]*)\s*\(")
_TOKEN = re.compile(rb"[^(),\s]+|[(),]")
_SPLINE = re.compile(rb"\b(?:B_SPLINE|BEZIER|QUASI_UNIFORM|UNIFORM)_(CURVE|SURFACE)(?:_WITH_KNOTS)?\s*\(")
_LOGICAL = {b".T.": True, b".F.": False, b".U.": None}


def _parameters(data: bytes, start: int):
    stack = [[]]
    for token in _TOKEN.finditer(data, start):
        item = token[0]
        if item == b"(":
            stack.append([])
        elif item == b")":
            group = stack.pop()
            if not stack:
                return group
            stack[-1].append(group)
        elif item != b",":
            stack[-1].append(item)
    raise ValueError("Unterminated STEP parameter list")


def _entities(path: Path):
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("STEP exceeds the 64 MiB inspection limit")
    data = _STRING_OR_COMMENT.sub(lambda m: b" " if m[0].startswith(b"/") else b"''",
                                  path.read_bytes()).upper()
    if not data.strip().endswith(b"END-ISO-10303-21;") or not re.search(rb";\s*DATA\s*;", data):
        raise ValueError("Missing STEP data section or end marker")
    points, splines = {}, {}
    for line in data.split(b";"):
        key, sep, body = line.partition(b"=")
        if not sep:
            continue
        key, body = key.strip(), body.strip()
        if body.startswith(b"CARTESIAN_POINT"):
            if key in points:
                raise ValueError("Duplicate STEP point identifier")
            points[key] = body
        elif match := _SPLINE.search(body):
            if key in splines or not re.fullmatch(rb"#\d+", key):
                raise ValueError("Invalid STEP spline identifier")
            splines[key] = match[1], body
    return points, splines


def _definition(kind, body):
    parts = {m[1]: _parameters(body, m.end()) for m in _COMPONENT.finditer(body)}
    base = b"B_SPLINE_" + kind
    name = base + b"_WITH_KNOTS"
    n = 2 if kind == b"SURFACE" else 1
    if base in parts and body.startswith(b"("):
        attrs = parts[base]
        knots = parts.get(name)
        rational = parts.get(b"RATIONAL_" + base)
        weights = rational[0] if rational else None
    else:
        values = next(iter(parts.values()))[1:]
        attrs = values[:2 * n + 3]
        knots = values[len(attrs):] if name in parts else None
        weights = None
    if b"BEZIER_" + kind in parts:
        knots = [[int(d) + 1] * 2 for d in attrs[:n]] + [[0, 1]] * n
    return n, attrs, knots, weights


def _axis(degree, size, mult, knots):
    multiplicity = np.asarray(mult, dtype=int)
    values = np.asarray(knots, dtype=float)
    if not (1 <= degree <= 8 and degree < size <= 256 and
            values.ndim == 1 and len(values) >= 2 and values.shape == multiplicity.shape and
            np.isfinite(values).all() and (np.diff(values) > 0).all() and
            multiplicity[0] == multiplicity[-1] == degree + 1 and
            (multiplicity > 0).all() and (multiplicity[1:-1] <= degree).all() and
            multiplicity.sum() == size + degree + 1):
        raise ValueError("Unsupported degree, discontinuity or knot vector")
    return np.repeat(values, multiplicity)


def _geometry(points, n, attrs, knots, weights):
    if not knots:
        raise ValueError("No explicit knot vector")
    degree = list(map(int, attrs[:n]))
    refs = attrs[n] if n == 2 else [[key] for key in attrs[n]]
    if len(refs) > 256 or any(len(row) > 256 for row in refs):
        raise ValueError("Control net exceeds inspection limit")
    poles = np.array([[_parameters(points[key], points[key].index(b"(") + 1)[1]
                       for key in row] for row in refs], dtype=float)
    if poles.ndim != 3 or poles.shape[2] not in (2, 3) or not np.isfinite(poles).all():
        raise ValueError("Invalid control point coordinates")
    if poles.shape[2] == 2:
        poles = np.pad(poles, ((0, 0), (0, 0), (0, 1)))
    w = np.ones(poles.shape[:2]) if weights is None else np.asarray(weights, dtype=float)
    if n == 1 and weights is not None:
        w = w[:, None]
    if w.shape != poles.shape[:2] or not np.isfinite(w).all() or not (w > 0).all():
        raise ValueError("Invalid spline weights")
    axes = [_axis(d, poles.shape[i], knots[i], knots[n+i]) for i, d in enumerate(degree)]
    along = 0
    if n == 2:
        if poles.shape[1] != 2:
            if poles.shape[0] != 2:
                raise ValueError("Surface is not a linear sweep")
            poles, w, along = poles.swapaxes(0, 1), w.T, 1
        if not np.array_equal(w[:, 0], w[:, 1]):
            raise ValueError("Sweep weights vary across the ruling")
    closed = _LOGICAL[attrs[n + 2 + along]]
    return check_spline(poles, w[:, 0], axes[along], degree[along], closed, along)


def inspect_step(path: Path) -> dict:
    points, splines = _entities(path)
    counts = Counter()
    findings = []
    conflicts = {"flag_only": [], "geometry_only": []}
    for key, (kind, body) in splines.items():
        declared = None
        detail = {}
        try:
            n, attrs, knots, weights = _definition(kind, body)
            declared = _LOGICAL[attrs[-1]]
            with np.errstate(all="raise"):
                observed, detail = _geometry(points, n, attrs, knots, weights)
        except (ValueError, IndexError, KeyError, TypeError, StopIteration,
                ArithmeticError, np.linalg.LinAlgError) as exc:
            observed = None
            detail = {"reason": str(exc)[:120] or "Incomplete spline definition"}
        mismatch = declared is not None and observed is not None and declared != observed
        counts[kind.decode().lower()] += 1
        counts["flagged"] += declared is True
        counts["unknown_flags"] += declared is None
        counts["intersections"] += observed is True
        counts["unresolved"] += observed is None
        counts["disagreements"] += mismatch
        if mismatch:
            ids = conflicts["flag_only" if declared else "geometry_only"]
            if len(ids) < 64:
                ids.append(key.decode())
        if observed is not False or mismatch:
            findings.append(dict(entity=key.decode(), kind=kind.decode().lower(),
                                 declared=declared, observed=observed, **detail))
    findings.sort(key=lambda f: (f["observed"] is not True, f["observed"] is None,
                                 f["declared"] is not False))
    status = "not_applicable" if not splines else "clear"
    if counts["intersections"] or counts["disagreements"]:
        status = "review"
    elif counts["unresolved"]:
        status = "inconclusive"
    return dict(status=status, scope="individual_splines", curves=counts["curve"],
                surfaces=counts["surface"], checked=len(splines) - counts["unresolved"],
                unresolved=counts["unresolved"], flagged=counts["flagged"],
                unknown_flags=counts["unknown_flags"], intersections=counts["intersections"],
                disagreements=counts["disagreements"], disagreement_ids=conflicts,
                findings=findings[:12], omitted=max(0, len(findings) - 12))
