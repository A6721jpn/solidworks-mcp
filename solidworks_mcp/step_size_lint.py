"""Read-only ISO 10303-21 B-spline support size lint (no CAD kernel required)."""
from __future__ import annotations

import argparse
from collections import defaultdict
from decimal import Decimal, InvalidOperation
import json
from math import isfinite
from pathlib import Path
import re
import sys


_STRING = rb"'(?:[^']|'')*'"
_SPECIAL = re.compile(rb"'|/\*|;")
_QUOTED = re.compile(_STRING)
_DEF = re.compile(rb"#(\d+)\s*=\s*(.+)", re.S)
_TYPE = re.compile(rb"[A-Z_][A-Z_0-9]*", re.I)
_NUMBER = rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?"
_TOKEN = re.compile(_STRING + rb"|#\d+|\.[A-Za-z0-9_]+\.|" + _NUMBER +
                    rb"|[A-Za-z_][A-Za-z_0-9]*|[(),$*]|\s+|.", re.S)
_SPLINES = {b"B_SPLINE_SURFACE", b"B_SPLINE_SURFACE_WITH_KNOTS",
            b"RATIONAL_B_SPLINE_SURFACE", b"BEZIER_SURFACE",
            b"QUASI_UNIFORM_SURFACE", b"UNIFORM_SURFACE"}
_FACES = {b"ADVANCED_FACE", b"FACE_SURFACE"}
_BASIS = {b"RECTANGULAR_TRIMMED_SURFACE", b"CURVE_BOUNDED_SURFACE", b"OFFSET_SURFACE"}
_TARGET = re.compile(rb"\b(?:" + b"|".join(_SPLINES | _FACES | _BASIS) + rb")\s*\(", re.I)


def _records(data):
    """Split at unquoted semicolons, removing comments only outside strings."""
    start = pos = 0
    parts = []
    while match := _SPECIAL.search(data, pos):
        pos = match.end()
        if match[0] == b"'":
            quoted = _QUOTED.match(data, match.start())
            if quoted is None:
                raise ValueError("unterminated STEP string")
            pos = quoted.end()
        elif match[0] == b"/*":
            end = data.find(b"*/", pos)
            if end < 0:
                raise ValueError("unterminated STEP comment")
            parts.append(data[start:match.start()])
            start = pos = end + 2
        else:
            parts.append(data[start:match.start()])
            yield b" ".join(parts).strip()
            parts.clear()
            start = pos
    if parts or data[start:].strip():
        if b" ".join([*parts, data[start:]]).strip():
            raise ValueError("truncated STEP record")


def _components(body):
    """Parse a simple entity or the components of a complex entity."""
    tokens = iter(m[0] for m in _TOKEN.finditer(body) if not m[0].isspace())

    # The opening parenthesis was consumed by the caller.
    def items():
        values = []
        token = next(tokens, None)
        if token == b")":
            return ()
        while True:
            if token is None or token in (b",", b")"):
                raise ValueError("missing STEP parameter")
            values.append(items() if token == b"(" else token)
            separator = next(tokens, None)
            if separator == b")":
                return tuple(values)
            if separator != b",":
                raise ValueError("invalid STEP parameter separator")
            token = next(tokens, None)

    name = next(tokens, None)
    complex_entity = name == b"("
    if complex_entity:
        name = next(tokens, None)
    components = {}
    while name and _TYPE.fullmatch(name):
        name = name.upper()
        if name in components:
            raise ValueError("repeated STEP entity component")
        if next(tokens, None) != b"(":
            raise ValueError("expected STEP parameter list")
        components[name] = items()
        name = next(tokens, None)
        if not complex_entity:
            break
    if not components or (complex_entity and name != b")") or next(tokens, None) is not None:
        raise ValueError("malformed STEP entity")
    if not complex_entity and name is not None:
        raise ValueError("trailing STEP parameters")
    return components, complex_entity


def _ref(value):
    if not isinstance(value, bytes) or not re.fullmatch(rb"#\d+", value):
        raise ValueError("expected STEP entity reference")
    return int(value[1:])


def _number(token):
    if not isinstance(token, bytes) or not re.fullmatch(_NUMBER, token):
        raise ValueError("expected STEP numeric parameter")
    return Decimal(token.decode("ascii"))


