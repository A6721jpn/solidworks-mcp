"""The part that passed review must still be the part being delivered."""
from __future__ import annotations

from pathlib import Path
import re
import sys
import time

from document_hygiene import _event_tools, document_key, result_payload


PART_EDITS = frozenset("""
boss_extrude cut_extrude revolve fillet chamfer shell draft rib simple_hole sweep loft
linear_pattern circular_pattern mirror_feature delete_feature set_feature_suppression
offset_surface thicken_surface create_curve_deform insert_step_reference insert_part_body
create_sketched_bend create_flat_sheet_body set_configuration_features
""".split())
SHARED_EDITS = frozenset("""
set_dimension set_dimensions set_equation delete_sketch_relations add_dimension add_relation
sketch_fillet sketch_chamfer sketch_trim sketch_offset sketch_mirror convert_entities
set_construction_geometry
""".split())
NATIVE_EDIT = re.compile(
    r'\b(?:Feature(?:Cut|Extrusion|Revolve|Boss|Fillet|Chamfer|Draft|Loft|Sweep|Thicken)\w*|'
    r'Insert(?:DeleteFace|MoveFace|FeatureReplaceFace|OffsetSurface|CombineFeature|Cut|Boss|'
    r'Protrusion|Fillet|Draft|Loft|Sweep|Thicken)\w*|DeleteSelection2?|EditDelete|'
    r'ModifyDefinition|SetSystemValue\d*|SetCoords)\s*\(|\.\s*SystemValue\s*=(?!=)', re.I)


def edit(state, identity, part='', configuration=None):
    if part and (not isinstance(part, str) or not Path(part).is_absolute() or not part.lower().endswith('.sldprt')):
        raise ValueError('Part edits require the saved SLDPRT path.')
    review = state.setdefault('part_design', {'events': [], 'targets': {}})
    if identity in review['events']:
        return False
    review['events'].append(identity)
    key = document_key(part) if part else '*'
    review['targets'][key] = {'changed_ns': time.time_ns(), 'configuration': configuration}
    state.setdefault('selected_work', {}).pop('deferral', None)
    return True


def observe(a, root, state, event, identity, operation):
    if state.get('version') != 2 or (state.get('preflight') or {}).get('validation_of'):
        return False
    inputs = a.text_input(event)
    tools, code = _event_tools(event, inputs, operation)
    if not tools and not operation and not (
            'SldWorks.Application' in code and 'apply_patch' not in code and 'coverage_audit.py' not in code):
        return False
    only = tools[0] if len(tools) == 1 else None
    response = result_payload(event.get('tool_response')) if only else None
    data = (response or {}).get('data')
    data = data if isinstance(data, dict) else {}
    targets = state.get('part_design', {}).get('targets', {})
    if event.get('tool_name') == 'mcp__solidworks__review_part_design' and targets and response:
        try:
            if not response['ok']:
                raise ValueError('Review failed.')
            if inputs.get('review_id') and inputs['review_id'] != data.get('review_id'):
                raise ValueError('Review result does not match the requested ID.')
            bind(a, root, state, data.get('review_id'), inputs.get('part'))
        except ValueError as exc:
            state['part_design']['last_failure'] = str(exc)
        return True
    if response and not response['ok'] and not (data.get('partial') or data.get('may_have_changes')):
        return False

    doc = data.get('document', {})
    doc = doc if isinstance(doc, dict) else {}
    if only in {'get_active_document_info', 'list_open_documents', 'open_document', 'close_document',
                'create_new_document', 'create_drawing', 'save_document', 'save_active_document'}:
        if only == 'list_open_documents':
            docs = data.get('documents')
            doc = next((d for d in docs if isinstance(d, dict) and d.get('active')), {}) if isinstance(docs, list) else {}
        state['design_document'] = {} if only == 'close_document' else {
            'path': doc.get('path'), 'type': doc.get('document_type')}
        part = doc.get('path')
        if (only in {'save_document', 'save_active_document'} and targets
                and isinstance(part, str) and part.lower().endswith('.sldprt')):
            previous = document_key(data.get('previous_document_key') or '')
            old = previous if previous in targets else '*'
            if old in targets and old != document_key(part):
                targets[document_key(part)] = targets.pop(old)
        return True
    active = state.get('design_document', {})
    scope = data.get('diff_scope', {})
    scope = scope if isinstance(scope, dict) else {}
    part = inputs.get('expected_document_path') or scope.get('document_key') or doc.get('path') or active.get('path') or ''
    if not isinstance(part, str):
        return False
    calls = set(tools) | set((operation or {}).get('registered_calls', []))
    if calls & {'run_script', 'run_recipe', 'run_macro'}:
        calls.update(re.findall(r"""\bcall\(\s*['"](\w+)['"]""", code))
    if not calls & PART_EDITS:
        if part.lower().endswith(('.sldasm', '.slddrw')) or (
                not part and (doc.get('document_type') or active.get('type')) in {'assembly', 'drawing'}):
            return False
        if not calls & SHARED_EDITS and not NATIVE_EDIT.search(code):
            return False
    config = inputs.get('expected_configuration') or scope.get('configuration')
    return edit(state, identity, part if part.lower().endswith('.sldprt') and Path(part).is_absolute() else '', config)


