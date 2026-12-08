# Copyright 2026 JIALE LIU
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Feedback channel: topology listings, screenshots, mass properties, measurement,
bounding boxes, and rebuild-error readback.

Without this an agent builds blind.  capture_screenshot returns the picture as
real image content, so the model can actually look at what it made.
"""

from __future__ import annotations

import base64
import io
import math
import time
from pathlib import Path
from typing import Any

from .sw_core import (
    active_document,
    apply_selection,
    apply_transform,
    as_list,
    byref_long,
    clear_selection,
    component_transform,
    document_type,
    double_array,
    empty_variant,
    enumerate_edges,
    enumerate_faces,
    enumerate_vertices,
    extension,
    flag_methods,
    invoke_no_arg,
    iter_features,
    logger,
    mm_point,
    nothing,
    OUTPUT_ROOT,
    rebuild,
    require_part,
    result,
    safe,
    SELECTION_SCHEMA,
    tool,
    to_deg,
    to_m,
    to_mm,
    value,
    whats_wrong,
)


# swStandardViews_e. Addressing views by number rather than by the "*Front"
# style name matters: on a localized SOLIDWORKS those names are translated, and
# ShowNamedView2 silently does nothing when it cannot resolve the name.
NAMED_VIEWS = {
    "front": 1, "back": 2, "left": 3, "right": 4, "top": 5,
    "bottom": 6, "isometric": 7, "trimetric": 8, "dimetric": 9,
}


def _orient(doc: Any, view: str) -> None:
    doc.ShowNamedView2("", NAMED_VIEWS[view])


def _strip_internal(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop the raw metre-space pick points; the mm ones are the public contract."""
    return [{k: v for k, v in entry.items() if not k.startswith("_")} for entry in entries]


# --------------------------------------------------------------------------
# Topology listings — the input side of every selection spec
# --------------------------------------------------------------------------


@tool(
    "list_faces",
    "Read-only: list the faces of the active part with surface type, area, a point on the face, and "
    "the index that selection.faces takes. Re-list after any geometry change, because indices move.",
    {
        "surface_type": {
            "type": "string",
            "enum": ["plane", "cylinder", "cone", "sphere", "torus", "bsurface"],
            "description": "Only return faces of this surface type.",
        },
        "min_area_mm2": {"type": "number", "description": "Only return faces at least this large."},
        "normal": {
            "type": "array",
            "items": {"type": "number"},
            "minItems": 3, "maxItems": 3,
            "description": "Only return planar faces whose normal points this way, e.g. [0,0,1] for up.",
        },
        "tolerance": {"type": "number", "default": 0.02, "description": "Direction tolerance for the normal filter."},
        "limit": {"type": "integer", "default": 60, "description": "Page size; filter first, page second."},
        "offset": {"type": "integer", "default": 0},
    },
)
def list_faces(args: dict[str, Any]) -> dict[str, Any]:
    _, doc = active_document()
    faces = enumerate_faces(doc)
    total = len(faces)

    wanted_type = args.get("surface_type")
    if wanted_type:
        faces = [f for f in faces if f.get("surface_type") == wanted_type]
    min_area = args.get("min_area_mm2")
    if min_area is not None:
        faces = [f for f in faces if f.get("area_mm2", 0.0) >= float(min_area)]
    direction = args.get("normal")
    if direction:
        tolerance = float(args.get("tolerance", 0.02))
        target = [float(c) for c in direction]
        magnitude = sum(c * c for c in target) ** 0.5 or 1.0
        target = [c / magnitude for c in target]
        faces = [
            f for f in faces
            if f.get("normal") and abs(sum(a * b for a, b in zip(f["normal"], target)) - 1.0) <= tolerance
        ]

    matched = len(faces)
    faces, note = _page(faces, args)
    return result(
        True,
        f"Read {len(faces)} of {matched} matching faces ({total} in model){note}.",
        faces=_strip_internal(faces),
        total_faces=total,
        matched=matched,
    )


def _page(entries: list[dict[str, Any]], args: dict[str, Any], default_limit: int = 60) -> tuple[list[dict[str, Any]], str]:
    """Page a listing so a 170-face import does not cost 25 KB per look."""
    offset = max(0, int(args.get("offset", 0) or 0))
    limit = max(1, int(args.get("limit", default_limit) or default_limit))
    page = entries[offset:offset + limit]
    if len(page) < len(entries):
        return page, f", showing {offset}..{offset + len(page) - 1}; use offset/limit or filters for the rest"
    return page, ""


