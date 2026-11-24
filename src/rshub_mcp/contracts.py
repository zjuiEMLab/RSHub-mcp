"""Pluggable ContractProvider interface and static compiled bundle-v1 implementation.

When RSHub-agent's internal contract format changes, only the bundle exporter changes;
this module validates against the stable `bundle_version: 1` manifest and JSON Schema.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Protocol

from .config import Settings

try:
    import jsonschema  # type: ignore
except ImportError:  # pragma: no cover - optional fallback for stdlib-only test envs
    jsonschema = None

try:
    import referencing  # type: ignore
    from referencing.exceptions import NoSuchResource as _NoSuchResource  # type: ignore
except ImportError:  # pragma: no cover
    referencing = None
    _NoSuchResource = Exception


_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,49}$")


def validate_identifier(label: str, value: Any) -> str:
    """Validate project_name / task_name as safe single path segments (<= 50 chars for MySQL)."""
    if not isinstance(value, str):
        raise ContractError("INVALID_IDENTIFIER", f"{label} must be a non-empty string.")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 50:
        raise ContractError(
            "INVALID_IDENTIFIER",
            f"{label} must be 1-50 characters (matching RSHub database limits).",
        )
    if (
        ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or cleaned in {".", ".."}
        or not _SAFE_IDENTIFIER_RE.match(cleaned)
    ):
        raise ContractError(
            "INVALID_IDENTIFIER",
            f"{label} '{value}' contains disallowed characters or path traversal sequences. "
            "Use 1-50 alphanumeric characters plus '.', '_', '-', or spaces (no '..', '/', or '\\').",
        )
    return cleaned


def assert_local_schema_refs(node: Any, path: str = "$") -> None:
    """Recursively reject any external/remote $ref or $dynamicRef to prevent SSRF."""
    if isinstance(node, dict):
        for ref_key in ("$ref", "$dynamicRef"):
            if ref_key in node:
                ref_val = node[ref_key]
                if not isinstance(ref_val, str) or not ref_val.startswith("#"):
                    raise ContractError(
                        "REMOTE_SCHEMA_REF_BLOCKED",
                        f"Blocked non-local {ref_key} '{ref_val}' at {path}; only in-document '#...' references are allowed.",
                    )
        for key, child in node.items():
            assert_local_schema_refs(child, f"{path}.{key}")
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            assert_local_schema_refs(item, f"{path}[{idx}]")


_DEFAULT_SHORT_LABELS: dict[str, str] = {
    "scenario_flag": "Target scenario",
    "algorithm": "Model algorithm",
    "output_var": "Output mode (tb = passive brightness temp, sigma = active backscatter)",
    "fGHz": "Microwave frequency",
    "angle": "Incidence angle",
    "depth": "Snow layer thickness (top-to-bottom)",
    "rho": "Snow layer density",
    "Tsnow": "Snow layer temperature",
    "Tg": "Ground temperature",
    "kc": "Snow microstructure wavenumber / zeta scale (kc)",
    "zp": "Snow microstructure shape / b parameter (zp)",
    "wet": "Snow liquid water content (wetness %)",
    "film": "Water film share of total liquid water (%)",
    "mv": "Volumetric soil moisture (0-1)",
    "clayfrac": "Soil clay fraction (0-1)",
    "surf_model_setting": "Ground surface roughness model (QH for tb, OH for sigma)",
    "dia": "Snow grain diameter",
    "tau": "Snow grain stickiness parameter",
    "lut_flag": "Lookup-table mode (nearest, auto, force)",
}


def _resolve_parameter_labels(contract: dict[str, Any]) -> dict[str, str]:
    labels: dict[str, str] = {}
    explicit = contract.get("parameter_labels") or {}
    notes_map = contract.get("parameter_notes") or {}
    props = (contract.get("json_schema") or {}).get("properties") or {}
    all_keys = set(explicit.keys()) | set(notes_map.keys()) | set(props.keys()) | set((contract.get("defaults") or {}).keys())
    for key in sorted(all_keys):
        if key in explicit and str(explicit[key]).strip():
            labels[key] = str(explicit[key]).strip()
        elif key in _DEFAULT_SHORT_LABELS:
            labels[key] = _DEFAULT_SHORT_LABELS[key]
        else:
            raw_desc = str(notes_map.get(key) or (props.get(key) or {}).get("description") or "").strip()
            cleaned = re.sub(r"^Default:\s*`[^`]+`\.?\s*", "", raw_desc)
            cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
            first = re.split(r"[.;]", cleaned, maxsplit=1)[0].strip()
            labels[key] = first or key
    return labels


def _adapt_layer_default(default_val: Any, target_layers: Optional[int]) -> Any:
    """Adapt a uniform layer-array default (e.g. [10000, 10000, 10000]) to match the user's layer count."""
    if target_layers is None or target_layers <= 0:
        return list(default_val) if isinstance(default_val, list) else default_val
    if isinstance(default_val, list):
        if len(default_val) == target_layers:
            return list(default_val)
        if default_val:
            return [default_val[0]] * target_layers
        return []
    return [default_val] * target_layers


