import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from solidworks_mcp import sw_file
from solidworks_mcp.step_intersections import inspect_step


def sheet_step(flag, *, crossing):
    profile = [(0, 0), (2, 3), (-1, 3), (1, 0)] if crossing else [
        (0, 0), (0, 3), (1, 3), (1, 0)]
    points = "\n".join(f"#{i+4*z} = CARTESIAN_POINT('',({x}.,{y}.,{z}.));"
                       for z in (0, 1) for i, (x, y) in enumerate(profile, 1))
    return f"""ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('test; ''#30'' /* is text */'),'2;1');
FILE_NAME('sample.stp','2026-01-01T00:00:00',(''),(''),'','','');
FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));
ENDSEC;
DATA;
#9=B_SPLINE_CURVE_WITH_KNOTS('profile',3,(#1,#2,#3,#4),.UNSPECIFIED.,.F.,{flag},
(4,4),(0.,1.),.UNSPECIFIED.);
#10=(BOUNDED_SURFACE() B_SPLINE_SURFACE(3,1,((#1,#5),(#2,#6),(#3,#7),(#4,#8)),
.UNSPECIFIED.,.F.,.F.,{flag}) B_SPLINE_SURFACE_WITH_KNOTS((4,4),(2,2),
(0.,1.),(0.,1.),.UNSPECIFIED.) GEOMETRIC_REPRESENTATION_ITEM()
RATIONAL_B_SPLINE_SURFACE(((1.,1.),(1.,1.),(1.,1.),(1.,1.)))
REPRESENTATION_ITEM('') SURFACE());
/* #11=B_SPLINE_CURVE(); */
{points}
ENDSEC;
END-ISO-10303-21;""".encode("ascii")


class StepIntersectionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name).resolve() / "sample.STP"

    def test_intersections_do_not_depend_on_the_flag(self):
        for flag, count in ((".T.", 0), (".F.", 2), (".U.", 0)):
            with self.subTest(flag=flag):
                data = sheet_step(flag, crossing=True)
                self.path.write_bytes(data)
                report = inspect_step(self.path)
                self.assertEqual(report["intersections"], 2, report)
                self.assertEqual(report["disagreements"], count)
                self.assertEqual(report["disagreement_ids"]["geometry_only"],
                                 ["#9", "#10"] if flag == ".F." else [])
                self.assertEqual(report["status"], "review")
                for item in report["findings"]:
                    a, b = item["normalized_parameters"]
                    self.assertAlmostEqual(abs(a[0]-b[0]), math.sqrt(.6))
                self.assertEqual(self.path.read_bytes(), data)

    def test_false_flags_and_missing_geometry(self):
        sample = sheet_step(".T.", crossing=False)
        self.path.write_bytes(sample)
        report = inspect_step(self.path)
        self.assertEqual(report["disagreements"], 2)
        self.assertEqual(report["disagreement_ids"]["flag_only"], ["#9", "#10"])
        self.assertEqual(report["intersections"], 0)
        self.path.write_bytes(sample.replace(b"#1,", b"#123,"))
        report = inspect_step(self.path)
        self.assertEqual(report["status"], "inconclusive")
        self.assertEqual(report["unresolved"], 2)
        self.assertEqual(report["disagreements"], 0)

    def test_export_contract(self):
        args = {"path": str(self.path)}
        with (patch.object(sw_file, "active_document", return_value=(None, object())),
              patch.object(sw_file, "OUTPUT_ROOT", self.path.parent.resolve()),
              patch.object(sw_file, "clear_selection"),
              patch.object(sw_file, "_save_as", return_value=True) as save):
            self.assertEqual(sw_file.export_document(args)["data"], args)
            args["check_self_intersections"] = True
            rejected = sw_file.export_document(dict(args, path="other.stl"))
            self.assertFalse(rejected["ok"])
            save.assert_called_once()
            save.side_effect = lambda doc, path: bool(Path(path).write_bytes(b"truncated"))
            with self.assertLogs(sw_file.logger, level="ERROR"):
                response = sw_file.export_document(args)
            self.assertTrue(response["ok"])
            self.assertEqual(response["data"]["self_intersections"]["status"], "inconclusive")
            save.side_effect = None
            save.return_value = False
            self.assertFalse(sw_file.export_document(dict(args, path="failed.step"))["ok"])
