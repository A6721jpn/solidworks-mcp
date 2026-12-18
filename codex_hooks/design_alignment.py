"""Project-wide PreToolUse design-alignment gate for SolidWorks_operation.

Allows read-only inspection first so the agent can measure mating parts and
existing documents, then blocks CAD write/modeling and STEP export until
major unresolved design forks (process / construction / datum-direction /
tolerances / file scope) are aligned with the user in one concise message.
"""
from __future__ import annotations

from pathlib import Path
import re

import selected_work


READ_ONLY_SW_TOOLS = {
    'activate_solidworks_window',
    'capture_screenshot',
    'check_errors',
    'close_document',
    'explain_part_face',
    'get_active_document_info',
    'get_bounding_box',
    'get_mass_properties',
    'get_recipe',
    'get_sketch_status',
    'get_sketched_bend',
    'inspect_document_references',
    'inspect_drawing_assets',
    'inspect_part_design',
    'inspect_sketch',
    'inspect_solidworks_ui',
    'lint_open_documents',
    'list_bodies',
    'list_components',
    'list_configurations',
    'list_dimensions',
    'list_drawing_entities',
    'list_drawing_views',
    'list_edges',
    'list_faces',
    'list_features',
    'list_mates',
    'list_open_documents',
    'list_recipes',
    'list_reference_planes',
    'list_sheets',
    'list_sketch_segments',
    'list_sketches',
    'list_vertices',
    'measure',
    'model_diff',
    'model_snapshot',
    'open_document',
    'review_part_design',
    'set_view',
    'solidworks_status',
}

_NEW_DESIGN_RE = re.compile(
    r'(?:ゼロから|いちから|一から)'
    r'|(?:新規.{0,12}(?:設計|部品|治具|JIG|ジグ|筐体|ブラケット|ホルダ|カバー|金型|パーツ|モデル|ネスト))'
    r'|(?:(?:剣山|治具|JIG|ジグ|筐体|ブラケット|ホルダ|ネスト|アライメント.{0,8}(?:治具|JIG)).{0,24}(?:設計|作っ|作れ|モデリング|作成|考えて))'
    r'|(?:(?:design|create|build|model)\s+(?:a\s+)?new\s+(?:part|jig|fixture|bracket|housing|holder|nest|mold))'
    r'|(?:(?:jig|fixture|bracket|housing|part)\s+from\s+scratch)',
    re.I | re.S,
)

_READONLY_OR_DRAWING_RE = re.compile(
    r'(?:読み取り専用|レビューのみ|検査のみ|確認だけ|測定のみ|read-only|review\s+only)'
    r'|(?:図面.{0,12}(?:出力|PDF|DXF)|(?:PDF|DXF).{0,8}(?:出力|書き出し))',
    re.I,
)

_PROCESS_SPECIFIED_RE = re.compile(
    r'(?:CNC|切削|マシニング|フライス|旋盤|放電|ワイヤカット'
    r'|3Dプリント|3Dプリンタ|3DP|積層造形|\bSLA\b|\bFDM\b|\bSLS\b|\bMJF\b'
    r'|板金|曲げ加工|射出成形|樹脂成形|金型成形|注型|真空注型'
    r'|市販ピン圧入|圧入ピン|ダウエルピン|別体ピン'
    r'|cnc_milling|additive_3dp|sheet_metal|injection_molding|press_fit_pins'
    r'|\bconcept\b|コンセプト設計|理想形状)',
    re.I,
)

_AUTONOMOUS_OVERRIDE_RE = re.compile(
    r'(?:仮定で進め|確認不要|質問不要|質問なし|聞かずに|お任せで|おまかせで|自律で進め'
    r'|proceed\s+without\s+asking|skip\s+alignment|do\s+not\s+ask)',
    re.I,
)

_SHELL_TOOLS = {'Bash', 'exec', 'exec_command', 'functions.exec', 'functions.exec_command'}

_SHELL_CAD_WRITE_RE = re.compile(
    r'(?:STEPControl_Writer)'
    r'|(?:(?:Copy-Item|Move-Item|Out-File|Set-Content|Write\s*\()[^\n]{0,200}outputs[/\\][^\n]{0,160}\.(?:step|stp|sldprt|sldasm|slddrw|dxf|pdf)\b)'
    r'|(?:(?:GetActiveObject|Dispatch|ComObject)[^\n]*SldWorks\.Application[^\n]*(?:SaveAs|FeatureExtrusion|InsertSketch|NewDocument|Create))',
    re.I | re.S,
)


