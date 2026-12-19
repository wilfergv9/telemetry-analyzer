#!/usr/bin/env bash
# Guided A-B-A-B-A-B overhead experiment runner using MangoHud fixed-duration logs.
set -euo pipefail

ENGINE_BIN="${ENGINE_BIN:-./build/telemetry_engine}"
SESSIONS_DIR="${SESSIONS_DIR:-sessions_overhead/v2}"
MANGOHUD_DIR="${TELEMETRY_MANGOHUD_DIR:-$HOME/.local/share/mangohud-logs}"
LOG_DURATION="${LOG_DURATION:-120}"
PRE_BUFFER_SEC="${PRE_BUFFER_SEC:-5}"
POST_BUFFER_SEC="${POST_BUFFER_SEC:-10}"
ROUNDS="${ROUNDS:-3}"
TARGET_PATTERN="${TARGET_PATTERN:-GTA5_Enhanced}"
SCENE_TAG="${SCENE_TAG:-director_fixed}"
FPS_LIMIT_TAG="${FPS_LIMIT_TAG:-none}"

TARGET_PID="${1:-}"
ENG_PID=""
TMP_LOG=""

usage() {
  cat <<EOF
Usage: $0 [PID]

Guides an alternating A-B-A-B-A-B overhead capture (n=${ROUNDS} per arm):
  Group A: MangoHud only (engine=off)
  Group B: MangoHud + telemetry_engine (engine=on)

Environment overrides:
  ENGINE_BIN        Path to telemetry_engine (default: ./build/telemetry_engine)
  SESSIONS_DIR      Output sessions root (default: sessions_overhead/v2)
  MANGOHUD_DIR / TELEMETRY_MANGOHUD_DIR
                    MangoHud CSV directory (default: ~/.local/share/mangohud-logs)
  LOG_DURATION      MangoHud log_duration in seconds (default: 120)
  PRE_BUFFER_SEC    Engine start cushion before hotkey (default: 5)
  POST_BUFFER_SEC   Engine stop cushion after log_duration (default: 10)
  ROUNDS            Number of A/B pairs (default: 3)
  TARGET_PATTERN    Process name filter when PID is omitted (default: GTA5_Enhanced)
  SCENE_TAG         Tag value for scene=... (default: director_fixed)
  FPS_LIMIT_TAG     Tag value for fps_limit=... (default: none)
EOF
}

if [[ "${TARGET_PID}" == "-h" || "${TARGET_PID}" == "--help" ]]; then
  usage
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
echo "Checklist before starting Round 1:"
echo "  1. Game is running in fixed scene (${SCENE_TAG}), fps_limit=${FPS_LIMIT_TAG}, warmed up ~2 min."
echo "  2. MangoHud has: autostart_log=0, toggle_logging=Shift_L+F2, log_duration=${LOG_DURATION}, log_interval=0."
echo "     (Make sure Steam launch options do NOT override autostart_log=1.)"
echo "  3. Output folder: ${SESSIONS_DIR}"
echo ""
read -r -p "Press ENTER to begin Round A1... " _ </dev/tty

declare -a A_CSVS=()
declare -a B_SESSIONS=()
ENGINE_TOTAL_SEC=$((PRE_BUFFER_SEC + LOG_DURATION + POST_BUFFER_SEC))
TMP_LOG="$(mktemp /tmp/telemetry_overhead_XXXXXX.log)"

