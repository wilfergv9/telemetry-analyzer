#!/usr/bin/env bash
# Guided counterbalanced (A-B-B-A, B-A-A-B, or A-B-A-B) experiment runner
# using MangoHud fixed-duration logs.
set -euo pipefail

ENGINE_BIN="${ENGINE_BIN:-./build/telemetry_engine}"
if [[ -n "${SESSIONS_DIR+x}" && -n "${SESSIONS_DIR}" ]]; then
  SESSIONS_DIR_EXPLICIT=1
else
  SESSIONS_DIR=""
  SESSIONS_DIR_EXPLICIT=0
fi
MANGOHUD_DIR="${TELEMETRY_MANGOHUD_DIR:-$HOME/.local/share/mangohud-logs}"
LOG_DURATION="${LOG_DURATION:-120}"
PRE_BUFFER_SEC="${PRE_BUFFER_SEC:-5}"
POST_BUFFER_SEC="${POST_BUFFER_SEC:-10}"
ROUNDS="${ROUNDS:-3}"
ORDER="${ORDER:-abba}"
MODE="${MODE:-overhead}"
COOLDOWN_SEC="${COOLDOWN_SEC:-0}"
TARGET_PATTERN="${TARGET_PATTERN:-GTA5_Enhanced}"
GAME_LABEL="${GAME_LABEL:-the game}"
SCENE_TAG="${SCENE_TAG:-director_fixed}"
FPS_LIMIT_TAG="${FPS_LIMIT_TAG:-none}"
DRY_RUN=0

declare -a ARM_A_TAGS=()
declare -a ARM_B_TAGS=()
declare -a EXTRA_TAGS=()

TARGET_PID=""
ENG_PID=""
TMP_LOG=""

usage() {
  cat <<EOF
Usage: $0 [OPTIONS] [PID]

Guides a counterbalanced A/B capture using MangoHud fixed-duration logs.

Modes (--mode):
  overhead  Group A: MangoHud only (engine=off); Group B: MangoHud + telemetry_engine (engine=on)
  ab        Both Group A and Group B run telemetry_engine + MangoHud (e.g. Proton/DLSS comparisons)

Options:
  --order ORDER           Slot ordering: abba | baab | abab (default: ${ORDER})
  --mode MODE             Experiment mode: overhead | ab (default: ${MODE})
  --rounds N              Number of A/B pairs; use even N (2, 4, 6) for exact linear drift
                          cancellation in abba/baab (default: ${ROUNDS})
  --sessions-dir DIR      Output sessions root (default: sessions_overhead/run_<order>)
  --log-duration SEC      MangoHud log_duration in seconds (default: ${LOG_DURATION})
  --cooldown SEC          Wait SEC seconds between consecutive slots (default: ${COOLDOWN_SEC})
  --target-pattern PAT    Process name filter when PID is omitted (default: ${TARGET_PATTERN})
  --game-label LABEL      Display name used in interactive prompts (default: "${GAME_LABEL}")
  --scene TAG             Tag value for scene=... (default: ${SCENE_TAG})
  --fps-limit TAG         Tag value for fps_limit=... (default: ${FPS_LIMIT_TAG})
  --arm-a-tag KEY=VALUE   Extra tag for Arm A (repeatable; --mode ab only)
  --arm-b-tag KEY=VALUE   Extra tag for Arm B (repeatable; --mode ab only)
  --extra-tag KEY=VALUE   Extra tag applied to both arms (repeatable)
  --dry-run               Validate options and print the planned schedule without running
  -h, --help              Show this help message and exit

Environment overrides:
  ENGINE_BIN, SESSIONS_DIR, MANGOHUD_DIR / TELEMETRY_MANGOHUD_DIR, LOG_DURATION,
  PRE_BUFFER_SEC, POST_BUFFER_SEC, ROUNDS, ORDER, MODE, COOLDOWN_SEC,
  TARGET_PATTERN, GAME_LABEL, SCENE_TAG, FPS_LIMIT_TAG

Examples:
  # Counterbalanced overhead check (exact 0.00 linear drift imbalance with 4 pairs)
  $0 --order abba --rounds 4 --cooldown 15

  # Proton/DLSS A/B comparison with engine enabled in both arms
  $0 --mode ab --order abba --rounds 4 --arm-a-tag dlss=off --arm-b-tag dlss=quality --extra-tag preset=high
EOF
}

