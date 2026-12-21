# Cross-session analysis (draft v0.3)

## Goal

- Group the sessions of the same game and compare them.
- The more sessions (and hours of play) there are, the more reliable the diagnosis.
- Answer questions such as "did switching Proton versions, enabling DLSS or updating the driver change anything?".
- When the program cannot reach a conclusion, export the evidence (`json` and `md`) so a person or an AI assistant can continue.

## Decisions taken

| Topic | Decision |
| --- | --- |
| Game identity | `game_id` is `steam:<AppID>` when `SteamAppId` (or `STEAM_COMPAT_APP_ID`) is present in the process environment; otherwise, the normalized executable filename from `/proc/<pid>/cmdline` (lowercase, without trailing `.exe`). A `game=...` tag overrides both and also sets `display_name`. |
| Tags | One `tags.json` per session, managed atomically by `tools/tag_session.py` (keys matching `[a-z0-9][a-z0-9_.-]*`, non-empty stripped string values). Raw files (`samples.csv`, `events.csv`, `metadata.json`) are never modified. |
| Configuration fingerprint | Built from `metadata.json` (`gpu.driver_version`, `system.kernel`, `system.distro`, `target_process.compat_tool`) plus `tags.json`, excluding non-configuration keys (`game`, `notes`). |
| Comparisons | Computed **on demand** from raw data plus tags, never stored as final truth. Changing a configuration tag changes the fingerprint, so results are recomputed. |
| Evidence ladder | See the table below. |
| Spread between sessions | Min-max range with 3 or 4 sessions; median and MAD with 5 or more. |
| Short sessions | Under 5 minutes (`duration_ms < 300000`): still get an `overview` (with `is_short: true`) and appear in history, but are excluded from cross-session statistics and baselines. |
| Warm-up | Not excluded by default (open decision). A fixed cut cannot handle a long load. |

## Evidence ladder

| Sessions of the same configuration | What is shown |
| --- | --- |
| 1 | Overview only |
| 2 | Descriptive difference, labeled `indicative` |
| 3 or 4 | Comparison against the spread, labeled `reduced sample` |
| 5 or more | Stable baseline, with "unusual for this game" findings |

Changing the driver, Proton version or tags often means that 5 identical sessions can take a long time to accumulate. That is why the 3 to 4 range still produces a provisional result instead of silence.

## Principles

- One session is an **observation**, not a conclusion. A change is only claimed when there is evidence beyond normal session-to-session variation.
- Keep two kinds of change apart: **the context changed** (exact, always reportable) and **the behavior changed** (statistical, needs enough sessions).
- Never state "better" or "worse performance" without FPS or frame time. Without them, report differences in **resource usage** only.
- Every statement shows its evidence (which sessions, which metric, which values) and its limits.

## Privacy

- From `/proc/<pid>/environ`, only `SteamAppId` (or `STEAM_COMPAT_APP_ID`) and `STEAM_COMPAT_TOOL_PATHS` are inspected.
- Full command lines and full filesystem paths (including Proton install paths) are never saved: only the executable filename and the Proton directory name (`compat_tool`) are recorded in `metadata.json`.

## Building blocks

### 1. Session identity

`game_id`, `display_name` and `tags` as implemented in `tools/session_io.py` and `tools/tag_session.py`.

### 2. Session overview

Added to `analysis.json` as an additive `overview` object under the existing top-level `schema_version: 1`:

- Session-level fields: `duration_ms`, `sample_count`, and `is_short` (`duration_ms < 300000`).
- Per metric (for every continuous column in `samples.csv` — resolved by header name rather than column count under `schema_version: 1` — with at least one valid value, including `gpu_clock_mhz` and `cpu_max_core_percent` when present, while excluding bitmask channels like `gpu_throttle_reasons`): `valid_samples`, `p5`, `p50`, `p95`, and `max` computed with linear interpolation (stdlib only). `p5` and `p95` are `null` when `valid_samples < 20` (too few samples for meaningful tail percentiles).
- Optional `"frames"` object when `frames.csv` contains frames overlapping the session window: `frame_count`, time-weighted `fps_avg`, `fps_1_low` (`>= 100` frames), `fps_0_1_low` (`>= 1000` frames), `frametime_p50`, `frametime_p95` (`>= 20` frames), `frametime_max`, `stutter_threshold_ms`, and `stutter_count`.
- Threshold shares (`pct_above`, percentage of valid samples `>=` threshold, never assuming a fixed tick count):
  - `gpu_usage_percent`: `80`, `90`, `95`
  - `vram_used_percent`: `80`, `90`
  - `cpu_temp_celsius`: `80`, `90`
  - `gpu_temp_celsius`: `75`, `83`
  - `cpu_max_core_percent`: `85`, `95`
  - `ram_used_percent`: `80`, `90`

