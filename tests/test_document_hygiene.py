from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def document(title, path='', *, dirty=False, visible=True, read_only=False):
    return SimpleNamespace(GetTitle=title, GetPathName=str(path), GetType=1,
                           GetSaveFlag=dirty, Visible=visible, IsOpenedReadOnly=read_only)


def app_with(*docs):
    return SimpleNamespace(ActiveDoc=docs[0] if docs else None, GetDocuments=lambda: docs,
                           IsSame=lambda left, right: 1 if left is right else 2, CloseDoc=Mock())


class DocumentToolTests(unittest.TestCase):
    def test_dirty_window_needs_explicit_discard(self):
        from solidworks_mcp import sw_file

        doc = document('Part1', dirty=True)
        app = app_with(doc)
        with patch.object(sw_file, 'running_app', return_value=app):
            response = sw_file.close_document({'document_key': 'untitled:Part1'})
        self.assertFalse(response['ok'])
        self.assertIn('discard_unsaved=True', response['message'])
        app.CloseDoc.assert_not_called()

    def test_list_distinguishes_active_visible_read_only_and_hidden_documents(self):
        from solidworks_mcp import sw_file

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'scratch/verify.sldprt'
            active = document('verify', path, dirty=True, read_only=True)
            hidden = document('Part1', visible=False)
            app = app_with(active, hidden)
            with patch.object(sw_file, 'running_app', return_value=app):
                listed = sw_file.list_open_documents({'workspace_root': folder})['data']['documents']
        self.assertEqual([e['document_key'] for e in listed], [str(path), 'untitled:Part1'])
        self.assertEqual(listed[0]['type'], 'part')
        for flag in ('active', 'visible', 'read_only', 'disposable_path', 'dirty'):
            self.assertTrue(listed[0][flag], flag)
            self.assertFalse(listed[1][flag], flag)
        self.assertTrue(listed[1]['untitled'])
        self.assertIs(app.ActiveDoc, active)
        app.CloseDoc.assert_not_called()

    def test_baseline_keeps_visible_and_unsaved_documents_in_full_list_order(self):
        from solidworks_mcp import sw_file

        visible = document('Visible')
        hidden = document('Hidden', visible=False)
        modified = document('Modified', visible=False, dirty=True)
        both = document('Both', dirty=True)
        app = app_with(visible, hidden, modified, both)
        with patch.object(sw_file, 'running_app', return_value=app):
            full = sw_file.list_open_documents({})
            self.assertEqual(full, sw_file.list_open_documents({'baseline_only': False}))
            rows = full['data']['documents']
            self.assertEqual(len(rows), 4)
            baseline = sw_file.list_open_documents({'baseline_only': True})['data']['documents']
            self.assertEqual(baseline, [rows[0], rows[2], rows[3]])
            modified.GetSaveFlag = False
            self.assertEqual(sw_file.list_open_documents({'baseline_only': True})['data']['documents'],
                             [rows[0], rows[3]])
        self.assertIs(app.ActiveDoc, visible)

    def test_baseline_skips_clean_hidden_metadata_but_requires_a_readable_save_flag(self):
        from solidworks_mcp import sw_file

        hidden = SimpleNamespace(Visible=False, GetSaveFlag=False)
        with patch.object(sw_file, 'running_app', return_value=app_with(hidden)):
            self.assertEqual(sw_file.list_open_documents({'baseline_only': True})['data']['documents'], [])
            hidden.GetSaveFlag = Mock(spec=[], side_effect=RuntimeError('unreadable'))
            with self.assertRaisesRegex(RuntimeError, 'unreadable'):
                sw_file.list_open_documents({'baseline_only': True})
            with self.assertRaisesRegex(ValueError, 'baseline_only'):
                sw_file.list_open_documents({'baseline_only': 'false'})

    def test_close_verifies_discard_or_hidden_reference_without_saving_other_docs(self):
        from solidworks_mcp import sw_file

        for reference in (False, True):
            with self.subTest(reference=reference):
                target = document('Scratch.sldprt', r'C:\Scratch\Scratch.sldprt', dirty=True)
                user = document('User', dirty=True)
                app = app_with(target, user)

                def close(_):
                    app.ActiveDoc = user
                    target.Visible = False
                    target.GetSaveFlag = False
                    app.GetDocuments = lambda: [user, target] if reference else [user]

                app.CloseDoc.side_effect = close
                with patch.object(sw_file, 'running_app', return_value=app):
                    response = sw_file.close_document({'document_key': 'c:/scratch/scratch.SLDPRT',
                                                       'discard_unsaved': True})
                self.assertTrue(response['ok'])
                self.assertEqual(response['data']['still_loaded_as_reference'], reference)
                self.assertTrue(response['data']['discarded_unsaved'])
                self.assertEqual(response['data']['active_document_after']['document_key'], 'untitled:User')
                self.assertEqual([d['title'] for d in response['data']['remaining_visible_documents']], ['User'])
                app.CloseDoc.assert_called_once_with('Scratch.sldprt')
                self.assertTrue(user.GetSaveFlag)

    def test_close_refuses_missing_or_ambiguous_matches_and_verifies_window_is_gone(self):
        from solidworks_mcp import sw_file

        a = document('Same', r'C:\one\part.sldprt')
        b = document('same', r'C:\two\part.sldprt', visible=False)
        app = app_with(a, b)
        with patch.object(sw_file, 'running_app', return_value=app):
            reply = sw_file.close_document({'document_key': a.GetPathName})
            self.assertIn('ambiguous', reply['message'])
            self.assertFalse(sw_file.close_document({'document_key': 'untitled:missing'})['ok'])
            app.CloseDoc.assert_not_called()
            app.GetDocuments = lambda: [a]
            self.assertFalse(sw_file.close_document({'document_key': a.GetPathName})['data']['closed'])

    def test_window_lint_needs_only_visibility_for_hidden_references(self):
        from solidworks_mcp import sw_file

        visible = document('Active', dirty=True)
        hidden = SimpleNamespace(Visible=False)
        with patch.object(sw_file, 'running_app', return_value=app_with(visible, hidden)):
            reply = sw_file.lint_open_documents({'baseline_document_keys': ['untitled:Active']})
        self.assertTrue(reply['ok'])
        self.assertEqual([d['title'] for d in reply['data']['visible_documents']], ['Active'])

    def test_lint_preserves_baseline_and_requires_saved_explicit_keep_for_new_windows(self):
        from solidworks_mcp import sw_file

        with tempfile.TemporaryDirectory() as folder:
            scratch = Path(folder) / 'scratch'
            scratch.mkdir()
            backup = scratch / 'backup.sldprt'
            backup.touch()
            user = document('User', dirty=True)
            dirty = document('Dirty', backup, dirty=True)
            untitled = document('Temp')
            hidden = document('Reference', visible=False, dirty=True)
            saved = document('Backup', backup)
            app = app_with(user, dirty, untitled, hidden)
            inputs = {'workspace_root': folder, 'baseline_document_keys': ['untitled:User']}
            with patch.object(sw_file, 'running_app', return_value=app):
                response = sw_file.lint_open_documents(inputs)
                self.assertEqual([v['rule'] for v in response['data']['violations']], ['dirty', 'untitled'])
                self.assertEqual(response['data']['exempt_baseline'], ['untitled:User'])
                self.assertEqual(len(response['data']['visible_documents']), 3)
                for entry in (dirty, user, untitled, document('Missing', scratch / 'missing.sldprt')):
                    key = entry.GetPathName or 'untitled:' + entry.GetTitle
                    app.GetDocuments = lambda: [entry]
                    invalid = sw_file.lint_open_documents({
                        **inputs, 'keep': [{'document_key': key, 'reason': 'Backup'}],
                    })
                    self.assertIn('invalid_keep', [v['rule'] for v in invalid['data']['violations']])
                app.GetDocuments = lambda: [user, saved, hidden]
                self.assertEqual(sw_file.lint_open_documents(inputs)['data']['violations'][0]['rule'], 'undeclared')
                self.assertEqual(sw_file.lint_open_documents({'workspace_root': folder})['data']['violations'][-1]['rule'],
                                 'undeclared')
                retained = {'document_key': str(backup), 'reason': 'Release backup'}
                self.assertFalse(sw_file.lint_open_documents({
                    **inputs, 'keep': [{**retained, 'reason': '  '}],
                })['ok'])
                clean = sw_file.lint_open_documents({**inputs, 'keep': [retained]})
                self.assertTrue(clean['ok'])
                self.assertEqual(clean['data']['kept'], [retained])

    def test_lint_respects_explicit_empty_baseline_and_reports_app_absence(self):
        from solidworks_mcp import sw_file

        saved = document('Outside', r'C:\non-scratch\outside.sldprt')
        with patch.object(sw_file, 'running_app', return_value=app_with(saved)):
            self.assertTrue(sw_file.lint_open_documents({})['ok'])
            self.assertFalse(sw_file.lint_open_documents({'baseline_document_keys': []})['ok'])
        with patch.object(sw_file, 'running_app', side_effect=sw_file.NoRunningSolidWorks), \
                patch('solidworks_mcp.sw_deform.native_frames', return_value=[]):
            response = sw_file.lint_open_documents({})
        self.assertTrue(response['ok'])
        self.assertEqual(response['data']['status'], 'cad_not_running')
        self.assertFalse(response['data']['cad_running'])

    def test_open_reports_if_a_document_already_had_a_visible_window(self):
        from solidworks_mcp import sw_file

        with tempfile.TemporaryDirectory() as folder:
            path = (Path(folder) / 'opened.sldprt').resolve()
            path.touch()
            for already_visible in (False, True):
                doc = document(path.name, path, visible=already_visible)
                app = app_with(doc)
                app.OpenDoc6 = Mock(return_value=doc)
                app.ActivateDoc3 = Mock(return_value=doc)
                with patch.object(sw_file, 'running_app', return_value=app):
                    opened = sw_file.open_document({'path': str(path)})
                self.assertTrue(opened['ok'])
                self.assertEqual(opened['data']['opened_new_window'], not already_visible)

    def test_cli_exit_codes_and_json(self):
        from solidworks_mcp import cli

        class Stdout(io.StringIO):
            def reconfigure(self, **_):
                pass

        for payload, code in (({'ok': True, 'data': {'status': 'clean'}}, 0),
                              ({'ok': True, 'data': {'status': 'cad_not_running'}}, 0),
                              ({'ok': False, 'data': {'status': 'violations'}}, 2),
                              ({'ok': False, 'message': 'COM unavailable'}, 1)):
            with self.subTest(code=code), patch.object(cli, 'dispatch', return_value=payload) as dispatch, \
                    patch.object(sys, 'argv', ['solidworks_mcp.cli', 'lint-documents']), redirect_stdout(Stdout()) as out:
                self.assertEqual(cli.main(), code)
                self.assertEqual(json.loads(out.getvalue()), payload)
                dispatch.assert_called_once_with('lint_open_documents', {})


