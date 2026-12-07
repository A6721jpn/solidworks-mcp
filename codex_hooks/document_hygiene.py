"""Track observed document windows and validate read-only lint receipts."""
from __future__ import annotations

import json
import math
import ntpath
from pathlib import Path
import re
import tempfile
import time

from ui_routes import tokens


LIFECYCLE = {
    'create_new_document', 'create_drawing', 'open_document', 'copy_part_document',
    'save_document', 'save_active_document', 'close_document',
}
WINDOW_CALL = re.compile(
    r'\b(?:NewDocument|NewPart|NewAssembly|NewDrawing2?|OpenDoc[67]?|LoadFile[4]?|'
    r'SaveAs[234]?|CloseDoc|CloseAllDocuments|ActivateDoc[23]?|DocumentVisible|'
    r'create_new_document|create_drawing|open_document|copy_part_document|save_document|'
    r'save_active_document|close_document)\b', re.I)
COM_ACTION = re.compile(
    r'\b(?:Save3|Rebuild|ForceRebuild3|EditRebuild3|(?:Set|Insert|Create|Delete|Modify|Edit|Add)\w+)\b', re.I)
REMEDIATION = ('Close disposable windows with close_document(discard_unsaved=True). '
               'Save intentional backups or deliverables, give each a keep reason, '
               'and verify with lint_open_documents. Preserve pre-existing user windows.')


def document_key(key):
    return key if key.startswith('untitled:') else ntpath.normcase(ntpath.normpath(key))


def key_list(value):
    if not isinstance(value, list) or any(not isinstance(key, str) or not key.strip() for key in value):
        raise ValueError('Expected an array of nonempty document keys.')
    return {document_key(key) for key in value}


def result_payload(value, depth=0):
    if depth > 6:
        return None
    if isinstance(value, str):
        try:
            return result_payload(json.loads(value), depth + 1)
        except ValueError:
            return None
    if isinstance(value, dict):
        if value.get('isError') is True:
            return None
        if type(value.get('ok')) is bool:
            return value
        for key in ('structuredContent', 'content', 'result', 'text', 'output'):
            payload = result_payload(value.get(key), depth + 1)
            if payload is not None:
                return payload
    if isinstance(value, list):
        matches = [payload for item in value if (payload := result_payload(item, depth + 1)) is not None]
        return matches[0] if len(matches) == 1 else None
    return None


def _is_read_only(tool):
    return tool == 'inspect' or tool.startswith(('list_', 'get_', 'inspect_', 'lint_')) or tool in {
        'solidworks_status', 'model_snapshot', 'model_diff', 'measure', 'check_errors', 'capture_screenshot',
    }


def _event_tools(event, data, operation):
    name = str(event.get('tool_name', ''))
    match = re.fullmatch(r'mcp__solidworks__(\w+)', name)
    if match:
        return [match[1]], str(data.get('code', ''))
    if name not in {'functions.exec', 'functions.exec_command', 'exec_command', 'Bash', 'exec'}:
        return [], ''
    text = '\n'.join(str(data.get(key, '')) for key in ('code', 'command', 'cmd'))
    program = tokens(data.get('code', ''))
    tools = [
        member.removeprefix('mcp__solidworks__')
        for i, (kind, member, _) in enumerate(program[2:-1], 2)
        if kind == 'word' and member.startswith('mcp__solidworks__')
        and [(k, value) for k, value, _ in program[i-2:i]] == [('word', 'tools'), ('punct', '.')]
        and program[i+1][:2] == ('punct', '(')
    ]
    if tools:
        return tools, text
    if 'coverage_audit.py' in text or 'apply_patch' in text:
        return [], ''
    cli = re.search(r'-m\s+solidworks_mcp\.cli\s+call\s+[\'"]?(\w+)', text, re.I)
    if cli:
        return [cli[1]], text
    if (operation or re.search(r'\b(?:win32com|pythoncom|SldWorks\.Application)\b', text, re.I)
            or re.search(r'(?:\.|::)(?:NewDocument|NewPart|NewAssembly|NewDrawing2?|OpenDoc[67]?|'
                         r'LoadFile4?|CloseDoc|SaveAs[234]?)\s*\(', text, re.I)):
        if WINDOW_CALL.search(text):
            return ['opaque_window'], text
        if COM_ACTION.search(text):
            return ['opaque_edit'], text
    return [], ''


def _new_activity(state, identity):
    hygiene = state.setdefault('document_hygiene', {})
    events = hygiene.setdefault('activity', {})
    if identity in events:
        return None
    events[identity] = time.time()
    hygiene.pop('lint_receipt', None)
    return hygiene


def _disposable(root, path):
    if not path:
        return False
    location = Path(path).resolve()
    return any(location.is_relative_to(parent.resolve())
               for parent in (root / 'scratch', Path(tempfile.gettempdir())))