for ((round = 1; round <= ROUNDS; round++)); do
  echo ""
  echo "============================================================"
  echo " ROUND A${round}/${ROUNDS} — Control (WITHOUT telemetry_engine)"
  echo "============================================================"
  read -r -p "Press ENTER here FIRST, then switch to GTA V, press Shift_L+F2, and STAY in the game for ${LOG_DURATION}s... " _ </dev/tty
  before_csv="$(latest_mangohud_csv "${MANGOHUD_DIR}")"
  echo ">>> Switch to GTA V, press Shift_L+F2, and STAY in the game until the bell / ~${LOG_DURATION}s! <<<"
  a_csv="$(wait_for_new_csv "${before_csv}" "A${round}")"
  A_CSVS+=("${a_csv}")
  echo "Recorded A${round} CSV: ${a_csv}"
  printf '\a'

  echo ""
  echo "============================================================"
  echo " ROUND B${round}/${ROUNDS} — Treatment (WITH telemetry_engine)"
  echo "============================================================"
  if ! kill -0 "${TARGET_PID}" 2>/dev/null; then
    echo "[Error] Target PID ${TARGET_PID} is no longer running." >&2
    exit 1
  fi

  read -r -p "Press ENTER here FIRST to start telemetry_engine, then switch to GTA V and wait ~${PRE_BUFFER_SEC}s before pressing Shift_L+F2... " _ </dev/tty
  before_csv="$(latest_mangohud_csv "${MANGOHUD_DIR}")"

  : > "${TMP_LOG}"
  timeout --preserve-status -s INT "${ENGINE_TOTAL_SEC}" \
    "${ENGINE_BIN}" --sessions-dir "${SESSIONS_DIR}" "${TARGET_PID}" > "${TMP_LOG}" 2>&1 &
  ENG_PID=$!

  echo ">>> telemetry_engine started! Switch to GTA V NOW; wait ~${PRE_BUFFER_SEC}s, press Shift_L+F2, and STAY in the game! <<<"
  sleep "${PRE_BUFFER_SEC}"
  if ! kill -0 "${ENG_PID}" 2>/dev/null; then
    echo "[Error] telemetry_engine exited prematurely:" >&2
    cat "${TMP_LOG}" >&2
    exit 1
  fi

  printf '\a'
  echo ""
  echo ">>> PRESS Shift_L+F2 IN GTA V NOW! (Stay in the game for ${LOG_DURATION}s) <<<"
  echo ""

  wait "${ENG_PID}" || true
  ENG_PID=""

  echo "Engine summary for B${round}:"
  grep '^\[Main\]' "${TMP_LOG}" || cat "${TMP_LOG}"

  b_session="$(ls -td "${SESSIONS_DIR}"/session_20* 2>/dev/null | head -n1 || true)"
  if [[ -z "${b_session}" ]]; then
    echo "[Error] Could not find newly created session folder in '${SESSIONS_DIR}'." >&2
    exit 1
  fi
  B_SESSIONS+=("${b_session}")

  b_csv="$(wait_for_new_csv "${before_csv}" "B${round}")"
  echo "Matched MangoHud CSV for B${round}: ${b_csv}"

  python3 -m tools.tag_session "${b_session}" \
    engine=on "fps_limit=${FPS_LIMIT_TAG}" "scene=${SCENE_TAG}"

  if ! python3 -m tools.import_mangohud "${b_session}" --auto \
      --logs-dir "${MANGOHUD_DIR}" --sessions-dir "${SESSIONS_DIR}"; then
    echo "[Warning] --auto import failed; falling back to detected CSV '${b_csv}'."
    python3 -m tools.import_mangohud "${b_session}" "${b_csv}" --sessions-dir "${SESSIONS_DIR}"
  fi

  python3 -m tools.analyze_session "${b_session}" --html
  printf '\a'
done

echo ""
echo "============================================================"
echo " Packaging Group A control sessions and running comparison"
echo "============================================================"
REF_B="${B_SESSIONS[0]}"
for ((idx = 0; idx < ROUNDS; idx++)); do
  ctrl_name="session_A$((idx + 1))"
  python3 -m tools.package_control "${REF_B}" "${A_CSVS[$idx]}" \
    --sessions-dir "${SESSIONS_DIR}" --name "${ctrl_name}"
  python3 -m tools.analyze_session "${SESSIONS_DIR}/${ctrl_name}" --html
done

echo ""
python3 -m tools.compare_sessions --list --include-short --sessions-dir "${SESSIONS_DIR}"

GAME_ID="$(python3 -c '
import sys
from tools.session_io import game_id, load_session
s = load_session(sys.argv[1])
print(game_id(s).game_id)
' "${REF_B}")"

echo ""
python3 -m tools.compare_sessions --game "${GAME_ID}" --configs 0 1 --include-short --sessions-dir "${SESSIONS_DIR}"
echo ""
echo "Done! Comparison outputs are inside '${SESSIONS_DIR}/_comparisons/'."
