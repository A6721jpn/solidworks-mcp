import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from solidworks_mcp import sw_file


class AssemblyReferenceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        source, self.copy, old, new, other = [
            root / name for name in ("source.SLDASM", "copy.SLDASM", "old.SLDPRT", "new.SLDPRT", "other.SLDPRT")
        ]
        new.touch()
        self.args = dict(expected_document_path=str(source), path=str(self.copy),
                         old_reference_path=str(old), new_reference_path=str(new))
        self.before = ("old", str(old), "other", str(other))
        self.after = ("other", str(other), "new", str(new))
        self.app = SimpleNamespace(_FlagAsMethod=Mock(), GetOpenDocumentByName=Mock(return_value=None),
                                   GetDocumentDependencies2=Mock(side_effect=[self.before, self.after]),
                                   ReplaceReferencedDocument=Mock(return_value=True))
        self.doc = SimpleNamespace(GetPathName=str(source), GetSaveFlag=True)
        self.save = Mock(side_effect=self.save_copy)
        for p in (patch.object(sw_file, "OUTPUT_ROOT", root),
                  patch.object(sw_file, "require_document_path", return_value=(self.app, self.doc)),
                  patch.object(sw_file, "extension", return_value=SimpleNamespace(SaveAs=self.save))):
            p.start()
            self.addCleanup(p.stop)

    def save_copy(self, path, version, flags, *_):
        self.assertEqual((path, flags), (str(self.copy), 3))
        self.copy.touch()
        return True

    def test_only_copy_is_referenced_and_order_is_irrelevant(self):
        self.assertTrue(sw_file.replace_assembly_reference(self.args)["ok"])
        self.app.ReplaceReferencedDocument.assert_called_once_with(str(self.copy), self.before[1], self.after[3])

    def test_preserves_existing_destination(self):
        self.copy.touch()
        with self.assertRaises(RuntimeError):
            sw_file.replace_assembly_reference(self.args)
        self.save.assert_not_called()

    def test_wrong_target_is_not_replaced(self):
        self.app.GetDocumentDependencies2.side_effect = [self.after]
        self.assertFalse(sw_file.replace_assembly_reference(self.args)["ok"])
        self.app.ReplaceReferencedDocument.assert_not_called()

    def test_dropped_sibling_fails_verification(self):
        self.app.GetDocumentDependencies2.side_effect = [self.before, self.after[2:]]
        self.assertFalse(sw_file.replace_assembly_reference(self.args)["ok"])

    def test_dirty_flag_change_stops_before_replacement(self):
        self.doc.GetSaveFlag = iter([True, False]).__next__
        self.assertFalse(sw_file.replace_assembly_reference(self.args)["ok"])
        self.app.ReplaceReferencedDocument.assert_not_called()
