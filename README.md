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
- **CSV output**: every sample is written to `sessions/session_YYYYMMDD_HHMMSS.csv` while the engine runs (empty fields mean `N/D`).
- **Per-process info**: pass a PID to record that process's thread count and resident memory in the session CSV (empty fields if the process exits during a sample). When the monitored process ends, a `process_exit` event is written to a sibling `sessions/session_YYYYMMDD_HHMMSS_events.csv` file (`timestamp_ms,event,details`).
- A demo `main` that samples until stopped with `Ctrl+C` (or until the monitored PID exits) and prints a table.

Example output (values will differ on your machine):

```text
Index   CPU (%)       CPU Temp      RAM Used (MB)   RAM (%)
----------------------------------------------------------------
1       N/D           45.0 °C       10214           43.1
2       7.0           45.0 °C       10217           43.1
3       3.6           45.0 °C       10218           43.1
```

## Known limitations

- Temperature support is limited to the Intel `coretemp` sensor; AMD (`k10temp`) is not supported yet.
- No GPU metrics and no FPS or frame time yet.
- In-memory sample history is capped at the most recent 1000 samples (older samples remain in the session CSV).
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

Requires `python3-matplotlib`. Plots the newest CSV in `sessions/` (or a specific file) and saves a PNG next to it:

```bash
python3 tools/plot_session.py
```

## Roadmap

The design notes, scope and ideas live in [IDEAS.md](IDEAS.md). Short term:

- Add GPU metrics.
- Later: frame time capture, post-session report, session comparison.

## Contributing

Feedback and ideas are welcome: please open an issue.

## License

A license has not been chosen yet.