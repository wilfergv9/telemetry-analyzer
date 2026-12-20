# Overhead Experiment Report (v2)

This document summarizes the controlled A/B overhead experiment executed on **2026-12-19** to measure the impact of `telemetry_engine` (`engine_version: "0.2.0"`) on game performance and its own persistence latency.

## Setup

- **Target game:** `GTA5_Enhanced.exe` (`steam:3240220`, Director Mode fixed intersection scene, clear weather, fixed noon time, uncapped FPS / V-Sync Off, borderless windowed)
- **Hardware / OS:** Fedora Linux 45 (KDE Plasma Desktop Edition), kernel `7.3.9-300.fc45.x86_64`, Intel Core i5-12450HX, NVIDIA GeForce RTX 3050 6GB Laptop GPU, driver `620.85.02`, `GE-Proton11-17-x86_64`
- **Protocol:** 6 alternating rounds (`A1 -> B1 -> A2 -> B2 -> A3 -> B3`, `n=3` per arm) run via `tools/run_overhead.sh` against a single running game instance, `120 s` MangoHud per-frame logs per round (`autostart_log=0`, `toggle_logging=Shift_L+F2`, `log_duration=120`, `log_interval=0`, `no_display` to avoid an ImGui assertion crash in Fedora's `mangohud-0.8.3~rc1-4.fc45`).
- **Artifacts:** stored locally under gitignored `sessions_overhead/v2/` (`steam_3240220_20261219_013903.{json,md}`).
- **Load level:** GPU `94.0%` p50 (`99.0%` p95), CPU `55.2%` p50, `0` out-of-window frames discarded in `B1–B3` (`541` samples collected per B round).

## Internal C++ persistence overhead (`WriteTimingStats`)

| Round | Writes | Avg (`us`) | Max (`us`) | Total (`ms`) | Avg % of `250 ms` tick |
| --- | ---: | ---: | ---: | ---: | ---: |
| `B1` | `541` | `57.9` | `517.3` | `31.307` | `0.023%` |
| `B2` | `541` | `56.9` | `382.5` | `30.760` | `0.023%` |
| `B3` | `541` | `60.8` | `735.1` | `32.892` | `0.024%` |

Sample persistence + flush costs `~57–61 us` per `250 ms` tick (`~0.023–0.024%` of the interval), so introducing an asynchronous writer queue is not justified.

## Direct engine self-overhead measurement (standalone, no game)

To answer *"how much does the monitor itself cost?"* independently from in-game thermal variance, 3 consecutive `60 s` standalone runs (`S1–S3`, **2026-12-20**) were executed with no game running via `./build/telemetry_engine -- sleep 60` (`250 ms` interval, full 15-column capture including `/proc/stat` per-core max, `hwmon` `coretemp`, NVML, and `/proc/<pid>/status`), reading `engine_self_overhead` (`getrusage` + `/proc/self/status`) and `write_timing` directly from each session's `metadata.json`:

| Run | Samples | User CPU (ms) | Sys CPU (ms) | Total CPU (ms) | CPU % of wall | RSS (MB) | Peak RSS (MB) | Write avg (us) | Write max (us) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `S1` | `241` | `81.16` | `157.76` | `238.93` | `0.398%` | `31.64` | `31.11` | `30.7` | `74.6` |
| `S2` | `241` | `78.89` | `125.72` | `204.61` | `0.341%` | `31.64` | `30.98` | `32.9` | `522.9` |
| `S3` | `241` | `83.20` | `113.47` | `196.67` | `0.327%` | `31.69` | `31.05` | `25.7` | `90.8` |
| **Median** | `241` | `81.16` | `125.72` | `204.61` | `0.341%` | `31.64` | `31.05` | `30.7` | `90.8` |

- **CPU overhead:** median `204.61 ms` of CPU time over `60 s` (`0.341%` of one logical core's wall time; range `0.327–0.398%`), roughly `0.85 ms` of CPU per `250 ms` tick including `/proc` reads and NVML queries.
- **Memory footprint:** steady-state RSS remained flat at `31.64–31.69 MB` (`~31.6 MB`, dominated by the dynamically loaded NVIDIA driver/NVML libraries). Note that `peak_rss_mb` (`ru_maxrss`: `30.98–31.11 MB`) reads `~0.6 MB` below `VmRSS` (`31.64–31.69 MB`) because Linux updates `ru_maxrss` lazily across threads using per-task RSS counter accounting.
- **CSV write+flush latency:** median `30.7 us` per write (`0.012%` of the `250 ms` tick; single-write max `522.9 us` in `S2`), slightly lower than the `56.9–60.8 us` observed under full game I/O/load in v2.

## Formal A vs. B comparison (`compare_sessions`, `reduced_sample`)

- **Context diff:** `tag.engine` (`off` vs. `on`) only.
- **Evidence level:** `reduced_sample` (`n=3` vs. `n=3`, short sessions `< 5 min` included).

| Metric | Stat | Median A (`[min, max]`) | Median B (`[min, max]`) | Delta | Rel % | Verdict |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `frames` | `fps_avg` | `113.63` (`[101.22, 115.83]`) | `105.63` (`[99.67, 107.98]`) | `-7.99` | `-7.03%` | `within_spread` |
| `frames` | `fps_1_low` | `65.56` (`[65.41, 69.23]`) | `66.43` (`[63.04, 68.60]`) | `+0.87` | `+1.33%` | `within_spread` |
| `frames` | `fps_0_1_low` | `43.91` (`[42.22, 59.14]`) | `46.18` (`[41.92, 50.57]`) | `+2.26` | `+5.15%` | `within_spread` |
| `frames` | `frametime_p50` | `8.92 ms` (`[8.77, 9.75]`) | `9.54 ms` (`[9.12, 10.11]`) | `+0.62 ms` | `+6.95%` | `within_spread` |
| `frames` | `frametime_p95` | `11.70 ms` (`[11.50, 12.19]`) | `12.09 ms` (`[11.59, 12.70]`) | `+0.39 ms` | `+3.37%` | `within_spread` |
| `frames` | `frametime_max` | `56.90 ms` (`[20.39, 71.55]`) | `49.02 ms` (`[34.53, 59.73]`) | `-7.88 ms` | `-13.85%` | `within_spread` |
| `frames` | `stutter_count` | `1.00` (`[0.00, 1.00]`) | `1.00` (`[1.00, 2.00]`) | `+0.00` | `+0.00%` | `within_spread` |

All 7 frame-pacing metrics landed inside `within_spread`, with no observable degradation in `1% low`, `0.1% low`, or `stutter_count`.

## Sensitivity check and methodological caveats

1. **Thermal drift under uncapped load:** the RTX 3050 stayed at its thermal ceiling (`86–87 °C` p50/p95, clock `1680–1687 MHz`, `59.7 W` p50; CPU `91 °C` p50). Diagnostic rule `R3b` (`medium`, NVML thermal throttling corroborated) triggered in all three `B` rounds.
   - Across the clean first 90 s (`Q1–Q3`) of each round (`A1: 108.40`, `B1: 107.70`, `A2: 107.20`, `B2: 101.77`, `A3: 101.37`, `B3: 96.97 FPS`), linear OLS regression (`y = intercept + drift * round + engine * is_B`) shows a thermal drift of **`-2.22 FPS/round`** ($R^2 = 0.9310$), leaving a residual engine effect of **`-1.29 FPS` (`-1.24%`)**.
   - With `n=3` and thermal variance, `within_spread` means *no degradation distinguishable above thermal noise*, not a proven `0%` cost.
2. **Brief focus-loss frames in `Q4`:** switching windows near the end of 4 of 6 rounds produced `< 5 ms` menu/transition frames in `A1` (`598`), `A2` (`500`), `B2` (`245`), and `B3` (`163`), motivating the fast-frame burst warning now implemented in `tools/diagnostics.py`, `tools/analyze_session.py`, and `tools/comparison.py`.
3. **Counterbalanced ordering implemented for future comparisons:** `tools/run_overhead.sh` now defaults to `--order abba` (also supporting `baab`, `abab`, `--cooldown SEC`, `--dry-run`, and `--mode ab` for Proton/DLSS comparisons), backed by `tools/experiment_schedule.py` to compute linear-drift imbalance (use even `--rounds` such as `2`, `4`, or `6` for exact `0.00` linear drift cancellation).
4. **Direct self-overhead persistence:** `telemetry_engine` measures and persists both `write_timing` and `engine_self_overhead` (`getrusage` + `/proc/self/status`) in `metadata.json` (`schema_version: 1`) at session end, surfaced in both `report.html` and `analysis.md` (measured standalone above as `0.341%` median CPU of wall time and `31.64 MB` median RSS).