def _build_local_only_registry() -> Any:
    """Create a referencing.Registry that refuses every external URI fetch."""
    if referencing is None:
        return None

    def _deny_remote_retrieve(uri: str) -> Any:
        raise _NoSuchResource(f"External schema retrieval is disabled: {uri}")

    return referencing.Registry(retrieve=_deny_remote_retrieve)


class ContractError(ValueError):
    """Structured error raised when a contract lookup or validation fails."""

    def __init__(self, code: str, message: str, details: Optional[dict[str, Any]] = None):
        self.code = code
        self.message = message
        self.details = details or {}
        super().__init__(message)


@dataclass(frozen=True)
class ModelSummary:
    model_id: str
    name: str
    scenario_flag: str
    algorithm: str
    output_vars: list[str]
    privilege_level: int
    credits: int
    runtime_tier: str
    ready: bool
    summary: str
    package: str = ""
    contract_path: str = ""
    doc_paths: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "name": self.name,
            "package": self.package,
            "scenario_flag": self.scenario_flag,
            "algorithm": self.algorithm,
            "output_vars": list(self.output_vars),
            "privilege_level": self.privilege_level,
            "credits": self.credits,
            "runtime_tier": self.runtime_tier,
            "ready": self.ready,
            "summary": self.summary,
            "doc_paths": list(self.doc_paths),
        }


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    model_id: str
    canonical_params: dict[str, Any]
    changes: list[dict[str, Any]]
    warnings: list[str]
    errors: list[dict[str, Any]]
    required_credits: int
    contract_revision: str
    units: dict[str, str]
    defaults_applied: list[str]
    parameter_labels: dict[str, str] = field(default_factory=dict)
    parameter_summary: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "model_id": self.model_id,
            "canonical_params": self.canonical_params,
            "changes": self.changes,
            "warnings": self.warnings,
            "errors": self.errors,
            "required_credits": self.required_credits,
            "contract_revision": self.contract_revision,
            "units": self.units,
            "defaults_applied": self.defaults_applied,
            "parameter_labels": self.parameter_labels,
            "parameter_summary": self.parameter_summary,
        }


class ContractProvider(Protocol):
    """Stable 3-method contract & knowledge boundary insulating MCP from contract rewrites."""

    def list_models(
        self,
        *,
        max_privilege_level: Optional[int] = None,
        ready_only: bool = True,
    ) -> list[ModelSummary]: ...

    def get_contract(self, model_id: str) -> dict[str, Any]: ...

    def validate_and_normalize(
        self,
        model_id: str,
        params: dict[str, Any],
    ) -> ValidationResult: ...

    def search_docs(
        self,
        query: str = "",
        *,
        model_id: Optional[str] = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]: ...

    def get_doc(self, doc_id_or_path: str) -> dict[str, Any]: ...


