# Telemetry Analyzer

> **Status: early prototype.** Not usable as a product yet. This repository is under active development and its design is still changing.

Telemetry Analyzer is an open-source tool for Linux that aims to record what happens on your machine while you play a game, and to help you analyze it afterwards: hardware behavior, performance, errors and crashes, kept as one history per game session.

The long-term goal is to turn every play session into a record you can explore, compare and diagnose later, for example:

- Did my frame times get worse after switching Proton versions?
- What was the system doing right before the game crashed?

## What works today

- A background sampling engine (C++20, `std::jthread`) collecting samples every 250 ms with monotonic `std::chrono::steady_clock` pacing.
- **CPU usage** (aggregate total plus hottest logical core `cpu_max_core_percent`), computed in a single pass from `/proc/stat` (reported as `N/D` when it cannot be computed, such as in the first sample).
- **CPU package temperature**, discovered dynamically through `hwmon` (`coretemp` on Intel, preferring `Package id 0`; `k10temp` and `zenpower` on AMD, preferring `Tdie` over `Tctl` — validated via synthetic `hwmon` unit tests, pending verification on physical AMD hardware). If no supported sensor is present, the engine keeps running and reports the temperature as `N/D`.
- **RAM and swap usage** (`ram_used_mb`, `ram_used_percent`, `swap_used_mb`, `swap_used_percent`), read from `/proc/meminfo` (`swap_used_percent` stays `N/D` when system swap is disabled / `SwapTotal == 0`).
- **Multi-vendor GPU metrics** (single selected GPU, auto-selecting NVIDIA NVML first and falling back to Linux DRM/`sysfs` for discrete/integrated AMD `amdgpu` and Intel `i915`/`xe`, overridable via `TELEMETRY_GPU_VENDOR=auto|nvidia|amd|intel|sysfs` and `TELEMETRY_DRM_CARD=cardN`):
  - **NVIDIA (`NvidiaGpuMonitor` via NVML `dlopen`)**: usage, temperature, VRAM used (`nvmlDeviceGetMemoryInfo_v2` when available), power draw, graphics clock (`gpu_clock_mhz`), and NVML clock event/throttle reasons (`gpu_throttle_reasons`, NVML-only bitmask).
  - **AMD (`SysfsGpuMonitor` via `amdgpu` DRM/`sysfs`)**: `gpu_busy_percent`, `mem_info_vram_used`/`mem_info_vram_total`, `hwmon` `edge` temperature, `power1_average`/`power1_input`, and `freq1_input`/`pp_dpm_sclk` clock (`gpu_throttle_reasons` stays `N/D`).
  - **Intel (`SysfsGpuMonitor` via `i915`/`xe` DRM/`sysfs`)**: unprivileged RC6/GT non-idle residency (`1 - Δrc6_ms / Δwall_ms`), `rps_act_freq_mhz`/`act_freq` clock, plus optional discrete Arc `mem_info_vram_*` and `hwmon` temperature / `power1_*` / `energy1_input` delta (`gpu_throttle_reasons` stays `N/D`).
  - Without a supported GPU (or for individual unsupported sensors) the engine keeps running and leaves unavailable fields as `N/D`.