@tool(
    "list_edges",
    "Read-only: list the edges of the active part with curve type, length, and the index that "
    "selection.edges takes. Re-list after any geometry change.",
    {
        "curve_type": {
            "type": "string",
            "enum": ["line", "circle", "ellipse", "bcurve"],
            "description": "Only return edges of this curve type.",
        },
        "min_length_mm": {"type": "number"},
        "max_length_mm": {"type": "number"},
        "limit": {"type": "integer", "default": 80, "description": "Page size; filter first, page second."},
        "offset": {"type": "integer", "default": 0},
    },
)
def list_edges(args: dict[str, Any]) -> dict[str, Any]:
    _, doc = active_document()
    edges = enumerate_edges(doc)
    total = len(edges)

    wanted = args.get("curve_type")
    if wanted:
        edges = [e for e in edges if e.get("curve_type") == wanted]
    if args.get("min_length_mm") is not None:
        edges = [e for e in edges if e.get("length_mm", 0.0) >= float(args["min_length_mm"])]
    if args.get("max_length_mm") is not None:
        edges = [e for e in edges if e.get("length_mm", 1e18) <= float(args["max_length_mm"])]

    matched = len(edges)
    edges, note = _page(edges, args, 80)
    return result(
        True,
        f"Read {len(edges)} of {matched} matching edges ({total} in model){note}.",
        edges=_strip_internal(edges),
        total_edges=total,
        matched=matched,
    )


@tool(
    "list_vertices",
    "Read-only: list the vertices of the active part with the index that selection.vertices takes.",
    {},
)
def list_vertices(args: dict[str, Any]) -> dict[str, Any]:
    _, doc = active_document()
    vertices = enumerate_vertices(doc)
    return result(True, f"Read {len(vertices)} vertices.", vertices=_strip_internal(vertices))


def _body_contexts(doc: Any, include_surfaces: bool) -> tuple[list, list, list[str]]:
    """Preserve the legacy solid traversal, but retain enumeration failures."""
    solids: list = []
    surfaces: list = []
    errors: list[str] = []
    kind = document_type(doc)
    if kind == 1:
        for body_type, target in ((0, solids), (1, surfaces)):
            if body_type == 1 and not include_surfaces:
                continue
            try:
                raw = doc.GetBodies2(body_type, False)
                if isinstance(raw, (list, tuple)) and any(body is None for body in raw):
                    errors.append(f"Null {'solid' if body_type == 0 else 'surface'} body in enumeration")
                target.extend((body, str(safe(body, "Name", "")), None, body_type) for body in as_list(raw))
            except Exception as exc:
                errors.append(f"Could not enumerate {'solid' if body_type == 0 else 'surface'} bodies: {exc}")
        return solids, surfaces, errors
    if kind != 2:
        return solids, surfaces, ["Body enumeration requires a part or assembly document"]

    try:
        components = doc.GetComponents(False)
        if isinstance(components, (list, tuple)) and any(item is None for item in components):
            errors.append("Null component in enumeration")
    except Exception as exc:
        return solids, surfaces, [f"Could not enumerate assembly components: {exc}"]

    for component in as_list(components):
        try:
            suppressed = value(component, "IsSuppressed")
            if suppressed is None:
                errors.append("Could not determine whether a component is suppressed")
            if bool(suppressed):
                continue
        except Exception:
            errors.append("Could not determine whether a component is suppressed")
        label = str(safe(component, "Name2", "") or "")
        matrix = component_transform(component)
        for body_type, target in ((0, solids), (1, surfaces)):
            if body_type == 1 and not include_surfaces:
                continue
            typed = True
            try:
                raw = flag_methods(component, "GetBodies3").GetBodies3(body_type, empty_variant())
                if isinstance(raw, (list, tuple)) and any(body is None for body in raw):
                    errors.append(f"Null body in component {label!r}")
                bodies = as_list(raw)
            except Exception as exc:
                errors.append(f"Could not enumerate component {label!r} bodies of type {body_type}: {exc}")
                bodies = []
            # The legacy solid traversal uses GetBody as a fallback even when
            # GetBodies3 returns an empty array. Its body type is not guaranteed.
            if body_type == 0 and not bodies:
                typed = False
                try:
                    bodies = as_list(value(component, "GetBody"))
                except Exception as exc:
                    errors.append(f"Could not read fallback body of component {label!r}: {exc}")
            for body in bodies:
                target.append((body, f"{label}/{safe(body, 'Name', '')}", matrix, body_type if typed else None))
    return solids, surfaces, errors