def canonical_digest(data: Any) -> str:
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _has_non_finite(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, list):
        return any(_has_non_finite(item) for item in value)
    if isinstance(value, dict):
        return any(_has_non_finite(item) for item in value.values())
    return False


_UNIT_CONVERSIONS: dict[tuple[str, str], Any] = {
    ("c", "k"): lambda x: x + 273.15,
    ("°c", "k"): lambda x: x + 273.15,
    ("celsius", "k"): lambda x: x + 273.15,
    ("degc", "k"): lambda x: x + 273.15,
    ("mm", "cm"): lambda x: x / 10.0,
    ("m", "cm"): lambda x: x * 100.0,
    ("cm", "m"): lambda x: x / 100.0,
    ("mm", "m"): lambda x: x / 1000.0,
    ("hz", "ghz"): lambda x: x / 1e9,
    ("khz", "ghz"): lambda x: x / 1e6,
    ("mhz", "ghz"): lambda x: x / 1e3,
    ("rad", "deg"): lambda x: math.degrees(x),
    ("radians", "deg"): lambda x: math.degrees(x),
    ("kg/m3", "g/cm3"): lambda x: x / 1000.0,
    ("kg/m^3", "g/cm3"): lambda x: x / 1000.0,
    ("kg/m³", "g/cm3"): lambda x: x / 1000.0,
    ("g/cm^3", "g/cm3"): lambda x: x,
    ("g/cm³", "g/cm3"): lambda x: x,
}


def _norm_unit(unit: str) -> str:
    return unit.strip().lower().replace(" ", "").replace("³", "3").replace("°", "")


def _convert_unit_value(value: Any, from_unit: str, target_unit: str) -> Optional[Any]:
    src = _norm_unit(from_unit)
    dst = _norm_unit(target_unit)
    if not src or not dst or src == dst:
        return value
    converter = _UNIT_CONVERSIONS.get((src, dst))
    if converter is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return round(float(converter(float(value))), 12)
    if isinstance(value, list) and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value):
        return [round(float(converter(float(v))), 12) for v in value]
    return None


def _basic_schema_validate(instance: dict[str, Any], schema: dict[str, Any]) -> list[dict[str, Any]]:
    """Fallback structural validator if jsonschema is unavailable."""
    errors: list[dict[str, Any]] = []
    for req in schema.get("required", []):
        if req not in instance or instance[req] is None:
            errors.append({"field": req, "code": "MISSING_REQUIRED", "message": f"Missing required parameter '{req}'."})

    props = schema.get("properties", {})
    for key, val in instance.items():
        prop_schema = props.get(key)
        if not isinstance(prop_schema, dict):
            continue
        _check_prop_schema(key, val, prop_schema, errors)
    return errors


def _matches_type(value: Any, expected: Any) -> bool:
    if isinstance(expected, list):
        return any(_matches_type(value, item) for item in expected)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return True


def _check_numeric_bounds(field: str, value: Any, prop_schema: dict[str, Any], errors: list[dict[str, Any]]) -> None:
    minimum = prop_schema.get("minimum")
    maximum = prop_schema.get("maximum")
    nums = value if isinstance(value, list) else [value]
    for item in nums:
        if not isinstance(item, (int, float)) or isinstance(item, bool):
            continue
        if minimum is not None and item < minimum:
            errors.append({"field": field, "code": "OUT_OF_RANGE", "message": f"'{field}' value {item} < minimum {minimum}."})
            return
        if maximum is not None and item > maximum:
            errors.append({"field": field, "code": "OUT_OF_RANGE", "message": f"'{field}' value {item} > maximum {maximum}."})
            return