- **Target process monitoring** (optional `<PID>` attach mode with optional `--track-tree`, or `-- <command> [args...]` wrapper launch mode with automatic full process-tree tracking): records threads and RSS (aggregated across the live process tree in wrapper/`--track-tree` mode), identifies the primary non-wrapper executable (`primary_process_name`, `primary_pid`, `peak_process_count`), resolves the executable name from `/proc/<pid>/cmdline` (with command basename fallback in wrapper mode), extracts `SteamAppId` (or `STEAM_COMPAT_APP_ID`) and Proton directory name (`compat_tool`) from `/proc/<pid>/environ` (with inherited environment and primary-child backfill), detects process exit (`process_exit`), and in wrapper mode uses `PR_SET_CHILD_SUBREAPER` + process-group signaling to forward `SIGINT`/`SIGTERM`/`SIGKILL` across descendants, capture `exit_code`/`exit_signal`, and return the child's exit status.
- **Session folders**: each run creates `sessions/session_YYYYMMDD_HHMMSS/` (or under `--sessions-dir DIR`) with:
  - `samples.csv`: 17 columns (`timestamp_ms`, `cpu_usage_percent`, `cpu_temp_celsius`, `ram_used_mb`, `ram_used_percent`, `process_threads`, `process_rss_mb`, `gpu_usage_percent`, `gpu_temp_celsius`, `vram_used_mb`, `vram_used_percent`, `gpu_power_watts`, `gpu_clock_mhz`, `gpu_throttle_reasons`, `cpu_max_core_percent`, `swap_used_mb`, `swap_used_percent`), with empty fields meaning `N/D`. `gpu_throttle_reasons` is an NVML unsigned integer bitmask channel excluded from continuous quantiles and baseline intervals. `schema_version: 1` is preserved for additive columns because the `samples.csv` compatibility contract is **header-name lookup** (never positional index or fixed column count); all Python tools remain 100% backwards-compatible with legacy 7-, 12-, 14-, and 15-column sessions.
  - `metadata.json`: `schema_version: 1` and `engine_version` (`0.2.0`) with system info (CPU model, `ram_total_mb`, `swap_total_mb`, kernel, distro, and primary DRM/EDID `display` with `connector`, `resolution`, and `max_refresh_hz`), GPU info, target process info (`launch_mode`, `process_tree`, `peak_process_count`, `primary_process_name`, `primary_pid`, `exit_code`, `exit_signal`), duration, `stop_reason` (`"process_exit"`, `"sigint"`, `"sigterm"`), and optional `write_timing` / `engine_self_overhead` stats recorded at session end.
  - `events.csv`: created only if an event occurred (`process_exit` with `pid=<pid>`, plus `exit_code=<code>` or `exit_signal=<sig>` in wrapper mode).
  - Optional `tags.json` (`tools.tag_session`), optional `game_config.json` (`v0.4` normalized configuration contract via `tools.config_profile`), and optional `frames.csv` imported from MangoHud (`tools.import_mangohud`).
- **Post-session diagnostics, interactive HTML report, cross-session comparison and plotting**: Python tools (standard library only, plus `matplotlib` for plotting) for single-session diagnostics (`tools.analyze_session`, `rules_version: "1.4"`), self-contained interactive HTML reports (`--html` / `tools.html_report`), cross-session comparison and baseline evaluation (`tools.compare_sessions` and `tools.html_comparison`, including `frames.csv` metrics and responsible `context_status` / confounder checks), and PNG charts (`tools.plot_session`).
- A CLI runner (`telemetry_engine`) supporting `--sessions-dir DIR`, optional `<PID>`, or wrapper launch (`-- <command> [args...]`) that samples until stopped with `SIGINT`/`SIGTERM` (or until the monitored PID / wrapped child exits) and prints a summary table, CSV write/flush latency stats, and self CPU/RAM overhead (`getrusage` + `/proc/self/status`).

Example output (values will differ on your machine):

```text
Index   CPU (%)       CPU Temp      RAM Used (MB)   RAM (%)     GPU (%)     GPU Temp      VRAM (MB)
------------------------------------------------------------------------------------------------------
1       N/D           44.0 °C      8969            37.8        0.0         45.0 °C      36
2       4.7           44.0 °C      8973            37.8        0.0         45.0 °C      36
3       4.8           44.0 °C      8973            37.8        0.0         45.0 °C      36
```

## Known limitations

