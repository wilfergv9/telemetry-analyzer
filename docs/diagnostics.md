# Diagnostics (draft v0.3)

> **Status: draft.** The thresholds below are starting values to be calibrated with real sessions (a game, plus synthetic load such as `yes`). Every value here is a decision the author can change.

## Principles

- A finding is a **hypothesis**, never a proven cause (correlation is not causation).
- Every finding states: rule, hypothesis, confidence, evidence (time range and values) and caveats.
- `N/D` (empty CSV fields) is never treated as zero. A window is broken by missing data. If a rule cannot be evaluated because too little valid data is available, report `insufficient_data` separately from findings.
- **CSV compatibility contract (`schema_version: 1`):** `samples.csv` columns are resolved strictly by **header name** (never by positional index or fixed column count). Additive columns (`gpu_clock_mhz`, `gpu_throttle_reasons`, `cpu_max_core_percent`, `swap_used_mb`, `swap_used_percent`) keep `schema_version: 1`; consumers must treat missing columns or empty cells as `N/D`.
- Without FPS or frame time we cannot confirm that performance was bad. These rules describe **resource saturation**, so confidence never goes above `medium`.

## Definitions

- **Window:** a raw window is a sequence of consecutive valid samples that satisfy a condition.
- **Sustained:** a window whose duration, computed from the sample timestamps (not the sample count), is at least the rule's minimum duration.
- **Window merging:** raw windows for the same rule may be merged across a short gap of up to 2 s only when every sample in the gap is valid but does not satisfy the threshold. A gap containing `N/D` breaks the window and is never merged.
- **Insufficient data:** for a metric rule, report this when the required metric has no continuous valid-data span at least as long as that rule's minimum duration. This includes sessions shorter than the minimum duration and sessions whose `N/D` gaps break all valid spans before that duration. If a valid span is long enough but the condition is not met, the rule was evaluated and produces no finding. Insufficient-data status is not a finding: list it separately in `analysis.md` and in the `rule_status` array in `analysis.json`, with the rule ID and reason.
- **Rule status:** metric rules use `evaluated` or `insufficient_data`. R5 uses `not_applicable` when no process was monitored, `no_exit_event` when a monitored process has no exit event, and `evaluated` when `process_exit` exists. R4 uses `not_applicable` when no process was monitored, `insufficient_data` when no continuous 60 s valid-data span of `process_rss_mb` exists, and `evaluated` otherwise.
- **Frametime data (`frames.csv`):** optional per-frame CSV inside a folder session with header `timestamp_ms,frametime_ms` (non-decreasing integer timestamps in ms and finite `frametime_ms > 0`). Can be imported manually or auto-discovered from a MangoHud log with `python3 -m tools.import_mangohud [session_dir] --auto` (or `--auto-import-mangohud` on `analyze_session`), which trims out-of-window frames to `[started_at_ms, ended_at_ms]` (falling back to `samples.csv` bounds). `compute_overview` and `R1`/`R2`/`R6`/`R7` also scope `frames.csv` to the session window.
  - **`fps_avg`:** time-weighted average `1000.0 * N / sum(frametimes_ms)` (equivalently `1000.0 / mean(frametimes_ms)`).
  - **`1% low` and `0.1% low`:** computed as `1000.0 / mean(slowest k frametimes)` from the slowest 1% (requires `>= 100` frames, otherwise `null`) and slowest 0.1% (requires `>= 1000` frames, otherwise `null`).
  - **Stutter:** any frame with `frametime_ms >= max(33.33, 2.0 * frametime_p50)`.
  - **Fast-frame burst warning (non-destructive):** `overview.frames` also reports `fast_frame_count` (`< 5.0 ms`), `fast_frame_share_pct`, `ultra_fast_frame_count` (`< 2.0 ms`), and `fast_frame_warning` (`true` when `fast_frame_count >= 50` and `fast_frame_share_pct >= 1.0%`). Frames are never dropped silently; `analysis.md` and `compare_sessions` emit a warning that menu, pause, or loading transitions may inflate `fps_avg` and lower `frametime_p50`.
