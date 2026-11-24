#!/usr/bin/env python3
"""Compile RSHub-agent contracts + rshub/docs into a static `bundle_version: 1` directory.

This script is the ONLY adapter that knows RSHub-agent's internal contract YAML format.
When RSHub-agent's contract schema changes, update this exporter so `rshub-mcp` keeps
reading the exact same stable `bundle_version: 1` manifest and JSON Schemas.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml


_COMMON_PARAMETER_LABELS = {
    "scenario_flag": "Target scenario (snow, soil, veg, icesheet)",
    "algorithm": "Radiative transfer / scattering algorithm",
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
    "scatters": "Canopy scatterer geometry & density entries",
    "Height_total": "Total canopy height",
    "sm": "Soil volumetric moisture",
    "rmsh": "Soil surface RMS height",
    "clay": "Soil clay fraction",
    "kl": "Normalized surface correlation length (k*l)",
    "ks": "Normalized surface RMS height (k*s)",
    "rough_type": "Surface correlation function (1=Gaussian, 2=Exp, 3=1.5-power)",
}


def _extract_short_label(name: str, notes: str) -> str:
    if name in _COMMON_PARAMETER_LABELS:
        return _COMMON_PARAMETER_LABELS[name]
    cleaned = re.sub(r"^Default:\s*`[^`]+`\.?\s*", "", (notes or "").strip())
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    first_clause = re.split(r"[.;]", cleaned, maxsplit=1)[0].strip()
    return first_clause or name


_RUNTIME_TIER_BY_PACKAGE = {
    "AIEM/python": "fast",
    "SMRT": "fast",
    "DMRT_QMS": "fast",
    "DMRT_BIC-v1": "fast",
    "DMRT_TRI/python": "fast",
    "VPRT/python": "medium",
    "VPRT/v0": "medium",
    "VART/python": "medium",
    "VART/matlab": "medium",
    "WSIS/v1": "medium",
    "NMM3D-VIE-DDA/v1": "hpc",
    "NMM3D_SIE/v1": "hpc",
    "LUT/DMRT": "hpc",
}

_DOC_FOLDER_TO_MODEL = {
    "DMRT_TRI": "dmrt_tri/python",
    "DMRT_QMS": "dmrt_qms",
    "DMRT_BIC": "dmrt_bic-v1",
    "NMM3D_VIE_DDA": "nmm3d-vie-dda/v1",
    "VPRT": "vprt/python",
}


def _digest(data: Any) -> str:
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _compile_parameter_schema(param_spec: dict[str, Any]) -> dict[str, Any]:
    raw_schema = param_spec.get("schema")
    schema: dict[str, Any] = dict(raw_schema) if isinstance(raw_schema, dict) else {}

    if not schema and param_spec.get("accepted_type"):
        accepted = str(param_spec["accepted_type"]).strip().lower()
        if accepted in {"string", "number", "integer", "boolean", "array", "object"}:
            schema["type"] = accepted

    if param_spec.get("allowed_values"):
        schema["enum"] = list(param_spec["allowed_values"])

    minimum = param_spec.get("minimum")
    maximum = param_spec.get("maximum")
    if minimum is not None:
        schema["minimum"] = minimum
    if maximum is not None:
        schema["maximum"] = maximum

    if param_spec.get("notes"):
        schema["description"] = str(param_spec["notes"])
    return schema


def _compile_contract(
    model_id: str,
    entry: dict[str, Any],
    raw_contract: dict[str, Any],
    credits: int,
) -> dict[str, Any]:
    routes = [r for r in (entry.get("routes") or []) if r.get("output_var") != "test"]
    output_vars = sorted({str(r["output_var"]) for r in routes if r.get("output_var")})
    first_route = routes[0] if routes else {}

    properties: dict[str, Any] = {}
    required: list[str] = []
    units: dict[str, str] = {}
    defaults: dict[str, Any] = {}
    layer_fields: list[str] = []
    scalar_to_array_fields: list[str] = []
    parameter_notes: dict[str, str] = {}
    parameter_labels: dict[str, str] = {}

    for pname, pspec in (raw_contract.get("parameters") or {}).items():
        if not isinstance(pspec, dict):
            continue
        # Skip placeholders with no type/schema/default/required info.
        has_definition = any(
            pspec.get(k) not in (None, "", [])
            for k in ("schema", "accepted_type", "required", "source_default", "units", "notes")
        )
        if not has_definition:
            continue

        properties[pname] = _compile_parameter_schema(pspec)
        if pspec.get("required") is True:
            required.append(pname)
        if pspec.get("units"):
            units[pname] = str(pspec["units"])
        if "source_default" in pspec and pspec["source_default"] is not None:
            defaults[pname] = pspec["source_default"]
        if str(pspec.get("shape") or "").strip().lower() == "layers":
            layer_fields.append(pname)
        if str(pspec.get("normalize") or "").strip() == "scalar_to_array":
            scalar_to_array_fields.append(pname)
        notes_str = str(pspec.get("notes") or "")
        if notes_str:
            parameter_notes[pname] = notes_str
        parameter_labels[pname] = _extract_short_label(pname, notes_str)

    if output_vars and "output_var" in properties:
        properties["output_var"]["enum"] = output_vars

    json_schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": properties,
        "required": sorted(set(required)),
        "additionalProperties": False,
    }

    compiled = {
        "bundle_version": 1,
        "model_id": model_id,
        "package": str(entry.get("package") or raw_contract.get("package") or model_id),
        "scenario_flag": str(first_route.get("scenario_flag") or ""),
        "algorithm": str(first_route.get("algorithm") or ""),
        "output_vars": output_vars,
        "credits": credits,
        "units": units,
        "defaults": defaults,
        "layer_fields": sorted(layer_fields),
        "scalar_to_array_fields": sorted(scalar_to_array_fields),
        "input_aliases": dict(raw_contract.get("input_aliases") or {}),
        "ignored_input_fields": list(raw_contract.get("ignored_input_fields") or []),
        "ignored_input_prefixes": list(raw_contract.get("ignored_input_prefixes") or []),
        "surface_models_by_output": dict(raw_contract.get("surface_models_by_output") or {}),
        "parameter_labels": parameter_labels,
        "parameter_notes": parameter_notes,
        "json_schema": json_schema,
    }
    compiled["contract_revision"] = _digest(compiled)
    return compiled


def export_bundle(
    *,
    agent_dir: Path,
    docs_dir: Optional[Path],
    output_dir: Path,
    default_credits: int = 1,
    credits_map: Optional[dict[str, int]] = None,
) -> dict[str, Any]:
    contracts_root = agent_dir / "app" / "skills" / "rshub-environment" / "contracts"
    index_path = contracts_root / "index.yaml"
    if not index_path.exists():
        raise FileNotFoundError(f"Could not find RSHub-agent index.yaml at {index_path}")

    index_data = yaml.safe_load(index_path.read_text(encoding="utf-8")) or {}
    credits_lookup = credits_map or {}

    if output_dir.exists():
        shutil.rmtree(output_dir)
    (output_dir / "contracts").mkdir(parents=True, exist_ok=True)
    (output_dir / "docs").mkdir(parents=True, exist_ok=True)

    manifest_docs: list[dict[str, Any]] = []
    docs_by_model: dict[str, list[str]] = {}

    if docs_dir is not None and docs_dir.exists():
        for md_file in sorted(docs_dir.rglob("*.md")):
            # Exclude paper benchmark datasets and figures READMEs.
            rel = md_file.relative_to(docs_dir)
            if "papers" in rel.parts or "figures" in rel.parts:
                continue
            dest_rel = Path("docs") / rel
            dest_abs = output_dir / dest_rel
            dest_abs.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(md_file, dest_abs)

            top = rel.parts[0] if len(rel.parts) > 1 else ""
            mapped_model = _DOC_FOLDER_TO_MODEL.get(top)
            doc_id = str(rel.with_suffix("")).replace("/", "_").lower()
            manifest_docs.append(
                {
                    "doc_id": doc_id,
                    "title": md_file.stem.replace("_", " "),
                    "model_id": mapped_model,
                    "category": "agent-guide" if "agent-guide" in md_file.name else "model-doc",
                    "path": dest_rel.as_posix(),
                    "tags": [p.lower() for p in rel.parts[:-1]],
                }
            )
            if mapped_model:
                docs_by_model.setdefault(mapped_model, []).append(dest_rel.as_posix())

    manifest_models: list[dict[str, Any]] = []
    for entry in index_data.get("models") or []:
        routes = [r for r in (entry.get("routes") or []) if r.get("output_var") != "test"]
        if not routes:
            continue
        package = str(entry["package"])
        model_id = package.lower()
        contract_rel_src = Path(str(entry["contract"]))
        contract_src = contracts_root / contract_rel_src
        if not contract_src.exists():
            continue

        raw_contract = yaml.safe_load(contract_src.read_text(encoding="utf-8")) or {}
        model_credits = int(credits_lookup.get(model_id, credits_lookup.get(package, default_credits)))
        compiled = _compile_contract(model_id, entry, raw_contract, credits=model_credits)

        contract_out_rel = Path("contracts") / f"{model_id.replace('/', '__')}.json"
        (output_dir / contract_out_rel).write_text(
            json.dumps(compiled, indent=2),
            encoding="utf-8",
        )

        first = routes[0]
        privilege_level = min(int(r.get("privilege_level", 0)) for r in routes)
        ready = bool(raw_contract.get("approved_for_harness", False))
        manifest_models.append(
            {
                "model_id": model_id,
                "name": str(first.get("model_name") or package),
                "package": package,
                "scenario_flag": str(first["scenario_flag"]),
                "algorithm": str(first["algorithm"]),
                "output_vars": compiled["output_vars"],
                "privilege_level": privilege_level,
                "credits": model_credits,
                "runtime_tier": _RUNTIME_TIER_BY_PACKAGE.get(package, "medium"),
                "ready": ready,
                "summary": f"{first.get('model_name', package)} ({first['scenario_flag']}/{first['algorithm']})",
                "contract_path": contract_out_rel.as_posix(),
                "doc_paths": docs_by_model.get(model_id, []),
            }
        )

    manifest = {
        "bundle_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "models": manifest_models,
        "docs": manifest_docs,
    }
    (output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Export RSHub-agent contracts to static bundle-v1.")
    parser.add_argument("--agent-dir", type=Path, required=True, help="Path to RSHub-agent checkout")
    parser.add_argument("--docs-dir", type=Path, default=None, help="Optional path to rshub/docs")
    parser.add_argument("--output", type=Path, required=True, help="Output directory for bundle-v1")
    parser.add_argument("--default-credits", type=int, default=1, help="Default per-model credit cost")
    parser.add_argument("--credits-map", type=Path, default=None, help="Optional JSON file mapping model_id -> credits")
    args = parser.parse_args()

    credits_map = None
    if args.credits_map is not None:
        credits_map = json.loads(args.credits_map.read_text(encoding="utf-8"))

    manifest = export_bundle(
        agent_dir=args.agent_dir.resolve(),
        docs_dir=args.docs_dir.resolve() if args.docs_dir else None,
        output_dir=args.output.resolve(),
        default_credits=args.default_credits,
        credits_map=credits_map,
    )
    print(
        f"Exported bundle_version=1 to {args.output.resolve()}: "
        f"{len(manifest['models'])} models, {len(manifest['docs'])} docs."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