- CPU temperature discovery covers Intel (`coretemp`, verified on physical Intel hardware) and AMD (`k10temp` / `zenpower`, validated via synthetic `hwmon` tests and pending physical Ryzen hardware verification, where `Tctl` vs. `Tdie` behavior can vary by generation); other sensor drivers and CPU clock/throttling telemetry are not collected yet.
- GPU telemetry monitors one selected GPU per session: NVIDIA (`NVML`) and integrated Intel (`i915`) are verified on physical hardware, while discrete AMD (`amdgpu`) and Intel (`xe`/Arc) `sysfs` paths are validated via synthetic unit tests and pending verification on physical AMD/Arc GPUs. On Intel GPUs without unprivileged engine-busyness `sysfs` files, `gpu_usage_percent` reflects RC6 non-idle residency (`1 - Δrc6_ms / Δwall_ms`), and `gpu_throttle_reasons` remains an NVML-only bitmask (`N/D` on AMD/Intel).
- Per-core CPU telemetry (`cpu_max_core_percent`) is system-wide (`/proc/stat`), not per-process: background tasks or saturated E-cores on hybrid CPUs can raise it, while rapid thread migration across cores within a `250 ms` tick can dilute a single-thread bottleneck.
- Frame times are imported post-session from MangoHud logs (no native capture layer yet); without `frames.csv`, diagnostics and comparisons only reflect resource usage, not game performance.
- Wrapper mode tracks the full descendant process tree (including fork-and-exit launchers via `PR_SET_CHILD_SUBREAPER`), but games launched out-of-tree by an already-running Steam daemon still require attach mode (`<PID>` with optional `--track-tree`).
- `--sessions-dir` defaults to `sessions` relative to the current working directory (`cwd`): running `./telemetry_engine` from `build/` without `--sessions-dir` writes to `build/sessions/` instead of `sessions/`. Run `./build/telemetry_engine` from the repository root or pass `--sessions-dir DIR`.
- In-memory sample history is capped at the most recent 1000 samples (older samples remain in `samples.csv`).
- Every sample is flushed to the OS, so killing the program loses nothing; a full system freeze or power loss can still lose the last few seconds (no `fsync` yet).
- Linux only.

## Build and run

Requirements:

- Linux
- CMake 3.20 or newer
- A C++20 compiler with `std::jthread` support (developed on Fedora; also builds with GCC 13)
- Python 3 (for analysis, tagging, MangoHud import and comparison tools) and `python3-matplotlib` (optional, for plotting)

Run from the repository root so sessions are written under `sessions/` (or pass `--sessions-dir DIR`):

```bash
git clone https://github.com/wilfergv9/telemetry-analyzer.git
cd telemetry-analyzer
cmake -S . -B build
cmake --build build
./build/telemetry_engine [--sessions-dir DIR]
```

To attach to an already-running process, pass its PID (add `--track-tree` to aggregate threads/RSS across its descendants):

```bash
./build/telemetry_engine [--sessions-dir DIR] [--track-tree] <PID>
```

Or launch a command directly in wrapper mode (`-h` / `--help` prints CLI usage):

```bash
./build/telemetry_engine [--sessions-dir DIR] -- <command> [args...]
```

Wrapper mode behavior:

- Spawns `<command> [args...]` directly via POSIX `fork`/`execvp` in its own process group (`setpgid`), passing every argument after `--` verbatim (without shell splitting), and enables `PR_SET_CHILD_SUBREAPER` so orphaned grandchildren from fork-and-exit launchers remain tracked until they exit.
- Aggregates live threads and RSS across the full process tree, identifies the primary non-wrapper executable (`primary_process_name`, `primary_pid`, `peak_process_count`), and backfills `steam_app_id`/`compat_tool` from the primary child when not set on the launcher.
- Forwards `SIGINT` and `SIGTERM` to the entire process group and any remaining descendants (escalating to `SIGKILL` on a second signal or after a 5 s grace period), reaps reparented grandchildren, and finalizes the session cleanly.
- Records `"launch_mode": "wrapper"`, `"process_tree": true`, `peak_process_count`, `primary_process_name`, `primary_pid`, `exit_code` or `exit_signal`, and `stop_reason` (`"process_exit"`, `"sigint"`, or `"sigterm"`) in `metadata.json`, and writes `process_exit` with `pid=<pid> exit_code=<code>` or `pid=<pid> exit_signal=<sig>` (plus `tree_peak=<N>` when `peak_process_count > 1`) in `events.csv`.
- Returns the child's exit code (`128 + signal` when terminated by a signal; `2` on invalid CLI arguments; `127`/`126` if `execvp` fails, without creating a session folder).

