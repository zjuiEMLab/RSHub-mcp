"""Tests for stdout-safe RSHubExecutor wrapping `rshub` PyPI SDK."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Optional

from rshub_mcp.config import Settings
from rshub_mcp.contracts import ContractError
from rshub_mcp.executor import ExecutionError, RSHubExecutor, resolve_safe_output_dir, summarize_value


class _FakeLoader:
    def __init__(self, token, project_name, task_name, scenario_flag, algorithm, output_var, show_progress=False):
        self.project_name = project_name
        self.task_name = task_name

    def load_parameters(self) -> dict[str, Any]:
        return {"scenario_flag": "snow", "algorithm": "tri", "output_var": "tb", "fGHz": 37}

    def list_files(self) -> list[str]:
        return ["TB_fGHz37.h5"]

    def load_error_message(self) -> None:
        # Mirrors rshub 0.4.0 behavior: prints message and returns None!
        print("message: ValueError: invalid snow density")

    def load_outputs(
        self,
        filename: Optional[str] = None,
        fGHz: Optional[float] = None,
        inc_ang: Optional[float] = None,
        var: Optional[str] = None,
        download_path: Optional[str] = None,
    ) -> Any:
        if download_path is not None:
            Path(download_path).mkdir(parents=True, exist_ok=True)
            (Path(download_path) / "TB_fGHz37.h5").write_bytes(b"FAKE-H5")
            return None
        return {
            "inc_angle": [30.0, 40.0, 50.0],
            "TBv": [245.12345678901234, 248.5, 240.25],
            "TBh": [220.0, 215.5, 208.75],
        }


class _FakeSDK:
    load_file = _FakeLoader

    @staticmethod
    def run(data: dict[str, Any]) -> dict[str, Any]:
        print("stray SDK print that must never reach MCP stdout!")
        return {"result": "Job submitted!", "model": "DMRT TRI Passive"}

    @staticmethod
    def check_completion(token: str, project_name: str, task_name: str) -> dict[str, Any]:
        return {"task_status": "completed", "project_name": project_name, "task_name": task_name}

    @staticmethod
    def return_task_path(token: str, project_name: str, task_name: str) -> dict[str, Any]:
        return {"path": "uid123", "task_status": "completed", "error_message": None, "result": True}


class ExecutorTests(unittest.TestCase):
    def test_submit_suppresses_stdout_for_mcp_stdio_safety(self) -> None:
        executor = RSHubExecutor(Settings(), sdk_module=_FakeSDK())
        captured_stdout = io.StringIO()
        with redirect_stdout(captured_stdout):
            res = executor.submit_task(
                token="tok_123",
                project_name="proj",
                task_name="task1",
                task_data={"scenario_flag": "snow", "algorithm": "tri", "output_var": "tb", "fGHz": 37},
            )
        self.assertEqual(captured_stdout.getvalue(), "")
        self.assertTrue(res["success"])
        self.assertEqual(res["model"], "DMRT TRI Passive")

    def test_get_error_message_captures_sdk_print(self) -> None:
        executor = RSHubExecutor(Settings(), sdk_module=_FakeSDK())
        msg = executor.get_error_message(token="tok_123", project_name="proj", task_name="task1")
        self.assertEqual(msg, "ValueError: invalid snow density")

    def test_download_and_summarize_saves_local_files_and_16_sig_digits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(output_dir=Path(tmp) / "outputs")
            executor = RSHubExecutor(settings, sdk_module=_FakeSDK())
            out = executor.download_and_summarize(
                token="tok_123",
                project_name="proj",
                task_name="task1",
                save_local=True,
            )
            self.assertEqual(out["available_files"], ["TB_fGHz37.h5"])
            saved_names = {Path(p).name for p in out["saved_files"]}
            self.assertIn("TB_fGHz37.h5", saved_names)
            self.assertIn("summary_1d.csv", saved_names)
            self.assertIn("summary.json", saved_names)
            self.assertAlmostEqual(out["summary"]["TBv"]["values"][0], 245.12345678901234, places=12)

            summary_disk = json.loads((settings.output_dir / "proj" / "task1" / "summary.json").read_text())
            self.assertEqual(summary_disk["TBh"]["count"], 3)

    def test_summarize_value_handles_large_arrays(self) -> None:
        arr = list(range(100))
        summary = summarize_value(arr)
        self.assertEqual(summary["count"], 100)
        self.assertEqual(summary["min"], 0.0)
        self.assertEqual(summary["max"], 99.0)
        self.assertEqual(len(summary["head"]), 8)
        self.assertEqual(len(summary["tail"]), 4)

    def test_blocks_path_traversal_and_enforces_allowed_output_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            default_out = root / "outputs"
            workspace = root / "workspace"
            user_extra = root / "custom_research_dir"
            forbidden = root / "forbidden_ssh"
            for d in (default_out, workspace, user_extra, forbidden):
                d.mkdir()

            settings = Settings(output_dir=default_out, allowed_output_dirs=(user_extra,))
            executor = RSHubExecutor(settings, sdk_module=_FakeSDK())

            # project_name="../escaped" is blocked before any disk write
            with self.assertRaises(ContractError) as ctx:
                executor.download_and_summarize(
                    token="tok_123",
                    project_name="../escaped",
                    task_name="task1",
                    save_local=True,
                )
            self.assertEqual(ctx.exception.code, "INVALID_IDENTIFIER")
            self.assertFalse((root / "escaped").exists())

            # Allowed: inside RSHUB_OUTPUT_DIR, inside cwd, and inside RSHUB_ALLOWED_OUTPUT_DIRS
            p1 = resolve_safe_output_dir(settings, project_name="p", task_name="t", output_dir=default_out / "sub", cwd=workspace)
            self.assertTrue(p1.is_relative_to(default_out))
            p2 = resolve_safe_output_dir(settings, project_name="p", task_name="t", output_dir=Path("results/run1"), cwd=workspace)
            self.assertTrue(p2.is_relative_to(workspace))
            p3 = resolve_safe_output_dir(settings, project_name="p", task_name="t", output_dir=user_extra / "snow", cwd=workspace)
            self.assertTrue(p3.is_relative_to(user_extra))

            # Blocked: outside all three trusted roots
            with self.assertRaises(ExecutionError):
                resolve_safe_output_dir(settings, project_name="p", task_name="t", output_dir=forbidden, cwd=workspace)
            with self.assertRaises(ExecutionError):
                resolve_safe_output_dir(settings, project_name="p", task_name="t", output_dir=Path("../forbidden_ssh"), cwd=workspace)

            # Blocked: path separators in filename
            with self.assertRaises(ExecutionError):
                executor.download_and_summarize(
                    token="tok_123",
                    project_name="proj",
                    task_name="task1",
                    filename="../evil.h5",
                    save_local=True,
                )


if __name__ == "__main__":
    unittest.main()
