"""PreToolUse check for declared revision destinations. No CAD dependencies."""
import hashlib
import json
from pathlib import Path
import re


def destinations(event):
    name = event.get('tool_name', '')
    data = event.get('tool_input', {})
    if not isinstance(data, dict):
        data = {'code': str(data)}
    if name.endswith(('__save_document', '__export_document', '__save_active_document')):
        if data.get('path'):
            yield data['path']
        return
    text = '\n'.join(str(data.get(k, '')) for k in ('code', 'command', 'cmd'))
    if re.search(r'(?i)save(?:as|_document|_active_document)|export_document|copy-item|move-item|copyfile|shutil\.copy', text):
        yield from re.findall(r"""(?i)["'` ]([^"'`\r\n]*?\.(?:sldprt|step|stp))(?=["'`\s]|$)""", text)


def check(root, event):
    outputs = (root / 'outputs').resolve()
    for raw in destinations(event):
        path = Path(str(raw).replace('\\\\', '\\'))
        if not path.is_absolute():
            path = (root if path.parts and path.parts[0].lower() == 'outputs' else outputs) / path
        path = path.resolve()
        if not path.is_relative_to(outputs) or path.suffix.lower() not in {'.step','.stp','.sldprt'}:
            continue
        manifest = path.with_suffix('.changes.json')
        if not manifest.exists():
            continue
        try:
            spec = json.loads(manifest.read_text(encoding='utf-8-sig'))
            receipt = json.loads(manifest.with_suffix('.pass.json').read_text(encoding='utf-8'))
            inputs = [manifest, manifest.parent/spec['baseline'], manifest.parent/spec['candidate']]
            if receipt['hashes'] == [hashlib.sha256(p.read_bytes()).hexdigest() for p in inputs]:
                continue
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return {'hookSpecificOutput': {
            'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
            'permissionDecisionReason': f'Run step_baseline_diff.py with current inputs and --changes "{manifest}" before saving {path.name}.',
        }}