def _document(data):
    doc = data.get('document')
    if not isinstance(doc, dict) or not isinstance(doc.get('path'), str) or not doc.get('title'):
        return None
    path, title = doc['path'], doc['title']
    return {'document_key': path or f'untitled:{title}', 'title': title, 'path': path,
            'dirty': doc.get('dirty')}


def observe(a, root, state, event, identity, operation):
    data = a.text_input(event)
    tools, text = _event_tools(event, data, operation)
    if not tools:
        return False
    existing = state.get('document_hygiene', {})
    only = tools[0] if len(tools) == 1 else None
    response = result_payload(event.get('tool_response')) if only else None
    body = response.get('data', response) if response else {}
    if not isinstance(body, dict):
        body = {}
    ok = bool(response and response['ok'])

    if only == 'list_open_documents' and ok and not existing.get('activity') and 'baseline_document_keys' not in existing:
        docs = body.get('documents')
        if isinstance(docs, list):
            baseline = [doc['document_key'] for doc in docs if doc.get('visible') is True or doc.get('dirty') is True]
            key_list(baseline)
            state.setdefault('document_hygiene', {})['baseline_document_keys'] = baseline
            return _refresh(state)
    if only == 'lint_open_documents' and ok and existing.get('activity'):
        try:
            record_receipt(a, state, response, 'mcp')
        except ValueError:
            return False
        return True
    if all(_is_read_only(tool) for tool in tools):
        return False

    scripts = {'run_script', 'run_recipe', 'run_macro'}
    copies = existing.get('copies', [])
    doc = _document(body)
    open_path = body.get('source_path') or (doc['path'] if doc else '') or data.get('path', '')
    opaque = (
        'opaque_window' in tools or any(tool in {'run_macro', 'run_recipe'} for tool in tools)
        or ('run_script' in tools and (bool(copies) or WINDOW_CALL.search(text)
                                        or re.search(r'\b(?:exec|run_path)\s*\(', text)))
        or (only == 'open_document' and bool(open_path) and document_key(open_path) in copies)
        or (only is None and bool(set(tools) & LIFECYCLE))
        or (response is None and bool(set(tools) & (LIFECYCLE - {'copy_part_document'})))
    )
    watched = bool(set(tools) & LIFECYCLE) or opaque or bool(existing.get('activity'))
    if not watched:
        return False
    hygiene = _new_activity(state, identity)
    if hygiene is None:
        return False
    tracked = hygiene.setdefault('tracked_documents', {})
    baseline = hygiene.get('baseline_document_keys', [])
    if opaque:
        hygiene['opaque_window_activity'] = True
    if only == 'copy_part_document' and body.get('copied') and body.get('path'):
        hygiene['copies'] = sorted(set(copies) | {document_key(body['path'])})
    if doc and (only in {'create_new_document', 'create_drawing'} or
                only == 'open_document' and (body.get('opened_new_window') is True or
                'opened_new_window' not in body and not body.get('reloaded') and _disposable(root, open_path))):
        key = document_key(doc['document_key'])
        if key not in key_list(baseline):
            tracked[key] = doc
    if only == 'save_document' and ok and doc:
        previous = body.get('previous_document_key')
        if previous:
            old_key = document_key(previous)
            if tracked.pop(old_key, None) is not None:
                tracked[document_key(doc['document_key'])] = doc
            elif old_key in key_list(baseline):
                baseline[:] = [doc['document_key'] if document_key(key) == old_key else key for key in baseline]
    if only == 'save_document' and ok and tracked and (not doc or not body.get('previous_document_key')):
        hygiene['opaque_window_activity'] = True
    if only == 'save_active_document' and ok and doc:
        key = document_key(doc['document_key'])
        if key in tracked:
            tracked[key] = doc
    if only == 'close_document' and ok and body.get('closed') is True and body.get('document_key'):
        tracked.pop(document_key(body['document_key']), None)
    return _refresh(state)


def observe_note(state, item):
    # For scripts invoked by filename, the note supplies the operation that the hook could not see.
    window_activity = WINDOW_CALL.search(item['operation']) or re.search(
            r'\b(?:open|create|import|close)\b.{0,45}\b(?:document|window|part|assembly|drawing)\b',
            item['operation'], re.I)
    if window_activity or (state.get('document_hygiene', {}).get('activity') and
                           (COM_ACTION.search(item['operation']) or re.search(
                               r'\b(?:save|reload|rebuild|write|update|change|modify|edit|delete|replace)\b',
                               item['operation'], re.I))):
        hygiene = _new_activity(state, item['id'])
        if hygiene is not None:
            if window_activity:
                hygiene['opaque_window_activity'] = True
            _refresh(state)
            return True
    return False