- **Confidence:**
  - `low`: weak or ambiguous signal, or the threshold depends on the hardware model.
  - `medium`: sustained signal backed by an independent second signal (for example R1, R2, R6, or R7 corroborated by frametime degradation inside the finding's `[start_ms, end_ms]` window: either `window_stutters >= 2` with `stutters_per_min >= 1.0` or `stutter_frame_share >= 0.001`, OR `window_fps_avg <= 0.85 * session_fps_avg` across `>= 15` frames; R7 corroborated by active `swap_used_mb` growth `>= 64 MB` inside the window; or R3b corroborated by NVML SW/HW thermal throttling bits `0x20` / `0x40`).
  - `info`: context for the reader, not a diagnosis.
- **Bitmask channels:** `gpu_throttle_reasons` is an NVML unsigned integer bitmask, not a continuous metric, so it is excluded from quantile summaries (`p5`/`p50`/`p95`) and baseline intervals and used for diagnostic corroboration in R3b (`0x04` `SwPowerCap`, `0x20` `SwThermalSlowdown`, `0x40` `HwThermalSlowdown`).
- **Threshold finding summary:** alongside `min` (`range_min`), `avg`, `max`, and `sample_count` over the full merged window, each threshold finding records `qualifying_min`, `qualifying_samples`, `bridged_gaps`, and `bridged_duration_ms` so sub-threshold gaps bridged up to 2 s are explicit.

## Rules (`rules_version: "1.4"`)

| ID | Rule | Condition (starting value) | Hypothesis | Confidence |
| --- | --- | --- | --- | --- |
| R1 | GPU saturated | `gpu_usage_percent` ≥ 95 for ≥ 10 s | Possible GPU-bound limitation | `low` without `frames.csv` (`cpu_usage_percent` < 80 does not raise confidence); promoted to `medium` on `>= 15%` FPS drop (`>= 15` frames) or `>= 2` stutters (`>= 1.0/min` or `>= 0.1%` frame share) |
| R2 | VRAM pressure | `vram_used_percent` ≥ 90 for ≥ 10 s | VRAM nearly full; possible stutter | `low` without `frames.csv` (`>= 95` alone does not raise confidence); promoted to `medium` with the same frame corroboration criteria as R1 |
| R3a | High CPU temperature  | `cpu_temp_celsius` ≥ 90 for ≥ 10 s                                                                                                                                                              | Possible CPU thermal limiting      | `low` (limits depend on the hardware model; no throttle data yet)                                                                                               |
| R3b | High GPU temperature  | `gpu_temp_celsius` ≥ 83 for ≥ 10 s                                                                                                                                                              | Possible GPU thermal limiting      | `low` without thermal throttling (`SwPowerCap` / `GpuIdle` alone stays `low`); promoted to `medium` when NVML `gpu_throttle_reasons` reports `SwThermalSlowdown` (`0x20`) or `HwThermalSlowdown` (`0x40`), attaching `gpu_clock_mhz` stats if available |
| R4  | Process memory growth | Continuous valid-data window ≥ 60 s with OLS slope ≥ 10 MB/min and net gain > 0; if span ≥ 180 s, splits into 3 equal thirds (`early`, `middle`, `late`) and suppresses finding as `stabilized` in `rule_status` when `late < 5.0 MB/min` | Possible memory leak               | `low` (games also load assets progressively)                                                                                                                    |
| R5  | Pre-exit window       | a `process_exit` event exists in `events.csv`                                                                                                                                                   | Context before the process ended   | `info`                                                                                                                                                          |
| R6  | Single-core CPU saturated | `cpu_max_core_percent` ≥ 90 AND `gpu_usage_percent` < 85 for ≥ 10 s | Possible single-thread / CPU-core bottleneck | `low` without `frames.csv`; promoted to `medium` with the same frame corroboration criteria as R1/R2 (`insufficient_data` if either `cpu_max_core_percent` or `gpu_usage_percent` is missing/`N/D`) |
| R7  | System memory / swap pressure | `ram_used_percent` ≥ 90 for ≥ 10 s | System RAM nearly full; possible swap thrashing / stutter | `low` by default (pre-existing idle swap pages alone do not raise confidence); promoted to `medium` when `swap_used_mb` grows by `>= 64 MB` inside the window or with the same `frames.csv` corroboration criteria as R1/R2/R6 |

R5 is context, not an anomaly: its summary is stored in the top-level `pre_exit_summary`, never in `findings`, and has no confidence value. It reports min, average and max of available metrics in the last 10 s before the event, plus the last sample. `window_duration_ms` records the actual interval after clipping to the session start. With no monitored process its status is `not_applicable`; with a monitored process but no exit event it is `no_exit_event`. The exit code is unknown, so it cannot tell a crash from a normal exit.

## Not covered yet

- **Per-thread CPU attribution and per-core clocks:** `R6` uses system-wide `cpu_max_core_percent` (`/proc/stat`), not per-process thread usage, so background tasks or saturated hybrid E-cores can produce false positives while rapid OS thread migration across cores within `250 ms` can produce false negatives. Full per-core vectors, per-core frequencies, and game-thread attribution are not stored yet.
- **R7 on small swap / ZRAM systems:** `ram_used_percent` counts page cache pressure from any process (not only the game), and on laptops with small disk swap or ZRAM (compressed in-RAM swap, where `swap_used_mb` growth also consumes RAM) the `>= 64 MB` growth promotion may fire late or reflect unrelated cache pressure. R7 is system-wide and validated with synthetic tests; real-game evidence is pending.
- **CPU thermal throttling confirmation:** CPU clock speeds and CPU throttle flags are not collected yet (GPU thermal throttling IS corroborated in `R3b` via NVML `gpu_throttle_reasons` and `gpu_clock_mhz`).
- **Performance drops:** require `frames.csv` (without FPS or frame time, confidence in R1/R2/R6 stays `low`, and R7 stays `low` unless corroborated by active `swap_used_mb` growth).

## Output

For folder-based sessions, the analyzer writes two files inside the session folder:

- `analysis.md`: for people.
- `analysis.json`: for tools and AI assistants. `rule_status` is separate from anomaly `findings`; R5 context is in `pre_exit_summary`.

For legacy CSV sessions, the same reports are written next to the CSV with `_analysis` appended to its stem.

```json
{
  "schema_version": 1,
  "rules_version": "1.4",
  "session": "session_YYYYMMDD_HHMMSS",
  "session_start_ms": 0,
  "overview": {
    "duration_ms": 0,
    "sample_count": 0,
    "is_short": true,
    "metrics": {
      "gpu_usage_percent": {
        "valid_samples": 0,
        "p5": null,
        "p50": 0.0,
        "p95": null,
        "max": 0.0,
        "pct_above": {
          "80": 0.0,
          "90": 0.0,
          "95": 0.0
        }
      }
    },
    "frames": null
  },
  "rule_status": [
    {
      "rule": "R1",
      "status": "insufficient_data",
      "reason": "No continuous valid-data span of 10 s"
    }
  ],
  "findings": [
    {
      "rule": "R2",
      "hypothesis": "VRAM nearly full; possible stutter",
      "confidence": "low",
      "start_ms": 0,
      "end_ms": 0,
      "evidence": {},
      "caveats": []
    }
  ],
  "pre_exit_summary": null
}
```

Run the analyzer from the repository root with `python3 -m tools.analyze_session [session_path]`. Use `--no-write` to print the JSON report without creating files, and `--auto-import-mangohud` (or `--mangohud-dir DIR`) to auto-discover and import `frames.csv` when missing.
