"""Isolated, stdout-safe execution wrapper over the public `rshub` PyPI SDK."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import math
import sys
from pathlib import Path
from types import FunctionType, MethodType
from typing import Any, Optional
from urllib.parse import urlsplit

from .config import Settings
from .contracts import validate_identifier


class ExecutionError(RuntimeError):
    """Raised when an RSHub SDK call fails."""


def _validate_filename(filename: Optional[str]) -> Optional[str]:
    if filename is None:
        return None
    cleaned = filename.strip()
    if not cleaned:
        return None
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned or "\x00" in cleaned:
        raise ExecutionError(f"Invalid filename '{filename}': must be a bare filename without path separators.")
    return cleaned


def resolve_safe_output_dir(
    settings: Settings,
    *,
    project_name: str,
    task_name: str,
    output_dir: Optional[Path] = None,
    cwd: Optional[Path] = None,
) -> Path:
    """Resolve output directory and enforce containment within trusted roots.

    Trusted roots:
      1. `settings.output_dir` (`RSHUB_OUTPUT_DIR`, default `~/.rshub/outputs`)
      2. Current working directory (`cwd`)
      3. Any user-configured `settings.allowed_output_dirs` (`RSHUB_ALLOWED_OUTPUT_DIRS`)
    """
    safe_project = validate_identifier("project_name", project_name)
    safe_task = validate_identifier("task_name", task_name)
    default_root = settings.output_dir.expanduser().resolve()

    if output_dir is None:
        target = (default_root / safe_project / safe_task).resolve()
        if not target.is_relative_to(default_root):
            raise ExecutionError(
                f"Resolved output path '{target}' escapes configured RSHUB_OUTPUT_DIR '{default_root}'."
            )
        return target

    current_dir = (cwd or Path.cwd()).expanduser().resolve()
    allowed_roots = [
        default_root,
        current_dir,
        *(p.expanduser().resolve() for p in settings.allowed_output_dirs),
    ]
    raw_path = output_dir.expanduser()
    target = raw_path.resolve() if raw_path.is_absolute() else (current_dir / raw_path).resolve()

    if not any(target.is_relative_to(root) for root in allowed_roots):
        roots_display = ", ".join(str(r) for r in allowed_roots)
        raise ExecutionError(
            f"Output directory '{target}' is outside allowed roots ({roots_display}). "
            "Add it to RSHUB_ALLOWED_OUTPUT_DIRS or save inside RSHUB_OUTPUT_DIR / current workspace."
        )
    return target


def _format_sig16(value: float) -> float:
    if not math.isfinite(value):
        return value
    return float(f"{value:.16g}")


def summarize_value(value: Any, *, max_inline_items: int = 24) -> Any:
    """Summarize scalar, array, or nested dict outputs at 16-significant-digit precision."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return _format_sig16(value)

    # Support numpy scalars/arrays without hard-requiring numpy during lightweight unit tests.
    if hasattr(value, "ndim") and hasattr(value, "tolist"):
        shape = tuple(int(dim) for dim in getattr(value, "shape", ()))
        if getattr(value, "ndim", 0) == 0:
            return summarize_value(value.item(), max_inline_items=max_inline_items)
        flat = value.ravel().tolist()
        return _summarize_sequence(flat, shape=shape, max_inline_items=max_inline_items)

    if isinstance(value, (list, tuple)):
        return _summarize_sequence(list(value), shape=(len(value),), max_inline_items=max_inline_items)

    if isinstance(value, dict):
        return {
            str(k): summarize_value(v, max_inline_items=max_inline_items)
            for k, v in value.items()
            if not str(k).startswith("__")
        }

    return str(value)


def _flatten_numbers(items: list[Any]) -> tuple[list[float], bool]:
    nums: list[float] = []
    for item in items:
        if isinstance(item, (list, tuple)):
            sub_nums, ok = _flatten_numbers(list(item))
            if not ok:
                return [], False
            nums.extend(sub_nums)
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            nums.append(float(item))
        else:
            return [], False
    return nums, True


