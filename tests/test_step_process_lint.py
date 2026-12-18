"""Offline checks for the STEP process and fixture-fit command."""
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from solidworks_mcp import step_process_lint as lint


class StepProcessLintTests(unittest.TestCase):
    def test_invalid_declaration(self):
        for option in ('--process', '--construction', '--stage'):
            with self.subTest(option=option), redirect_stderr(StringIO()) as err:
                with self.assertRaises(SystemExit) as exc:
                    lint.main(['part.step', option, 'unknown'])
                self.assertEqual(exc.exception.code, 2)
                self.assertIn(option, err.getvalue())

    def test_missing_part_and_mate(self):
        with tempfile.TemporaryDirectory() as folder:
            part = Path(folder) / 'part.step'
            with redirect_stderr(StringIO()) as err:
                self.assertEqual(lint.main([str(part)]), 2)
            self.assertIn('STEP file not found', err.getvalue())
            part.touch()
            with redirect_stderr(StringIO()) as err:
                self.assertEqual(lint.main([str(part), '--mate', str(part.with_name('mate.step'))]), 2)
            self.assertIn('Mate STEP file not found', err.getvalue())

    def test_normal_and_degenerate_vectors(self):
        normal = lint._cross((3, 0, 0), (0, 4, 0))
        self.assertEqual(lint._unit(normal), (0, 0, 1))
        self.assertEqual(lint._unit((0, 0, 0)), (0, 0, 0))
        self.assertEqual(lint._dot(normal, (1, 1, 0)), 0)

    @unittest.skipUnless(find_spec('OCP'), 'Optional OCP geometry dependency')
    def test_box_passes_and_overlapping_mate_fails(self):
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
        from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

        with tempfile.TemporaryDirectory() as folder:
            part = str(Path(folder) / 'box.step')
            writer = STEPControl_Writer()
            writer.Transfer(BRepPrimAPI_MakeBox(10, 10, 10).Shape(), STEPControl_AsIs)
            writer.Write(part)
            args = [part, '--process', 'cnc_milling', '--stage', 'production', '--json']
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(lint.main(args), 0, out.getvalue())
            self.assertTrue(json.loads(out.getvalue())['passed'])
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(lint.main(args + ['--mate', part]), 1, out.getvalue())
            fit = json.loads(out.getvalue())['mate_fit']
            self.assertAlmostEqual(fit['interferences'][0]['overlap_volume_mm3'], 1000)