def _body_entry(context: tuple, index: int, surface: bool = False) -> dict[str, Any]:
    body, label, matrix, type_hint = context
    try:
        raw_type = value(body, "GetType")
        body_type = int(raw_type) if raw_type is not None else type_hint
    except Exception:
        body_type = type_hint
    type_names = {0: "solid", 1: "surface", 2: "wire", 3: "point", 4: "general", 5: "empty", 6: "mesh", 7: "graphics"}
    try:
        raw_visible = value(body, "Visible")
        visible = bool(raw_visible) if isinstance(raw_visible, (bool, int)) and raw_visible in (-1, 0, 1) else None
    except Exception:
        visible = None
    entry: dict[str, Any] = {
        "surface_index" if surface else "index": index,
        "name": label or f"body{index}",
        "body_type": type_names.get(body_type, "unknown"),
        "visible": visible,
    }
    box = safe(body, "GetBodyBox")
    if box is not None and len(box) >= 6:
        entry["min_mm"] = mm_point(apply_transform(box[0:3], matrix))
        entry["max_mm"] = mm_point(apply_transform(box[3:6], matrix))
    return entry


@tool(
    "list_bodies",
    "Read-only: list bodies in the active part or assembly. The bodies array preserves legacy "
    "solid-selection indices; body_type and body-level visible (true, false, or null if unknown) "
    "describe each body. Optional surface bodies are returned in a separate array and their "
    "surface_index is not a solid-selection index. Assembly component visibility is not included.",
    {"include_surfaces": {"type": "boolean", "default": False, "description": "Also return surface bodies separately."}},
)
def list_bodies(args: dict[str, Any]) -> dict[str, Any]:
    _, doc = active_document()
    include_surfaces = bool(args.get("include_surfaces", False))
    solid_contexts, surface_contexts, errors = _body_contexts(doc, include_surfaces)
    bodies = [_body_entry(context, index) for index, context in enumerate(solid_contexts)]
    data: dict[str, Any] = {"bodies": bodies, "complete": not errors}
    if include_surfaces:
        data["surface_bodies"] = [_body_entry(context, index, True) for index, context in enumerate(surface_contexts)]
    if errors:
        data["read_errors"] = errors
    return result(not errors, f"Read {len(bodies)} bodies in the legacy solid traversal" + (" (incomplete)." if errors else "."), **data)


_FEATURE_FACE_LIMIT = 1000
_FEATURE_RELATION_LIMIT = 100


def _feature_relation_names(feature: Any, member: str, count_member: str) -> tuple[list[str] | None, bool]:
    try:
        raw = value(feature, member)
    except Exception:
        return None, False
    if raw is None:
        try:
            return ([], True) if int(value(feature, count_member)) == 0 else (None, False)
        except Exception:
            return None, False
    items = list(raw) if isinstance(raw, (tuple, list)) else [raw]
    complete = len(items) <= _FEATURE_RELATION_LIMIT
    names: list[str] = []
    for related in items[:_FEATURE_RELATION_LIMIT]:
        try:
            name = value(related, "Name") if related is not None else None
            if not isinstance(name, str) or not name:
                complete = False
            else:
                names.append(name)
        except Exception:
            complete = False
    return names, complete


