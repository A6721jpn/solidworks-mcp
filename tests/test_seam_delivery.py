"""Offline coverage of the seam and interior gate and its delivery boundary."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from solidworks_mcp import sw_seam_gate as gate


def _spec(offsets=(.25, .5, .75), peak=.2, waviness=.03):
    return {"seams": [{
        "name": "arm root",
        "points_mm": [[0, 2, 0], [0, 3, 0], [0, 4, 0]],
        "continuity": "G2",
        "position_tolerance_mm": .005,
        "angle_tolerance_deg": .03,
        "curvature_tolerance_per_mm": .001,
        "interior": {"direction": [1, 0, 0], "offsets_mm": list(offsets),
                     "peak_curvature_limit_per_mm": peak, "waviness_limit_per_mm": waviness},
    }]}


def _report(shape, spec, limit=1.):
    edge = SimpleNamespace(GetClosestPointOn=lambda x, y, z: (0, y, 0, 0, 0))

    def face(sign, evaluate):
        surface = SimpleNamespace(
            GetClosestPointOn=lambda x, y, z: (x, y, 0, x, y),
            EvaluateAtPoint=lambda x, y, z: (0, 0, 1, 1, 0, 0, 0, 1, 0, 1000*evaluate(x*1000), 0),
        )
        return SimpleNamespace(
            GetSurface=lambda: surface,
            FaceInSurfaceSense=lambda: False,
            GetEdges=lambda: [edge],
            GetBox=lambda: (min(0, sign*limit)/1000, 0, 0, max(0, sign*limit)/1000, .01, 0),
            GetClosestPointOn=lambda x, y, z: (sign*max(0., min(limit/1000, sign*x)), y, 0, x, y),
        )

    faces = [face(-1., lambda x: 0.), face(1., shape)]
    edge.GetTwoAdjacentFaces2 = lambda: faces
    body = SimpleNamespace(GetFaces=lambda: faces)
    doc = SimpleNamespace(GetBodies2=lambda kind, visible: [body])
    app = SimpleNamespace(IsSame=lambda a, b: int(a is b))
    return gate._report(app, doc, gate._requests(spec))[0]


class SeamDeliveryTests(unittest.TestCase):
    def test_one_scan_matches_shared_edges_but_rejects_distinct_overlaps_and_misses(self):
        reads = []
        faces = []

        def edges(side):
            reads.append(side)
            return [SimpleNamespace(
                key=key, GetTwoAdjacentFaces2=lambda: faces,
                GetClosestPointOn=lambda x, y, z, at=at: (at, y, 0.),
            ) for key, at in enumerate((0., .001, .001, .002))]

        for side in (0, 1):
            faces.append(SimpleNamespace(
                key=side, GetBox=lambda: (0., 0., 0., .002, .01, 0.),
                GetEdges=lambda side=side: edges(side),
            ))
        app = SimpleNamespace(IsSame=lambda a, b: int(a.key == b.key))
        doc = SimpleNamespace(GetBodies2=lambda *_: [SimpleNamespace(GetFaces=lambda: faces)])
        spec = {"seams": [dict(name=str(x), points_mm=[[x, y, 0] for y in (1, 2, 3)],
                               continuity="G1", position_tolerance_mm=.005, angle_tolerance_deg=.01)
                          for x in (2, 1, .5, 0)]}
        with patch.object(gate, "_measure", return_value=(0., None)):
            rows = gate._report(app, doc, gate._requests(spec))
        self.assertEqual([row["name"] for row in rows], ["2", "1", "0.5", "0"])
        self.assertEqual([row["status"] for row in rows], ["pass", "unmeasured", "unmeasured", "pass"])
        self.assertEqual([row.get("reason") for row in rows[1:3]], ["edge ambiguous", "edge missing"])
        self.assertEqual([len(row["samples"]) for row in rows], [3, 0, 0, 3])
        self.assertCountEqual(reads, [0, 1])

    def test_monotone_interior_passes_but_peak_and_reversal_are_detected(self):
        good = _report(lambda x: .1*x, _spec())
        self.assertEqual(good["status"], "pass")
        self.assertAlmostEqual(good["samples"][0]["interior"]["peak_curvature_per_mm"], .075)
        self.assertEqual(good["samples"][0]["interior"]["waviness_per_mm"], 0.)
        peaked = _report(lambda x: .5*x, _spec())
        self.assertEqual(peaked["status"], "fail")
        self.assertAlmostEqual(peaked["samples"][0]["interior"]["peak_curvature_per_mm"], .375)
        wavy = _report(lambda x: .4*x if x <= .25 else .15-.2*x, _spec())
        self.assertEqual(wavy["status"], "fail")
        self.assertAlmostEqual(wavy["samples"][0]["interior"]["waviness_per_mm"], .1)

    def test_missing_interior_fails_closed_and_the_original_spec_still_works(self):
        spec = _spec()
        unmeasured = _report(lambda x: .1*x, spec, limit=.6)
        self.assertEqual(unmeasured["status"], "unmeasured")
        self.assertIn("leaves the trimmed face", unmeasured["samples"][0]["interior"]["error"])
        del spec["seams"][0]["interior"]
        original = _report(lambda x: .1*x, spec, limit=.6)
        self.assertEqual(original["status"], "pass")
        self.assertNotIn("interior", original["samples"][0])

    @patch("solidworks_mcp.design_record.verified_review", return_value=({}, {"configuration": "Default"}))
    def test_delivery_publishes_only_the_checked_snapshot(self, reviewed):
        with TemporaryDirectory() as directory:
            source = Path(directory, "trial.SLDPRT")
            destination = Path(directory, "released.SLDPRT")
            source.write_bytes(b"untouched until inspection")
            with patch.object(gate, "check_saved_seams", return_value={"ok": False}):
                report = gate.deliver_part(source, destination, _spec())
            self.assertFalse(report["delivered"])
            self.assertFalse(destination.exists())

            def success(staged, spec):
                self.assertEqual(staged.read_bytes(), b"untouched until inspection")
                source.write_bytes(b"changed after staging")
                return {"ok": True, "configuration": "Default"}

            with patch.object(gate, "check_saved_seams", side_effect=success):
                report = gate.deliver_part(source, destination, _spec())
            self.assertTrue(report["delivered"])
            self.assertEqual(destination.read_bytes(), b"untouched until inspection")
            with self.assertRaises(FileExistsError):
                gate.deliver_part(source, destination, _spec())

    @patch("solidworks_mcp.design_record.verified_review", return_value=({}, {"configuration": "Default"}))
    def test_delivery_race_cannot_replace_a_destination_created_during_inspection(self, reviewed):
        with TemporaryDirectory() as directory:
            source = Path(directory, "trial.SLDPRT")
            destination = Path(directory, "released.SLDPRT")
            source.write_bytes(b"incoming")

            def concurrent_release(staged, spec):
                destination.write_bytes(b"other release")
                return {"ok": True, "configuration": "Default"}

            with patch.object(gate, "check_saved_seams", side_effect=concurrent_release):
                with self.assertRaises(FileExistsError):
                    gate.deliver_part(source, destination, _spec())
            self.assertEqual(destination.read_bytes(), b"other release")