## Capture frame times with MangoHud

You can record per-frame timings with MangoHud alongside a Telemetry Analyzer capture and import them into the matching session folder afterwards.

Make sure the target output directory exists first, then enable MangoHud logging.

For a persistent setup (recommended with `--auto`), create `~/.local/share/mangohud-logs` (`mkdir -p ~/.local/share/mangohud-logs`) and add to `~/.config/MangoHud/MangoHud.conf`:

```ini
output_folder=/home/<user>/.local/share/mangohud-logs
autostart_log=1
log_interval=0
```

Or pass a one-off environment override (for example in Steam launch options after `mkdir -p /tmp/mh_real`):

```bash
MANGOHUD_CONFIG="output_folder=/tmp/mh_real,autostart_log=1,log_interval=0" mangohud %command%
```

Then auto-discover and import the matching MangoHud CSV from the repository root:

```bash
# Auto-discover for the newest session (reads $TELEMETRY_MANGOHUD_DIR or ~/.local/share/mangohud-logs)
python3 -m tools.import_mangohud --auto

# Auto-discover for a specific session and/or custom logs folder
python3 -m tools.import_mangohud sessions/<session_dir> --auto [--logs-dir DIR]

# Or pass the explicit per-frame MangoHud CSV file
python3 -m tools.import_mangohud sessions/<session_dir> <mangohud_csv>
```

- `--auto` matches raw `.csv` logs overlapping the session window (`metadata.json` `started_at_ms`/`ended_at_ms`, or `samples.csv` bounds), prefers filenames matching `target_process.name`, ignores `*_summary.csv`, and errors cleanly if 0 or multiple conflicting logs match.
- Raw files ending in `*_summary.csv` are always rejected.
- Frames outside the session window (`metadata.json` `started_at_ms`/`ended_at_ms`, falling back to `samples.csv` bounds) are trimmed, the number of discarded frames is reported, and logs with 0 frames inside the window are rejected unless `--force` is passed.
- Generates `frames.csv` (`timestamp_ms,frametime_ms`) atomically without modifying `samples.csv`, `events.csv`, or `metadata.json`.
- Optional flags: `--start-ms START_MS` to override the inferred start timestamp, and `--force` to overwrite an existing `frames.csv` or import untrimmed frames when 0 frames fall inside the session window.

## Analyze, compare and plot

Run all Python tools as modules from the repository root.

### Analyze a session

```bash
python3 -m tools.analyze_session [session_path] [--no-write] [--html] [--auto-import-mangohud] [--mangohud-dir DIR]
```

By default this analyzes the newest session in `sessions/` (or the given session folder / CSV) and writes `analysis.json` and `analysis.md` inside the session folder without scanning external directories. Pass `--html` (or run `python3 -m tools.html_report [session_path]`) to also generate a self-contained interactive `report.html` with synchronized panels, zoom, and clickable findings/events. Use `--no-write` to print the JSON report to stdout without writing files. Pass `--auto-import-mangohud` (or `--mangohud-dir DIR`) to auto-discover and import `frames.csv` when it is not yet present in the session folder.

The report uses `rules_version: "1.4"`, includes a session `overview` (with `frames` metrics such as time-weighted `fps_avg`, `1% low`, `0.1% low`, frametime quantiles, stutter count, and non-destructive fast-frame `< 5 ms` menu/transition burst warnings when `frames.csv` is present, plus `cpu_max_core_percent`, `swap_used_mb`, `swap_used_percent`, and `gpu_clock_mhz` while excluding `gpu_throttle_reasons`), and evaluates diagnostic rules `R1`–`R7`:

- **R1** (`gpu_usage_percent >= 95` for `>= 10 s`): possible GPU saturation (`low` confidence by default; promoted to `medium` when `frames.csv` shows a `>= 15%` FPS drop across `>= 15` frames or `>= 2` stutters at `>= 1.0/min` / `>= 0.1%` frame share in the window).
- **R2** (`vram_used_percent >= 90` for `>= 10 s`): VRAM pressure (`low` confidence by default; promoted to `medium` with the same frame corroboration criteria).
- **R3a** (`cpu_temp_celsius >= 90` for `>= 10 s`): sustained high CPU temperature (`low` confidence; no CPU throttle telemetry yet).
- **R3b** (`gpu_temp_celsius >= 83` for `>= 10 s`): sustained high GPU temperature (`low` confidence by default, even under `SwPowerCap`; promoted to `medium` when NVML `gpu_throttle_reasons` reports SW or HW thermal throttling `0x20`/`0x40`, with `gpu_clock_mhz` stats attached).
- **R4** (`process_rss_mb` OLS slope `>= 10 MB/min` with positive net gain over a continuous `>= 60 s` span): possible process memory growth (`low` confidence; spans `>= 180 s` with late-third slope `< 5 MB/min` are suppressed as stabilized asset loading).
- **R5** (`process_exit` in `events.csv`): records `pre_exit_summary` over the last 10 s before process exit (`info` context, not an anomaly). When wrapper `metadata.json` provides `exit_code` or `exit_signal`, `R5` surfaces it in `pre_exit_summary` and `analysis.md` (legacy attached sessions remain unchanged).
- **R6** (`cpu_max_core_percent >= 90` AND `gpu_usage_percent < 85` for `>= 10 s`): possible single-thread / CPU-core bottleneck (`low` confidence by default; promoted to `medium` with the same frame corroboration criteria as `R1`/`R2`; marked `insufficient_data` when either `cpu_max_core_percent` or `gpu_usage_percent` is missing/`N/D`, so it never fires on CPU saturation alone). Because `cpu_max_core_percent` comes from system-wide `/proc/stat`, background workloads, hybrid E-cores, or rapid thread migration across cores are called out as caveats.
- **R7** (`ram_used_percent >= 90` for `>= 10 s`): possible system RAM / swap pressure (`low` confidence by default so pre-existing idle swap pages do not false-trigger; promoted to `medium` when `swap_used_mb` grows by `>= 64 MB` inside the window or when `frames.csv` corroborates stutters / `>= 15%` FPS drop).

Threshold findings (`R1`–`R3b`, `R6`, `R7`) report both `qualifying_min` and `range_min` plus `bridged_gaps` / `bridged_duration_ms` whenever below-threshold gaps up to 2 s are bridged. See [docs/diagnostics.md](docs/diagnostics.md) for rule details and thresholds.

### Tag sessions (optional)

Manage configuration tags in `tags.json` inside a session folder without altering raw telemetry files:

```bash
python3 -m tools.tag_session sessions/<session_dir> key=value ... [--remove KEY] [--show]
```

### Compare sessions and evaluate baselines

```bash
# List discovered games and numbered configurations
python3 -m tools.compare_sessions --list [--sessions-dir SESSIONS_DIR] [--include-short]

# Compare two configurations of a game
python3 -m tools.compare_sessions --game GAME_ID [--configs IDX_A IDX_B] [--sessions-dir SESSIONS_DIR] [--include-short] [--no-write] [--html] [--output-dir OUTPUT_DIR]

# Compare two explicit sessions
python3 -m tools.compare_sessions <session_a> <session_b> [--sessions-dir SESSIONS_DIR] [--include-short] [--no-write] [--html] [--output-dir OUTPUT_DIR]

# Standalone offline interactive HTML comparison view for two sessions
python3 -m tools.html_comparison <session_a> <session_b> [-o OUTPUT] [--sessions-dir SESSIONS_DIR] [--include-short]

# Evaluate one session against its historical baseline (>= 5 same-config sessions)
python3 -m tools.compare_sessions --baseline SESSION_PATH [--sessions-dir SESSIONS_DIR] [--include-short] [--no-write] [--output-dir OUTPUT_DIR]
```