def _feature_faces(feature: Any) -> tuple[int | None, list[str] | None, bool, int]:
    try:
        native_count = int(value(feature, "GetFaceCount"))
        if native_count < 0:
            native_count = None
    except Exception:
        native_count = None
    try:
        raw = value(feature, "GetFaces")
    except Exception:
        return native_count, None, False, 0
    if raw is None:
        return native_count, [] if native_count == 0 else None, native_count == 0, 0
    faces = list(raw) if isinstance(raw, (tuple, list)) else [raw]
    count = len(faces) if native_count is None else native_count
    complete = len(faces) <= _FEATURE_FACE_LIMIT and len(faces) == count
    if len(faces) != count:
        count = None
    names: list[str] = []
    for face in faces[:_FEATURE_FACE_LIMIT]:
        try:
            body = value(face, "GetBody") if face is not None else None
            name = value(body, "Name") if body is not None else None
            if not isinstance(name, str) or not name:
                complete = False
            elif name not in names:
                names.append(name)
        except Exception:
            complete = False
    return count, names, complete, min(len(faces), _FEATURE_FACE_LIMIT)


@tool(
    "list_features",
    "Read-only: list the active document's model features in order. Supply feature_name for an "
    "exact name from that list to inspect its current owned-face count, distinct owning body names, "
    "and direct feature parents and children. Body names are examined for at most 1000 faces; "
    "completeness flags and null distinguish partial or unknown reads.",
    {"feature_name": {"type": "string", "description": "Exact feature name from the unfiltered list."}},
)
def list_features(args: dict[str, Any]) -> dict[str, Any]:
    _, doc = active_document()
    if "feature_name" not in args:
        return result(True, "Read feature tree.", features=iter_features(doc))
    name = args["feature_name"]
    if not isinstance(name, str) or not name:
        return result(False, "feature_name must be a nonempty exact name.")
    matches = []
    try:
        feature = value(doc, "FirstFeature")
        visited = 0
        while feature is not None:
            visited += 1
            if visited > 10000:
                return result(False, "Feature enumeration exceeded its limit; the exact name cannot be resolved safely.")
            current_name = value(feature, "Name")
            if not isinstance(current_name, str):
                return result(False, "A feature name could not be read; the exact name cannot be resolved safely.")
            if current_name == name:
                matches.append(feature)
                if len(matches) > 1:
                    return result(False, f"Feature name {name!r} is ambiguous in the active document.")
            feature = value(feature, "GetNextFeature")
    except Exception as exc:
        return result(False, f"Could not enumerate features to resolve {name!r}: {exc}")
    if not matches:
        return result(False, f"No feature named {name!r} was found in the model feature list.")
    feature = matches[0]
    face_count, body_names, bodies_complete, examined = _feature_faces(feature)
    parents, parents_complete = _feature_relation_names(feature, "GetParents", "IGetParentCount")
    children, children_complete = _feature_relation_names(feature, "GetChildren", "IGetChildCount")
    feature_type = safe(feature, "GetTypeName2")
    details = {
        "name": name, "type": str(feature_type) if feature_type is not None else None,
        "face_count": face_count, "body_names": body_names, "body_names_complete": bodies_complete,
        "faces_examined": examined, "parents": parents, "parents_complete": parents_complete,
        "children": children, "children_complete": children_complete,
    }
    complete = face_count is not None and bodies_complete and parents_complete and children_complete
    return result(True, "Read feature details." if complete else "Read feature details; some results are incomplete or unknown.", feature=details)


# --------------------------------------------------------------------------
# Measurement and properties
# --------------------------------------------------------------------------


@tool(
    "get_bounding_box",
    "Read-only: overall bounding box of the active part, in millimetres.",
    {},
)
def get_bounding_box(args: dict[str, Any]) -> dict[str, Any]:
    _, doc = active_document()
    box = None
    try:
        # NoConversion=True keeps GetPartBox in system units (metres); passing
        # False returns document units, which would be silently 1000x off here.
        box = doc.GetPartBox(True) if document_type(doc) == 1 else doc.GetBox(0)
    except Exception:
        pass
    if box is None or len(box) < 6:
        return result(False, "The active document has no geometry to bound.")
    low, high = mm_point(box[0:3]), mm_point(box[3:6])
    return result(
        True,
        "Read the bounding box.",
        min_mm=low,
        max_mm=high,
        size_mm=[round(high[i] - low[i], 6) for i in range(3)],
    )