### 3. Configuration fingerprint

Built from `metadata.json` and `tags.json`: GPU driver version, kernel, distribution, `compat_tool` (Proton directory name, detected automatically), and configuration tags (excluding `game` and `notes`). Two sessions belong to the **same configuration** when their fingerprints match.

## Comparisons

- **Context diff:** the fingerprint fields that differ. Always exact.
- **Metric diff:** for each continuous `overview.metrics` column and sanitized `frames.csv` summary statistic (`fps_avg`, `fps_1_low`, `fps_0_1_low`, `frametime_p50`, `frametime_p95`, `frametime_max`, `stutter_count`), `compare_groups` (pair and `--game` modes) compares `p50` / `p95` and frame stats and reports absolute and relative differences (same frame stats are evaluated in `--baseline`).
- **Evidence level:** from the ladder above. A change inside the spread between sessions of the same configuration is reported as "not distinguishable from normal variation".

## Per-game baseline

- Built from 5 or more sessions of the same game and configuration: the median of the session medians and its spread (`median ± 2 * 1.4826 * MAD` when `count >= 5` and `MAD > 0`, with the lower bound clamped to `>= 0.0` for non-negative metrics; `[min, max]` when `MAD == 0` or `3 <= count <= 4`).
- A new session outside that spread produces a finding (`above_baseline` / `below_baseline`) only when `|rel_diff_pct| >= 2.0%` (avoiding noisy flags on tight metrics like VRAM or GPU power), except when `ref_median == 0` where `rel_diff_pct` is `null` and interval bounds apply directly.
- Baselines replace part of the fixed thresholds: "unusual for this game" is more robust than an absolute number.

## Output

`<safe_game_id>_YYYYMMDD_HHMMSS.{json,md}` (and `<safe_game_id>_baseline_YYYYMMDD_HHMMSS.{json,md}` for `--baseline`), stored outside the session folders (under `sessions/_comparisons/` by default, or `--output-dir`), so they can be handed to a person or to an AI assistant. The per-session `analysis.json` stays focused on one session.

## Limits to state openly

- Without FPS or frame time, "did it improve?" cannot be answered for performance, only for resource usage.
- On legacy 12/14-column sessions, per-core CPU usage is not collected, so single-thread CPU bottlenecks are invisible; on 15-column sessions, `cpu_max_core_percent` is system-wide (`/proc/stat`, not per-process) and can be affected by background tasks, hybrid P/E cores, or rapid thread migration across cores.
- Game scenes differ between sessions. Comparable sessions need a similar scene (for example the same benchmark or route).

## Open decisions

- [ ] Warm-up exclusion: yes or no, and how long.

---

## Game configuration contract & extensible parsers (planned v0.4)

This contract defines how system metadata, optional game configuration files, and manual `tags.json` entries combine into a single normalized session profile without changing `samples.csv`, altering `telemetry_engine` capture overhead, or migrating legacy sessions.

### 1. Normalized configuration contract

Each session may carry an optional additive configuration profile (either an optional `"game_config"` object in `metadata.json` or a sibling `game_config.json` inside folder sessions; `schema_version` remains `1`). Raw capture files (`samples.csv`, `events.csv`, `tags.json`) remain untouched.

Every interpreted setting under `"settings"` uses a uniform structure so `comparison.py` stays independent of `.ini`, `.cfg`, `.xml`, or registry formats:

