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
- Per metric (for every continuous column in `samples.csv` with at least one valid value, including `gpu_clock_mhz` when present, while excluding bitmask channels like `gpu_throttle_reasons`): `valid_samples`, `p5`, `p50`, `p95`, and `max` computed with linear interpolation (stdlib only). `p5` and `p95` are `null` when `valid_samples < 20` (too few samples for meaningful tail percentiles).
- Optional `"frames"` object when `frames.csv` contains frames overlapping the session window: `frame_count`, time-weighted `fps_avg`, `fps_1_low` (`>= 100` frames), `fps_0_1_low` (`>= 1000` frames), `frametime_p50`, `frametime_p95` (`>= 20` frames), `frametime_max`, `stutter_threshold_ms`, and `stutter_count`.
- Threshold shares (`pct_above`, percentage of valid samples `>=` threshold, never assuming a fixed tick count):
  - `gpu_usage_percent`: `80`, `90`, `95`
  - `vram_used_percent`: `80`, `90`
  - `cpu_temp_celsius`: `80`, `90`
  - `gpu_temp_celsius`: `75`, `83`

### 3. Configuration fingerprint

Built from `metadata.json` and `tags.json`: GPU driver version, kernel, distribution, `compat_tool` (Proton directory name, detected automatically), and configuration tags (excluding `game` and `notes`). Two sessions belong to the **same configuration** when their fingerprints match.

## Comparisons

- **Context diff:** the fingerprint fields that differ. Always exact.
- **Metric diff:** for each continuous `overview.metrics` column, `compare_groups` (pair and `--game` modes) compares `p50` and `p95` and reports the absolute and relative difference (comparing `frames.csv` metrics across A vs. B `compare_groups` is still pending, while `--baseline` already evaluates `frames.csv` metrics when present).
- **Evidence level:** from the ladder above. A change inside the spread between sessions of the same configuration is reported as "not distinguishable from normal variation".

## Per-game baseline

- Built from 5 or more sessions of the same game and configuration: the median of the session medians and its spread (`median ± 2 * 1.4826 * MAD` when `count >= 5` and `MAD > 0`, with the lower bound clamped to `>= 0.0` for non-negative metrics; `[min, max]` when `MAD == 0` or `3 <= count <= 4`).
- A new session outside that spread produces a finding (`above_baseline` / `below_baseline`) only when `|rel_diff_pct| >= 2.0%` (avoiding noisy flags on tight metrics like VRAM or GPU power), except when `ref_median == 0` where `rel_diff_pct` is `null` and interval bounds apply directly.
- Baselines replace part of the fixed thresholds: "unusual for this game" is more robust than an absolute number.

## Output

`<safe_game_id>_YYYYMMDD_HHMMSS.{json,md}` (and `<safe_game_id>_baseline_YYYYMMDD_HHMMSS.{json,md}` for `--baseline`), stored outside the session folders (under `sessions/_comparisons/` by default, or `--output-dir`), so they can be handed to a person or to an AI assistant. The per-session `analysis.json` stays focused on one session.

## Limits to state openly

- Without FPS or frame time, "did it improve?" cannot be answered for performance, only for resource usage.
- Per-core CPU usage is not collected, so CPU-limited cases are invisible.
- Game scenes differ between sessions. Comparable sessions need a similar scene (for example the same benchmark or route).

## Open decisions

- [ ] Warm-up exclusion: yes or no, and how long.