@tool(
    "get_mass_properties",
    "Read-only: mass, volume, surface area, and centre of mass of the active part, in millimetre "
    "and gram units.",
    {},
)
def get_mass_properties(args: dict[str, Any]) -> dict[str, Any]:
    _, doc = active_document()
    status = byref_long(0)
    try:
        values = extension(doc).GetMassProperties2(2, status, False)
    except Exception as exc:
        return result(False, f"SOLIDWORKS could not compute mass properties: {exc}")
    if values is None or len(values) < 6:
        return result(False, "SOLIDWORKS returned no mass properties. Does the document contain a solid body?")

    volume_m3 = float(values[3])
    payload = {
        "center_of_mass_mm": mm_point(values[0:3]),
        "volume_mm3": round(volume_m3 * 1e9, 4),
        "surface_area_mm2": round(float(values[4]) * 1e6, 4),
        "mass_g": round(float(values[5]) * 1000.0, 6),
    }
    try:
        payload["density_g_per_cm3"] = round(float(values[5]) / volume_m3 / 1000.0, 6) if volume_m3 else None
    except Exception:
        pass
    if len(values) >= 15:
        payload["moments_of_inertia_kg_m2"] = [round(float(v), 12) for v in values[6:15]]
    return result(True, "Read mass properties.", **payload)


@tool(
    "measure",
    "Read-only: measure the selected entities. One face gives area and perimeter, one edge gives "
    "length, two entities give the distance and delta between them. Millimetres and degrees.",
    {"selection": SELECTION_SCHEMA},
    ["selection"],
)
def measure(args: dict[str, Any]) -> dict[str, Any]:
    _, doc = active_document()
    count = apply_selection(doc, args["selection"])
    if count == 0:
        return result(False, "The selection specification did not resolve to anything to measure.")

    # CreateMeasure takes no arguments, so pywin32 has already evaluated it on
    # attribute access; calling the result would invoke IMeasure's default
    # member and fail with "member not found".
    measurement = value(extension(doc), "CreateMeasure")
    if measurement is None:
        clear_selection(doc)
        return result(False, "SOLIDWORKS did not provide a measure object.")
    try:
        measurement.ArcOption = 0  # centre-to-centre for circular entities
    except Exception:
        pass
    # IMeasure::Calculate takes no arguments in this type library.
    if not bool(value(measurement, "Calculate")):
        clear_selection(doc)
        return result(False, "SOLIDWORKS could not measure that selection.", entities=count)

    area = lambda v: v * 1e6  # noqa: E731 - square metres to square millimetres
    readings: dict[str, Any] = {}
    for member, key, convert in (
        ("Length", "length_mm", to_mm),
        ("TotalLength", "total_length_mm", to_mm),
        ("ArcLength", "arc_length_mm", to_mm),
        ("ChordLength", "chord_length_mm", to_mm),
        ("Perimeter", "perimeter_mm", to_mm),
        ("Area", "area_mm2", area),
        ("TotalArea", "total_area_mm2", area),
        ("Distance", "distance_mm", to_mm),
        ("NormalDistance", "normal_distance_mm", to_mm),
        ("CenterDistance", "center_distance_mm", to_mm),
        ("DeltaX", "delta_x_mm", to_mm),
        ("DeltaY", "delta_y_mm", to_mm),
        ("DeltaZ", "delta_z_mm", to_mm),
        ("Angle", "angle_deg", to_deg),
        ("Diameter", "diameter_mm", to_mm),
        ("Radius", "radius_mm", to_mm),
    ):
        raw = safe(measurement, member)
        # SOLIDWORKS reports -1 for readings that do not apply to the selection.
        if raw is None:
            continue
        try:
            number = float(raw)
        except (TypeError, ValueError):
            continue
        if number < 0:
            continue
        readings[key] = round(convert(number), 6)

    clear_selection(doc)
    return result(True, f"Measured {count} entities.", entities=count, **readings)


@tool(
    "check_errors",
    "Read-only: rebuild the active document and report every feature that SOLIDWORKS flags. "
    "The COM API returns null far more often than it raises, so call this after a suspicious build.",
    {"rebuild_first": {"type": "boolean", "default": True}},
)
def check_errors(args: dict[str, Any]) -> dict[str, Any]:
    _, doc = active_document()
    rebuilt = rebuild(doc) if bool(args.get("rebuild_first", True)) else None
    problems = whats_wrong(doc)
    return result(
        not problems,
        "No feature errors or warnings." if not problems else f"{len(problems)} features are flagged.",
        problems=problems,
        rebuilt=rebuilt,
    )