def _receipt(a, root, review_id, requested=None):
    if not isinstance(review_id, str) or not re.fullmatch('[0-9a-f]{32}', review_id):
        raise ValueError('A valid design review ID is required.')
    path = root / 'outputs' / 'design-reviews' / review_id / 'review.json'
    if path.resolve() != path:
        raise ValueError('Review must be a local receipt.')
    report = a.read_json(path)
    if (not isinstance(report, dict) or report.get('review_id') != review_id or report.get('ok') is not True
            or report.get('issues') != [] or type(report.get('face_count')) is not int or report['face_count'] < 1
            or type(report.get('covered_count')) is not int or report['covered_count'] != report['face_count']
            or not isinstance(report.get('configuration'), str) or not report['configuration'].strip()
            or not isinstance(report.get('part'), str)):
        raise ValueError('All faces need a passing design review with no unresolved issues.')
    part = Path(report['part'])
    if (not part.is_absolute() or part.suffix.lower() != '.sldprt' or
            requested and document_key(str(requested)) != document_key(str(part))):
        raise ValueError('Design review does not identify the requested part.')
    measured = path.with_name('evidence.json')
    return report, min(measured.stat().st_mtime_ns, path.stat().st_mtime_ns)


def _validate(a, root, targets, review_id, requested=None):
    try:
        report, checked = _receipt(a, root, review_id, requested)
        part = Path(report['part'])
        key = document_key(str(part))
        if key not in targets and ('*' not in targets or not a.inside(part, root)):
            raise ValueError('Design review does not match an edited part.')
        relevant = [t for k, t in targets.items() if k in (key, '*')]
        if any(t['changed_ns'] > checked for t in relevant):
            raise ValueError('Design review predates the latest part edit.')
        if any(t['configuration'] and t['configuration'] != report['configuration'] for t in relevant):
            raise ValueError('Design review configuration mismatch.')
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        try:
            from solidworks_mcp.design_record import file_digest, verified_review
        finally:
            sys.path.pop(0)
        if file_digest(part) != report.get('after_sha256'):
            raise ValueError('Saved part changed after design review.')
        verified_review(root / 'outputs', part, review_id)
        return key, a.digest(report)
    except (OSError, RuntimeError, KeyError, TypeError, ImportError) as error:
        raise ValueError('Design review receipt or saved part unavailable.') from error


def bind(a, root, state, review_id, requested=None):
    review = state.get('part_design', {})
    targets = review.get('targets', {})
    key, digest = _validate(a, root, targets, review_id, requested)
    previous = targets.get(key, {})
    if previous.get('review_id') == review_id and previous.get('receipt_digest') != digest:
        raise ValueError('Bound review was overwritten. Create a fresh design review.')
    unknown = targets.pop('*', None)
    if unknown and (key not in targets or unknown['changed_ns'] > targets[key]['changed_ns']):
        targets[key] = unknown
    targets[key].update(review_id=review_id, receipt_digest=digest)
    review.pop('last_failure', None)
    return {'status': 'bound', 'part': key, 'review_id': review_id}


def verify(a, root, state):
    review = state.get('part_design', {})
    if review.get('last_failure'):
        raise ValueError(review['last_failure'])
    targets = review.get('targets', {})
    for key, target in targets.items():
        if not target.get('review_id'):
            raise ValueError(f'Missing all-face design review for {key}.')
        _, digest = _validate(a, root, {key: target}, target['review_id'])
        if digest != target['receipt_digest']:
            raise ValueError('Design review receipt changed after binding.')
