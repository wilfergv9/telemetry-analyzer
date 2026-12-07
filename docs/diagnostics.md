# Diagnostics (draft v0.2)

> **Status: draft.** The thresholds below are starting values to be calibrated with real sessions (a game, plus synthetic load such as `yes`). Every value here is a decision the author can change.

## Principles

- A finding is a **hypothesis**, never a proven cause (correlation is not causation).
- Every finding states: rule, hypothesis, confidence, evidence (time range and values) and caveats.
- `N/D` (empty CSV fields) is never treated as zero. A window is broken by missing data, and a rule with too little data reports "insufficient data".
- Without FPS or frame time we cannot confirm that performance was bad. These rules describe **resource saturation**, so confidence never goes above `medium`.

## Definitions

- **Window:** consecutive samples that satisfy a condition, with no `N/D` gaps.
- **Sustained:** a window whose duration, computed from the sample timestamps (not the sample count), is at least the rule's minimum duration.
- **Window merging:** windows for the same rule may be merged across a short gap of up to 2 s when the required metrics are present throughout the gap and there is no `N/D` segment or data discontinuity. Never merge across missing data.
- **Confidence:**
  - `low`: weak or ambiguous signal, or the threshold depends on the hardware model.
  - `medium`: sustained signal backed by an independent second signal.
  - `info`: context for the reader, not a diagnosis.

## Rules (v0.2)

| ID | Rule | Condition (starting value) | Hypothesis | Confidence |
| --- | --- | --- | --- | --- |
| R1 | GPU saturated | `gpu_usage_percent` ≥ 95 for ≥ 10 s | Possible GPU-bound limitation | `low` with current telemetry; `cpu_usage_percent` < 80 does not raise confidence. Raise it only if a real, independent corroborating signal becomes available |
| R2 | VRAM pressure | `vram_usage_percent` ≥ 90 for ≥ 10 s | VRAM nearly full; possible stutter | `low`; `medium` if ≥ 95 |
| R3a | High CPU temperature | `cpu_temp_celsius` ≥ 90 for ≥ 10 s | Possible CPU thermal limiting | `low` (limits depend on the hardware model; no throttle data yet) |
| R3b | High GPU temperature | `gpu_temp_celsius` ≥ 83 for ≥ 10 s | Possible GPU thermal limiting | `low` (limits depend on the hardware model; no throttle data yet) |
| R4 | Process memory growth | In a continuous valid-data window of ≥ 60 s, the linear-regression slope of `process_rss_mb` is ≥ 10 MB/min and the net gain across the window is positive; samples need not rise monotonically | Possible memory leak | `low` (games also load assets progressively) |
| R5 | Pre-exit window | a `process_exit` event exists in `events.csv` | Context before the process ended | `info` |

R5 reports min, average and max of the main metrics in the last 10 s before the event, plus the last sample. The exit code is unknown, so it cannot tell a crash from a normal exit.

## Not covered yet

- **CPU-bound detection:** needs per-core usage. Total CPU usage hides a limit on a single thread.
- **Confirming thermal throttling:** needs clock speeds or throttle reasons.
- **Performance drops:** need FPS or frame time.

## Output

For each session the analyzer writes two files inside the session folder:

- `analysis.md`: for people.
- `analysis.json`: for tools and AI assistants. Sketch:

```json
{
  "schema_version": 1,
  "session": "session_YYYYMMDD_HHMMSS",
  "findings": [
    {
      "rule": "R1",
      "hypothesis": "Possible GPU-bound limitation",
      "confidence": "low",
      "start_ms": 0,
      "end_ms": 0,
      "evidence": {},
      "caveats": []
    }
  ]
}
```