# --------------------------------------------------------------------------
# Views and screenshots
# --------------------------------------------------------------------------


def _checked_camera(camera: Any) -> dict[str, Any]:
    if not isinstance(camera, dict) or set(camera) != {'rotation', 'scale', 'translation_mm'}:
        raise ValueError('camera requires rotation, scale and translation_mm.')
    rotation, scale, pan = camera['rotation'], camera['scale'], camera['translation_mm']
    if not isinstance(rotation, list) or len(rotation) != 9 or not isinstance(pan, list) or len(pan) != 3:
        raise ValueError('Expected 9 rotation coefficients and 3 translations in mm.')
    if not all(type(x) in (int, float) and math.isfinite(x) for x in (*rotation, scale, *pan)) or scale <= 0:
        raise ValueError('Camera values must be finite numbers and scale must be positive.')
    rows = rotation[:3], rotation[3:6], rotation[6:]
    for i, row in enumerate(rows):
        for j in range(i + 1):
            if abs(sum(a*b for a, b in zip(row, rows[j])) - int(i == j)) > 1e-8:
                raise ValueError('Camera rotation must be orthonormal.')
    a,b,c,d,e,f,g,h,i = rotation
    if a*(e*i-f*h) - b*(d*i-f*g) + c*(d*h-e*g) <= 0:
        raise ValueError('Camera rotation must be right-handed.')
    return camera


def _read_camera(view: Any) -> dict[str, Any]:
    if value(view, 'HasPerspective') != 0:
        raise ValueError('Only orthographic model views can be matched.')
    return _checked_camera({'rotation': list(value(value(view, 'Orientation3'), 'ArrayData')[:9]),
                            'scale': value(view, 'Scale2'),
                            'translation_mm': [to_mm(x) for x in value(value(view, 'Translation3'), 'ArrayData')]})


def _apply_camera(view: Any, doc: Any, mu: Any, camera: dict[str, Any]) -> dict[str, Any]:
    orientation = mu.CreateTransform(double_array(camera['rotation'] + [0, 0, 0, 1, 0, 0, 0]))
    pan = mu.CreateVector(double_array([to_m(x) for x in camera['translation_mm']]))
    if orientation is None or pan is None:
        raise RuntimeError('SOLIDWORKS could not create the camera transform or translation.')
    view.Orientation3 = orientation
    view.Scale2 = camera['scale']
    view.Translation3 = pan
    invoke_no_arg(doc, 'GraphicsRedraw2')
    actual = _read_camera(view)
    if (not math.isclose(actual['scale'], camera['scale'], rel_tol=1e-9)
            or any(abs(a-b) > tol for key, tol in [('rotation', 1e-7), ('translation_mm', 1e-6)]
                   for a, b in zip(actual[key], camera[key]))):
        raise RuntimeError('SOLIDWORKS camera readback differs from the requested camera.')
    return actual


_CAMERA_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['rotation','scale','translation_mm'],
                  'properties': {'rotation': {'type': 'array', 'minItems': 9, 'maxItems': 9, 'items': {'type':'number'}},
                                 'scale': {'type': 'number', 'exclusiveMinimum': 0},
                                 'translation_mm': {'type': 'array', 'minItems': 3, 'maxItems': 3, 'items': {'type':'number'}}}}