AUDIT = Path(__file__).resolve().parents[1] / 'codex_hooks/coverage_audit.py'


def envelope(ok=True, **data):
    return {'ok': ok, 'data': data}


def window(title, path='', *, dirty=False):
    return {'title': title, 'path': str(path), 'dirty': dirty, 'visible': True,
            'document_key': str(path) or f'untitled:{title}'}


def receipt(docs=(), baseline=None, kept=(), exempt=()):
    return envelope(status='clean', cad_running=True, checked_at=time.time(), violations=[],
                    baseline_document_keys=baseline, visible_documents=list(docs),
                    kept=list(kept), exempt_baseline=list(exempt))


class HookWindowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.turn, self.call = 'turn', 0
        self.file('tools/solidworks-mcp/solidworks_mcp/ops.py', source="@tool('inspect', 'Inspect')\ndef inspect(args): pass\n")
        self.hook('UserPromptSubmit', prompt='Run a CAD job.')
        self.context = next((self.root / 'outputs/mcp-coverage-audit').glob('*.json'))

    def file(self, relative, payload=None, source=None):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source if source is not None else json.dumps(payload), encoding='utf-8')
        return str(path)

    def invoke(self, *args, expected=0, event=None):
        proc = subprocess.run([sys.executable, '-X', 'utf8', str(AUDIT), '--workspace', str(self.root), *map(str, args)],
                              input=json.dumps(event) if event else None, encoding='utf-8',
                              capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, expected, proc.stderr or proc.stdout)
        return json.loads(proc.stdout if expected != 1 else proc.stderr)

    def hook(self, kind, **kwargs):
        return self.invoke('hook', event={'hook_event_name': kind, 'session_id': 'session', 'turn_id': self.turn,
                                         'cwd': str(self.root), **kwargs})

    def post(self, name, response=None, inputs=None, **kwargs):
        self.call += 1
        return self.hook('PostToolUse', tool_name=name, tool_use_id=f'call-{self.call}',
                         tool_input=inputs or {}, tool_response=response, **kwargs)

    def mcp(self, name, response=None, inputs=None):
        return self.post('mcp__solidworks__' + name, response, inputs)

    def state(self):
        return self.invoke('status', '--context', self.context)

    def lint(self, expected=0):
        return self.invoke('lint-windows', '--context', self.context, expected=expected)

    def record(self, report, expected=0):
        path = self.file('window-lint.json', report)
        return self.invoke('record-window-lint', '--context', self.context, '--report', path, expected=expected)

    def test_created_and_opened_windows_resolve_through_save_keep_or_close(self):
        user = window('Original', dirty=True)
        temporary = window('Part2', dirty=True)
        self.mcp('list_open_documents', envelope(documents=[user]))
        self.mcp('open_document', envelope(document=user, opened_new_window=False))
        self.mcp('create_drawing', envelope(False, document=temporary, partial=True))
        first = self.lint(2)['violations']
        self.assertEqual([v['document_key'] for v in first], ['untitled:Part2'])
        saved_path = self.file('deliverable.sldprt', {})
        saved = window('Deliverable', saved_path)
        self.mcp('save_document', envelope(previous_document_key=temporary['document_key'], document=saved))
        summary = self.state()['document_hygiene']
        self.assertEqual([v['document_key'] for v in summary['violations']], [saved_path])
        self.assertFalse(summary['violations'][0]['dirty'])
        baseline = [user['document_key']]
        kept = [{'document_key': saved_path, 'reason': 'Deliverable'}]
        forged = receipt([user, saved], baseline + [saved_path], exempt=baseline + [saved_path])
        self.assertIn('baseline', self.record(forged, 1)['error'])
        clean = receipt([user, saved], baseline, kept, baseline)
        self.mcp('lint_open_documents', {'content': [{'type': 'text', 'text': json.dumps(clean)}]})
        self.assertEqual(self.lint()['lint_receipt']['kept'], kept)
        self.mcp('list_faces', envelope())
        self.assertEqual(self.lint()['status'], 'clean')
        self.mcp('close_document', envelope(closed=True, document_key=saved_path))
        self.assertFalse(self.lint()['tracked_documents'])

    def test_opaque_activity_requires_current_lint_and_invalidates_on_later_mutations(self):
        original = window('Original', dirty=True)
        self.mcp('list_open_documents', envelope(documents=[original]))
        self.post('exec_command', inputs={'cmd': "python -c \"app.OpenDoc6('copy.sldprt')\""})
        self.assertEqual(self.lint(2)['violations'][0]['rule'], 'unverified_opaque_activity')
        self.assertTrue(self.state()['document_hygiene']['opaque_window_activity'])
        baseline = [original['document_key']]
        self.assertIn('baseline', self.record(receipt(), 1)['error'])
        verified = receipt([original], baseline, exempt=baseline)
        self.assertEqual(self.record(verified)['lint_receipt']['source'], 'cli')
        self.mcp('run_script', envelope(), {'code': 'doc.EditRebuild3()'})
        self.assertEqual(self.lint(2)['status'], 'violations')
        self.assertIn('stale', self.record(verified, 1)['error'])
        self.mcp('run_script', envelope(), {'code': "call('open_document', path=work)"})
        self.record(receipt([original], baseline, exempt=baseline))
        self.assertEqual(self.lint()['status'], 'clean')

    def test_legacy_temp_open_and_stop_bound_apply_during_validation(self):
        owner = json.loads(self.context.read_text(encoding='utf-8'))
        owner['selected_work'] = {'proposal': {'id': 'p', 'candidates': [{'id': 'item'}]},
                                  'selection': {'selected_ids': ['item']},
                                  'tasks': {'item': {'status': 'progress'}}}
        self.context.write_text(json.dumps(owner), encoding='utf-8')
        owner_path = self.context
        self.turn = 'validation'
        self.hook('UserPromptSubmit', prompt='Verify with a copy.')
        self.context = next(p for p in self.context.parent.glob('*.json') if p != owner_path)
        plan = self.file('ops.json', [{'operation': 'Inspect', 'tool': 'inspect', 'status': 'covered',
                                      'reason': 'Read model.'}])
        self.invoke('preflight', '--context', self.context, '--operations', plan, '--validation-of', owner_path)
        scratch = str(self.root / 'scratch' / 'copy.sldprt')
        self.mcp('open_document', envelope(document=window('copy', scratch)))
        self.assertEqual(self.lint(2)['violations'][0]['document_key'], scratch)
        stop = self.hook('Stop', stop_hook_active=False)
        self.assertIn(scratch, stop['reason'])
        self.assertEqual(stop['decision'], 'block')
        warning = self.hook('Stop', stop_hook_active=True)
        self.assertNotIn(scratch, warning.get('reason', ''))
        self.assertIn(scratch, warning['systemMessage'])
        self.hook('Stop', stop_hook_active=True)
        bounded = self.hook('Stop', stop_hook_active=True)
        self.assertNotIn('decision', bounded)
        self.assertIn(scratch, bounded['systemMessage'])
        self.mcp('close_document', envelope(closed=True, document_key=scratch))
        self.assertEqual(self.lint()['status'], 'clean')
        stored_owner = json.loads(owner_path.read_text(encoding='utf-8'))
        self.assertNotIn('document_hygiene', stored_owner)
        self.assertTrue(stored_owner['validation_events'])

    def test_read_only_and_non_cad_calls_do_not_require_window_lint(self):
        self.post('exec_command', inputs={'cmd': 'git status'})
        self.assertEqual(self.hook('Stop'), {})
        self.mcp('list_faces', envelope())
        self.mcp('inspect', envelope())
        self.assertEqual(self.lint()['status'], 'not_required')

    def test_batch_copy_followed_by_opaque_script_requires_check(self):
        path = self.file('copy.sldprt', {})
        self.mcp('copy_part_document', envelope(path=path, copied=True))
        self.assertEqual(self.lint()['status'], 'clean')
        self.post('functions.exec', inputs={'code': (
            'const out = await Promise.all([tools.mcp__solidworks__run_script({code: "verify()"}), '
            'tools.mcp__solidworks__list_faces({})]); text(out);'
        )})
        self.assertEqual(self.lint(2)['violations'][0]['rule'], 'unverified_opaque_activity')


if __name__ == '__main__':
    unittest.main()
