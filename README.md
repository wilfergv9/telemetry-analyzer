# Telemetry Analyzer

> **Status: early prototype.** Not usable as a product yet. This repository is under active development and its design is still changing.

Telemetry Analyzer is an open-source tool for Linux that aims to record what happens on your machine while you play a game, and to help you analyze it afterwards: hardware behavior, performance, errors and crashes, kept as one history per game session.

The long-term goal is to turn every play session into a record you can explore, compare and diagnose later, for example:

- Did my frame times get worse after switching Proton versions?
- What was the system doing right before the game crashed?

## What works today

- A background sampling engine (C++20, `std::jthread`) that collects samples at a fixed interval.
- **CPU usage**, computed from `/proc/stat` (reported as `N/D` when it cannot be computed, such as in the first sample).
- **CPU package temperature**, discovered dynamically through `hwmon` (the `coretemp` sensor, Intel only for now). If the sensor is missing, the engine keeps running and reports the temperature as `N/D`.
- **RAM usage** (and swap, parsed but not stored yet), read from `/proc/meminfo` (reported as `N/D` if unavailable).
- **NVIDIA GPU metrics** (first GPU only): usage, temperature, VRAM used and power draw, read through NVML loaded at runtime (`libnvidia-ml.so.1` via `dlopen`; no CUDA headers or `nvidia-smi` needed). VRAM uses `nvmlDeviceGetMemoryInfo_v2` when the driver provides it, so it matches `nvidia-smi`. Without an NVIDIA driver the engine keeps running and reports GPU fields as `N/D`.
- **Session folders**: each run creates `sessions/session_YYYYMMDD_HHMMSS/` with `samples.csv` (12 columns, empty fields mean `N/D`), `metadata.json` (system, GPU, PID, duration and stop reason) and `events.csv` (only if an event happened, such as `process_exit`).
- A demo `main` that samples until stopped with `Ctrl+C` (or until the monitored PID exits) and prints a table.

Example output (values will differ on your machine):

```text
Index   CPU (%)       CPU Temp      RAM Used (MB)   RAM (%)     GPU (%)     GPU Temp      VRAM (MB)
------------------------------------------------------------------------------------------------------
1       N/D           44.0 °C      8969            37.8        0.0         45.0 °C      36
2       4.7           44.0 °C      8973            37.8        0.0         45.0 °C      36
3       4.8           44.0 °C      8973            37.8        0.0         45.0 °C      36
```

## Known limitations

- Temperature support is limited to the Intel `coretemp` sensor; AMD (`k10temp`) is not supported yet.
- GPU metrics are NVIDIA only (through NVML) and limited to the first GPU; AMD and Intel GPUs are not supported yet.
- No FPS or frame time yet.
- In-memory sample history is capped at the most recent 1000 samples (older samples remain in the session CSV).
- Every sample is flushed to the OS, so killing the program loses nothing; a full system freeze or power loss can still lose the last few seconds (no `fsync` yet).
- Linux only.

## Build and run

Requirements:

- Linux
- CMake 3.20 or newer
- A C++20 compiler with `std::jthread` support (developed on Fedora; also builds with GCC 13)

```bash
git clone https://github.com/wilfergv9/telemetry-analyzer.git
cd telemetry-analyzer
cmake -S . -B build
cmake --build build
./build/telemetry_engine
```

Optionally pass a PID to also record that process: `./build/telemetry_engine 1234`.

## Plot a session

Requires `python3-matplotlib`. Run from the repository root to plot the newest CSV in `sessions/` (or a specific folder/file) and save a PNG next to it:

```bash
python3 -m tools.plot_session
```

## Analyze a session

Run from the repository root to execute the diagnostics for the newest session, or specify a session folder or samples CSV:

```bash
python3 -m tools.analyze_session [session_path]
```

By default, the analyzer writes `analysis.json` and `analysis.md` to the session folder. Use `--no-write` to print the JSON report without writing files.

## Run tests

Run the Python test suite from the repository root:

```bash
python3 -m unittest discover -s tests
```

## Roadmap

The design notes, scope and ideas live in [IDEAS.md](IDEAS.md). Short term:

- Add GPU metrics.
- Later: frame time capture, post-session report, session comparison.

## Contributing

Feedback and ideas are welcome: please open an issue.

## License

A license has not been chosen yet.