def _summarize_sequence(
    items: list[Any],
    *,
    shape: tuple[int, ...],
    max_inline_items: int,
) -> Any:
    if not items:
        return {"shape": list(shape), "count": 0, "values": []}

    nums, all_numeric = _flatten_numbers(items)
    if all_numeric and nums:
        finite = [n for n in nums if math.isfinite(n)]
        summary: dict[str, Any] = {
            "shape": list(shape),
            "count": len(nums),
        }
        if finite:
            summary["min"] = _format_sig16(min(finite))
            summary["max"] = _format_sig16(max(finite))
            summary["mean"] = _format_sig16(sum(finite) / len(finite))
        if len(nums) <= max_inline_items:
            summary["values"] = [_format_sig16(n) for n in nums]
        else:
            summary["head"] = [_format_sig16(n) for n in nums[:8]]
            summary["tail"] = [_format_sig16(n) for n in nums[-4:]]
        return summary

    if len(items) <= max_inline_items:
        return [summarize_value(i, max_inline_items=max_inline_items) for i in items]
    return {
        "shape": list(shape),
        "count": len(items),
        "head": [summarize_value(i, max_inline_items=max_inline_items) for i in items[:8]],
    }


def _save_summary_csv(data: dict[str, Any], csv_path: Path) -> Optional[Path]:
    """Write a clean CSV for flat 1D equal-length numeric variables when applicable."""
    columns: dict[str, list[Any]] = {}
    for key, val in data.items():
        if str(key).startswith("__"):
            continue
        if hasattr(val, "ndim") and hasattr(val, "tolist"):
            if getattr(val, "ndim", 0) == 1:
                columns[str(key)] = val.tolist()
            elif getattr(val, "ndim", 0) == 2 and getattr(val, "shape", (0, 0))[0] == 1:
                columns[str(key)] = val.ravel().tolist()
        elif isinstance(val, list) and all(isinstance(v, (int, float, str)) for v in val):
            columns[str(key)] = val
    if not columns:
        return None
    lengths = {len(col) for col in columns.values()}
    if len(lengths) != 1 or next(iter(lengths)) == 0:
        return None

    row_count = next(iter(lengths))
    headers = list(columns.keys())
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        for idx in range(row_count):
            writer.writerow([columns[h][idx] for h in headers])
    return csv_path


class _Transport:
    """Per-instance HTTP transport preventing rshub SDK from mutating globals or using wrong URL."""

    def __init__(self, base_url: str, user_agent: str, timeout: float):
        import requests

        self._requests = requests
        self.exceptions = requests.exceptions
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent
        self.timeout = timeout

    def _url(self, url: str) -> str:
        target = urlsplit(url)
        configured = urlsplit(self.base_url)
        configured_path = configured.path.rstrip("/")
        if (
            target.scheme
            and target.netloc == configured.netloc
            and (
                not configured_path
                or target.path == configured_path
                or target.path.startswith(configured_path + "/")
            )
        ):
            return url
        return f"{self.base_url}{target.path}"

    def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        headers = dict(kwargs.get("headers") or {})
        headers.setdefault("User-Agent", self.user_agent)
        kwargs["headers"] = headers
        kwargs.setdefault("timeout", self.timeout)
        return getattr(self._requests, method)(self._url(url), **kwargs)

    def post(self, url: str, **kwargs: Any) -> Any:
        path = urlsplit(url).path
        if path not in {"/models", "/request_download"}:
            raise ExecutionError(f"Blocked unexpected RSHub POST path: {path}")
        return self._request("post", url, **kwargs)

    def get(self, url: str, **kwargs: Any) -> Any:
        return self._request("get", url, **kwargs)

    def head(self, url: str, **kwargs: Any) -> Any:
        return self._request("head", url, **kwargs)