@tool(
    "set_view",
    "Orient to a named view, or use view='current' alone to read a reusable orthographic part/assembly camera. "
    "Pass its camera object alone on another model to apply and verify the same orientation, scale and pan. "
    "Capture both with capture_screenshot(view='current', zoom_to_fit=false) at the same viewport and output size.",
    {
        "view": {"type": "string", "enum": sorted(NAMED_VIEWS) + ['current']},
        "camera": _CAMERA_SCHEMA,
        "zoom_to_fit": {"type": "boolean", "default": True},
        "shaded_with_edges": {"type": "boolean", "default": True},
    },
)
def set_view(args: dict[str, Any]) -> dict[str, Any]:
    app, doc = active_document()
    if args.get('view') == 'current' or 'camera' in args:
        if set(args) not in ({'view'}, {'camera'}):
            return result(False, "Supply view='current' alone, or camera alone, without fit or shading options.")
        if document_type(doc) not in (1, 2):
            return result(False, 'Camera matching requires an active part or assembly.')
        try:
            view = value(doc, 'ActiveView')
            before = _read_camera(view)
            if 'camera' not in args:
                return result(True, 'Read the orthographic camera.', camera=before)
            wanted = _checked_camera(args['camera'])
            mu = flag_methods(value(flag_methods(app, 'GetMathUtility'), 'GetMathUtility'), 'CreateTransform', 'CreateVector')
        except Exception as exc:
            return result(False, f'Camera not changed: {exc}')
        try:
            actual = _apply_camera(view, doc, mu, wanted)
        except Exception as exc:
            try:
                _apply_camera(view, doc, mu, before)
            except Exception as restore_error:
                return result(False, f'Camera apply failed: {exc}. Restoration could not be verified: {restore_error}')
            return result(False, f'Camera apply failed: {exc}. Restored the previous camera.')
        return result(True, 'Applied and verified the orthographic camera.', camera=actual)
    view = str(args.get("view", "isometric"))
    _orient(doc, view)
    if bool(args.get("shaded_with_edges", True)):
        try:
            # swViewDisplayMode_e: 4 = shaded with edges
            doc.ViewDisplayShadedwithedges()
        except Exception:
            pass
    if bool(args.get("zoom_to_fit", True)):
        try:
            invoke_no_arg(doc, "ViewZoomtofit2")
        except Exception:
            pass
    return result(True, f"Set the {view} view.", view=view)


def _capture_png(doc: Any, width: int) -> bytes:
    directory = OUTPUT_ROOT / "screenshots"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"capture_{time.strftime('%Y%m%d_%H%M%S')}_{int(time.time() * 1000) % 1000}.png"

    errors, warnings = byref_long(0), byref_long(0)
    saved = False
    try:
        saved = bool(extension(doc).SaveAs(str(path), 0, 0, nothing(), errors, warnings))
    except Exception:
        logger.exception("Extension.SaveAs refused the screenshot path")
    if not saved:
        try:
            saved = bool(doc.SaveAs(str(path)))
        except Exception:
            logger.exception("ModelDoc2.SaveAs refused the screenshot path")
    if not saved or not path.is_file():
        raise RuntimeError("SOLIDWORKS did not write a PNG of the current view.")

    data = path.read_bytes()
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            image = image.convert("RGB")
            if image.width > width:
                height = round(image.height * width / image.width)
                image = image.resize((width, height), Image.LANCZOS)
            buffer = io.BytesIO()
            image.save(buffer, format="PNG", optimize=True)
            data = buffer.getvalue()
    except Exception:
        logger.info("Returning the raw SOLIDWORKS PNG without resizing.")
    finally:
        try:
            path.unlink()
        except OSError:
            pass
    return data


@tool(
    "capture_screenshot",
    "Take a picture of the current SOLIDWORKS view and return it as an image, so you can actually "
    "see the model you just built. Optionally reorients the view first.",
    {
        "view": {
            "type": "string",
            "enum": sorted(NAMED_VIEWS) + ["current"],
            "default": "isometric",
            "description": "Orient the view before capturing; 'current' leaves it alone.",
        },
        "zoom_to_fit": {"type": "boolean", "default": True},
        "width_px": {
            "type": "integer", "default": 800, "minimum": 200, "maximum": 2000,
            "description": "Image width; tokens scale with pixels, so stay small unless detail matters.",
        },
    },
)
def capture_screenshot(args: dict[str, Any]) -> dict[str, Any]:
    _, doc = active_document()
    view = str(args.get("view", "isometric"))
    clear_selection(doc)
    if view != "current":
        _orient(doc, view)
    if bool(args.get("zoom_to_fit", True)):
        try:
            invoke_no_arg(doc, "ViewZoomtofit2")
        except Exception:
            pass
    # The PNG comes from the graphics buffer, so let SOLIDWORKS finish drawing
    # the new orientation before asking for it.
    try:
        invoke_no_arg(doc, "GraphicsRedraw2")
    except Exception:
        pass
    time.sleep(0.35)

    data = _capture_png(doc, int(args.get("width_px", 800)))
    payload = result(True, f"Captured the {view} view.", view=view, bytes=len(data))
    payload["_image_png_base64"] = base64.b64encode(data).decode("ascii")
    return payload