```json
{
  "parser": {
    "parser_id": "example_game_ini",
    "parser_version": "1.0.0",
    "parsed_at_ms": 1797006400000
  },
  "settings": {
    "vsync": {
      "effective": { "value": false, "status": "manual", "source": "tags.json" },
      "layers": {
        "detected": { "value": true, "status": "detected", "source": "config_file" },
        "manual": { "value": false, "status": "manual", "source": "tags.json" }
      }
    },
    "dlss_mode": {
      "effective": { "value": "quality", "status": "detected", "source": "config_file" },
      "layers": {
        "detected": { "value": "quality", "status": "detected", "source": "config_file" }
      }
    },
    "ray_tracing": {
      "effective": { "value": null, "status": "unknown", "source": null },
      "layers": {}
    }
  }
}
```

- **Status taxonomy (`status`):**
  - `"detected"`: read directly from a structured source (`metadata.json`, `/proc/<pid>/environ`, or a verified game configuration file).
  - `"inferred"`: derived by heuristic (not directly confirmed).
  - `"manual"`: explicitly entered by the user via `tags.json` (`tools/tag_session.py`).
  - `"unknown"`: could not be determined (`value` must be `null`).
- **Source taxonomy (`source`):** `"metadata.json"`, `"environ"`, `"config_file"`, `"tags.json"`, or `null`.
- **Disabled vs. unknown distinction:** an explicit disabled value (`false`, `"off"`, `0`) is meaningful data and must never be collapsed into `"unknown"` (`value: null`).
- **Non-destructive precedence:** effective value resolution follows `manual` (`tags.json`) > `detected` (`config_file` / `metadata.json` / `environ`) > `inferred` > `unknown`. Whenever a manual tag overrides a detected or inferred entry, **both** `"effective"` and the original `"layers"` record are preserved so underlying evidence is never lost.
- **Parser versioning:** every parser output records `parser_id` and `parser_version` so historical interpretations remain traceable and reproducible when a parser is updated.
- **Canonical key vocabulary (initial, extensible):** `vsync`, `dlss_mode`, `fsr_mode`, `ray_tracing`, `resolution`, `refresh_rate_hz`, `fps_limit`, `graphics_preset`, `launch_args`.

### 2. Configuration integrity (`file_hashes`) and in-session changes

File hashes are stored separately from `"settings"` under an optional `"file_hashes"` list (never replacing parsed values, since a changed hash alone does not identify which setting changed):

```json
"file_hashes": [
  {
    "file_id": "settings.xml",
    "sha256_start": "...",
    "sha256_end": "...",
    "changed_during_session": false
  }
]
```

- **Privacy & path safety:** matching `## Privacy`, `file_id` stores only a symbolic or relative filename (never full filesystem paths containing user home directories or personal identifiers).
- **Never used for cohort grouping:** `file_hashes` are **excluded** from `ConfigFingerprint` and `group_sessions_by_config()` keys. Game configuration files routinely change non-performance state (camera, volume, shader caches, timestamps); using raw file hashes for grouping would fragment sessions into singletons and break `--baseline` (`>= 5` sessions).
- **In-session change detection:** if `sha256_start` and `sha256_end` differ (`changed_during_session: true`), analysis/comparison keeps the session usable and surfaces a warning that in-game settings may have changed mid-session.
- **Optional selective snapshots:** arbitrary or whole-directory copies are forbidden. Only explicitly allowlisted, small graphical config files (e.g., `<= 64 KiB` containing defined graphics keys) may optionally be copied into a session snapshot (`config_snapshots/`). Offline re-analysis in Python may re-parse stored session snapshots, never mutable live files elsewhere on disk from a different day.

### 3. Strategy + Registry architecture (Python analysis layer)

Game configuration parsing lives strictly in the Python analysis layer (`tools/`), keeping the C++ collector engine minimal and allowing parser improvements to re-evaluate preserved session snapshots without re-running games.