def _bind(function: Any, **overrides: Any) -> Any:
    return FunctionType(
        function.__code__,
        {**function.__globals__, **overrides},
        function.__name__,
        function.__defaults__,
        function.__closure__,
    )


class RSHubExecutor:
    """Executes RSHub jobs exclusively through the installed `rshub` PyPI SDK."""

    def __init__(self, settings: Settings, sdk_module: Any = None, *, bind_transport: Optional[bool] = None):
        self.settings = settings
        self._sdk_module = sdk_module
        self._bind_transport = (sdk_module is None) if bind_transport is None else bind_transport
        self._transport: Optional[_Transport] = None
        self._run_fn: Any = None
        self._check_fn: Any = None
        self._task_path_fn: Any = None

    def _ensure_sdk(self) -> Any:
        if self._run_fn is not None:
            return self._sdk_module

        if self._sdk_module is None:
            try:
                import rshub  # type: ignore
            except ImportError as exc:
                raise ExecutionError(
                    "The `rshub` PyPI package is not installed. Run `pip install rshub>=0.4.0`."
                ) from exc
            self._sdk_module = rshub

        if not self._bind_transport or not hasattr(getattr(self._sdk_module, "run", None), "__code__"):
            self._run_fn = self._sdk_module.run
            self._check_fn = self._sdk_module.check_completion
            self._task_path_fn = self._sdk_module.return_task_path
            return self._sdk_module

        self._transport = _Transport(
            self.settings.public_url,
            self.settings.http_user_agent,
            self.settings.request_timeout_seconds,
        )
        bindings = {
            "requests": self._transport,
            "http_headers": self._http_headers,
            "public_url": lambda: self._transport.base_url,
            "print": lambda *a, **k: None,
        }
        self._task_path_fn = _bind(self._sdk_module.return_task_path, **bindings)
        self._run_fn = _bind(self._sdk_module.run, **bindings)
        self._check_fn = _bind(
            self._sdk_module.check_completion,
            **bindings,
            return_task_path=self._task_path_fn,
        )
        return self._sdk_module

    def _http_headers(
        self,
        user_agent: Optional[str] = None,
        *,
        content_type: Optional[str] = None,
        accept: str = "*/*",
    ) -> dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": (user_agent or self.settings.http_user_agent).strip(),
        }
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    @staticmethod
    def _run_stdout_safe(fn: Any, *args: Any, **kwargs: Any) -> Any:
        # Critical for MCP stdio: redirect any stray print() from rshub away from stdout.
        with contextlib.redirect_stdout(sys.stderr):
            return fn(*args, **kwargs)

    def submit_task(
        self,
        *,
        token: str,
        project_name: str,
        task_name: str,
        task_data: dict[str, Any],
        force_update_flag: str = "0",
    ) -> dict[str, Any]:
        safe_project = validate_identifier("project_name", project_name)
        safe_task = validate_identifier("task_name", task_name)
        self._ensure_sdk()
        payload = {
            **task_data,
            "token": token,
            "project_name": safe_project,
            "task_name": safe_task,
            "force_update_flag": str(force_update_flag),
        }
        result = self._run_stdout_safe(self._run_fn, payload)
        if not isinstance(result, dict):
            return {"success": False, "error": str(result)}
        error = result.get("errormessage") or result.get("error")
        if error:
            return {"success": False, "error": str(error), "raw": result}
        return {
            "success": True,
            "result": result.get("result"),
            "model": result.get("model"),
            "project_name": safe_project,
            "task_name": safe_task,
        }

    def check_status(self, *, token: str, project_name: str, task_name: str) -> dict[str, Any]:
        safe_project = validate_identifier("project_name", project_name)
        safe_task = validate_identifier("task_name", task_name)
        self._ensure_sdk()
        result = self._run_stdout_safe(self._check_fn, token, safe_project, safe_task)
        return result if isinstance(result, dict) else {"task_status": None, "error_message": str(result)}

    def task_info(self, *, token: str, project_name: str, task_name: str) -> dict[str, Any]:
        safe_project = validate_identifier("project_name", project_name)
        safe_task = validate_identifier("task_name", task_name)
        self._ensure_sdk()
        result = self._run_stdout_safe(self._task_path_fn, token, safe_project, safe_task)
        return result if isinstance(result, dict) else {"error_message": str(result)}

    def _build_loader(
        self,
        *,
        token: str,
        project_name: str,
        task_name: str,
        scenario_flag: str,
        algorithm: str,
        output_var: str,
        captured_prints: Optional[list[str]] = None,
    ) -> Any:
        project_name = validate_identifier("project_name", project_name)
        task_name = validate_identifier("task_name", task_name)
        sdk = self._ensure_sdk()
        load_file_cls = sdk.load_file

        # Mock loader in tests
        if self._transport is None:
            return load_file_cls(
                token,
                project_name,
                task_name,
                scenario_flag,
                algorithm,
                output_var,
                show_progress=False,
            )

        info = self.task_info(token=token, project_name=project_name, task_name=task_name)
        task_path = info.get("path")
        if isinstance(task_path, (list, tuple)):
            task_path = task_path[0] if task_path else None
        if isinstance(task_path, str) and task_path.startswith("['") and task_path.endswith("']"):
            task_path = task_path[2:-2]
        if not task_path:
            raise ExecutionError(str(info.get("error_message") or "Task path not available."))

        loader = load_file_cls.__new__(load_file_cls)
        loader.url = f"{self._transport.base_url}/"
        loader.token = token
        loader.project_name = project_name
        loader.task_name = task_name
        loader.size_threshold_mb = 50
        loader.chunk_size = 8192
        loader.show_progress = False
        loader.scenario_flag = scenario_flag
        loader.algorithm = algorithm
        loader.output_var = output_var
        loader.data = None
        loader.task_path = task_path

        def _capture_print(*args: Any, **kwargs: Any) -> None:
            if captured_prints is not None:
                captured_prints.append(" ".join(str(a) for a in args))

        loader_bindings = {
            "requests": self._transport,
            "http_headers": self._http_headers,
            "public_url": lambda: self._transport.base_url,
            "print": _capture_print,
        }
        for name in (
            "load_error_message",
            "list_files",
            "load_parameters",
            "load_output_from_method",
            "download_only",
            "load_outputs",
        ):
            fn = getattr(load_file_cls, name, None)
            if fn is not None and hasattr(fn, "__code__"):
                setattr(loader, name, MethodType(_bind(fn, **loader_bindings), loader))
        return loader

    def read_parameters(
        self,
        *,
        token: str,
        project_name: str,
        task_name: str,
        scenario_flag: str = "snow",
        algorithm: str = "tri",
        output_var: str = "tb",
    ) -> dict[str, Any]:
        loader = self._build_loader(
            token=token,
            project_name=project_name,
            task_name=task_name,
            scenario_flag=scenario_flag,
            algorithm=algorithm,
            output_var=output_var,
        )
        params = self._run_stdout_safe(loader.load_parameters)
        if not isinstance(params, dict):
            raise ExecutionError("Could not read parameters.json for this task.")
        return params

    def list_files(
        self,
        *,
        token: str,
        project_name: str,
        task_name: str,
        scenario_flag: str,
        algorithm: str,
        output_var: str,
    ) -> list[str]:
        loader = self._build_loader(
            token=token,
            project_name=project_name,
            task_name=task_name,
            scenario_flag=scenario_flag,
            algorithm=algorithm,
            output_var=output_var,
        )
        files = self._run_stdout_safe(loader.list_files)
        return list(files) if isinstance(files, (list, tuple)) else []

    def get_error_message(
        self,
        *,
        token: str,
        project_name: str,
        task_name: str,
        scenario_flag: str = "snow",
        algorithm: str = "tri",
        output_var: str = "tb",
    ) -> str:
        captured: list[str] = []
        loader = self._build_loader(
            token=token,
            project_name=project_name,
            task_name=task_name,
            scenario_flag=scenario_flag,
            algorithm=algorithm,
            output_var=output_var,
            captured_prints=captured,
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            returned = loader.load_error_message()
        if isinstance(returned, str) and returned.strip():
            return returned.strip()
        text = "\n".join(captured).strip() or buf.getvalue().strip()
        if text.startswith("message:"):
            text = text[len("message:") :].strip()
        return text or "No error log found for this task."

    def download_and_summarize(
        self,
        *,
        token: str,
        project_name: str,
        task_name: str,
        scenario_flag: Optional[str] = None,
        algorithm: Optional[str] = None,
        output_var: Optional[str] = None,
        filename: Optional[str] = None,
        fGHz: Optional[float] = None,
        inc_ang: Optional[float] = None,
        variables: Optional[str] = None,
        save_local: bool = True,
        output_dir: Optional[Path] = None,
    ) -> dict[str, Any]:
        safe_project = validate_identifier("project_name", project_name)
        safe_task = validate_identifier("task_name", task_name)
        safe_filename = _validate_filename(filename)

        # Validate target output path up front before any network or disk I/O.
        target_dir: Optional[Path] = None
        if save_local:
            target_dir = resolve_safe_output_dir(
                self.settings,
                project_name=safe_project,
                task_name=safe_task,
                output_dir=output_dir,
            )

        # Auto-discover scenario/algorithm/output_var from parameters.json if omitted.
        params: Optional[dict[str, Any]] = None
        if not (scenario_flag and algorithm and output_var):
            params = self.read_parameters(
                token=token,
                project_name=safe_project,
                task_name=safe_task,
                scenario_flag=scenario_flag or "snow",
                algorithm=algorithm or "tri",
                output_var=output_var or "tb",
            )
            scenario_flag = scenario_flag or str(params.get("scenario_flag") or "snow")
            algorithm = algorithm or str(params.get("algorithm") or "tri")
            output_var = output_var or str(params.get("output_var") or "tb")

        loader = self._build_loader(
            token=token,
            project_name=safe_project,
            task_name=safe_task,
            scenario_flag=scenario_flag,
            algorithm=algorithm,
            output_var=output_var,
        )

        available_files = self._run_stdout_safe(loader.list_files) or []
        data = self._run_stdout_safe(
            loader.load_outputs,
            filename=safe_filename,
            fGHz=fGHz,
            inc_ang=inc_ang,
            var=variables,
        )

        saved_files: list[str] = []
        if save_local and target_dir is not None:
            target_dir.mkdir(parents=True, exist_ok=True)
            # Download raw .h5/.mat/.json outputs via rshub SDK into target_dir.
            self._run_stdout_safe(
                loader.load_outputs,
                filename=safe_filename,
                download_path=str(target_dir),
            )
            saved_files = sorted(str(p) for p in target_dir.iterdir() if p.is_file())
            if isinstance(data, dict):
                csv_file = _save_summary_csv(data, target_dir / "summary_1d.csv")
                if csv_file is not None and str(csv_file) not in saved_files:
                    saved_files.append(str(csv_file))
            summary_json = target_dir / "summary.json"
            summary_json.write_text(
                json.dumps(summarize_value(data), indent=2),
                encoding="utf-8",
            )
            if str(summary_json) not in saved_files:
                saved_files.append(str(summary_json))

        return {
            "project_name": safe_project,
            "task_name": safe_task,
            "scenario_flag": scenario_flag,
            "algorithm": algorithm,
            "output_var": output_var,
            "available_files": list(available_files),
            "saved_files": saved_files,
            "summary": summarize_value(data),
        }
