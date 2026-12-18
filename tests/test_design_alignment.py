from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
AUDIT = REPO_ROOT / 'codex_hooks' / 'coverage_audit.py'


class DesignAlignmentGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        pkg = self.root / 'tools/solidworks-mcp/solidworks_mcp'
        pkg.mkdir(parents=True)
        (pkg / 'sample.py').write_text(
            "def tool(name, desc=''):\n"
            "    return lambda fn: fn\n"
            "@tool('list_faces', 'Read faces')\n"
            "def list_faces(): pass\n"
            "@tool('boss_extrude', 'Extrude')\n"
            "def boss_extrude(): pass\n"
            "@tool('run_script', 'Run script')\n"
            "def run_script(): pass\n",
            encoding='utf-8',
        )

    def tearDown(self):
        self.temp.cleanup()

    def cli(self, *args, event=None, ok=True):
        proc = subprocess.run(
            [sys.executable, '-X', 'utf8', str(AUDIT), '--workspace', str(self.root), *args],
            input=json.dumps(event) if event is not None else None,
            text=True,
            encoding='utf-8',
            timeout=10,
            capture_output=True,
            check=False,
        )
        if ok:
            self.assertEqual(proc.returncode, 0, f'stderr={proc.stderr}\nstdout={proc.stdout}')
            return json.loads(proc.stdout)
        self.assertNotEqual(proc.returncode, 0)
        return proc.stderr

    def event(self, kind, *, session='s1', turn='t1', prompt=None, tool_name='exec_command', tool_input=None):
        ev = {
            'hook_event_name': kind,
            'cwd': str(self.root),
            'session_id': session,
            'turn_id': turn,
        }
        if prompt is not None:
            ev['prompt'] = prompt
        if kind in {'PreToolUse', 'PostToolUse'}:
            ev['tool_name'] = tool_name
            ev['tool_input'] = tool_input or {}
        return ev

    def write_json(self, rel, data):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        return str(p)

    def test_ambiguous_new_design_allows_reads_blocks_writes_and_unlocks_on_reply(self):
        # Turn 1: ambiguous new design prompt
        p1 = self.cli(
            'hook',
            event=self.event(
                'UserPromptSubmit',
                turn='t1',
                prompt='UpperFrameとTouchPadの剣山JIGをゼロから設計してみて。',
            ),
        )
        self.assertIn('DESIGN ALIGNMENT GATE ACTIVE', p1['hookSpecificOutput']['additionalContext'])

        # Prepare preflight so SolidWorks MCP tools are tested purely against the alignment gate
        ctx = next((self.root / 'outputs/mcp-coverage-audit').glob('*.json'))
        ops = self.write_json('scratch/ops.json', [
            {'operation': 'Read faces', 'status': 'covered', 'tool': 'list_faces', 'reason': 'ok'},
            {'operation': 'Extrude', 'status': 'covered', 'tool': 'boss_extrude', 'reason': 'ok'},
        ])
        self.cli('preflight', '--context', str(ctx), '--operations', ops)

        # Read-only MCP tool -> ALLOWED
        ro_mcp = self.cli(
            'hook',
            event=self.event('PreToolUse', turn='t1', tool_name='mcp__solidworks__list_faces'),
        )
        self.assertNotIn('permissionDecision', ro_mcp.get('hookSpecificOutput', {}))

        # Read-only Python STEP reader script -> ALLOWED
        ro_py = self.root / 'scratch/inspect_holes.py'
        ro_py.write_text('from OCP.STEPControl import STEPControl_Reader\nprint("read")\n', encoding='utf-8')
        ro_shell = self.cli(
            'hook',
            event=self.event('PreToolUse', turn='t1', tool_name='exec_command', tool_input={'cmd': 'python scratch/inspect_holes.py'}),
        )
        self.assertEqual(ro_shell, {})

        # SolidWorks MCP write tool -> DENIED
        wr_mcp = self.cli(
            'hook',
            event=self.event('PreToolUse', turn='t1', tool_name='mcp__solidworks__boss_extrude'),
        )
        self.assertEqual(wr_mcp['hookSpecificOutput']['permissionDecision'], 'deny')

        # Inline STEPControl_Writer -> DENIED
        wr_inline = self.cli(
            'hook',
            event=self.event(
                'PreToolUse',
                turn='t1',
                tool_name='exec_command',
                tool_input={'cmd': 'python -c "from OCP.STEPControl import STEPControl_Writer"'},
            ),
        )
        self.assertEqual(wr_inline['hookSpecificOutput']['permissionDecision'], 'deny')

        # External script containing STEPControl_Writer -> DENIED
        wr_py = self.root / 'scratch/build_jig.py'
        wr_py.write_text('from OCP.STEPControl import STEPControl_Writer\n', encoding='utf-8')
        wr_script = self.cli(
            'hook',
            event=self.event('PreToolUse', turn='t1', tool_name='exec_command', tool_input={'cmd': 'python scratch/build_jig.py'}),
        )
        self.assertEqual(wr_script['hookSpecificOutput']['permissionDecision'], 'deny')

        # Self-approval on Turn 1 without user reply -> REJECTED
        align_file = self.write_json('scratch/align.json', {
            'process': 'unspecified',
            'construction': 'integral',
            'stage': 'concept',
            'datum_direction': 'TouchPad outer dome',
        })
        self.cli('align', '--context', str(ctx), '--alignment', align_file, ok=False)

        # Turn 2: genuine user reply unlocks CAD writes
        p2 = self.cli(
            'hook',
            event=self.event('UserPromptSubmit', turn='t2', prompt='推奨案（CNC＋市販ピン圧入、TouchPad受け）で進めて'),
        )
        self.assertIn('unlocked', p2['hookSpecificOutput']['additionalContext'])

        # Prepare preflight on Turn 2 and verify writes are now ALLOWED
        ctx2, = (p for p in ctx.parent.glob('*.json') if p != ctx)
        confirmed = self.cli('align', '--context', str(ctx2), '--alignment', align_file)
        self.assertEqual(confirmed['status'], 'confirmed')
        self.cli('preflight', '--context', str(ctx2), '--operations', ops)
        wr_after = self.cli(
            'hook',
            event=self.event('PreToolUse', turn='t2', tool_name='mcp__solidworks__boss_extrude'),
        )
        self.assertNotIn('permissionDecision', wr_after.get('hookSpecificOutput', {}))
        wr_script_after = self.cli(
            'hook',
            event=self.event('PreToolUse', turn='t2', tool_name='exec_command', tool_input={'cmd': 'python scratch/build_jig.py'}),
        )
        self.assertEqual(wr_script_after, {})

    def test_simple_revision_and_process_specified_do_not_block(self):
        cases = [
            ('t_rev', '穴径を2.0mmから2.2mmに変更して再構築して'),
            ('t_drw', 'この図面をPDF出力して'),
            ('t_cnc', 'CNC切削で新規ブラケットをゼロから設計して'),
            ('t_ovr', '新規筐体をゼロから設計して。確認不要、仮定で進めて。'),
        ]
        for turn, prompt in cases:
            out = self.cli('hook', event=self.event('UserPromptSubmit', session='s2', turn=turn, prompt=prompt))
            self.assertNotIn('DESIGN ALIGNMENT GATE ACTIVE', out['hookSpecificOutput']['additionalContext'], msg=prompt)
            wr = self.cli(
                'hook',
                event=self.event(
                    'PreToolUse',
                    session='s2',
                    turn=turn,
                    tool_name='exec_command',
                    tool_input={'cmd': 'python -c "from OCP.STEPControl import STEPControl_Writer"'},
                ),
            )
            self.assertEqual(wr, {}, msg=prompt)


if __name__ == '__main__':
    unittest.main()