- **Strategy (`GameConfigParser` ABC):**
  - Attributes: `parser_id: str`, `parser_version: str`.
  - `can_parse(context: SessionConfigContext) -> bool`: receives structured identity (`game_id`, `steam_app_id`, `executable_name`) so a manual `game=...` tag override does not hide the underlying Steam App ID or executable from parser selection.
  - `parse(config_inputs) -> ParsedGameConfig`: maps game-specific files into the normalized `"settings"` contract and omits unsupported keys (`unknown`) rather than guessing.
- **Registry (`ParserRegistry`):**
  - Holds registered parsers ordered from game-specific to any future generic parsers and returns the first match (or `None`).
  - No `Factory` / `AbstractFactory` hierarchy is introduced yet; `Adapter` may be added later only if external tools or binary config formats justify it.
- **Fallback when no parser matches (`None`):** session loading, overview, diagnostics, and comparison proceed normally using `metadata.json`, `file_hashes` (if present), manual `tags.json`, and `unknown` for unparsed game settings.

### 4. Backwards compatibility

- Legacy sessions (single `.csv` or folder sessions with `metadata.json` v1 without `game_config`, without `file_hashes`, or without `tags.json`) must continue loading and comparing with zero migrations or errors.
- Flat `tags.json` (`dict[str, str]`, managed atomically by `tools/tag_session.py`) stays unchanged as the manual entry format; all configuration tags (excluding `NON_CONFIG_TAG_KEYS = {"game", "notes"}`) project seamlessly into the normalized profile with `status: "manual"`, `source: "tags.json"`.

### 5. Responsible comparison semantics

Grouping and comparability verdicts are decoupled so missing metadata never forces false equivalence or blocks useful comparisons:

- **Cohort grouping (`ConfigFingerprint` / `group_sessions_by_config`):** groups sessions by known shared environment fields (`gpu_driver`, `kernel`, `distro`, `compat_tool`), configuration `tags.json` keys, and normalized effective `settings` (ignoring `file_hashes`).
- **Context status (`context_status` in comparisons):**
  - `"identical"`: all relevant comparison fields are known (`detected` or `manual`), match between A and B, and `file_hashes` agree with no `changed_during_session` flag.
  - `"indeterminate"`: all known fields match, **but** at least one relevant field is `"unknown"` or `"inferred"` on either side (e.g., two legacy sessions both lacking `compat_tool` or game settings), **or** `file_hashes` differ / changed mid-session without an interpreted difference. Two `"unknown"` values never count as `"identical"`.
  - `"different"`: at least one known field differs across groups (including known value vs. `"unknown"`, or `false` vs. `true`).
- **Non-blocking warnings (`limits`):** warnings inform interpretation without preventing `compare_groups` or `--baseline` from computing results:
  - **Confounder warning:** when `len(differing_fields) >= 2` (e.g., `compat_tool`, `vsync`, and `dlss_mode` change together), emit an explicit limit stating that the comparison measures the combined configuration change and cannot isolate a single variable.
  - **Indeterminacy warning:** when `context_status == "indeterminate"`, state clearly which context gaps or unparsed config hash changes prevent confirming identical conditions.
  - **Scalar normalization:** equivalent values across `tags.json` and parsed config files are normalized before grouping and conflict detection (`"none"`/`"off"`/`"unlimited"`/`"uncapped"`/`"0"`/`0` -> `0` for `fps_limit`/`fps_cap`; boolean strings for `vsync`/`ray_tracing`; optional `"Hz"` suffix for `refresh_rate_hz`; lowercased strings for `dlss_mode`, `fsr_mode`, `graphics_preset`, and `resolution`).
  - **Layer conflicts (`context_details.layer_conflicts`):** when a manual override in `tags.json` or `game_config.json` disagrees with a `detected`/`inferred` layer (or with `metadata.json` for `gpu_driver`, `kernel`, `distro`, `compat_tool`), `context_status` degrades to `"indeterminate"` (if no known group diff exists) and a warning is appended to `limits`.
  - **Thermal context (`context_details.thermal_context`):** records `thermal_throttling_sessions` (sessions exhibiting NVML thermal throttling bits `0x20`/`0x40`) and `start_temp_gap_c` (initial `gpu_temp_celsius` median gap between groups). Warnings are appended to `limits` when thermal throttling occurs or when `start_temp_gap_c >= 5.0 °C`.