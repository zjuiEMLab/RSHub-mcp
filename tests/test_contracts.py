"""Tests for StaticBundleContractProvider (`bundle_version: 1`)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from rshub_mcp.config import Settings
from rshub_mcp.contracts import (
    ContractError,
    StaticBundleContractProvider,
    assert_local_schema_refs,
    validate_identifier,
)


def write_sample_bundle(root: Path) -> Path:
    (root / "contracts").mkdir(parents=True, exist_ok=True)
    (root / "docs").mkdir(parents=True, exist_ok=True)

    contract = {
        "bundle_version": 1,
        "model_id": "dmrt_tri/python",
        "package": "DMRT_TRI/python",
        "scenario_flag": "snow",
        "algorithm": "tri",
        "output_vars": ["tb", "sigma"],
        "credits": 2,
        "units": {
            "fGHz": "GHz",
            "angle": "deg",
            "depth": "cm",
            "rho": "g/cm3",
            "Tsnow": "K",
            "Tg": "K",
        },
        "defaults": {
            "clayfrac": 0.3,
        },
        "layer_fields": ["depth", "rho", "Tsnow"],
        "scalar_to_array_fields": ["Tsnow"],
        "input_aliases": {
            "frequency": "fGHz",
            "incidence_angle": "angle",
            "ground_temp": "Tg",
        },
        "ignored_input_fields": ["layers"],
        "surface_models_by_output": {
            "tb": ["QH"],
            "sigma": ["OH"],
        },
        "json_schema": {
            "type": "object",
            "required": ["scenario_flag", "algorithm", "output_var", "fGHz", "angle", "depth", "rho", "Tsnow", "Tg"],
            "properties": {
                "scenario_flag": {"type": "string", "enum": ["snow"]},
                "algorithm": {"type": "string", "enum": ["tri"]},
                "output_var": {"type": "string", "enum": ["tb", "sigma"]},
                "fGHz": {"type": "number", "minimum": 0.1, "maximum": 100},
                "angle": {"type": "number", "minimum": 0, "maximum": 180},
                "depth": {"type": "array", "minItems": 1, "items": {"type": "number", "minimum": 0}},
                "rho": {"type": "array", "minItems": 1, "items": {"type": "number", "minimum": 0.01, "maximum": 0.7}},
                "Tsnow": {"type": "array", "minItems": 1, "items": {"type": "number", "minimum": 200, "maximum": 280}},
                "Tg": {"type": "number", "minimum": 200, "maximum": 300},
                "clayfrac": {"type": "number", "minimum": 0, "maximum": 1},
                "surf_model_setting": {"type": "array"},
            },
        },
    }
    (root / "contracts" / "dmrt_tri__python.json").write_text(json.dumps(contract), encoding="utf-8")
    (root / "docs" / "dmrt_tri_guide.md").write_text(
        "# DMRT-TRI Guide\nSnow layers are ordered top-to-bottom. Use QH for passive tb and OH for active sigma.\n",
        encoding="utf-8",
    )

    manifest = {
        "bundle_version": 1,
        "generated_at": "2026-11-22T00:00:00Z",
        "models": [
            {
                "model_id": "dmrt_tri/python",
                "name": "DMRT TRI",
                "package": "DMRT_TRI/python",
                "scenario_flag": "snow",
                "algorithm": "tri",
                "output_vars": ["tb", "sigma"],
                "privilege_level": 0,
                "credits": 2,
                "runtime_tier": "fast",
                "ready": True,
                "summary": "Wet snow tricontinuous DMRT",
                "contract_path": "contracts/dmrt_tri__python.json",
                "doc_paths": ["docs/dmrt_tri_guide.md"],
            },
            {
                "model_id": "lut/dmrt",
                "name": "DMRT GPU LUT",
                "package": "LUT/DMRT",
                "scenario_flag": "snow",
                "algorithm": "rt",
                "output_vars": ["lut"],
                "privilege_level": 50,
                "credits": 15,
                "runtime_tier": "hpc",
                "ready": True,
                "summary": "GPU LUT generator",
                "contract_path": "contracts/dmrt_tri__python.json",
                "doc_paths": [],
            },
        ],
        "docs": [
            {
                "doc_id": "dmrt_tri_guide",
                "title": "DMRT-TRI Agent Guide",
                "model_id": "dmrt_tri/python",
                "category": "agent-guide",
                "path": "docs/dmrt_tri_guide.md",
                "tags": ["snow", "dmrt", "tri"],
            }
        ],
    }
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


class ContractProviderTests(unittest.TestCase):
    def test_list_models_respects_privilege_level(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = write_sample_bundle(Path(tmp))
            provider = StaticBundleContractProvider(Settings(contract_dir=bundle))

            public_models = provider.list_models(max_privilege_level=0)
            self.assertEqual([m.model_id for m in public_models], ["dmrt_tri/python"])
            self.assertEqual(public_models[0].credits, 2)

            all_models = provider.list_models(max_privilege_level=50)
            self.assertEqual(len(all_models), 2)

    def test_validate_and_normalize_converts_units_aliases_and_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = write_sample_bundle(Path(tmp))
            provider = StaticBundleContractProvider(Settings(contract_dir=bundle))

            res = provider.validate_and_normalize(
                "dmrt_tri/python",
                {
                    "output_var": "tb",
                    "frequency": {"value": 37000, "unit": "MHz"},
                    "incidence_angle": 40,
                    "depth": {"value": [100, 200], "unit": "mm"},
                    "rho": [0.25, 0.35],
                    "Tsnow": {"value": [-5, -3], "unit": "°C"},
                    "ground_temp": {"value": -2, "unit": "C"},
                    "surf_model_setting": ["QH", 0.1, 7],
                    "layers": 2,
                },
            )
            self.assertTrue(res.valid, res.errors)
            self.assertEqual(res.canonical_params["fGHz"], 37.0)
            self.assertEqual(res.canonical_params["depth"], [10.0, 20.0])
            self.assertEqual(res.canonical_params["Tsnow"], [268.15, 270.15])
            self.assertEqual(res.canonical_params["Tg"], 271.15)
            self.assertEqual(res.canonical_params["clayfrac"], 0.3)
            self.assertIn("clayfrac", res.defaults_applied)
            self.assertEqual(res.required_credits, 2)
            by_name = {row["name"]: row for row in res.parameter_summary}
            self.assertEqual(by_name["depth"]["source"], "user")
            self.assertEqual(by_name["depth"]["original_input"], {"value": [100, 200], "unit": "mm"})
            self.assertEqual(by_name["depth"]["normalizations"][0]["action"], "unit_convert")
            self.assertEqual(by_name["scenario_flag"]["source"], "model_derived")
            self.assertEqual(by_name["algorithm"]["source"], "model_derived")
            self.assertEqual(by_name["clayfrac"]["source"], "contract_default")

    def test_rejects_layer_mismatch_unknown_param_and_wrong_surface_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = write_sample_bundle(Path(tmp))
            provider = StaticBundleContractProvider(Settings(contract_dir=bundle))

            res = provider.validate_and_normalize(
                "dmrt_tri/python",
                {
                    "output_var": "tb",
                    "fGHz": 37,
                    "angle": 40,
                    "depth": [10, 20],
                    "rho": [0.25],  # mismatched layer length!
                    "Tsnow": [270, 271],
                    "Tg": 270,
                    "surf_model_setting": ["OH", 0.5, 5],  # invalid for tb!
                    "bogus_param": 42,  # unknown parameter!
                },
            )
            self.assertFalse(res.valid)
            codes = {err["code"] for err in res.errors}
            self.assertIn("LAYER_LENGTH_MISMATCH", codes)
            self.assertIn("INVALID_SURFACE_MODEL", codes)
            self.assertIn("UNKNOWN_PARAMETER", codes)

    def test_search_docs_and_bad_bundle_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = write_sample_bundle(Path(tmp))
            provider = StaticBundleContractProvider(Settings(contract_dir=bundle))

            hits = provider.search_docs("top-to-bottom", model_id="dmrt_tri/python")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["doc_id"], "dmrt_tri_guide")

            (bundle / "manifest.json").write_text(json.dumps({"bundle_version": 99}), encoding="utf-8")
            with self.assertRaises(ContractError):
                provider.load_manifest(force_reload=True)

    def test_remote_schema_ref_ssrf_is_blocked(self) -> None:
        # Local in-document fragment $ref is allowed
        assert_local_schema_refs({"$defs": {"t": {"type": "number"}}, "properties": {"Tg": {"$ref": "#/$defs/t"}}})

        # Remote HTTP / file $ref and $dynamicRef are blocked
        for bad_schema in (
            {"properties": {"fGHz": {"$ref": "http://127.0.0.1:9999/ssrf.json"}}},
            {"properties": {"fGHz": {"$ref": "https://evil.example/schema.json"}}},
            {"properties": {"fGHz": {"$ref": "file:///etc/passwd"}}},
            {"properties": {"fGHz": {"$dynamicRef": "http://127.0.0.1/dyn"}}},
        ):
            with self.assertRaises(ContractError) as ctx:
                assert_local_schema_refs(bad_schema)
            self.assertEqual(ctx.exception.code, "REMOTE_SCHEMA_REF_BLOCKED")

        # Tampered bundle contract with remote $ref fails on get_contract / validate_and_normalize
        with tempfile.TemporaryDirectory() as tmp:
            bundle = write_sample_bundle(Path(tmp))
            contract_file = bundle / "contracts" / "dmrt_tri__python.json"
            data = json.loads(contract_file.read_text(encoding="utf-8"))
            data["json_schema"]["properties"]["fGHz"] = {"$ref": "http://127.0.0.1:9999/probe"}
            contract_file.write_text(json.dumps(data), encoding="utf-8")

            provider = StaticBundleContractProvider(Settings(contract_dir=bundle))
            with self.assertRaises(ContractError) as ctx:
                provider.validate_and_normalize("dmrt_tri/python", {"fGHz": 37})
            self.assertEqual(ctx.exception.code, "REMOTE_SCHEMA_REF_BLOCKED")

    def test_validate_identifier_blocks_traversal_and_overlong_names(self) -> None:
        self.assertEqual(validate_identifier("project_name", "snow_demo-01"), "snow_demo-01")
        for bad in ("../escaped", "foo/bar", "foo\\bar", "..", ".", "a..b", "", "x" * 51, "/abs"):
            with self.assertRaises(ContractError) as ctx:
                validate_identifier("project_name", bad)
            self.assertEqual(ctx.exception.code, "INVALID_IDENTIFIER")

    def test_autofills_omitted_layer_and_scalar_defaults_with_short_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = write_sample_bundle(Path(tmp))
            cfile = bundle / "contracts" / "dmrt_tri__python.json"
            data = json.loads(cfile.read_text(encoding="utf-8"))
            data["defaults"].update(
                {
                    "kc": [10000, 10000, 10000],
                    "zp": [1.2, 1.2, 1.2],
                    "wet": [0, 0, 0],
                    "film": [0, 0, 0],
                    "mv": 0.4,
                    "clayfrac": 0.3,
                }
            )
            data["layer_fields"].extend(["kc", "zp", "wet", "film"])
            for k in ("kc", "zp", "wet", "film"):
                data["json_schema"]["properties"][k] = {"type": "array", "minItems": 1, "items": {"type": "number"}}
                data["json_schema"]["required"].append(k)
            data["json_schema"]["properties"]["mv"] = {"type": "number", "minimum": 0, "maximum": 1}
            data["json_schema"]["required"].extend(["mv", "clayfrac"])
            cfile.write_text(json.dumps(data), encoding="utf-8")

            provider = StaticBundleContractProvider(Settings(contract_dir=bundle))
            res = provider.validate_and_normalize(
                "dmrt_tri/python",
                {
                    "output_var": "tb",
                    "fGHz": 37,
                    "angle": 40,
                    "depth": {"value": [100, 200], "unit": "mm"},
                    "rho": [0.25, 0.35],
                    "Tsnow": {"value": [-5, -3], "unit": "°C"},
                    "Tg": {"value": -2, "unit": "°C"},
                    "surf_model_setting": ["QH", 0.1, 7],
                },
            )
            self.assertTrue(res.valid, res.errors)
            self.assertEqual(res.canonical_params["kc"], [10000, 10000])
            self.assertEqual(res.canonical_params["zp"], [1.2, 1.2])
            self.assertEqual(res.canonical_params["wet"], [0, 0])
            self.assertEqual(res.canonical_params["film"], [0, 0])
            self.assertEqual(res.canonical_params["mv"], 0.4)
            self.assertEqual(res.canonical_params["clayfrac"], 0.3)

            by_name = {row["name"]: row for row in res.parameter_summary}
            self.assertEqual(by_name["depth"]["source"], "user")
            self.assertEqual(by_name["kc"]["source"], "contract_default")
            self.assertNotEqual(by_name["kc"]["label"], "kc")
            self.assertIn("moisture", by_name["mv"]["label"].lower())


if __name__ == "__main__":
    unittest.main()
