"""Numerical self-contact checks for clamped spline curves and ruled strips."""
from __future__ import annotations

from dataclasses import dataclass
from math import comb

import numpy as np


@dataclass
class _Span:
    h: np.ndarray
    lo: float
    hi: float

    def __post_init__(self):
        self.p = self.h[..., :3] / self.h[..., 3:]
        self.lower = self.p.min(axis=(0, 1))
        self.upper = self.p.max(axis=(0, 1))

    def split(self):
        left, right = [], []
        layer = self.h
        while len(layer):
            left.append(layer[0])
            right.append(layer[-1])
            layer = (layer[1:] + layer[:-1]) * 0.5
        mid = (self.lo + self.hi) / 2
        return _Span(np.array(left), self.lo, mid), _Span(np.array(right[::-1]), mid, self.hi)

    def evaluate(self, params):
        u = params[0]
        row = np.array([1 - params[1], params[1]]) if len(params) == 2 else np.ones(1)
        d = len(self.h) - 1
        basis = np.array([comb(d-1, i) * u**i * (1-u)**(d-1-i) for i in range(d)])
        a, b = (np.tensordot(basis, layer, axes=1) for layer in (self.h[:-1], self.h[1:]))
        at = (1-u)*a + u*b
        point = row @ at
        derivatives = [d * (row @ (b-a))]
        if len(params) == 2:
            derivatives.append(at[1] - at[0])
        xyz = point[:3] / point[3]
        tangent = np.array([(v[:3] - xyz*v[3]) / point[3] for v in derivatives])
        return xyz, tangent


def _bezier_spans(h, knots, degree):
    """Insert internal knots up to degree multiplicity without sampling the spline."""
    breaks, mult = np.unique(knots, return_counts=True)
    for knot, count in zip(breaks[1:-1], mult[1:-1]):
        for repeated in range(count, degree):
            k = np.searchsorted(knots, knot, side="right") - 1
            first, last = k - degree + 1, k - repeated
            i = np.arange(first, last + 1)
            alpha = ((knot - knots[i]) / (knots[i + degree] - knots[i]))[:, None, None]
            h = np.concatenate((h[:first], (1-alpha)*h[i-1] + alpha*h[i], h[last:]))
            knots = np.insert(knots, k + 1, knot)
    for i, (lo, hi) in enumerate(zip(breaks, breaks[1:])):
        yield _Span(h[i*degree:(i+1)*degree+1], lo, hi)


def _has_monotone_projection(*spans):
    # Positive weights keep forward chords in the pole-difference cone.
    # On a strip this cone must also be transverse to every ruling.
    du = np.concatenate([np.diff(s.p, axis=0).reshape(-1, 3) for s in spans])
    directions = du
    if spans[0].p.shape[1] == 2:
        dv = np.concatenate([s.p[:, 1] - s.p[:, 0] for s in spans])
        directions = np.cross(du[:, None], dv).reshape(-1, 3)
    axis = directions.sum(axis=0)
    return bool((directions @ axis > 1e-13 * np.linalg.norm(axis)).all())


def _separated(a, b):
    if np.any(a.upper + 1e-13 < b.lower) or np.any(b.upper + 1e-13 < a.lower):
        return True
    x, y = a.p.reshape(-1, 3), b.p.reshape(-1, 3)
    axis = x.mean(axis=0) - y.mean(axis=0)
    if a.p.shape[1] == 2:
        v = (a.p[:, 1] - a.p[:, 0]).mean(axis=0)
        axis = np.cross(v, np.cross(axis, v))
    return (x @ axis).min() > (y @ axis).max() + 1e-13 * np.linalg.norm(axis)


def _witness(a, b, closed, along):
    dim = a.p.shape[1]
    uv = np.full(2*dim, 0.5)
    for _ in range(12):
        x, dx = a.evaluate(uv[:dim])
        y, dy = b.evaluate(uv[dim:])
        if np.linalg.norm(x-y) < 1e-11:
            u = a.lo + uv[0] * (a.hi-a.lo)
            v = b.lo + uv[dim] * (b.hi-b.lo)
            if abs(u-v) < 1e-7 or (closed and abs(u-v) > 1-1e-7):
                return None
            uv[0], uv[dim] = u, v
            pair = uv.reshape(2, dim)
            return {"normalized_parameters": (pair[:, ::-1] if along else pair).tolist()}
        step = np.linalg.lstsq(np.vstack((dx, -dy)).T, y-x, rcond=1e-12)[0]
        uv = np.clip(uv + step, 0, 1)
    return None


def check_spline(poles, weights, knots, degree, closed, along):
    """Return (True, witness), (False, {}) or (None, reason)."""
    scale = np.ptp(poles, axis=(0, 1)).max()
    if not scale:
        raise ValueError("Collapsed control net")
    p = (poles - poles[0, 0]) / scale
    knots = (knots - knots[0]) / (knots[-1] - knots[0])
    h = np.concatenate((p, np.ones_like(p[..., :1])), axis=-1) * weights[:, None, None]
    if closed and np.max(np.abs(p[0] - p[-1])) > 1e-9:
        raise ValueError("Closed spline has different endpoints")

    remaining = [(s, 0) for s in _bezier_spans(h, knots, degree)]
    spans = []
    incomplete = False
    while remaining:
        s, depth = remaining.pop()
        if _has_monotone_projection(s):
            spans.append(s)
        elif depth < 6 and len(spans) + len(remaining) < 256:
            remaining.extend((half, depth+1) for half in s.split())
        else:
            incomplete = True
            spans.append(s)
    spans.sort(key=lambda span: span.lo)
    pending = [(a, b, 0) for i, a in enumerate(spans) for b in spans[i+1:]
               if not _separated(a, b)]
    budget = 1024
    while pending:
        a, b, depth = pending.pop()
        budget -= 1
        if budget < 0:
            return None, {"reason": "Subdivision budget exhausted"}
        adjacent = a.hi == b.lo or (closed and a.lo == 0 and b.hi == 1)
        if adjacent and _has_monotone_projection(a, b):
            continue
        if not adjacent:
            witness = _witness(a, b, closed, along)
            if witness:
                return True, witness
        if depth == 10:
            incomplete = True
            continue
        children = ((sub, b) for sub in a.split()) if a.hi-a.lo >= b.hi-b.lo else (
            (a, sub) for sub in b.split())
        pending.extend((x, y, depth+1) for x, y in children if not _separated(x, y))
    if incomplete:
        return None, {"reason": "Could not separate all spline spans"}
    return False, {}