require_value() {
  local opt="$1"
  if [[ $# -lt 2 || -z "${2}" ]]; then
    echo "[Error] Option '${opt}' requires a value." >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    --order)
      require_value "$@"
      ORDER="$2"
      shift 2
      ;;
    --mode)
      require_value "$@"
      MODE="$2"
      shift 2
      ;;
    --rounds)
      require_value "$@"
      ROUNDS="$2"
      shift 2
      ;;
    --sessions-dir)
      require_value "$@"
      SESSIONS_DIR="$2"
      SESSIONS_DIR_EXPLICIT=1
      shift 2
      ;;
    --log-duration)
      require_value "$@"
      LOG_DURATION="$2"
      shift 2
      ;;
    --cooldown)
      require_value "$@"
      COOLDOWN_SEC="$2"
      shift 2
      ;;
    --target-pattern)
      require_value "$@"
      TARGET_PATTERN="$2"
      shift 2
      ;;
    --game-label)
      require_value "$@"
      GAME_LABEL="$2"
      shift 2
      ;;
    --scene)
      require_value "$@"
      SCENE_TAG="$2"
      shift 2
      ;;
    --fps-limit)
      require_value "$@"
      FPS_LIMIT_TAG="$2"
      shift 2
      ;;
    --arm-a-tag)
      require_value "$@"
      ARM_A_TAGS+=("$2")
      shift 2
      ;;
    --arm-b-tag)
      require_value "$@"
      ARM_B_TAGS+=("$2")
      shift 2
      ;;
    --extra-tag)
      require_value "$@"
      EXTRA_TAGS+=("$2")
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --)
      shift
      if [[ $# -gt 0 ]]; then
        if [[ -n "${TARGET_PID}" || $# -gt 1 ]]; then
          echo "[Error] Unexpected extra positional arguments: $*" >&2
          exit 2
        fi
        TARGET_PID="$1"
      fi
      break
      ;;
    -*)
      echo "[Error] Unknown option: '$1'. Run '$0 --help' for usage." >&2
      exit 2
      ;;
    *)
      if [[ -n "${TARGET_PID}" ]]; then
        echo "[Error] Unexpected extra positional argument: '$1'." >&2
        exit 2
      fi
      TARGET_PID="$1"
      shift
      ;;
  esac
done

# Normalize and validate options.
MODE="${MODE,,}"
if [[ "${MODE}" != "overhead" && "${MODE}" != "ab" ]]; then
  echo "[Error] Invalid --mode '${MODE}': expected 'overhead' or 'ab'." >&2
  exit 2
fi

if ! [[ "${ROUNDS}" =~ ^[1-9][0-9]*$ ]]; then
  echo "[Error] Invalid --rounds '${ROUNDS}': expected an integer >= 1." >&2
  exit 2
fi

if ! [[ "${LOG_DURATION}" =~ ^[1-9][0-9]*$ ]]; then
  echo "[Error] Invalid --log-duration '${LOG_DURATION}': expected an integer >= 1." >&2
  exit 2
fi

if ! [[ "${COOLDOWN_SEC}" =~ ^[0-9]+$ ]]; then
  echo "[Error] Invalid --cooldown '${COOLDOWN_SEC}': expected an integer >= 0." >&2
  exit 2
fi

if [[ "${MODE}" == "overhead" && ( ${#ARM_A_TAGS[@]} -gt 0 || ${#ARM_B_TAGS[@]} -gt 0 ) ]]; then
  echo "[Error] --arm-a-tag and --arm-b-tag are only valid with --mode ab." >&2
  exit 2
fi

validate_tags() {
  local label="$1"
  shift
  if [[ $# -eq 0 ]]; then
    return 0
  fi
  python3 -c '
import sys
from tools.session_io import validate_tag_key, validate_tag_value
label = sys.argv[1]
for raw in sys.argv[2:]:
    if "=" not in raw:
        sys.exit(f"[Error] Invalid {label} tag {raw!r}: expected KEY=VALUE.")
    key, value = raw.split("=", 1)
    try:
        validate_tag_key(key)
        validate_tag_value(key, value)
    except ValueError as exc:
        sys.exit(f"[Error] Invalid {label} tag {raw!r}: {exc}")
' "${label}" "$@"
}

validate_tags "arm-a" ${ARM_A_TAGS[@]+"${ARM_A_TAGS[@]}"}
validate_tags "arm-b" ${ARM_B_TAGS[@]+"${ARM_B_TAGS[@]}"}
validate_tags "extra" ${EXTRA_TAGS[@]+"${EXTRA_TAGS[@]}"}
validate_tags "scene" "scene=${SCENE_TAG}"
validate_tags "fps_limit" "fps_limit=${FPS_LIMIT_TAG}"

ORDER="${ORDER,,}"
SCHEDULE_TEXT="$(python3 -m tools.experiment_schedule --order "${ORDER}" --rounds "${ROUNDS}" --format text)"
SCHEDULE_TSV="$(python3 -m tools.experiment_schedule --order "${ORDER}" --rounds "${ROUNDS}" --format tsv)"
TOTAL_SLOTS=$((ROUNDS * 2))

if [[ "${SESSIONS_DIR_EXPLICIT}" -eq 0 ]]; then
  SESSIONS_DIR="sessions_overhead/run_${ORDER}"
fi

join_csv() {
  local IFS=", "
  echo "$*"
}

if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "Dry run — no files will be created and no processes will be monitored."
  echo ""
  echo "${SCHEDULE_TEXT}"
  echo "Mode: ${MODE}"
  echo "Sessions dir: ${SESSIONS_DIR}"
  echo "Log duration: ${LOG_DURATION}s | Cooldown: ${COOLDOWN_SEC}s | Pre/Post buffer: ${PRE_BUFFER_SEC}s/${POST_BUFFER_SEC}s"
  echo "Game label: ${GAME_LABEL} | Target pattern: ${TARGET_PATTERN}"
  if [[ "${MODE}" == "overhead" ]]; then
    dry_a=("engine=off" "scene=${SCENE_TAG}" "fps_limit=${FPS_LIMIT_TAG}")
    dry_b=("engine=on" "scene=${SCENE_TAG}" "fps_limit=${FPS_LIMIT_TAG}")
    if [[ ${#EXTRA_TAGS[@]} -gt 0 ]]; then
      dry_a+=("${EXTRA_TAGS[@]}")
      dry_b+=("${EXTRA_TAGS[@]}")
    fi
  else
    dry_a=("scene=${SCENE_TAG}" "fps_limit=${FPS_LIMIT_TAG}")
    dry_b=("scene=${SCENE_TAG}" "fps_limit=${FPS_LIMIT_TAG}")
    if [[ ${#EXTRA_TAGS[@]} -gt 0 ]]; then
      dry_a+=("${EXTRA_TAGS[@]}")
      dry_b+=("${EXTRA_TAGS[@]}")
    fi
    if [[ ${#ARM_A_TAGS[@]} -gt 0 ]]; then
      dry_a+=("${ARM_A_TAGS[@]}")
    fi
    if [[ ${#ARM_B_TAGS[@]} -gt 0 ]]; then
      dry_b+=("${ARM_B_TAGS[@]}")
    fi
  fi
  echo "Arm A tags: $(join_csv "${dry_a[@]}")"
  echo "Arm B tags: $(join_csv "${dry_b[@]}")"
  exit 0
fi

cleanup() {
  if [[ -n "${ENG_PID}" ]] && kill -0 "${ENG_PID}" 2>/dev/null; then
    kill -INT "${ENG_PID}" 2>/dev/null || true
    wait "${ENG_PID}" 2>/dev/null || true
  fi
  if [[ -n "${TMP_LOG}" && -f "${TMP_LOG}" ]]; then
    rm -f "${TMP_LOG}"
  fi
}
trap cleanup EXIT INT TERM

latest_mangohud_csv() {
  local dir="$1"
  find "${dir}" -maxdepth 1 -type f -name '*.csv' ! -name '*_summary.csv' \
    -printf '%T@ %p\n' 2>/dev/null | sort -nr | head -n1 | cut -d' ' -f2-
}

list_session_dirs() {
  find "${SESSIONS_DIR}" -maxdepth 1 -mindepth 1 -type d -name 'session_*' \
    -printf '%f\n' 2>/dev/null | sort
}

wait_for_new_csv() {
  local prev_csv="$1"
  local label="$2"
  local max_wait=$((LOG_DURATION + 60))
  local elapsed=0
  local candidate=""
  echo "Waiting for new MangoHud CSV for ${label} (up to ${max_wait}s)..." >&2
  while true; do
    candidate="$(latest_mangohud_csv "${MANGOHUD_DIR}")"
    if [[ -n "${candidate}" && "${candidate}" != "${prev_csv}" ]]; then
      # Wait briefly for MangoHud to finish flushing and closing the file.
      local size1 size2
      size1="$(stat -c '%s' "${candidate}" 2>/dev/null || echo 0)"
      sleep 1
      size2="$(stat -c '%s' "${candidate}" 2>/dev/null || echo 0)"
      if [[ "${size1}" == "${size2}" && "${size2}" -gt 0 ]]; then
        echo "${candidate}"
        return 0
      fi
    fi
    if (( elapsed < max_wait )); then
      sleep 2
      elapsed=$((elapsed + 2))
      continue
    fi
    read -r -p "No new MangoHud CSV detected yet for ${label}. Press ENTER to re-check (Ctrl+C to abort)... " _ </dev/tty
    elapsed=0
  done
}

select_target_pid() {
  if [[ -n "${TARGET_PID}" ]]; then
    if ! [[ "${TARGET_PID}" =~ ^[0-9]+$ ]] || ! kill -0 "${TARGET_PID}" 2>/dev/null; then
      echo "[Error] Invalid or non-running PID: '${TARGET_PID}'" >&2
      exit 1
    fi
    return 0
  fi

  echo "Searching for processes matching '${TARGET_PATTERN}'..."
  local matches
  matches="$(pgrep -af "${TARGET_PATTERN}" | grep -v "run_overhead.sh" || true)"
  if [[ -n "${matches}" ]]; then
    echo "${matches}"
    local suggested
    suggested="$(echo "${matches}" | grep -Ev 'reaper|steam-launch|pressure-vessel|waitforexitandrun|/bin/(ba)?sh|_BE\.exe' | awk 'NR==1{print $1}' || true)"
    if [[ -z "${suggested}" ]]; then
      suggested="$(echo "${matches}" | awk 'NR==1{print $1}')"
    fi
    read -r -p "Target PID [${suggested}]: " chosen </dev/tty
    TARGET_PID="${chosen:-${suggested}}"
  else
    read -r -p "No automatic match found. Enter target PID manually: " TARGET_PID </dev/tty
  fi

  if ! [[ "${TARGET_PID}" =~ ^[0-9]+$ ]] || ! kill -0 "${TARGET_PID}" 2>/dev/null; then
    echo "[Error] Invalid or non-running PID: '${TARGET_PID}'" >&2
    exit 1
  fi
}

run_engine_capture() {
  local label="$1"
  local arm="$2"
  shift 2
  local -a session_tags=("$@")

  if [[ -z "${TARGET_PID}" ]] || ! kill -0 "${TARGET_PID}" 2>/dev/null; then
    if [[ "${MODE}" == "ab" ]]; then
      echo "Target PID is not running; select the active PID for Arm ${arm} (${label}):"
      TARGET_PID=""
      select_target_pid
    else
      echo "[Error] Target PID ${TARGET_PID} is no longer running." >&2
      exit 1
    fi
  fi

  read -r -p "Press ENTER here FIRST to start telemetry_engine, then switch to ${GAME_LABEL} and wait ~${PRE_BUFFER_SEC}s before pressing Shift_L+F2... " _ </dev/tty
  local before_csv before_sessions after_sessions new_session_name matched_csv
  before_csv="$(latest_mangohud_csv "${MANGOHUD_DIR}")"
  before_sessions="$(list_session_dirs)"

  : > "${TMP_LOG}"
  timeout --preserve-status -s INT "${ENGINE_TOTAL_SEC}" \
    "${ENGINE_BIN}" --sessions-dir "${SESSIONS_DIR}" "${TARGET_PID}" > "${TMP_LOG}" 2>&1 &
  ENG_PID=$!

  echo ">>> telemetry_engine started! Switch to ${GAME_LABEL} NOW; wait ~${PRE_BUFFER_SEC}s, press Shift_L+F2, and STAY in the game! <<<"
  sleep "${PRE_BUFFER_SEC}"
  if ! kill -0 "${ENG_PID}" 2>/dev/null; then
    echo "[Error] telemetry_engine exited prematurely:" >&2
    cat "${TMP_LOG}" >&2
    exit 1
  fi

  printf '\a'
  echo ""
  echo ">>> PRESS Shift_L+F2 IN ${GAME_LABEL} NOW! (Stay in the game for ${LOG_DURATION}s) <<<"
  echo ""

  wait "${ENG_PID}" || true
  ENG_PID=""

  echo "Engine summary for ${label}:"
  grep '^\[Main\]' "${TMP_LOG}" || cat "${TMP_LOG}"

  after_sessions="$(list_session_dirs)"
  new_session_name="$(comm -13 <(printf '%s\n' "${before_sessions}") <(printf '%s\n' "${after_sessions}") | tail -n1 || true)"
  if [[ -n "${new_session_name}" ]]; then
    CAPTURED_SESSION="${SESSIONS_DIR}/${new_session_name}"
  else
    CAPTURED_SESSION="$(ls -td "${SESSIONS_DIR}"/session_20* 2>/dev/null | head -n1 || true)"
  fi
  if [[ -z "${CAPTURED_SESSION}" || ! -d "${CAPTURED_SESSION}" ]]; then
    echo "[Error] Could not find newly created session folder in '${SESSIONS_DIR}'." >&2
    exit 1
  fi

  matched_csv="$(wait_for_new_csv "${before_csv}" "${label}")"
  echo "Matched MangoHud CSV for ${label}: ${matched_csv}"

  python3 -m tools.tag_session "${CAPTURED_SESSION}" "${session_tags[@]}"

  if ! python3 -m tools.import_mangohud "${CAPTURED_SESSION}" --auto \
      --logs-dir "${MANGOHUD_DIR}" --sessions-dir "${SESSIONS_DIR}"; then
    echo "[Warning] --auto import failed; falling back to detected CSV '${matched_csv}'."
    python3 -m tools.import_mangohud "${CAPTURED_SESSION}" "${matched_csv}" --sessions-dir "${SESSIONS_DIR}"
  fi

  python3 -m tools.analyze_session "${CAPTURED_SESSION}" --html
  printf '\a'
}

if [[ ! -x "${ENGINE_BIN}" ]]; then
  echo "[Error] '${ENGINE_BIN}' not found or not executable. Run from repository root after building." >&2
  exit 1
fi

if [[ ! -d "${MANGOHUD_DIR}" ]]; then
  echo "[Error] MangoHud logs directory does not exist: '${MANGOHUD_DIR}'" >&2
  exit 1
fi

mkdir -p "${SESSIONS_DIR}"
if compgen -G "${SESSIONS_DIR}/session_*" >/dev/null; then
  echo "[Warning] '${SESSIONS_DIR}' already contains existing session_* folders."
  read -r -p "Type 'yes' to continue using it anyway (or Ctrl+C to abort): " confirm </dev/tty
  if [[ "${confirm}" != "yes" ]]; then
    echo "Aborted."
    exit 1
  fi
fi

select_target_pid
echo ""
echo "Selected process:"
ps -p "${TARGET_PID}" -o pid=,comm=,args=
echo ""
echo "${SCHEDULE_TEXT}"
echo ""
echo "Checklist before starting Slot 1:"
echo "  1. ${GAME_LABEL} is running in fixed scene (${SCENE_TAG}), fps_limit=${FPS_LIMIT_TAG}, warmed up ~2 min."
echo "  2. MangoHud has: autostart_log=0, toggle_logging=Shift_L+F2, log_duration=${LOG_DURATION}, log_interval=0."
echo "     (Make sure Steam launch options do NOT override autostart_log=1.)"
echo "  3. Mode: ${MODE} | Cooldown: ${COOLDOWN_SEC}s | Output folder: ${SESSIONS_DIR}"
echo ""
read -r -p "Press ENTER to begin Slot 1... " _ </dev/tty

declare -a A_CSVS=()
declare -a A_ARM_INDICES=()
declare -a A_SLOTS=()
declare -a B_SESSIONS=()
declare -a SLOT_SESSION_MAP=()
CAPTURED_SESSION=""
ENGINE_TOTAL_SEC=$((PRE_BUFFER_SEC + LOG_DURATION + POST_BUFFER_SEC))
TMP_LOG="$(mktemp /tmp/telemetry_overhead_XXXXXX.log)"
prev_arm=""

while IFS=$'\t' read -r slot arm arm_idx label; do
  note_tag="notes=order=${ORDER};slot=${slot}/${TOTAL_SLOTS};arm=${label}"

  echo ""
  echo "============================================================"
  if [[ "${MODE}" == "overhead" && "${arm}" == "A" ]]; then
    echo " SLOT ${slot}/${TOTAL_SLOTS} (${label}) — Control (WITHOUT telemetry_engine)"
  elif [[ "${MODE}" == "overhead" ]]; then
    echo " SLOT ${slot}/${TOTAL_SLOTS} (${label}) — Treatment (WITH telemetry_engine)"
  else
    echo " SLOT ${slot}/${TOTAL_SLOTS} (${label}) — Arm ${arm} (WITH telemetry_engine)"
  fi
  echo "============================================================"

  if [[ "${MODE}" == "ab" && -n "${prev_arm}" && "${arm}" != "${prev_arm}" ]]; then
    if [[ "${arm}" == "A" ]]; then
      arm_a_desc="${ARM_A_TAGS[*]-}"
      echo ">>> Switch ${GAME_LABEL} configuration to Arm A (${arm_a_desc:-no explicit arm tags}) before continuing. <<<"
    else
      arm_b_desc="${ARM_B_TAGS[*]-}"
      echo ">>> Switch ${GAME_LABEL} configuration to Arm B (${arm_b_desc:-no explicit arm tags}) before continuing. <<<"
    fi
    read -r -p "Confirm Arm ${arm} configuration is active and press ENTER... " _ </dev/tty
    if ! kill -0 "${TARGET_PID}" 2>/dev/null; then
      TARGET_PID=""
      select_target_pid
    fi
  fi

  if [[ "${MODE}" == "overhead" && "${arm}" == "A" ]]; then
    read -r -p "Press ENTER here FIRST, then switch to ${GAME_LABEL}, press Shift_L+F2, and STAY in the game for ${LOG_DURATION}s... " _ </dev/tty
    before_csv="$(latest_mangohud_csv "${MANGOHUD_DIR}")"
    echo ">>> Switch to ${GAME_LABEL}, press Shift_L+F2, and STAY in the game until the bell / ~${LOG_DURATION}s! <<<"
    a_csv="$(wait_for_new_csv "${before_csv}" "${label}")"
    A_CSVS+=("${a_csv}")
    A_ARM_INDICES+=("${arm_idx}")
    A_SLOTS+=("${slot}")
    SLOT_SESSION_MAP+=("${slot}:session_A${arm_idx}")
    echo "Recorded ${label} CSV: ${a_csv}"
    printf '\a'
  else
    declare -a run_tags=("fps_limit=${FPS_LIMIT_TAG}" "scene=${SCENE_TAG}")
    if [[ "${MODE}" == "overhead" ]]; then
      run_tags+=("engine=on")
    elif [[ "${arm}" == "A" && ${#ARM_A_TAGS[@]} -gt 0 ]]; then
      run_tags+=("${ARM_A_TAGS[@]}")
    elif [[ "${arm}" == "B" && ${#ARM_B_TAGS[@]} -gt 0 ]]; then
      run_tags+=("${ARM_B_TAGS[@]}")
    fi
    if [[ ${#EXTRA_TAGS[@]} -gt 0 ]]; then
      run_tags+=("${EXTRA_TAGS[@]}")
    fi
    run_tags+=("${note_tag}")

    run_engine_capture "${label}" "${arm}" "${run_tags[@]}"
    B_SESSIONS+=("${CAPTURED_SESSION}")
    SLOT_SESSION_MAP+=("${slot}:$(basename "${CAPTURED_SESSION}")")
  fi

  prev_arm="${arm}"

  if (( slot < TOTAL_SLOTS && COOLDOWN_SEC > 0 )); then
    echo "Cooldown: waiting ${COOLDOWN_SEC}s before next slot..."
    sleep "${COOLDOWN_SEC}"
  fi
done <<< "${SCHEDULE_TSV}"

REF_SESSION="${B_SESSIONS[0]}"

if [[ "${MODE}" == "overhead" ]]; then
  echo ""
  echo "============================================================"
  echo " Packaging Group A control sessions"
  echo "============================================================"
  for ((idx = 0; idx < ${#A_CSVS[@]}; idx++)); do
    a_idx="${A_ARM_INDICES[$idx]}"
    a_slot="${A_SLOTS[$idx]}"
    ctrl_name="session_A${a_idx}"
    declare -a pkg_tags=("--tag" "notes=order=${ORDER};slot=${a_slot}/${TOTAL_SLOTS};arm=A${a_idx}")
    if [[ ${#EXTRA_TAGS[@]} -gt 0 ]]; then
      for etag in "${EXTRA_TAGS[@]}"; do
        pkg_tags+=("--tag" "${etag}")
      done
    fi
    python3 -m tools.package_control "${REF_SESSION}" "${A_CSVS[$idx]}" \
      --sessions-dir "${SESSIONS_DIR}" --name "${ctrl_name}" "${pkg_tags[@]}"
    python3 -m tools.analyze_session "${SESSIONS_DIR}/${ctrl_name}" --html
  done
fi

python3 -c '
import json, sys
from pathlib import Path
from tools.experiment_schedule import schedule_summary

sessions_dir = Path(sys.argv[1])
order = sys.argv[2]
rounds = int(sys.argv[3])
mode = sys.argv[4]
cooldown_sec = int(sys.argv[5])
log_duration_sec = int(sys.argv[6])
slot_map = {}
for item in sys.argv[7:]:
    slot_str, sid = item.split(":", 1)
    slot_map[int(slot_str)] = sid

payload = schedule_summary(order, rounds)
payload["mode"] = mode
payload["cooldown_sec"] = cooldown_sec
payload["log_duration_sec"] = log_duration_sec
for entry in payload["slots"]:
    entry["session_id"] = slot_map.get(entry["slot"])

(sessions_dir / "experiment_schedule.json").write_text(
    json.dumps(payload, indent=2, allow_nan=False) + "\n",
    encoding="utf-8",
)
' "${SESSIONS_DIR}" "${ORDER}" "${ROUNDS}" "${MODE}" "${COOLDOWN_SEC}" "${LOG_DURATION}" "${SLOT_SESSION_MAP[@]}"

echo ""
echo "============================================================"
echo " Running cross-session comparison"
echo "============================================================"
python3 -m tools.compare_sessions --list --include-short --sessions-dir "${SESSIONS_DIR}"

GAME_ID="$(python3 -c '
import sys
from tools.session_io import game_id, load_session
s = load_session(sys.argv[1])
print(game_id(s).game_id)
' "${REF_SESSION}")"

echo ""
python3 -m tools.compare_sessions --game "${GAME_ID}" --configs 0 1 --include-short --sessions-dir "${SESSIONS_DIR}"
echo ""
echo "Done! Schedule saved to '${SESSIONS_DIR}/experiment_schedule.json' and comparison outputs are inside '${SESSIONS_DIR}/_comparisons/'."