def classify_prompt(prompt: str | None) -> dict:
    if not isinstance(prompt, str) or not prompt.strip():
        return {'new_design': False, 'process_specified': False,
                'autonomous_override': False, 'requires_alignment': False}
    text = prompt.strip()
    if _READONLY_OR_DRAWING_RE.search(text) and not _NEW_DESIGN_RE.search(text):
        return {'new_design': False, 'process_specified': False,
                'autonomous_override': False, 'requires_alignment': False}
    new_design = bool(_NEW_DESIGN_RE.search(text))
    process_specified = bool(_PROCESS_SPECIFIED_RE.search(text))
    autonomous_override = bool(_AUTONOMOUS_OVERRIDE_RE.search(text))
    return {
        'new_design': new_design,
        'process_specified': process_specified,
        'autonomous_override': autonomous_override,
        'requires_alignment': bool(new_design and not process_specified and not autonomous_override),
    }


def observe_prompt(api, root, event, context_path, state) -> str | None:
    """Inspect UserPromptSubmit prompt, update alignment gate state, and return optional guidance."""
    prompt = event.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip():
        return None
    identity = selected_work.prompt_digest(prompt)
    session = event['session_id']
    turn = event.get('turn_id') or 'session'
    spath = selected_work.session_path(api, root, session)

    with api.locked(spath.with_suffix('.lock')):
        sdata = api.read_json(spath) if spath.exists() else {}
        if identity in sdata.get('synthetic_prompts', []):
            return None
        pending = sdata.get('pending_design_alignment')
        if pending and pending.get('origin_digest') != identity:
            # A genuine subsequent user reply arrived after the alignment pause.
            sdata['pending_design_alignment'] = None
            sdata['confirmed_design_alignment'] = {
                'origin_digest': pending.get('origin_digest'),
                'reply_digest': identity,
                'reply_turn_id': turn,
                'at': api.now(),
            }
            api.write_json(spath, sdata)
            state['design_alignment'] = {
                'required': False,
                'status': 'confirmed_by_reply',
                'origin_digest': pending.get('origin_digest'),
                'reply_digest': identity,
                'at': api.now(),
            }
            return ('User replied to the design alignment question; CAD write gate is now unlocked. '
                    'Proceed with modeling and verify outputs with step_size_lint.py and step_process_lint.py.')

        info = classify_prompt(prompt)
        if info['requires_alignment']:
            sdata['pending_design_alignment'] = {
                'origin_context': str(context_path),
                'origin_turn_id': turn,
                'origin_digest': identity,
                'at': api.now(),
            }
            api.write_json(spath, sdata)
            state['design_alignment'] = {
                'required': True,
                'status': 'pending_user',
                'origin_digest': identity,
                'turn_id': turn,
                'classification': info,
                'at': api.now(),
            }
            return (
                'DESIGN ALIGNMENT GATE ACTIVE: This is a new CAD design request with unspecified manufacturing process. '
                'First perform read-only inspection/measurement of the reference parts/documents. '
                'CAD modeling, SolidWorks write tools, and STEP/deliverable export are BLOCKED until you stop and ask the user '
                'ONE concise (<=3 lines) evidence-backed alignment message with recommended defaults covering unresolved forks '
                '(process / construction / datum-or-insertion direction / fit-tolerance / file scope). '
                'Do NOT self-assume stage=concept and skip asking.'
            )

        state['design_alignment'] = {
            'required': False,
            'status': 'not_required',
            'classification': info,
            'at': api.now(),
        }
        if info['new_design']:
            return (
                'New CAD design with process stated: verify the 5 structural forks '
                '(process / construction / datum-direction / fit-tolerance / file scope) during read-only inspection '
                'before modeling, and ask concisely if any remaining fork would flip the geometry.'
            )
    return None


_PY_SCRIPT_RE = re.compile(r'\bpython(?:\d+(?:\.\d+)?)?(?:\.exe)?\s+["\']?([^\s"\';|&]+\.py)["\']?', re.I)