def _check_prop_schema(field: str, value: Any, prop_schema: dict[str, Any], errors: list[dict[str, Any]]) -> None:
    if "enum" in prop_schema and value not in prop_schema["enum"]:
        errors.append({"field": field, "code": "INVALID_ENUM", "message": f"'{field}' must be one of {prop_schema['enum']}."})
        return
    if "oneOf" in prop_schema:
        matched = False
        for branch in prop_schema["oneOf"]:
            branch_errors: list[dict[str, Any]] = []
            _check_prop_schema(field, value, branch, branch_errors)
            if not branch_errors:
                matched = True
                break
        if not matched:
            errors.append({"field": field, "code": "INVALID_TYPE", "message": f"'{field}' does not match allowed schema."})
            return
    elif "type" in prop_schema and not _matches_type(value, prop_schema["type"]):
        errors.append({"field": field, "code": "INVALID_TYPE", "message": f"'{field}' expected type {prop_schema['type']}."})
        return

    if isinstance(value, list):
        min_items = prop_schema.get("minItems")
        if min_items is not None and len(value) < min_items:
            errors.append({"field": field, "code": "TOO_SHORT", "message": f"'{field}' requires at least {min_items} items."})
        items_schema = prop_schema.get("items")
        if isinstance(items_schema, dict):
            for idx, item in enumerate(value):
                item_errors: list[dict[str, Any]] = []
                _check_prop_schema(f"{field}[{idx}]", item, items_schema, item_errors)
                if item_errors:
                    errors.extend(item_errors)
                    break
    _check_numeric_bounds(field, value, prop_schema, errors)


_PACKAGED_BUNDLE_DIR = Path(__file__).resolve().parent / "bundle"


