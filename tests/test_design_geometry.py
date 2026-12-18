"""Behavioral checks for geometry findings and delivery of a saved revision."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from solidworks_mcp.design_geometry import inspect_geometry
from solidworks_mcp import sw_design_review as bridge, sw_seam_gate
from tests.test_design_guard import inspected_pair


class PartReviewTests(unittest.TestCase):
    def test_changes_detected_independently_of_feature_names(self):
        def land(name, h, normal=(0, 0, 1), width=2.):
            return dict(id=name, kind="plane", changed=True, area_mm2=1., feature="organized",
                        normal=normal, width_mm=width, origin_mm=(0, 0, h))
        faces = [land("base", 0), land("duplicate", 0), land("top", .055),
                 land("neck", 0, (1, 0, .002), .005)]
        joints = [{"faces": p, "angle_deg": a} for p, a in
                  ((["base", "duplicate"], 0), (["base", "neck"], 90), (["neck", "top"], 90))]
        steps = [dict(feature="organized", type="Boss", refill_mm3=.025, local_addition=True)]
        flags = inspect_geometry(faces, joints, steps, [0, 0, 1])
        self.assertEqual({item["code"] for item in flags},
                         {"refill", "local_pad", "split_surface", "tiny_step", "draft", "thin_face"})

    def test_approved_face_is_explainable_and_evidence_is_rechecked_at_delivery(self):
        with TemporaryDirectory() as directory, patch.object(bridge, "OUTPUT_ROOT", Path(directory).resolve() / "outputs"):
            root = Path(directory).resolve()
            part = root / "revised.SLDPRT"
            part.write_bytes(b"design")
            key, folder, _ = inspected_pair(root, part)
            args = {"part": str(part), "review_id": key}
            self.assertTrue(bridge.review_part_design(args)["ok"])
            result = bridge.explain_part_face(dict(args, face="side"))
            self.assertEqual(result["data"]["explanation"]["purpose"], "Locate outer race")
            self.assertFalse(bridge.explain_part_face(dict(args, face="deleted"))["ok"])
            dst = root / "delivery.SLDPRT"
            spec = {"review_id": key, "seams": []}
            with patch("solidworks_mcp.sw_core.OUTPUT_ROOT", bridge.OUTPUT_ROOT), patch.object(
                    sw_seam_gate, "check_saved_seams", return_value={"ok": True, "configuration": "Default"}):
                with self.assertRaises(ValueError):
                    sw_seam_gate.deliver_part(part, dst, {"seams":[]})
                self.assertFalse(dst.exists())
                self.assertTrue(sw_seam_gate.deliver_part(part, dst, spec)["delivered"])
                intent = json.loads((folder / "intent.json").read_text(encoding="utf-8"))
                intent["groups"].pop()
                (folder / "intent.json").write_text(json.dumps(intent))
                with self.assertRaises(ValueError):
                    sw_seam_gate.deliver_part(part, root / "stale.SLDPRT", spec)
                self.assertFalse(bridge.review_part_design(args)["ok"])
                (folder / "after.png").write_bytes(b"unrelated image")
                with self.assertRaises(ValueError):
                    bridge.review_part_design(args)