def _referenced_script_writes_cad(api, root: Path, text: str) -> bool:
    for match in _PY_SCRIPT_RE.finditer(text):
        rel = match.group(1)
        if any(skip in rel.lower() for skip in ('coverage_audit.py', 'step_size_lint.py', 'step_process_lint.py')):
            continue
        candidate = Path(rel)
        if not candidate.is_absolute():
            candidate = (root / candidate).resolve()
        if not api.inside(candidate, root) or not candidate.is_file():
            continue
        try:
            if candidate.stat().st_size <= 200_000:
                body = candidate.read_text(encoding='utf-8', errors='ignore')
                if _SHELL_CAD_WRITE_RE.search(body):
                    return True
        except OSError:
            continue
    return False


def is_cad_write(api, root, event, operation) -> bool:
    name = str(event.get('tool_name', ''))
    direct = re.search(r'mcp__solidworks__(\w+)', name)
    if direct:
        return direct.group(1) not in READ_ONLY_SW_TOOLS
    data = api.text_input(event)
    text = '\n'.join(str(data.get(key, '')) for key in ('code', 'command', 'cmd'))
    if operation and operation.get('wrapper_only'):
        called = re.findall(r'mcp__solidworks__(\w+)', text)
        if called and all(tool in READ_ONLY_SW_TOOLS for tool in called):
            return False
        return bool(called)
    if name in _SHELL_TOOLS or not direct:
        if 'coverage_audit.py' in text or 'step_size_lint.py' in text or 'step_process_lint.py' in text:
            return False
        if _SHELL_CAD_WRITE_RE.search(text):
            return True
        if _referenced_script_writes_cad(api, root, text):
            return True
    return False


def pre_tool_use(api, root, state, event, operation) -> dict | None:
    """Return a PreToolUse deny response if alignment is pending and the call mutates/exports CAD."""
    alignment = state.get('design_alignment') or {}
    if not alignment.get('required') or alignment.get('status') != 'pending_user':
        return None
    if not is_cad_write(api, root, event, operation):
        return None
    return {
        'hookSpecificOutput': {
            'hookEventName': 'PreToolUse',
            'permissionDecision': 'deny',
            'permissionDecisionReason': (
                'Design alignment gate blocked this CAD write/export operation. '
                'This is a new part/fixture request with unspecified manufacturing process/structural forks. '
                'Read-only inspection and measurement are allowed, but modeling and STEP/CAD export are blocked '
                'until you stop and ask the user ONE concise (<=3 lines) evidence-backed alignment question '
                'with recommended defaults (process / construction / datum-or-insertion direction / tolerances). '
                'Wait for the user reply before writing geometry.'
            ),
        }
    }


def record_alignment(api, root, path, alignment_doc) -> dict:
    """Explicit CLI record of confirmed design alignment; rejects Turn-1 self-approval."""
    if not isinstance(alignment_doc, dict):
        raise ValueError('Alignment payload must be a JSON object.')
    process = alignment_doc.get('process')
    construction = alignment_doc.get('construction')
    stage = alignment_doc.get('stage')
    if process not in {'cnc_milling', 'additive_3dp', 'sheet_metal', 'injection_molding', 'unspecified'}:
        raise ValueError('Invalid process value.')
    if construction not in {'integral', 'press_fit_pins', 'fastened'}:
        raise ValueError('Invalid construction value.')
    if stage not in {'concept', 'production'}:
        raise ValueError('Invalid stage value.')
    datum = api.bounded_text(alignment_doc.get('datum_direction', 'unspecified'), 'datum_direction', 400)

    with api.locked(path.with_suffix('.lock')):
        state = api.read_json(path)
        current = state.get('design_alignment') or {}
        if current.get('required') and current.get('status') == 'pending_user':
            latest = selected_work.latest_reply(api, root, state['session_id'])
            if not latest or latest.get('digest') == current.get('origin_digest'):
                raise ValueError(
                    'Cannot self-approve pending design alignment on the originating turn; '
                    'ask the user and wait for a genuine reply first.'
                )
        state['design_alignment'] = {
            'required': False,
            'status': 'confirmed',
            'process': process,
            'construction': construction,
            'stage': stage,
            'datum_direction': datum,
            'notes': str(alignment_doc.get('notes', ''))[:600],
            'at': api.now(),
        }
        api.write_json(path, state)
    return {'status': 'confirmed', 'context': str(path), 'design_alignment': state['design_alignment']}