class StaticBundleContractProvider:
    """Loads compiled `bundle_version: 1` files from a local dir or cached remote URL."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._manifest_cache: Optional[dict[str, Any]] = None
        self._contracts_cache: dict[str, dict[str, Any]] = {}

    def _bundle_root(self) -> Path:
        if self.settings.contract_dir is not None:
            return self.settings.contract_dir
        return self.settings.cache_dir

    def _fetch_remote_file(self, rel_path: str) -> bytes:
        if not self.settings.bundle_url:
            raise ContractError(
                "BUNDLE_NOT_CONFIGURED",
                "Set RSHUB_CONTRACT_DIR (local bundle) or RSHUB_BUNDLE_URL (remote static bundle).",
            )
        url = f"{self.settings.bundle_url}/{rel_path.lstrip('/')}"
        req = urllib.request.Request(url, headers={"User-Agent": self.settings.http_user_agent})
        with urllib.request.urlopen(req, timeout=self.settings.request_timeout_seconds) as resp:
            return resp.read()

    def _resolve_file(self, rel_path: str, *, allow_refresh: bool = False) -> Path:
        clean_rel = Path(rel_path)
        if clean_rel.is_absolute() or ".." in clean_rel.parts:
            raise ContractError("INVALID_BUNDLE_PATH", f"Unsafe bundle path: {rel_path}")

        root = self._bundle_root()
        target = (root / clean_rel).resolve()
        root_resolved = root.resolve()
        if root_resolved != target and root_resolved not in target.parents:
            raise ContractError("INVALID_BUNDLE_PATH", f"Path escapes bundle root: {rel_path}")

        if self.settings.contract_dir is not None:
            if not target.exists():
                raise ContractError("BUNDLE_FILE_MISSING", f"Bundle file not found: {target}")
            return target

        needs_fetch = not target.exists()
        if not needs_fetch and allow_refresh and self.settings.bundle_url:
            age = time.time() - target.stat().st_mtime
            needs_fetch = age >= max(0, self.settings.bundle_ttl_seconds)

        if needs_fetch and self.settings.bundle_url:
            try:
                content = self._fetch_remote_file(rel_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            except (urllib.error.URLError, OSError):
                # Network resilience: fall back to previously cached static file if available.
                if not target.exists():
                    raise ContractError(
                        "BUNDLE_FETCH_FAILED",
                        f"Failed to fetch static bundle file '{rel_path}' and no local cache exists.",
                    ) from None

        if not target.exists():
            packaged = (_PACKAGED_BUNDLE_DIR / clean_rel).resolve()
            packaged_root = _PACKAGED_BUNDLE_DIR.resolve()
            if (
                (packaged_root == packaged or packaged_root in packaged.parents)
                and packaged.exists()
            ):
                return packaged
            raise ContractError(
                "BUNDLE_NOT_AVAILABLE",
                f"Static bundle file '{rel_path}' is missing. Set RSHUB_CONTRACT_DIR or RSHUB_BUNDLE_URL.",
            )
        return target

    def load_manifest(self, *, force_reload: bool = False) -> dict[str, Any]:
        if self._manifest_cache is not None and not force_reload:
            return self._manifest_cache
        path = self._resolve_file("manifest.json", allow_refresh=True)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("bundle_version") != 1:
            raise ContractError(
                "UNSUPPORTED_BUNDLE_VERSION",
                f"Expected bundle_version == 1, got {data.get('bundle_version') if isinstance(data, dict) else type(data).__name__}.",
            )
        self._manifest_cache = data
        return data

    def _entry_to_summary(self, entry: dict[str, Any]) -> ModelSummary:
        return ModelSummary(
            model_id=str(entry["model_id"]),
            name=str(entry.get("name") or entry["model_id"]),
            package=str(entry.get("package") or ""),
            scenario_flag=str(entry["scenario_flag"]),
            algorithm=str(entry["algorithm"]),
            output_vars=[str(v) for v in entry.get("output_vars", [])],
            privilege_level=int(entry.get("privilege_level", 0)),
            credits=int(entry.get("credits", self.settings.default_model_credits)),
            runtime_tier=str(entry.get("runtime_tier", "medium")),
            ready=bool(entry.get("ready", True)),
            summary=str(entry.get("summary") or ""),
            contract_path=str(entry["contract_path"]),
            doc_paths=[str(p) for p in entry.get("doc_paths", [])],
        )

    def list_models(
        self,
        *,
        max_privilege_level: Optional[int] = None,
        ready_only: bool = True,
    ) -> list[ModelSummary]:
        manifest = self.load_manifest()
        results: list[ModelSummary] = []
        for entry in manifest.get("models", []):
            summary = self._entry_to_summary(entry)
            if ready_only and not summary.ready:
                continue
            if max_privilege_level is not None and summary.privilege_level > max_privilege_level:
                continue
            results.append(summary)
        return results

    def resolve_model_entry(
        self,
        model_id: Optional[str] = None,
        *,
        scenario_flag: Optional[str] = None,
        algorithm: Optional[str] = None,
        output_var: Optional[str] = None,
    ) -> ModelSummary:
        manifest = self.load_manifest()
        models = [self._entry_to_summary(e) for e in manifest.get("models", [])]

        if model_id:
            target = model_id.strip().lower()
            for item in models:
                if item.model_id.lower() == target or item.package.lower() == target:
                    return item

        if scenario_flag and algorithm:
            sf = scenario_flag.strip().lower()
            alg = algorithm.strip().lower()
            ov = output_var.strip().lower() if output_var else None
            for item in models:
                if item.scenario_flag.lower() == sf and item.algorithm.lower() == alg:
                    if ov is None or ov in [v.lower() for v in item.output_vars]:
                        return item

        raise ContractError(
            "MODEL_NOT_FOUND",
            f"Unknown model '{model_id or f'{scenario_flag}/{algorithm}/{output_var}'}'. Call list_models first.",
        )

    def get_contract(self, model_id: str) -> dict[str, Any]:
        entry = self.resolve_model_entry(model_id)
        if entry.model_id in self._contracts_cache:
            return self._contracts_cache[entry.model_id]
        path = self._resolve_file(entry.contract_path)
        contract = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(contract, dict):
            raise ContractError("INVALID_CONTRACT", f"Contract file for {entry.model_id} is not a JSON object.")
        if contract.get("json_schema"):
            assert_local_schema_refs(contract["json_schema"])
        merged = {
            **entry.to_dict(),
            **contract,
            "model_id": entry.model_id,
            "credits": int(contract.get("credits", entry.credits)),
            "contract_revision": contract.get("contract_revision") or canonical_digest(contract),
        }
        merged["parameter_labels"] = _resolve_parameter_labels(merged)
        self._contracts_cache[entry.model_id] = merged
        return merged

    def validate_and_normalize(
        self,
        model_id: str,
        params: dict[str, Any],
    ) -> ValidationResult:
        if not isinstance(params, dict):
            raise ContractError("INVALID_PARAMS", "Simulation parameters must be a JSON object.")

        contract = self.get_contract(model_id)
        schema = contract.get("json_schema") or {}
        aliases = contract.get("input_aliases") or {}
        ignored_fields = set(contract.get("ignored_input_fields") or [])
        ignored_prefixes = tuple(contract.get("ignored_input_prefixes") or [])
        units_map: dict[str, str] = dict(contract.get("units") or {})
        layer_fields: list[str] = list(contract.get("layer_fields") or [])
        scalar_to_array_fields = set(contract.get("scalar_to_array_fields") or [])
        defaults: dict[str, Any] = dict(contract.get("defaults") or {})
        surface_by_output: dict[str, list[str]] = dict(contract.get("surface_models_by_output") or {})
        allowed_keys = set((schema.get("properties") or {}).keys())

        changes: list[dict[str, Any]] = []
        warnings: list[str] = []
        errors: list[dict[str, Any]] = []
        canonical: dict[str, Any] = {}
        source_by_field: dict[str, str] = {}
        original_inputs: dict[str, Any] = {}
        defaults_applied: list[str] = []

        # Step 1: Resolve aliases, handle explicit ignored fields, and convert explicit unit objects.
        for raw_key, raw_val in params.items():
            if raw_key in ignored_fields or (ignored_prefixes and raw_key.startswith(ignored_prefixes)):
                warnings.append(f"Ignored auxiliary input field '{raw_key}'.")
                continue

            key = aliases.get(raw_key, raw_key)
            if key != raw_key:
                changes.append({"field": key, "action": "alias", "from": raw_key, "to": key})

            if allowed_keys and key not in allowed_keys:
                errors.append(
                    {
                        "field": raw_key,
                        "code": "UNKNOWN_PARAMETER",
                        "message": f"Unsupported parameter '{raw_key}' for model '{contract['model_id']}'.",
                    }
                )
                continue

            val = raw_val
            if isinstance(val, dict) and "value" in val and "unit" in val and key in units_map:
                converted = _convert_unit_value(val["value"], str(val["unit"]), units_map[key])
                if converted is None:
                    errors.append(
                        {
                            "field": key,
                            "code": "UNSUPPORTED_UNIT",
                            "message": f"Cannot convert '{key}' from '{val['unit']}' to '{units_map[key]}'.",
                        }
                    )
                    continue
                changes.append(
                    {
                        "field": key,
                        "action": "unit_convert",
                        "from_unit": str(val["unit"]),
                        "to_unit": units_map[key],
                        "from": val["value"],
                        "to": converted,
                    }
                )
                val = converted

            if _has_non_finite(val):
                errors.append(
                    {
                        "field": key,
                        "code": "NON_FINITE_NUMBER",
                        "message": f"Parameter '{key}' contains NaN or Infinity.",
                    }
                )
                continue

            if key in scalar_to_array_fields and isinstance(val, (int, float)) and not isinstance(val, bool):
                changes.append({"field": key, "action": "scalar_to_array", "from": val, "to": [val]})
                val = [val]

            canonical[key] = val
            source_by_field[key] = "user"
            original_inputs[key] = raw_val

        # Step 2: Populate route identifiers if omitted from params.
        for route_key in ("scenario_flag", "algorithm"):
            if route_key not in canonical and contract.get(route_key):
                canonical[route_key] = contract[route_key]
                source_by_field[route_key] = "model_derived"
        if "output_var" not in canonical:
            out_vars = contract.get("output_vars") or []
            if len(out_vars) == 1:
                canonical["output_var"] = out_vars[0]
                source_by_field["output_var"] = "model_derived"
            elif "output_var" in defaults:
                canonical["output_var"] = defaults["output_var"]
                source_by_field["output_var"] = "contract_default"
                defaults_applied.append("output_var")

        # Step 3: Fill omitted parameters from defaults (adapting uniform layer defaults to user layer count).
        # User-supplied mismatched layer vectors are NEVER silently padded and still fail in Step 5.
        user_layer_lengths = {
            lf: len(canonical[lf])
            for lf in layer_fields
            if lf in canonical and isinstance(canonical[lf], list)
        }
        inferred_layers = (
            next(iter(set(user_layer_lengths.values())))
            if len(set(user_layer_lengths.values())) == 1
            else None
        )
        layer_field_set = set(layer_fields)
        out_var_now = canonical.get("output_var")

        for d_key, d_val in defaults.items():
            if d_key in canonical:
                continue
            if d_key == "surf_model_setting" and out_var_now in surface_by_output:
                allowed_surfaces = surface_by_output[out_var_now]
                if isinstance(d_val, list) and d_val and d_val[0] not in allowed_surfaces:
                    if "OH" in allowed_surfaces:
                        canonical[d_key] = ["OH", 1.0, 10.0]
                    elif "QH" in allowed_surfaces:
                        canonical[d_key] = ["QH", 0.0, 0.0]
                    else:
                        continue
                    defaults_applied.append(d_key)
                    continue
            if d_key in layer_field_set:
                canonical[d_key] = _adapt_layer_default(d_val, inferred_layers)
            else:
                canonical[d_key] = list(d_val) if isinstance(d_val, list) else d_val
            defaults_applied.append(d_key)
            source_by_field[d_key] = "contract_default"

        labels = _resolve_parameter_labels(contract)

        # Step 4: Validate against JSON Schema (Draft 2020-12 via jsonschema if installed).
        # Never allow external $ref network/file retrieval (prevents SSRF via tampered bundles).
        if schema:
            assert_local_schema_refs(schema)
            if jsonschema is not None:
                registry = _build_local_only_registry()
                validator = (
                    jsonschema.Draft202012Validator(schema, registry=registry)
                    if registry is not None
                    else jsonschema.Draft202012Validator(schema)
                )
                for err in sorted(validator.iter_errors(canonical), key=lambda e: list(e.path)):
                    field_path = ".".join(str(p) for p in err.path) or (
                        err.validator_value if err.validator == "required" else "task_data"
                    )
                    errors.append(
                        {
                            "field": str(field_path),
                            "label": labels.get(str(field_path), str(field_path)),
                            "code": "SCHEMA_VIOLATION",
                            "message": err.message,
                        }
                    )
            else:
                for err in _basic_schema_validate(canonical, schema):
                    err.setdefault("label", labels.get(str(err.get("field", "")), str(err.get("field", ""))))
                    errors.append(err)

        # Step 5: Equal-length layer vector checks (never silently pad).
        present_layer_lengths: dict[str, int] = {}
        for lf in layer_fields:
            if lf in canonical and isinstance(canonical[lf], list):
                present_layer_lengths[lf] = len(canonical[lf])
        unique_lengths = set(present_layer_lengths.values())
        if len(unique_lengths) > 1:
            errors.append(
                {
                    "field": "layers",
                    "label": "Snow/soil layer arrays",
                    "code": "LAYER_LENGTH_MISMATCH",
                    "message": f"Layer arrays must have equal length; got {present_layer_lengths}.",
                }
            )

        # Step 6: Surface model compatibility by output_var (e.g., QH for tb vs OH for sigma).
        out_var = canonical.get("output_var")
        surf = canonical.get("surf_model_setting")
        if out_var in surface_by_output and isinstance(surf, list) and surf:
            allowed_surfaces = surface_by_output[out_var]
            if isinstance(surf[0], str) and surf[0] not in allowed_surfaces:
                errors.append(
                    {
                        "field": "surf_model_setting",
                        "label": labels.get("surf_model_setting", "surf_model_setting"),
                        "code": "INVALID_SURFACE_MODEL",
                        "message": f"For output_var='{out_var}', surf_model_setting[0] must be one of {allowed_surfaces}, got '{surf[0]}'.",
                    }
                )

        parameter_summary = []
        for key in sorted(canonical.keys()):
            row = {
                "name": key,
                "label": labels.get(key, key),
                "value": canonical[key],
                "unit": units_map.get(key, ""),
                "source": source_by_field.get(key, "model_derived"),
            }
            field_changes = [change for change in changes if change.get("field") == key]
            if key in original_inputs and field_changes:
                row["original_input"] = original_inputs[key]
                row["normalizations"] = field_changes
            parameter_summary.append(row)

        return ValidationResult(
            valid=len(errors) == 0,
            model_id=contract["model_id"],
            canonical_params=canonical,
            changes=changes,
            warnings=warnings,
            errors=errors,
            required_credits=int(contract.get("credits", self.settings.default_model_credits)),
            contract_revision=str(contract["contract_revision"]),
            units=units_map,
            defaults_applied=defaults_applied,
            parameter_labels=labels,
            parameter_summary=parameter_summary,
        )

    def search_docs(
        self,
        query: str = "",
        *,
        model_id: Optional[str] = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        manifest = self.load_manifest()
        docs = manifest.get("docs") or []
        terms = [t for t in query.lower().split() if t]
        scored: list[tuple[int, dict[str, Any]]] = []

        for doc in docs:
            if model_id and doc.get("model_id") and str(doc["model_id"]).lower() != model_id.lower():
                continue
            path = self._resolve_file(str(doc["path"]))
            text = path.read_text(encoding="utf-8", errors="replace")
            haystack = f"{doc.get('title', '')} {' '.join(doc.get('tags') or [])} {text}".lower()
            if terms:
                score = sum(haystack.count(term) for term in terms)
                if score == 0:
                    continue
            else:
                score = 1
            snippet = text[:800]
            if terms:
                first_pos = min((text.lower().find(t) for t in terms if text.lower().find(t) >= 0), default=0)
                start = max(0, first_pos - 160)
                snippet = text[start : start + 800]
            scored.append(
                (
                    score,
                    {
                        "doc_id": doc["doc_id"],
                        "title": doc["title"],
                        "model_id": doc.get("model_id"),
                        "category": doc.get("category", "guide"),
                        "path": doc["path"],
                        "score": score,
                        "snippet": snippet,
                    },
                )
            )

        scored.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored[: max(1, min(limit, 20))]]

    def get_doc(self, doc_id_or_path: str) -> dict[str, Any]:
        manifest = self.load_manifest()
        for doc in manifest.get("docs") or []:
            if doc.get("doc_id") == doc_id_or_path or doc.get("path") == doc_id_or_path:
                path = self._resolve_file(str(doc["path"]))
                return {
                    "doc_id": doc["doc_id"],
                    "title": doc["title"],
                    "model_id": doc.get("model_id"),
                    "category": doc.get("category", "guide"),
                    "content": path.read_text(encoding="utf-8", errors="replace"),
                }
        raise ContractError("DOC_NOT_FOUND", f"Document '{doc_id_or_path}' not found in static bundle.")
