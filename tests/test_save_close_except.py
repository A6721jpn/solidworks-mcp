"""Exercise the batch window policy without attaching to SOLIDWORKS."""

from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from solidworks_mcp import sw_file


class SaveCloseExceptTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.docs = []
        self.keep = [self.add_doc(name).GetPathName for name in
                     ("GO.SLDPRT", "NOGO.SLDPRT", "PASS.SLDASM")]
        self.app = SimpleNamespace(
            ActiveDoc=self.docs[-1], GetDocuments=lambda: list(self.docs),
            GetDocumentCount=lambda: len(self.docs), IsSame=lambda a, b: int(a is b),
            CloseDoc=Mock(side_effect=self.close),
        )

    def add_doc(self, name, dirty=False, visible=True):
        path = self.root / name
        path.touch()
        doc = SimpleNamespace(GetTitle=name, GetPathName=str(path),
                              GetType=2 if name.endswith(".SLDASM") else 1,
                              GetSaveFlag=dirty, Visible=visible, IsOpenedReadOnly=False)

        def save(*args):
            doc.GetSaveFlag = False
            return True

        doc.Save3 = Mock(side_effect=save)
        self.docs.append(doc)
        return doc

    def close(self, name):
        doc = next(d for d in self.docs if name in (d.GetTitle, d.GetPathName))
        self.assertFalse(doc.GetSaveFlag)
        self.docs.remove(doc)

    def invoke(self):
        with patch.object(sw_file, "running_app", return_value=self.app):
            return sw_file.save_close_except({"keep_document_keys": self.keep})

    def test_saves_then_closes_only_extra_visible_documents(self):
        extra = self.add_doc("old.SLDPRT", dirty=True)
        hidden = self.add_doc("reference.SLDPRT", visible=False)
        self.assertTrue(self.invoke()["ok"])
        extra.Save3.assert_called_once()
        self.app.CloseDoc.assert_called_once()
        self.assertEqual([d.GetPathName for d in self.docs], self.keep + [hidden.GetPathName])

    def test_failed_save_keeps_window_open(self):
        extra = self.add_doc("failed.SLDPRT", dirty=True)
        extra.Save3 = Mock(return_value=False)
        self.assertFalse(self.invoke()["ok"])
        extra.Save3.assert_called_once()
        self.app.CloseDoc.assert_not_called()

    def test_unknown_keep_key_stops_before_any_changes(self):
        extra = self.add_doc("old.SLDPRT", dirty=True)
        self.keep.append(str(self.root / "missing.SLDPRT"))
        self.assertFalse(self.invoke()["ok"])
        extra.Save3.assert_not_called()
        self.app.CloseDoc.assert_not_called()