def _surface(parts, complex_entity, point_id):
    if complex_entity:
        base = parts[b"B_SPLINE_SURFACE"]
        extra = {name: parts[name] for name in parts.keys() & (_SPLINES - {b"B_SPLINE_SURFACE"})}
    else:
        name, args = next(iter(parts.items()))
        base = args[1:8]  # representation_item.name is not geometric
        extra = {name: args[8:]} if name != b"B_SPLINE_SURFACE" else {}
    if len(base) != 7:
        raise ValueError("expected seven B_SPLINE_SURFACE attributes")
    u, v, grid, *flags = base
    if not isinstance(grid, tuple) or not grid or not isinstance(grid[0], tuple) or not grid[0]:
        raise ValueError("empty or invalid control net")
    rows, cols = len(grid), len(grid[0])
    if any(not isinstance(row, tuple) or len(row) != cols for row in grid):
        raise ValueError("non-rectangular control net")
    if not all(isinstance(x, bytes) and x.isdigit() for x in (u, v)):
        raise ValueError("invalid spline degrees")
    if not (0 < int(u) < rows and 0 < int(v) < cols):
        raise ValueError("spline degrees incompatible with control net")
    if any(not isinstance(f, bytes) or not re.fullmatch(rb"\.[A-Z0-9_]+\.", f, re.I) for f in flags):
        raise ValueError("invalid spline flags")
    net = tuple(point_id(_ref(p)) for row in grid for p in row)
    subtype = []
    for kind, values in sorted(extra.items()):
        if kind == b"B_SPLINE_SURFACE_WITH_KNOTS":
            if len(values) != 5 or not all(isinstance(seq, tuple) and seq for seq in values[:4]):
                raise ValueError("invalid spline knot lists")
            values = tuple(tuple(_number(n) for n in seq) for seq in values[:4]) + (values[4].upper(),)
            if len(values[0]) != len(values[2]) or len(values[1]) != len(values[3]):
                raise ValueError("mismatched spline knots and multiplicities")
        elif kind == b"RATIONAL_B_SPLINE_SURFACE":
            if len(values) != 1 or not isinstance(values[0], tuple) or len(values[0]) != rows or any(
                not isinstance(row, tuple) or len(row) != cols for row in values[0]
            ):
                raise ValueError("weight grid does not match control net")
            values = tuple(_number(w) for row in values[0] for w in row)
        elif values:
            raise ValueError("unexpected spline subtype parameters")
        subtype.append((kind, values))
    return (rows, cols, int(u), int(v), tuple(f.upper() for f in flags), net, tuple(subtype))


def lint_step(path, max_surface_poles=10000, min_duplicate_poles=1000):
    """Inspect saved STEP support definitions; IDs refer to the input file."""
    if max_surface_poles < 1 or min_duplicate_poles < 1:
        raise ValueError("pole thresholds must be positive")
    path = Path(path)
    data = path.read_bytes()
    file_bytes = len(data)
    records = _records(data.removeprefix(b"\xef\xbb\xbf"))
    if next(records, None) != b"ISO-10303-21" or next(records, b"").upper() != b"HEADER":
        raise ValueError("expected ISO-10303-21 and HEADER")
    seen, points, surfaces, face_support, bases = set(), {}, {}, {}, {}
    state = "header"
    for record in records:
        if state == "header":
            if record.upper() == b"ENDSEC":
                state = "before data"
        elif state in ("before data", "after data"):
            if re.fullmatch(rb"DATA(?:\s*\(.*\))?", record, re.I | re.S):
                state = "data"
            elif state == "after data" and record.upper() == b"END-ISO-10303-21":
                state = "done"
            else:
                raise ValueError("expected a supported DATA section or end of file")
        elif state == "done":
            raise ValueError("unexpected records after END-ISO-10303-21")
        elif record.upper() == b"ENDSEC":
            state = "after data"
        else:
            entity = _DEF.fullmatch(record)
            if not entity:
                raise ValueError("expected numbered DATA entity")
            eid, body = int(entity[1]), entity[2]
            if eid in seen:
                raise ValueError(f"duplicate entity #{eid}")
            seen.add(eid)
            simple_type = _TYPE.match(body)
            kind = simple_type[0].upper() if simple_type else None
            if (not kind and not body.startswith(b"(")) or not body.endswith(b")"):
                raise ValueError(f"malformed entity #{eid}")
            if kind == b"CARTESIAN_POINT":
                points[eid] = body
            elif kind in _SPLINES or kind in _FACES or kind in _BASIS or (not kind and _TARGET.search(body)):
                try:
                    parts, complex_entity = _components(body)
                    if parts.keys() & _SPLINES:
                        surfaces[eid] = parts, complex_entity
                    if parts.keys() & _FACES:
                        if complex_entity:
                            face_support[eid] = _ref(parts[b"FACE_SURFACE"][0])
                        else:
                            face_support[eid] = _ref(parts[kind][2])
                    for basis_kind in parts.keys() & _BASIS:
                        bases[eid] = _ref(parts[basis_kind][0 if complex_entity else 1])
                except (ValueError, KeyError, IndexError) as error:
                    raise ValueError(f"cannot read entity #{eid}: {error}") from error
    if state != "done" or not seen:
        raise ValueError("incomplete or empty STEP exchange file")
    del data
    face_ids = defaultdict(list)
    for face, surface in face_support.items():
        visited = set()
        while surface in bases:
            if surface in visited:
                raise ValueError(f"cyclic support references for face #{face}")
            visited.add(surface)
            surface = bases[surface]
        if surface not in seen:
            raise ValueError(f"unresolved support #{surface} for face #{face}")
        face_ids[surface].append(face)

    point_ids, coordinates = {}, {}

    def point_id(ref):
        if ref not in point_ids:
            parts, _ = _components(points[ref])
            coords = parts[b"CARTESIAN_POINT"][1]
            if not isinstance(coords, tuple) or len(coords) not in (2, 3):
                raise ValueError(f"invalid Cartesian point #{ref}")
            xyz = tuple(_number(p) for p in coords)
            point_ids[ref] = coordinates.setdefault(xyz, len(coordinates))
        return point_ids[ref]

    groups = defaultdict(list)
    for eid, (parts, complex_entity) in surfaces.items():
        try:
            key = _surface(parts, complex_entity, point_id)
        except (ValueError, KeyError, IndexError, AttributeError, InvalidOperation) as error:
            raise ValueError(f"cannot read spline #{eid}: {error}") from error
        groups[key].append(eid)

    findings = []

    def finding(code, ids, poles):
        faces = sorted(face for eid in ids for face in face_ids[eid])
        findings.append(dict(code=code, surface_ids=sorted(ids), face_ids=faces,
                             face_count=len(faces), poles_per_surface=poles,
                             redundant_poles=poles * (len(ids) - 1)))

    for key, ids in groups.items():
        poles = key[0] * key[1]
        if poles > max_surface_poles:
            for eid in ids:
                finding("oversized_surface", [eid], poles)
        if (len(ids) - 1) * poles >= min_duplicate_poles:
            finding("duplicate_surfaces", ids, poles)
    return dict(file=str(path), file_bytes=file_bytes, face_count=len(face_support),
                spline_surface_count=len(surfaces), findings=findings)


