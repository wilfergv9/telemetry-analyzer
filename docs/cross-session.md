# Cross-session analysis (draft v0.1)

> **Status: draft.** This is the design for the feature that sets the project apart: diagnosing a game from its **history of sessions**, not from one session in isolation. Every threshold and statistic below is a starting value to be decided and calibrated.

## Goal

- Group the sessions of the same game and compare them.
- The more sessions (and hours of play) there are, the more reliable the diagnosis.
- Answer questions such as "did switching Proton versions, enabling DLSS or updating the driver change anything?".
- When the program cannot reach a conclusion, export the evidence (`json` and `md`) so a person or an AI assistant can continue.

## Principles

- One session is an **observation**, not a conclusion. A change is only claimed when there is evidence beyond normal session-to-session variation.
- Keep two kinds of change apart: **the context changed** (exact, always reportable) and **the behavior changed** (statistical, needs enough sessions).
- Never state "better" or "worse performance" without FPS or frame time. Without them, report differences in **resource usage** only (for example, lower GPU power draw), not in speed.
- Every statement shows its evidence (which sessions, which metric, which values) and its limits.

## Building blocks

### 1. Session identity

- `game_id`: a stable key for the game. The kernel truncates process names to 15 characters (`GTA5_Enhanced.e`), so it must come from the full executable name (`/proc/<pid>/cmdline`).
- `tags` in `metadata.json`: free `key=value` labels for what cannot be detected, such as `dlss=on`, `preset=high`, `proton=...`. They must be editable after the session.

### 2. Session overview

Added to `analysis.json` as `overview`, with a fixed schema (`schema_version`):

- Duration and number of samples.
- Per metric: `p5`, `p50`, `p95`, `max`, and time above a few levels (for example GPU usage at 80, 90 and 95 %).
- An optional warm-up window (the first minutes, while the game loads) excluded from the comparable figures. To be decided.

### 3. Configuration fingerprint

Built from `metadata.json`: GPU driver version, kernel, distribution and `tags`. Two sessions belong to the **same configuration** when their fingerprints match.

## Comparisons

- **Context diff:** the fields of the fingerprint that differ. This is always exact.
- **Metric diff:** for each overview metric, compare `p50` and `p95` and report the absolute and relative difference.
- **Evidence level:**
  - 1 session against 1 session: `indicative` only. The change cannot be separated from normal variation.
  - 3 or more sessions per configuration: compare the difference against the **spread between sessions of the same configuration**. A change inside that spread is reported as "not distinguishable from normal variation".
- Sessions that are too short (for example under 5 minutes) are not compared.

## Per-game baseline

- For each game and configuration, with at least 3 sessions: the median of the session medians and its spread.
- A new session that falls **outside** the baseline spread produces a finding such as "GPU temperature p95 is above your usual range for this game".
- Baselines replace part of the fixed thresholds: "unusual for this game" is more robust than an absolute number.

## Output

- `compare.md` and `compare.json`, stored outside the session folders (for example `sessions/_comparisons/`), so they can be handed to a person or to an AI assistant.

## Limits to state openly

- Without FPS or frame time, "did it improve?" cannot be answered for performance, only for resource usage.
- Per-core CPU usage is not collected, so CPU-limited cases are invisible.
- Game scenes differ between sessions. Comparable sessions need a similar scene (for example the same benchmark or route).

## Open decisions

- [ ] How `game_id` is built and what happens when two executables share a name.
- [ ] How tags are entered (command-line option at start, a file edited later, or both).
- [ ] Warm-up exclusion: yes or no, and how long.
- [ ] Minimum session length and minimum number of sessions per configuration.
- [ ] Which statistic measures the spread between sessions.
