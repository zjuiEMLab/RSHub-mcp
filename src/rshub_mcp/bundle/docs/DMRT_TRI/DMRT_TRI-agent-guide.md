# DMRT-TRI agent guide

This guide gives an agent enough context to answer model questions and prepare a clear DMRT-TRI request. It is a research and usage summary, not an executable model specification. The versioned RSHub parameter contract remains authoritative for request validation.

## Sources and confidence

The maintained developer interface is `rshub/docs/DMRT_TRI/DMRT_TRI.md`; defaults are in `default-params.json`; the runnable example is `rshub/demo/Snow-demo-DMRT-TRI.ipynb`. This guide is maintained alongside those files. Run `python scripts/sync_rshub_model_docs.py` from the RSHub-agent checkout to refresh the agent copies after any source document or notebook changes. The sync reads notebook cells as text and does not execute them.

The citation of record is the published IEEE journal article [R01]. The current line-level evidence map was assembled against the TechRxiv v1 manuscript [R01-preprint], which remains the body text in the packaged paper corpus; those locators have not all been checked against the publisher PDF. The results describe the paper’s experiments and are not universal model guarantees. `references.yml` records this version distinction.

**Source-code status:** the local workspaces contain the agent’s `source-observations.json` inventory but not the listed `RShub-packages` implementation files. The code map below is therefore provisional and based on recorded file paths, route metadata, parameter reads, and filenames. It is not a line-by-line code review. Do not present internal source paths or code to end users. Do not infer undocumented subfunction behavior from a filename.

## What the model does

DMRT-TRI is a forward model for passive brightness temperature (`tb`) and active radar backscatter (`sigma`) from layered snow. The RSHub route is `scenario_flag=snow`, `algorithm=tri`; choose exactly one `output_var`: `tb` or `sigma`.

Wet snow is represented as a three-material random composite of ice, liquid water, and air, with liquid water further divided into continuous films and separate droplets. A thresholded random field assigns each voxel to ice, film, air, or droplet. The field is a sum of random-phase cosine waves; the wavenumber magnitude follows a Gamma distribution parameterized by mean wavenumber `⟨ζ⟩` and shape parameter `b`. The paper describes this random-field construction using earlier dense-medium and bicontinuous random-medium work [R02, R04, R05].

The paper's working hypothesis, inferred from its stated motivation rather than a formal hypothesis test, is that representing wet-snow water as connected films plus separate droplets changes electromagnetic scattering, absorption, brightness temperature, and backscatter relative to simpler wet-snow mixing assumptions [R01].

The paper uses DDA to solve the voxelized volume-integral equation and estimates scattering, absorption, phase-matrix terms, and effective permittivity over random realizations. A multilayer dense-media radiative-transfer calculation then predicts brightness temperatures and radar backscatter from the snowpack [R09]. These equations explain the model family; the precise implementation details and numerical options of the deployed RSHub code still need source-checkout review.

### Established physics and paper-specific additions

- **Established foundation:** bicontinuous random media and numerical electromagnetic scattering for dry snow precede this paper [R02]. The layered DMRT treatment of active/passive snow observations also predates it [R06, R07, R09].
- **Previously published tri-continuous idea:** Huang et al. already studied bi/tri-continuous media for wet snow and firn at L-band [R03]. Do not describe the entire three-material geometry as first introduced by this paper.
- **Additions claimed by this paper:** This paper separates liquid water into films and droplets in the generated geometry, uses DDA for the reported Ku/Ka characterization, and presents an effective-permittivity method that matches the coherent field and enforces the relation between extinction and the imaginary effective wavenumber. The paper contrasts this with the earlier L-band method [R03].
- **Application:** forward simulation and interpretation of wet-snow passive and active microwave signatures. The paper does not present a completed operational SWE retrieval. It discusses retrieval integration as future work and reports integration with RSHub.

## Inputs, requirements, and constraints

All three routing selectors are required in a job: `scenario_flag=snow`, `algorithm=tri`, and `output_var=tb` (passive) or `sigma` (active). The current DMRT-TRI agent contract marks its typed scientific inputs as required. Required fields must be explicitly supplied or confirmed by the user; source-code, notebook, and paper defaults do not satisfy them. Naming or selecting a demo/notebook does not confirm its parameter values; ask for missing required values even when an example is available. Apply a recorded default only when a contract marks that field `required: false`, and only after checking its type, bounds, dependencies, and cross-field constraints. The effective values must be shown to the user in the draft. Do not claim the original package accepts a missing field unless its active route contract says so.