- `--baseline` cannot be combined with `--game`, `--configs`, or positional sessions (`--list` is also standalone).
- `--baseline` requires at least 5 reference sessions matching the same game and configuration fingerprint (`gpu_driver`, `kernel`, `distro`, `compat_tool`, configuration tags, and normalized effective `game_config.json` settings), excluding `SESSION_PATH` itself. It clamps `median_mad` lower bounds to `>= 0.0` and applies a `2.0%` practical relative difference floor (except when `ref_median == 0`).
- Both A vs. B comparisons (`--game` / pair) and `--baseline` compare `frames.csv` metrics (`fps_avg`, `fps_1_low`, `fps_0_1_low`, `frametime_p50`, `frametime_p95`, `frametime_max`, `stutter_count`) alongside `samples.csv` when present, emit responsible `context_status` (`identical` / `indeterminate` / `different`), and surface warnings for multiple confounders, manual-vs-detected layer conflicts, file hash changes, fast-frame `< 5 ms` bursts, NVML thermal throttling (`0x20`/`0x40`), and `>= 5 °C` initial GPU temperature gaps.
- Short sessions (`< 5 min`) are excluded from statistical comparisons and baselines unless `--include-short` is passed.
- Reports are written as `.json` and `.md` under `sessions/_comparisons/` (or `--output-dir`); `--no-write` prints JSON to stdout. Passing `--html` (for pair and `--game` modes) or running `python3 -m tools.html_comparison` also generates a self-contained offline interactive `.html` comparison view with synchronized A/B overlay charts, gap shading, per-session selectors for `--game`, metric filters, PNG export, context diff, limits, and `engine_self_overhead`.
- Controlled A/B runs can be orchestrated with `./tools/run_overhead.sh` (using `tools.experiment_schedule` and `tools.package_control`): it defaults to counterbalanced `--order abba` (also supporting `baab` and `abab`), `--rounds N` (even `N` such as `2`, `4`, or `6` cancels linear thermal drift to `0.00`), `--cooldown SEC`, `--mode overhead|ab` (for engine overhead or general Proton/DLSS comparisons with `--arm-a-tag`/`--arm-b-tag`/`--extra-tag`), and `--dry-run` to preview the schedule without touching files. Execution order is saved in `experiment_schedule.json` and non-grouping `notes` tags. See [docs/overhead_experiment.md](docs/overhead_experiment.md) for the v2 results (`56.9–60.8 us` avg write+flush overhead, 7/7 frame metrics `within_spread` under uncapped load).

See [docs/cross-session.md](docs/cross-session.md) for identity, fingerprinting, and statistical comparison details.

### Plot a session

Requires `python3-matplotlib`. Plots the newest session in `sessions/` (or a specific folder/CSV) and saves a PNG next to `samples.csv` (or to `-o OUTPUT`):

```bash
python3 -m tools.plot_session [session_path] [-o OUTPUT]
```

## Run tests

Run the Python unit test suite and C++ CTest suite from the repository root:

```bash
python3 -m unittest discover -s tests
ctest --test-dir build --output-on-failure
```

## Roadmap

The design notes, scope and ideas live in [IDEAS.md](IDEAS.md), along with [docs/diagnostics.md](docs/diagnostics.md), [docs/cross-session.md](docs/cross-session.md), and [docs/overhead_experiment.md](docs/overhead_experiment.md). Next priorities:

- Per-core CPU frequencies/throttling flags and physical AMD/Arc GPU hardware validation.
- Optional minimal Vulkan layer (`vkQueuePresentKHR`) for native frame-time capture.

## Contributing

Feedback and ideas are welcome: please open an issue.

## License

MIT License. See [LICENSE](LICENSE) for details.