def record_receipt(a, state, report, source):
    hygiene = state.setdefault('document_hygiene', {})
    body = report.get('data', report) if isinstance(report, dict) else {}
    if (not isinstance(report, dict) or not isinstance(body, dict) or report.get('ok') is not True or
            body.get('status') not in {'clean', 'cad_not_running'} or body.get('violations') != []):
        raise ValueError('A clean lint_open_documents report is required.')
    running = body.get('status') == 'clean'
    documents, kept, exempt = (body.get(key) for key in ('visible_documents', 'kept', 'exempt_baseline'))
    checked = body.get('checked_at')
    activity = hygiene.get('activity', {})
    if (body.get('cad_running') is not running or not isinstance(documents, list) or not isinstance(kept, list)
            or not isinstance(checked, (int, float)) or isinstance(checked, bool) or not math.isfinite(checked)
            or not max(activity.values(), default=0) <= checked <= time.time() + 1):
        raise ValueError('Invalid or stale live document lint report. Recheck the current windows.')
    baseline = body.get('baseline_document_keys')
    if running and baseline is None and (hygiene.get('opaque_window_activity') or 'baseline_document_keys' in hygiene):
        raise ValueError('Pass the pre-CAD baseline_document_keys to the live lint.')
    keys = key_list([] if baseline is None else baseline)
    if running and 'baseline_document_keys' in hygiene and keys != key_list(hygiene['baseline_document_keys']):
        raise ValueError('The lint baseline differs from the pre-CAD window inventory.')
    if keys & hygiene.get('tracked_documents', {}).keys():
        raise ValueError('Agent-opened windows cannot be exempted as baseline documents.')
    exempt_keys = key_list(exempt)
    kept_keys = set()
    for item in kept:
        if not isinstance(item, dict) or not isinstance(item.get('reason'), str) or not item['reason'].strip():
            raise ValueError('Each kept window needs a reason.')
        kept_keys.update(key_list([item.get('document_key')]))
    visible_keys = set()
    for entry in documents:
        doc = _document({'document': entry})
        if (not doc or entry.get('visible') is not True or type(doc['dirty']) is not bool
                or entry.get('document_key') != doc['document_key']):
            raise ValueError('Invalid visible document in lint report.')
        key = document_key(doc['document_key'])
        if key in visible_keys:
            raise ValueError('Ambiguous document keys in lint report.')
        visible_keys.add(key)
        if key not in keys or key in kept_keys:
            if not doc['path'] or doc['dirty'] or (
                    key in kept_keys and not Path(doc['path']).is_file()):
                raise ValueError('A kept or new visible document is unsaved or missing from disk.')
        if (key not in keys | kept_keys and
                (baseline is not None or entry.get('disposable_path') or key in hygiene.get('tracked_documents', {}))):
            raise ValueError('An open document still lacks an explicit keep reason.')
    if (exempt_keys != visible_keys & keys or not kept_keys <= visible_keys or
            (not running and (visible_keys or kept_keys or exempt_keys))):
        raise ValueError('Lint report does not account for its visible documents.')
    hygiene['lint_receipt'] = {'source': source, 'status': body['status'], 'checked_at': checked,
                               'hygiene_digest': a.digest(activity), 'report_digest': a.digest(report),
                               'kept': kept}
    return _refresh(state)


def _refresh(state):
    hygiene = state['document_hygiene']
    violations = []
    if not hygiene.get('lint_receipt'):
        violations.extend({
            **doc, 'rule': 'tracked_open',
            'message': 'The agent-opened document has no verified close or keep declaration.',
            'remediation': REMEDIATION,
        } for doc in hygiene.get('tracked_documents', {}).values())
        if hygiene.get('opaque_window_activity'):
            violations.append({'rule': 'unverified_opaque_activity',
                               'message': 'Verify windows after script or direct CAD work using the pre-CAD baseline.',
                               'remediation': REMEDIATION})
    hygiene['violations'] = violations
    return True


def summary(state):
    hygiene = state.get('document_hygiene', {})
    violations = hygiene.get('violations', [])
    return {**hygiene, 'ok': not violations,
            'status': 'violations' if violations else 'clean' if hygiene.get('activity') else 'not_required',
            'violations': violations}


def stop(a, state, path, event):
    hygiene = state.get('document_hygiene', {})
    violations = hygiene.get('violations', [])
    if not violations:
        return {}
    details = '\n'.join(f"- {v.get('document_key', 'Script/direct CAD activity')}: {v['message']}" for v in violations)
    reason = f'SolidWorks のウィンドウ整理が未確認です。\n{details}\n{REMEDIATION}\nAudit context: {path}'
    signature = a.digest(sorted(v.get('document_key', v['rule']) for v in violations))
    requests = hygiene.setdefault('stop_signatures', [])
    if len(requests) >= 3 or (event.get('stop_hook_active') and signature in requests):
        return {'systemMessage': reason}
    requests.append(signature)
    return {'decision': 'block', 'reason': reason}
