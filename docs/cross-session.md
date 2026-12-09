# Cross-session analysis (draft v0.2)

## Goal

- Group the sessions of the same game and compare them.
- The more sessions (and hours of play) there are, the more reliable the diagnosis.
- Answer questions such as "did switching Proton versions, enabling DLSS or updating the driver change anything?".
- When the program cannot reach a conclusion, export the evidence (`json` and `md`) so a person or an AI assistant can continue.

## Decisions taken

| Topic                   | Decision                                                                                                                                                                                                                                            |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Game identity           | `game_id` is the normalized name of the executable: taken from `/proc/<pid>/cmdline` (not the 15-character `comm`), reduced to the file name, lowercase, without `.exe`. A tag `game=...` overrides it when two games collide.            |
| Tags                    | One `tags.json` per session, created and edited by a small tool or by hand. The raw files (`samples.csv`, `events.csv`, `metadata.json`) are never modified. A `--tag` option at start may come later, only if it turns out to be needed. |
| Comparisons             | Computed **on demand** from raw data plus tags, never stored as final truth. Changing a tag changes the fingerprint, so results are recomputed.                                                                                               |
| Evidence ladder         | See the table below.                                                                                                                                                                                                                                |
| Spread between sessions | Min-max range with 3 or 4 sessions; median and MAD with 5 or more.                                                                                                                                                                                  |
| Short sessions          | Under 5 minutes: listed in the history with a "short" flag, excluded from statistics and baselines.                                                                                                                                                 |
| Warm-up                 | Not excluded by default (open decision). A fixed cut cannot handle a long load.                                                                                                                                                                     |

## Evidence ladder

| Sessions of the same configuration | What is shown                                             |
| ---------------------------------- | --------------------------------------------------------- |
| 1                                  | Overview only                                             |
| 2                                  | Descriptive difference, labeled `indicative`            |
| 3 or 4                             | Comparison against the spread, labeled `reduced sample` |
| 5 or more                          | Stable baseline, with "unusual for this game" findings    |

Changing the driver, Proton version or tags often means that 5 identical sessions can take a long time to accumulate. That is why the 3 to 4 range still produces a provisional result instead of silence.

## Principles

- One session is an **observation**, not a conclusion. A change is only claimed when there is evidence beyond normal session-to-session variation.
- Keep two kinds of change apart: **the context changed** (exact, always reportable) and **the behavior changed** (statistical, needs enough sessions).
- Never state "better" or "worse performance" without FPS or frame time. Without them, report differences in **resource usage** only.
- Every statement shows its evidence (which sessions, which metric, which values) and its limits.

## Building blocks

### 1. Session identity

`game_id` and `tags` as described in the decisions above.

### 2. Session overview

Added to `analysis.json` as `overview` (one session, with `schema_version`):

- Duration and number of samples.
- Per metric: `p5`, `p50`, `p95`, `max`, and time above a few levels (for example GPU usage at 80, 90 and 95 %).

### 3. Configuration fingerprint

Built from `metadata.json` and `tags.json`: GPU driver version, kernel, distribution and tags. Two sessions belong to the **same configuration** when their fingerprints match.

## Comparisons

- **Context diff:** the fingerprint fields that differ. Always exact.
- **Metric diff:** for each overview metric, compare `p50` and `p95` and report the absolute and relative difference.
- **Evidence level:** from the ladder above. A change inside the spread between sessions of the same configuration is reported as "not distinguishable from normal variation".

## Per-game baseline

- Built from 5 or more sessions of the same game and configuration: the median of the session medians and its spread.
- A new session outside that spread produces a finding such as "GPU temperature p95 is above your usual range for this game".
- Baselines replace part of the fixed thresholds: "unusual for this game" is more robust than an absolute number.

## Output

`compare.md` and `compare.json`, stored outside the session folders (for example `sessions/_comparisons/`), so they can be handed to a person or to an AI assistant. The per-session `analysis.json` stays focused on one session.

## Limits to state openly

- Without FPS or frame time, "did it improve?" cannot be answered for performance, only for resource usage.
- Per-core CPU usage is not collected, so CPU-limited cases are invisible.
- Game scenes differ between sessions. Comparable sessions need a similar scene (for example the same benchmark or route).

## Open decisions

- [ ] Warm-up exclusion: yes or no, and how long.
- [ ] Exact normalization of `game_id` for Proton executables (to be checked against real `cmdline` values).
- [ ] The format and the tool for `tags.json`.
- [ ] Whether a Steam application identifier could serve as a more stable `game_id` (to be investigated).
