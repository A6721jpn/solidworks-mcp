import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import win32api

from solidworks_mcp import sw_file


class BodyFolderTests(unittest.TestCase):
    def test_counts_hidden_bodies_without_enumeration(self):
        def folder(kind, count, following):
            return SimpleNamespace(GetTypeName2=kind, GetSpecificFeature2=SimpleNamespace(GetBodyCount=count),
                                   GetNextFeature=following)
        sheets = folder('SurfaceBodyFolder', 2501, None)
        solids = folder('SolidBodyFolder', 1, sheets)
        self.assertEqual(sw_file._folder_body_counts(SimpleNamespace(FirstFeature=solids)), (1, 2501))
        self.assertEqual(sw_file._folder_body_counts(SimpleNamespace(FirstFeature=sheets)), (0, 2501))
        self.assertEqual(sw_file._folder_body_counts(SimpleNamespace(FirstFeature=None)), (0, 0))


class StepReferenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='STEP reference ')
        self.addCleanup(folder.cleanup)
        self.step = Path(folder.name) / 'source.STP'
        self.step.touch()
        self.args = {'expected_document_path': 'untitled:Part1', 'step_path': str(self.step)}
        self.doc = Mock()
        self.doc.IsOpenedReadOnly = Mock(spec=lambda: False, return_value=False)
        self.doc.SketchManager.ActiveSketch = None
        self.doc.SelectionManager.GetSelectedObjectCount2.return_value = 0
        patches = ExitStack()
        self.addCleanup(patches.close)
        self.counts = patches.enter_context(patch.object(sw_file, '_folder_body_counts', side_effect=[(1, 0), (1, 3)]))
        self.doc.GetDependencies2.side_effect = [None, ('source', str(self.step))]
        self.doc.InsertImportedFeature.return_value = SimpleNamespace(Name='Imported1', Is3DInterconnectFeature=True)
        self.guard = patches.enter_context(patch.object(sw_file, 'require_document_path', return_value=(None, self.doc)))

    def call(self):
        return sw_file.insert_step_reference(self.args)

    def test_links_one_feature_and_counts_only_new_bodies(self):
        result = self.call()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['data'], dict(reference_path=str(self.step), feature_name='Imported1',
                                              added_solid_bodies=0, added_sheet_bodies=3))
        self.guard.assert_called_once_with('untitled:Part1', 1)
        self.doc.InsertImportedFeature.assert_called_once()
        self.doc.Save3.assert_not_called()

    def test_rejects_bad_path_before_touching_cad(self):
        for invalid in ['file.stp', str(self.step.with_suffix('.sldprt')), str(self.step.with_stem('absent'))]:
            with self.subTest(invalid=invalid):
                self.args['step_path'] = invalid
                self.assertFalse(self.call()['ok'])
        self.guard.assert_not_called()

    def test_existing_link_refused_before_insert(self):
        self.doc.GetDependencies2.side_effect = [('source', str(self.step))]
        self.assertFalse(self.call()['ok'])
        self.doc.InsertImportedFeature.assert_not_called()

    def test_short_dependency_path_is_the_same_step(self):
        short = win32api.GetShortPathName(str(self.step))
        if Path(short) == self.step.resolve():
            self.skipTest('8.3 path names are disabled on this volume')
        self.doc.GetDependencies2.side_effect = [('source', short)]
        result = self.call()
        self.assertIn('already directly references', result['message'])
        self.doc.InsertImportedFeature.assert_not_called()

    def test_wrong_document_cannot_insert(self):
        self.guard.side_effect = RuntimeError('Active document mismatch')
        with self.assertRaisesRegex(RuntimeError, 'mismatch'):
            self.call()
        self.doc.InsertImportedFeature.assert_not_called()

    def test_open_sketch_leaves_target_untouched(self):
        self.doc.SketchManager.ActiveSketch = object()
        self.assertFalse(self.call()['ok'])
        self.doc.InsertImportedFeature.assert_not_called()

    def test_read_only_and_preselection_leave_target_untouched(self):
        for readonly, count in [(True, 0), (False, 1)]:
            with self.subTest(readonly=readonly, count=count):
                self.doc.IsOpenedReadOnly.return_value = readonly
                self.doc.SelectionManager.GetSelectedObjectCount2.return_value = count
                self.assertFalse(self.call()['ok'])
                self.doc.InsertImportedFeature.assert_not_called()

    def test_missing_or_wrong_link_after_insert_is_partial_failure(self):
        for refs in [None, ('other', str(self.step.with_name('other.step'))), ('unpaired',)]:
            with self.subTest(refs=refs):
                self.counts.side_effect = [(0, 0)]
                self.doc.GetDependencies2.side_effect = [None, refs]
                result = self.call()
                self.assertFalse(result['ok'])
                self.assertTrue(result['data']['may_have_changes'])
        self.doc.Save3.assert_not_called()

    def test_unlinked_import_and_empty_result_are_not_success(self):
        for linked in (False, True):
            with self.subTest(linked=linked):
                self.doc.InsertImportedFeature.return_value.Is3DInterconnectFeature = linked
                self.counts.side_effect = [(0, 0), (0, 0)]
                self.doc.GetDependencies2.side_effect = [None, ('source', str(self.step))]
                result = self.call()
                self.assertFalse(result['ok'])
                self.assertTrue(result['data']['may_have_changes'])