For a requested multilayer profile, `depth` sets the layer count; when it is absent, use the consistent count of other explicitly supplied layer arrays. The length of a stored `source_default` describes only that default and never defines the profile length. Accept a required array supplied by the user when it matches the profile even if its recorded default has another length. All layer-shaped arrays must have the same number of values as the profile. If an optional layer default has a different length, name the field, state the default and expected counts, and ask the user for exactly the expected number of values. Never pad or repeat a vector. For a missing required layer input, state the field name, key, units, and expected number of values.

| Input | Meaning and unit | Shape / current contract bounds | Agent handling |
| --- | --- | --- | --- |
| `fGHz` | Observation frequency, GHz | scalar or nonempty array; no numeric bound recorded | Ask the user to supply it because the current contract marks it required. Paper validation covers 16.7 and 37 GHz; this is not a complete supported-frequency range. |
| `angle` | Incidence angle, degrees | scalar or array; contract 0–180° | Ask the user to supply it because the current contract marks it required. Paper validation optimized at 40° and compared across 30–60°. Do not treat 0–180° as a scientifically validated range. |
| `depth` | Layer thickness, cm | one value per layer; no contract bound | Positive physical thickness is expected, but a supported interval is not documented. |
| `rho` | Snow density, g/cm³ | one value per layer; contract 0.01–0.7 | Current contract bound, not a claimed validation interval. |
| `kc` | `⟨ζ⟩` / inverse grain-scale parameter | one value per layer; documentation calls it a layered zeta parameter; no contract bound | Demo comments use m⁻¹; developer docs should confirm the unit and mapping to `⟨ζ⟩`. Paper sensitivity tests use 5,000, 10,000, and 15,000 m⁻¹. |
| `zp` | `b`, wavenumber-distribution shape / aggregation parameter | one value per layer; no contract bound | Dimensionless by model meaning; docs should declare the unit and valid interval. Paper tests use 0.5, 1.2, and 2. |
| `wet` | Layer liquid-water content, currently documented as percent | one value per layer; contract 0–100% | Paper uses 0%, 2%, and 10% in representative sweeps. The developer docs should state whether percent is volumetric and how it maps to phase volume fraction. |
| `film` | Percentage of total liquid water assigned to film morphology | one value per layer; contract 0–100% | Pair with `wet`; define whether the remainder is droplet water. Paper examples use a 70:30 film:drop split. |
| `Tsnow` | Layer snow temperature, K | one value per layer; contract 200–280 K | Current contract bound, not a paper-validated interval. |
| `Tg` | Ground temperature, K | scalar; contract 200–300 K | Current contract bound. |
| `mv` | Volumetric soil moisture | scalar; contract 0–1 | Dimensionless fraction; docs should say whether callers enter 0–1 or percent. |
| `clayfrac` | Soil clay fraction | scalar; contract 0–1 | Dimensionless fraction; docs should define the soil representation. |
| `surf_model_setting` | Boundary model and its parameters | exactly 3 items in current contract | Passive: `["QH", q, h]`. Active: `["OH", rms_cm, cl_over_rms]`. Use the tuple for the selected mode and state units for each slot. |

**Layer length rule:** `depth`, `rho`, `kc`, `zp`, `wet`, `film`, and `Tsnow` must all have the same nonzero number of entries. The four-layer demo uses four values in each. The original source observations report that some lower-level code can pad shorter arrays; the agent contract intentionally rejects unequal lengths to prevent silent assumptions. Do not rely on source padding.

**Mode rule:** use `tb` for passive brightness-temperature output and `sigma` for active backscatter. The notebook comment mentions `bs` as an active label, but `bs` is not an allowed DMRT-TRI route value in the current contract. Use `sigma`.

**Defaults are currently inconsistent.** `DMRT_TRI.md`, `default-params.json`, and the RSHub-agent contract disagree for several defaults, including frequency, angle, temperature, soil moisture, and surface settings. The active route contract controls validation. Its recorded defaults are reference metadata only for required fields; developers should mark a field `required: false` before an agent may apply its `source_default`. Developers should reconcile the source docs/defaults and regenerate rather than allowing the agent to choose whichever value looks plausible. The generated runtime reference lists these differences.

The source paper estimates `⟨ζ⟩` from observed grain size using a relationship attributed to earlier snow work [R08]. This is a paper-specific estimation approach, not a universal conversion rule for every snow measurement method.