def read_shape(path):
    """Transfer the saved geometry in millimetres."""
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader

    reader = STEPControl_Reader()
    if reader.ReadFile(str(path)) != IFSelect_RetDone:
        raise ValueError(f"Could not read STEP file: {path}")
    reader.SetSystemLengthUnit(1.0)
    if not reader.TransferRoots():
        raise ValueError("STEP has no transferable geometry.")
    return reader.OneShape()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--max-surface-poles", type=int, default=10000,
                        help="flag a support with more than this many control points (default: 10000)")
    parser.add_argument("--min-duplicate-poles", type=int, default=1000,
                        help="flag an identical-support group with at least this many control points "
                             "across its redundant copies (default: 1000)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--simple-faces", action="store_true",
                        help="also flag adjacent face splits that can be simplified (requires OCP)")
    parser.add_argument("--radius-fit-mm", type=float, metavar="MM",
                        help="candidate screening tolerance for --simple-faces (default: 0.01 mm)")
    options = parser.parse_args(argv)
    try:
        if options.radius_fit_mm is not None and (not options.simple_faces or
                not isfinite(options.radius_fit_mm) or options.radius_fit_mm <= 0):
            raise ValueError("--radius-fit-mm requires --simple-faces and a positive finite tolerance")
        report = lint_step(options.file, options.max_surface_poles, options.min_duplicate_poles)
        if options.simple_faces:
            if __package__:
                from .step_radius_runs import lint_radius_runs
                from .step_simple_faces import lint_simple_faces
            else:
                from step_radius_runs import lint_radius_runs
                from step_simple_faces import lint_simple_faces
            shape = read_shape(options.file)
            tolerance = options.radius_fit_mm or 0.01
            report["radius_fit_tolerance_mm"] = tolerance
            report["findings"].extend(lint_simple_faces(shape))
            report["findings"].extend(lint_radius_runs(shape, tolerance))
    except (OSError, ValueError, RecursionError, ImportError, RuntimeError) as error:
        if options.json:
            print(json.dumps(dict(file=str(options.file), error=str(error))))
        else:
            print(f"STEP lint error: {error}", file=sys.stderr)
        return 2
    if options.json:
        print(json.dumps(report))
    else:
        print(f"{report['file']}: {report['file_bytes']:,} bytes, "
              f"{report['face_count']} faces, {report['spline_surface_count']} spline supports")
        for item in report["findings"]:
            if "detail" in item:
                print(f"{item['code']}: OCCT faces {item['face_ids']}, {json.dumps(item['detail'])}")
            else:
                print(f"{item['code']}: supports {item['surface_ids']}, {item['poles_per_surface']} poles each, "
                      f"{item['redundant_poles']} redundant poles, {item['face_count']} faces {item['face_ids']}")
        if not report["findings"]:
            print("No findings." if options.simple_faces
                  else "No pole-budget or duplicate-support findings.")
    return int(bool(report["findings"]))


if __name__ == "__main__":
    raise SystemExit(main())
