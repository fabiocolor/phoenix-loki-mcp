"""Phoenix-free tests. The help excerpt is captured; auto-fix measurements are synthetic."""

import base64
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import Mock, patch

from phoenix_loki_mcp import win_py
from phoenix_loki_mcp.config import TargetRegistry, TargetSpec
from phoenix_loki_mcp.library import Phoenix
from phoenix_loki_mcp.phoenix import PhoenixClient
from phoenix_loki_mcp.tools import ToolDispatcher

HELP = (Path(__file__).parent / "fixtures" / "phoenix_2026_4_007_help_excerpt.txt").read_text().splitlines()
GPU_LINES = [line for line in HELP if line.startswith("[")] + [
    " [gpuPipeline] start", "[VRAM_BUDGET] active", "[POOL_ALLOC] active", "[RESIDENCY] active",
    "\x1b[33m[GPUCAPS]\x1b[0m mock colour",
]
EXPORT_LINE = r'--composition "Reel 1" --export "D:\Exports\With Spaces\frame%07d.dpx"'


def proc_result(lines=(), code=0):
    return {"lines": list(lines), "exit_code": code, "cleaned_testlock_pids": [], "duration_seconds": 0}


class TestPhoenixWorker(unittest.TestCase):
    def setUp(self):
        self.exe = r"C:\Phoenix\phoenix_finish.exe"
        self.help = HELP
        self.project_lines = ["1: Film (online) - D:\\Film"]
        self.composition_lines = ["1: Reel 1"]
        self.lock_code = 0
        resolve = patch.object(win_py, "_resolve_phoenix_exe", return_value=self.exe)
        invoke = patch.object(win_py, "_invoke_phoenix", side_effect=self.invoke)
        self.resolve = resolve.start()
        self.invoke_mock = invoke.start()
        self.addCleanup(resolve.stop)
        self.addCleanup(invoke.stop)
        self.batch = {
            "user": "Default", "mode": "export", "flag": "--export-batch",
            "prefix_args": ["--project", "Film"], "content": EXPORT_LINE + "\n", "command_count": 1,
        }
        self.auto_fix = {
            "arguments": ["--user", "Default", "--project", "Film", "--composition", "Reel 1",
                          "--auto-fix", "apply", "source", "--record-in", "0", "--length", "24"],
            "require_unlocked": False, "auto_fix_target": ["Default", "Film", "Reel 1"],
        }

    def invoke(self, exe, args, **kwargs):
        self.assertEqual(exe, self.exe)
        if args == ["--testlock"]:
            return proc_result(code=self.lock_code)
        if args == ["--help"]:
            return proc_result(self.help)
        if args[-1] == "--list":
            return proc_result(self.composition_lines if "--project" in args else self.project_lines)
        if "--export-batch" in args:
            self.tempfile = Path(args[-1])
            self.assertEqual(self.tempfile.read_text(), EXPORT_LINE + "\n")
        return proc_result(["[AUTOFIX] frame=0"])

    def argv(self):
        return [call.args[1] for call in self.invoke_mock.call_args_list]

    def test_old_versions_refused_before_operation(self):
        for version in ("2026.3", "2025.4"):
            self.help = [f"Phoenix Finish {version}", "--export PATH", "--batch-file <file>"]
            for feature, run, payload in (
                ("--auto-fix", win_py.act_run_cli, self.auto_fix),
                ("--export-batch", win_py.act_run_batch, self.batch),
            ):
                with self.subTest(version=version, feature=feature):
                    self.invoke_mock.reset_mock()
                    with self.assertRaisesRegex(ValueError, rf"{feature} requires Phoenix Finish 2026\.4"):
                        run({**payload, "phoenix_version": version})
                    self.assertEqual(self.argv(), [["--testlock"], ["--help"]])
                    self.resolve.assert_called_with("", version, "phoenix")

    def test_existing_commands_skip_probe(self):
        win_py.act_run_cli({"arguments": ["--list"]})
        self.assertEqual(self.argv(), [["--testlock"], ["--list"]])
        self.invoke_mock.reset_mock()
        for flag in ("--batch-file", "--ops-file"):
            self.assertTrue(win_py.act_run_batch({**self.batch, "flag": flag})["ok"])
        self.assertNotIn(["--help"], self.argv())

    def test_export_single_process_and_file_cleanup(self):
        self.assertTrue(win_py.act_run_batch(self.batch)["ok"])
        self.assertEqual(self.argv()[:2], [["--testlock"], ["--help"]])
        self.assertEqual(len(self.argv()), 3)
        self.assertEqual(self.argv()[-1][:-1], ["--user", "Default", "--project", "Film", "--export-batch"])
        self.assertFalse(self.tempfile.exists())

    def test_apply_requires_lock_even_if_raw_opted_out(self):
        self.lock_code = 1
        with self.assertRaisesRegex(RuntimeError, "lock active"):
            win_py.act_run_cli(self.auto_fix)
        self.assertEqual(self.argv(), [["--testlock"]])

    def test_apply_targets_existing_composition(self):
        self.assertTrue(win_py.act_run_cli(self.auto_fix)["ok"])
        self.assertEqual(self.argv()[-1], self.auto_fix["arguments"])
        self.assertIn(["--user", "Default", "--project", "Film", "--list"], self.argv())
        self.project_lines = ["1: Film (offline) - D:\\Film"]
        self.invoke_mock.reset_mock()
        with self.assertRaisesRegex(ValueError, "existing online project"):
            win_py.act_run_cli(self.auto_fix)
        self.assertEqual(self.argv()[-1], ["--user", "Default", "--list"])
        self.project_lines = ["1: Film (online) - D:\\Film"]
        self.composition_lines = ["1: Reel 2"]
        self.invoke_mock.reset_mock()
        with self.assertRaisesRegex(ValueError, "existing composition"):
            win_py.act_run_cli(self.auto_fix)
        self.assertEqual(self.argv()[-1], ["--user", "Default", "--project", "Film", "--list"])