## Source-code map (provisional)

The agent source inventory records these route and file roles:

| Path group recorded by inventory | What can currently be said |
| --- | --- |
| `python/wrapper/run_DMRT_Tri_model.py`; `python/code/run_DMRT_TRI.py` | Registered Python wrapper and top-level route selector for the active/passive implementation. The inventory records both `tb` and `sigma` dispatching through the wrapper. |
| `python/code/passive/DMRT_Tri_passive.py`, `DMRT_passive.py`, `fun_DMRTpassive.py` | Passive implementation files; parameter-read evidence shows frequency, angle, snow-layer properties, temperatures, and soil properties are consumed in this branch. Exact function call graph is unverified. |
| `python/code/active/DMRT_Tri_active.py`, `DMRT_active.py`, `AMLDRS.py`, `support_function.py` | Active implementation and helper filenames recorded by the inventory. Exact responsibilities beyond route and parameter-read observations are unverified. |
| `python/code/common/load_snowpack_wet.py`, `loadbicfile_wet.py` | Shared wet-snow / bicontinuous loading filenames; behavior and file formats need source review. |
| `python/code/common/Fresnel.py`, `GLNodeWt.py`, soil-permittivity modules; `passive/rough_ref_QH.py`, `rough_ref_WM.py` | Shared optics, quadrature, soil, and surface-related modules inferred from filenames. Confirm functions, inputs, and outputs against source before documenting them as fact. |

The inventory observes required field reads for the layered arrays, empty-frequency rejection, scalar-to-list normalization, and a source-level padding path for shorter layer arrays. The stricter equal-length harness rule above overrides that padding for agent requests. The inventory also flags drift between package defaults, developer docs, and agent defaults. These are metadata observations, not a substitute for reviewing the package at a pinned commit.

## Demo notebook: four-layer worked example

The notebook’s actual values form a **four-layer**, passive example: `scenario_flag=snow`, `algorithm=tri`, `output_var=tb`, `fGHz=[37]`, and `angle=0,5,…,65°`. Snow inputs in top-to-bottom order as presented in the demo are `depth=[6,1.5,10,10] cm`, `rho=[0.45,0.3,0.21,0.27] g/cm³`, `zp=[1.2,1.2,1.2,1.2]`, `kc=[8000,10000,6000,5000]`, `Tsnow=[273.15]*4 K`, `wet=[2,8,0,0]%`, `film=[0,0,0,0]%`; soil inputs are `Tg=273.2 K`, `mv=0.4`, `clayfrac=0.3`, and passive QH settings `["QH",1,10]`.

The workflow submits a job, checks completion, downloads `Tb_v0`, `Tb_h0`, and `inc_ang`, then plots vertical and horizontal brightness temperature against angle. These are example inputs, not recommended defaults. The notebook contains stale comments saying “3-layer” and mentioning `bs`; its cell values and current route show four layers and `sigma` for active mode. It also includes a token placeholder and a logging cell with undefined `task_name1`, `task_name2`, and `data2`; agents must not copy credential-handling or logging snippets into responses. The sync script extracts only an allowlist of scientific assignments and never exports the token or executes notebook cells.

## Findings and limits reported in the paper

The main parameter sweeps are at 37 GHz, with ice volume fraction 0.3, and use a uniform 5 cm snow layer for simplified observable simulations. Those simplified outputs are described by the authors as qualitative insights rather than exact natural-snowpack replicas [R01].

- At the tested dry-to-wet conditions, increasing `⟨ζ⟩` lowered both scattering and absorption coefficients; `b` affected scattering more strongly. Higher wetness reduced sensitivity to the ice microstructure in brightness temperature, while backscatter remained sensitive to `b` and `⟨ζ⟩` [R01].
- Scattering versus water content was non-monotonic and depended on how water was split between films and droplets. Morphology affected the imaginary effective permittivity more than the real part and had its largest reported signature differences at low wetness [R01].
- In the reported sweeps, brightness temperature first rose and then fell with increasing water content; water morphology mattered most around 1–4% wetness. Backscatter declined with increasing water content, with morphology more influential around 2–6% [R01]. The paper reports differences up to about 6 K in brightness temperature and 7 dB in backscatter at 2% wetness [R01]. These figures are conditional findings, not universal error bounds or calibration rules.
- Numerical convergence tests report stable ensemble statistics above about 200 realizations. The paper uses `N_r=200`, sample size `L=10 mm`, and voxel edge `d=0.05 mm` for its Ku/Ka scattering calculations [R01]. Its high-contrast water-sphere test also shows that DDA accuracy depends on voxel size and GMRES tolerance; the paper uses tolerance `10⁻³` [R01]. These are paper experiment settings and are not documented as user-settable RSHub inputs.

