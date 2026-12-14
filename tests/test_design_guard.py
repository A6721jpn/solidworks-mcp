"""Development hook and bind CLI over synthetic part and review files, without CAD."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'codex_hooks/coverage_audit.py'


def inspected_pair(root, part):
    from solidworks_mcp.design_record import evaluate, file_digest
    from tests.test_design_intent import _mount

    inventory, intent = _mount()
    baseline = root / "before.SLDPRT"
    baseline.write_bytes(b"before")
    output = root / "outputs"
    camera = {"before": b"before photo", "after": b"after photo"}
    visual = {tag + "_sha256": hashlib.sha256(image).hexdigest() for tag, image in camera.items()}
    inventory.update(part=str(part), baseline=str(baseline), configuration="Default", visual=visual,
                     before_sha256=file_digest(baseline), after_sha256=file_digest(part), history=[],
                     probes=[dict(passed=True, restored=True, observed=["seat"], moved=["seat"])],
                     request={"probes":[{"observe":["seat"]}]}, failures=[])
    intent.update(configuration="Default", before_sha256=file_digest(baseline), after_sha256=file_digest(part))
    intent["visual"].update(visual)
    raw = json.dumps(inventory).encode()
    key = hashlib.sha256(raw).hexdigest()[:32]
    folder = output / "design-reviews" / key
    folder.mkdir(parents=True, exist_ok=True)
    for tag, image in camera.items():
        (folder / (tag + ".png")).write_bytes(image)
    (folder / "evidence.json").write_bytes(raw)
    (folder / "intent.json").write_text(json.dumps(intent), encoding="utf-8")
    _, report = evaluate(output, part, key)
    assert report["ok"], report
    return key, folder, report


class DesignGuardTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.part = self.root / 'wall.SLDPRT'
        self.part.write_bytes(b'wall')
        self.key = inspected_pair(self.root, self.part)[0]
        self.hook('UserPromptSubmit', prompt='Redesign the wall')
        self.ctx = next((self.root / 'outputs/mcp-coverage-audit').glob('*.json'))

    def cli(self, *args, event=None, success=True):
        args = list(args) if event else [*args, '--context', str(self.ctx)]
        p = subprocess.run([sys.executable, '-X', 'utf8', str(SCRIPT), '--workspace', str(self.root), *args],
                           input=json.dumps(event) if event else None, capture_output=True, encoding='utf-8', timeout=15)
        self.assertEqual(p.returncode, 0 if success else 1, p.stderr or p.stdout)
        return json.loads(p.stdout if success else p.stderr)

    def hook(self, kind, **kwargs):
        return self.cli('hook', event={'hook_event_name': kind, 'cwd': str(self.root),
                                       'session_id': 's', 'turn_id': 't', **kwargs})

    def post(self, name, identity, inputs=None, response=None):
        self.hook('PostToolUse', tool_name='mcp__solidworks__' + name, tool_use_id=identity,
                  tool_input=inputs or {}, tool_response=response or {'ok': True})

    def receipt(self, **updates):
        key, folder, data = inspected_pair(self.root, self.part)
        self.assertEqual(self.key, key)
        p = folder / 'review.json'
        data.update(updates)
        p.write_text(json.dumps(data), encoding='utf-8')
        return p

    def test_edit_blocks_until_all_faces_verified_and_rechecks_file(self):
        code = 'await tools.mcp__solidworks__boss_extrude({})'
        args = dict(tool_name='functions.exec', tool_input={'code': code}, tool_use_id='extrude')
        self.hook('PostToolUse', **args)
        self.assertIn('review_part_design', self.hook('Stop')['reason'])
        self.receipt(covered_count=7)
        bind = ('bind-design', '--review-id', self.key)
        self.assertIn('faces', self.cli(*bind, success=False)['error'])
        self.receipt()
        self.assertEqual('bound', self.cli(*bind)['status'])
        self.hook('PostToolUse', **args)
        self.assertNotIn('decision', self.hook('Stop'))
        self.part.write_bytes(b'wall plus a patch')
        self.assertIn('Saved part changed', self.hook('Stop')['reason'])

    def test_scoped_native_result_is_bound_to_model_revision_and_configuration(self):
        self.post('set_dimensions', 'edit', {'expected_document_path': str(self.part)},
                  {'ok': True, 'data': {'diff_scope': {'configuration': 'Default'}}})
        bind = ('bind-design', '--review-id', self.key)
        self.receipt(configuration='Other')
        self.assertIn('configuration', self.cli(*bind, success=False)['error'])
        self.receipt(part=str(self.root / 'different.SLDPRT'))
        self.assertIn('edited part', self.cli(*bind, success=False)['error'])
        p = self.receipt()
        self.post('review_part_design', 'check', {'part': str(self.part)},
                  {'ok': True, 'data': {'review_id': self.key}})
        self.assertIn('receipt_digest', self.ctx.read_text(encoding='utf-8'))
        self.post('run_script', 'cut', {'code': 'doc.Extension.InsertDeleteFace(1)'})
        os.utime(p, (1, 1))
        self.assertIn('predates', self.cli(*bind, success=False)['error'])
        os.utime(p)
        os.utime(p.with_name('evidence.json'), (1, 1))
        self.assertIn('predates', self.cli(*bind, success=False)['error'])
        self.assertIn('review_part_design', self.hook('Stop')['reason'])
        deferred = self.root / 'pause.json'
        deferred.write_text(json.dumps({'job_state': 'unfinished', 'reason': 'Waiting for design constraints.'}))
        self.cli('propose', '--proposal', str(deferred))
        self.assertNotIn('decision', self.hook('Stop'))

    def test_non_model_activity_does_not_request_review(self):
        self.post('set_dimensions', 'view', {'expected_document_path': str(self.root / 'sheet.SLDDRW')})
        self.post('run_script', 'read', {'code': "call('list_faces')"})
        self.post('insert_component', 'assembly')
        self.post('cut_extrude', 'failed', response={'ok': False})
        self.assertNotIn('part_design', json.loads(self.ctx.read_text(encoding='utf-8')))

    def test_active_part_and_failed_review_cannot_be_replaced_by_another_file(self):
        self.post('list_open_documents', 'inventory', response={'ok': True, 'data': {'documents': [
            {'active': True, 'path': str(self.part), 'document_type': 'part'}]}})
        self.post('cut_extrude', 'cut')
        other = self.root / 'unchanged.SLDPRT'
        other.write_bytes(self.part.read_bytes())
        self.receipt(part=str(other))
        self.post('review_part_design', 'other', {'part': str(other)},
                  {'ok': True, 'data': {'review_id': self.key}})
        self.assertIn('edited part', self.hook('Stop')['reason'])
        self.receipt()
        self.cli('bind-design', '--review-id', self.key)
        self.post('review_part_design', 'failure', response={'ok': False})
        self.assertIn('Review failed', self.hook('Stop')['reason'])