class TestPhoenixSurface(unittest.TestCase):
    def setUp(self):
        self.client = PhoenixClient(TargetSpec(name="lab"))
        self.client.transport = Mock()
        self.client.transport.use_python.return_value = True

    def test_script_and_dispatch_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = TargetRegistry(Path(tmp) / "targets.json")
            registry.upsert(TargetSpec(name="lab"), set_default=True)
            phoenix = Phoenix(ToolDispatcher(registry))
            args = phoenix.auto_fix("Film", "Reel 1", source=True, record_in=0, length=24, dry_run=True)["arguments"]
            self.assertEqual(args, ["--project", "Film", "--composition", "Reel 1",
                                    "--auto-fix", "source", "--record-in", "0", "--length", "24"])
            self.assertIn("apply", phoenix.auto_fix("Film", "Reel 1", apply=True, dry_run=True)["arguments"])
            result = phoenix.batch(["", " # comment", EXPORT_LINE], mode="export", project="Film", dry_run=True)
            self.assertEqual(result["batch_content"], EXPORT_LINE + " --export-mode single\n")
            self.assertEqual(result["command_count"], 1)
            self.assertEqual(result["prefix_arguments"], ["--project", "Film"])
        with self.assertRaisesRegex(ValueError, "start with --composition"):
            self.client.run_batch(["--export path"], project="Film", mode="export")
        with self.assertRaisesRegex(ValueError, "booleans"):
            self.client.auto_fix("Film", "Reel 1", apply="false")
        self.client.transport.use_python.assert_not_called()

    def test_export_defaults_each_line_and_preserves_explicit_modes(self):
        path = r'--composition "Other --export-mode" --export "D:\Folder With Spaces\$f.dpx" --frame-padding 7'
        multi = EXPORT_LINE + " --export-mode multi --multi-mode visible-src"
        single = EXPORT_LINE + " --export-mode single"
        commands = [path, multi, single]
        expected = "\n".join([path + " --export-mode single", multi, single]) + "\n"

        preview = self.client.run_batch(commands, project="Film", mode="export")
        self.assertEqual(preview["batch_content"], expected)
        self.assertEqual(commands, [path, multi, single])

        self.client.transport.run_win_py.return_value = {"ok": True, "lines": []}
        self.client.run_batch(commands, project="Film", mode="export", dry_run=False)
        self.assertEqual(self.client.transport.run_win_py.call_args.args[1]["content"], expected)

        self.client.transport.use_python.return_value = False
        self.client.transport.run_powershell_json.return_value = {"ok": True, "lines": []}
        self.client.run_batch(commands, project="Film", mode="export", dry_run=False)
        script = self.client.transport.run_powershell_json.call_args.args[0]
        encoded = re.search(r"FromBase64String\('([^']+)'\)", script).group(1)
        self.assertEqual(base64.b64decode(encoded).decode("utf-8"), expected)

    def test_diagnostics_filtered_before_tail_for_both_transports(self):
        for use_python in (True, False):
            with self.subTest(use_python=use_python):
                self.client.transport.use_python.return_value = use_python
                lines = ["1: Film (online)"] + GPU_LINES * 60
                self.client.transport.run_win_py.return_value = proc_result(lines) | {"ok": True}
                self.client.transport.run_powershell_json.return_value = proc_result(lines) | {"ok": True}
                self.assertEqual(self.client.list_items("projects")["count"], 1)
                batch = self.client.run_batch([EXPORT_LINE], project="Film", mode="export", dry_run=False)
                self.assertEqual(batch["lines"], ["1: Film (online)"])
                if not use_python:
                    script = self.client.transport.run_powershell_json.call_args.args[0]
                    self.assertIn("Assert-PhoenixCliFeatures -Executable $exe -Arguments @('--export-batch')", script)
                    self.assertLess(script.index("$lockCheck ="), script.index("[IO.File]::WriteAllBytes($bf"))
                    self.assertIn("Remove-Item -LiteralPath $bf", script)

    def test_autofix_results_include_earlier_measurements_and_free_text(self):
        lines = [
            '[AUTOFIX] frame=0 amount=1.2e-3 effect="DVO Example" token=hidden',
            *GPU_LINES,
            *["progress"] * 310,
            "[AUTOFIX] No recommendation for this clip",
        ]
        self.client.transport.run_win_py.return_value = proc_result(lines) | {"ok": True}
        result = self.client.auto_fix("Film", "Reel 1")
        self.assertEqual(result["autofix"][0]["fields"],
                         {"frame": 0, "amount": 0.0012, "effect": "DVO Example", "token": "[REDACTED]"})
        self.assertEqual(result["autofix"][1], {"message": "No recommendation for this clip", "fields": {}})
        self.assertEqual(len(result["lines"]), 300)
        payload = self.client.transport.run_win_py.call_args.args[1]
        self.assertNotIn("apply", payload["arguments"])
        self.assertTrue(payload["require_unlocked"])