### Validation evidence and limitations

The paper compares to NoSREx observations for a wet period in November 2010, using a measured six-layer, roughly 56 cm snowpack. Parameters were optimized at 40° and carried across 30–60°. At 37 GHz, the reported passive differences at 40° are 1.43 K (H) and 0.88 K (V). For active observations at 16.7 GHz, the best-match scenario reports differences of 0.95, 0.24, 0.69, and 0.77 dB for VV, VH, HH, and HV. That active comparison adjusted the bottom three modeled layers to dry snow to account for uncertainty in measured wetness; it should not be presented as an unadjusted independent validation [R01, R11].

The paper says the DDA cost/storage prevented full parameter optimization and that microstructure parameters were fixed or estimated from a grain-size relationship. Its validation therefore supports specific observed cases, frequencies, angles, and parameter choices; it does not establish performance for every snow type, wetness regime, frequency, or layer count. The code’s runtime domain and paper’s validated domain are separate things.

## Missing information to add to `rshub/docs`

Keep the developer-facing interface and notebook as the source files, then add/confirm these fields there so the sync can carry them into the agent corpus:

1. **Contracted inputs:** required/optional by route, accepted types, defaults with source/version, scalar versus array, and cross-field rules. State layer order and require the seven snow arrays to have equal length.
2. **Physical meaning:** define `kc` ↔ `⟨ζ⟩`, `zp` ↔ `b`, water-content basis, film fraction meaning, density basis, and how measured snowpit values map to model parameters. Include units for every parameter, including dimensionless quantities.
3. **Evidence-backed domain:** separate hard implementation limits, recommended ranges, values tested in papers, and experimentally validated ranges. Record the supporting paper/figure/table for every range; do not convert paper sweep values into a universal allowed range.
4. **Surface boundary schemas:** separate active OH and passive QH forms, per-slot units, supported alternative models, and how roughness is represented. Make invalid mode/model combinations explicit.
5. **Outputs:** exact dimensions, axis ordering, polarization conventions, file format and filenames, units and numerical meaning for `ke` and `epsr_eff`, and the unexplained `epsr_eff` shape of 9×1.
6. **Numerics and reproducibility:** hidden or internal solver controls, package version/commit, random seed policy, ensemble size, voxel/sample dimensions, convergence notes, and parameter ranges safe for runtime.
7. **Notebook repair:** make title, layer-count comments, and active-output selector match the actual four-layer values and current route; replace placeholder credential flow with secure instructions; remove or define the stale logging names.
8. **Validation table:** dataset, dates, snow regime, frequency, polarization, angle, metric, tuned parameters, whether the values are a holdout or calibration case, and known measurement/model uncertainties.

## Agent response rules

- For broad questions, explain the model purpose, phases, physics pipeline, working hypothesis, assumptions, mode selector, available inputs/outputs, and evidence limits. Use the claim IDs in the generated `DMRT_TRI-claim-map.yml` when explaining where an idea came from; it is refreshed from the maintained `references.yml`.
- Before preparing a job, get the exact contract for the selected route and compare the proposed values with the length and mode rules above. Do not supply result names as inputs.
- If values are missing or disagree, list only the exact fields still needed, with units and layer count. For a four-layer run, the complete input checklist is `depth` (cm), `rho` (g/cm³), `kc` (m⁻¹), `zp` (dimensionless), `wet` (%), `film` (%), and `Tsnow` (K) for each layer, plus `fGHz` (GHz), `angle` (degrees), `Tg` (K), `mv` (fraction), `clayfrac` (fraction), and the mode-specific `surf_model_setting`. Include the three routing selectors in the draft. Never ask the vague question “please provide missing parameters or preferences.”
- Keep code and internal source paths private. If asked about a subfunction not covered by reviewed source, say that its implementation has not yet been confirmed; do not invent an answer.
- Treat the notebook as a demonstration and the paper as evidence, not as a parameter-default authority. Preserve the user’s stated settings and show only contract-applied optional defaults explicitly in the reviewable job draft.
