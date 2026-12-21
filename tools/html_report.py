"""Generate a self-contained, offline interactive HTML session report."""

from __future__ import annotations

import argparse
import html
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from tools.diagnostics import (
    NVML_THROTTLE_HW_THERMAL,
    NVML_THROTTLE_SW_POWER_CAP,
    NVML_THROTTLE_SW_THERMAL,
    _percentile,
    _sanitize_session_frames,
    analyze_session,
)
from tools.import_mangohud import (
    DEFAULT_MANGOHUD_DIR_ENV,
    discover_mangohud_csv,
    import_mangohud_frames,
)
from tools.session_io import (
    FrameSeries,
    Session,
    config_fingerprint,
    game_id,
    load_session,
    session_time_window,
)

DEFAULT_MAX_SAMPLE_POINTS = 2400
DEFAULT_SAMPLE_BUCKETS = 1200
DEFAULT_FRAME_BINS = 600

_NVML_THROTTLE_LEGEND: list[dict[str, Any]] = [
    {"bit": 0x01, "hex": "0x01", "name": "GpuIdle", "category": "idle"},
    {"bit": 0x02, "hex": "0x02", "name": "AppClockSetting", "category": "clock"},
    {"bit": NVML_THROTTLE_SW_POWER_CAP, "hex": "0x04", "name": "SwPowerCap", "category": "power"},
    {"bit": 0x08, "hex": "0x08", "name": "HwSlowdown", "category": "hw"},
    {"bit": NVML_THROTTLE_SW_THERMAL, "hex": "0x20", "name": "SwThermalSlowdown", "category": "thermal"},
    {"bit": NVML_THROTTLE_HW_THERMAL, "hex": "0x40", "name": "HwThermalSlowdown", "category": "thermal"},
    {"bit": 0x80, "hex": "0x80", "name": "HwPowerBrakeSlowdown", "category": "power"},
    {"bit": 0x400, "hex": "0x400", "name": "DisplayClockSetting", "category": "clock"},
]

_METRIC_CATALOG: dict[str, dict[str, str]] = {
    "cpu_usage_percent": {"label": "CPU Usage", "unit": "%", "source": "/proc/stat"},
    "cpu_max_core_percent": {"label": "CPU Max Core", "unit": "%", "source": "/proc/stat (per-core)"},
    "cpu_temp_celsius": {"label": "CPU Temp", "unit": "°C", "source": "hwmon (coretemp/k10temp)"},
    "ram_used_mb": {"label": "System RAM", "unit": "MB", "source": "/proc/meminfo"},
    "ram_used_percent": {"label": "System RAM %", "unit": "%", "source": "/proc/meminfo"},
    "swap_used_mb": {"label": "Swap Used", "unit": "MB", "source": "/proc/meminfo"},
    "swap_used_percent": {"label": "Swap Used %", "unit": "%", "source": "/proc/meminfo"},
    "process_threads": {"label": "Process Threads", "unit": "threads", "source": "/proc/<pid>/status"},
    "process_rss_mb": {"label": "Process RSS", "unit": "MB", "source": "/proc/<pid>/status"},
    "gpu_usage_percent": {"label": "GPU Usage", "unit": "%", "source": "NVML / DRM sysfs"},
    "gpu_temp_celsius": {"label": "GPU Temp", "unit": "°C", "source": "NVML / DRM sysfs"},
    "vram_used_mb": {"label": "VRAM Used", "unit": "MB", "source": "NVML / DRM sysfs"},
    "vram_used_percent": {"label": "VRAM Used %", "unit": "%", "source": "NVML / DRM sysfs"},
    "gpu_power_watts": {"label": "GPU Power", "unit": "W", "source": "NVML / DRM sysfs"},
    "gpu_clock_mhz": {"label": "GPU Clock", "unit": "MHz", "source": "NVML / DRM sysfs"},
    "gpu_throttle_reasons": {"label": "GPU Throttle Reasons", "unit": "bitmask", "source": "NVML"},
    "fps": {"label": "FPS (time-weighted)", "unit": "FPS", "source": "frames.csv (MangoHud)"},
    "ft_p50": {"label": "Frametime p50", "unit": "ms", "source": "frames.csv (MangoHud)"},
    "ft_max": {"label": "Frametime max", "unit": "ms", "source": "frames.csv (MangoHud)"},
}

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root {
  --bg: #0f131a;
  --surface: #171d27;
  --surface-alt: #1e2633;
  --border: #2b3547;
  --text: #e6edf7;
  --muted: #93a1b8;
  --accent: #4fa3ff;
  --accent-soft: rgba(79, 163, 255, 0.14);
  --ok: #3fcf8e;
  --warn: #f5b942;
  --danger: #f26b6b;
  --purple: #b185ff;
  --cyan: #3fd2d2;
  --orange: #ff9a52;
  --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  --sans: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: var(--sans);
  font-size: 14px;
  line-height: 1.45;
}
.container {
  max-width: 1380px;
  margin: 0 auto;
  padding: 20px 20px 48px;
}
.header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  margin-bottom: 16px;
}
.header h1 {
  margin: 0 0 4px;
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.01em;
}
.subtitle {
  color: var(--muted);
  font-size: 13px;
  font-family: var(--mono);
}
.badges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.badge {
  display: inline-flex;
  align-items: center;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 12px;
  font-family: var(--mono);
  background: var(--surface-alt);
  border: 1px solid var(--border);
  color: var(--text);
}
.badge.ok { border-color: rgba(63, 207, 142, 0.45); color: var(--ok); }
.badge.warn { border-color: rgba(245, 185, 66, 0.45); color: var(--warn); }
.badge.danger { border-color: rgba(242, 107, 107, 0.45); color: var(--danger); }
.badge.muted { color: var(--muted); }
.grid {
  display: grid;
  gap: 12px;
  margin-bottom: 16px;
}
.grid-3 { grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); }
.grid-kpis { grid-template-columns: repeat(auto-fit, minmax(185px, 1fr)); }
.grid-2 { grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); }
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 14px 16px;
}
.card h2, .card h3 {
  margin: 0 0 10px;
  font-size: 14px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}
.kv-list {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 5px 12px;
  font-size: 13px;
}
.kv-key { color: var(--muted); }
.kv-val {
  font-family: var(--mono);
  word-break: break-word;
}
.kpi-label {
  font-size: 12px;
  color: var(--muted);
  margin-bottom: 4px;
}
.kpi-main {
  font-size: 20px;
  font-weight: 700;
  font-family: var(--mono);
}
.kpi-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--muted);
  font-family: var(--mono);
}
.controls-bar {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px 16px;
  margin-bottom: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.controls-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.toggle-group {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.toggle-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 6px;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  font-size: 12px;
  cursor: pointer;
  user-select: none;
}
.toggle-pill input { margin: 0; accent-color: var(--accent); }
.toggle-pill.disabled {
  opacity: 0.48;
  cursor: not-allowed;
}
.zoom-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  font-size: 12px;
  font-family: var(--mono);
}
.zoom-controls input[type="range"] {
  width: 140px;
  accent-color: var(--accent);
}
button.btn {
  background: var(--surface-alt);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 5px 10px;
  font-size: 12px;
  font-family: var(--sans);
  cursor: pointer;
}
button.btn:hover:not(:disabled) {
  border-color: var(--accent);
  background: var(--accent-soft);
}
button.btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.inspector {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px 12px;
  margin-bottom: 12px;
  font-family: var(--mono);
  font-size: 12px;
  display: flex;
  flex-wrap: wrap;
  gap: 8px 16px;
  align-items: center;
  min-height: 36px;
}
.inspector-time { color: var(--accent); font-weight: 700; }
.inspector-item { color: var(--text); }
.inspector-muted { color: var(--muted); }
.charts-stack {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-bottom: 18px;
}
.chart-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 10px 12px 8px;
}
.chart-head {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: baseline;
  gap: 8px;
  margin-bottom: 6px;
}
.chart-title {
  font-size: 13px;
  font-weight: 600;
}
.chart-title-wrap {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.chart-source {
  font-size: 11px;
  font-family: var(--mono);
  color: var(--muted);
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 1px 7px;
}
.chart-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.chart-legend {
  font-size: 12px;
  font-family: var(--mono);
  color: var(--muted);
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
button.series-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  background: var(--surface-alt);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 2px 8px;
  font-size: 11px;
  font-family: var(--mono);
  cursor: pointer;
}
button.series-toggle:hover:not(:disabled) {
  border-color: var(--accent);
}
button.series-toggle.off {
  opacity: 0.42;
  text-decoration: line-through;
}
button.series-toggle:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
button.btn-mini {
  background: var(--surface-alt);
  color: var(--muted);
  border: 1px solid var(--border);
  border-radius: 5px;
  padding: 2px 7px;
  font-size: 11px;
  font-family: var(--mono);
  cursor: pointer;
}
button.btn-mini:hover {
  border-color: var(--accent);
  color: var(--text);
}
.nvml-summary {
  font-size: 11px;
  font-family: var(--mono);
  color: var(--muted);
  margin-top: 6px;
  padding-top: 6px;
  border-top: 1px solid var(--border);
  display: flex;
  flex-wrap: wrap;
  gap: 6px 12px;
  align-items: center;
}
.legend-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  margin-right: 2px;
}
canvas.timeline-canvas {
  display: block;
  width: 100%;
  height: 150px;
  cursor: crosshair;
}
canvas.timeline-canvas.compact {
  height: 136px;
}
.table-wrap { overflow-x: auto; }
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
  font-family: var(--mono);
}
th, td {
  padding: 7px 8px;
  border-bottom: 1px solid var(--border);
  text-align: left;
  vertical-align: top;
}
th {
  color: var(--muted);
  font-weight: 600;
  font-family: var(--sans);
  text-transform: uppercase;
  font-size: 11px;
  letter-spacing: 0.04em;
}
td.num, th.num { text-align: right; }
.finding-item {
  border: 1px solid var(--border);
  background: var(--surface-alt);
  border-radius: 8px;
  padding: 10px 12px;
  margin-bottom: 10px;
  cursor: pointer;
}
.finding-item:hover, .finding-item.active {
  border-color: var(--accent);
}
.finding-item.active {
  box-shadow: 0 0 0 1px var(--accent) inset;
}
.finding-top {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
.finding-title { font-weight: 600; font-size: 14px; }
.finding-details {
  font-size: 12px;
  font-family: var(--mono);
  color: var(--muted);
  margin-bottom: 6px;
}
.caveats-list {
  margin: 0;
  padding-left: 18px;
  color: var(--muted);
  font-size: 12px;
}
.clickable-row { cursor: pointer; }
.clickable-row:hover { background: var(--accent-soft); }
.section-note { color: var(--muted); font-size: 12px; margin: 6px 0 0; }
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <div>
      <h1 id="report-title">Telemetry Session Report</h1>
      <div class="subtitle" id="report-subtitle"></div>
    </div>
    <div class="badges" id="header-badges"></div>
  </div>

  <div class="grid grid-kpis" id="kpi-strip"></div>

  <div class="grid grid-3" id="context-cards"></div>

  <div class="controls-bar">
    <div class="controls-row">
      <div class="toggle-group" id="panel-toggles"></div>
      <div class="zoom-controls">
        <label>Start <input id="zoom-start-slider" type="range" min="0" max="1000" value="0"></label>
        <label>End <input id="zoom-end-slider" type="range" min="0" max="1000" value="1000"></label>
        <span id="zoom-range-label"></span>
        <button class="btn" id="btn-reset-zoom" type="button">Full Session</button>
        <button class="btn" id="btn-focus-r5" type="button">Last 10s (R5)</button>
        <button class="btn" id="btn-export-all-png" type="button">Export All PNG</button>
      </div>
    </div>
    <div class="section-note" id="timeline-note"></div>
  </div>

  <div class="inspector" id="hover-inspector">
    <span class="inspector-muted">Hover over any chart for synchronized readout. Drag on a chart to zoom; double-click to reset.</span>
  </div>

  <div class="charts-stack" id="charts-stack"></div>

  <div class="grid grid-2">
    <div class="card">
      <h2>Diagnostic Rule Status</h2>
      <div class="table-wrap" id="rule-status-container"></div>
    </div>
    <div class="card">
      <h2>Pre-Exit Context (R5) &amp; Events</h2>
      <div id="r5-container"></div>
      <h3 style="margin-top: 14px;">Session Events</h3>
      <div class="table-wrap" id="events-container"></div>
    </div>
  </div>

  <div class="grid grid-2" style="margin-top: 12px;">
    <div class="card">
      <h2>Findings (Click to focus window on timeline)</h2>
      <div id="findings-container"></div>
    </div>
    <div class="card">
      <h2>Overview Quantiles &amp; Tags</h2>
      <div class="table-wrap" id="overview-table-container"></div>
      <h3 style="margin-top: 14px;">Session Tags</h3>
      <div id="tags-container"></div>
    </div>
  </div>
</div>

<script id="telemetry-data" type="application/json">__DATA_JSON__</script>
<script>
(function() {
  "use strict";

  var dataEl = document.getElementById("telemetry-data");
  var DATA = JSON.parse(dataEl.textContent || "{}");
  var SAMPLES = DATA.samples || { t_s: [], metrics: {}, throttle_reasons: [] };
  var FRAMES = DATA.frames_series || null;
  var OVERVIEW = DATA.overview || { duration_ms: 0, sample_count: 0, is_short: true, metrics: {}, frames: null };
  var FINDINGS = Array.isArray(DATA.findings) ? DATA.findings : [];
  var RULE_STATUS = Array.isArray(DATA.rule_status) ? DATA.rule_status : [];
  var EVENTS = Array.isArray(DATA.events) ? DATA.events : [];
  var PRE_EXIT = DATA.pre_exit_summary || null;

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function clearEl(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function fmt(value, decimals) {
    if (value === null || value === undefined || typeof value !== "number" || !Number.isFinite(value)) {
      return "N/D";
    }
    return value.toFixed(decimals === undefined ? 1 : decimals);
  }

  function fmtOptionalInt(value) {
    if (value === null || value === undefined || typeof value !== "number" || !Number.isFinite(value)) {
      return "N/D";
    }
    return String(Math.round(value));
  }

  function hasData(arr) {
    if (!Array.isArray(arr) || arr.length === 0) {
      return false;
    }
    for (var i = 0; i < arr.length; i++) {
      if (arr[i] !== null && arr[i] !== undefined && Number.isFinite(arr[i])) {
        return true;
      }
    }
    return false;
  }

  function appendKvRow(list, key, val) {
    list.appendChild(el("div", "kv-key", key));
    list.appendChild(el("div", "kv-val", val === null || val === undefined || val === "" ? "N/D" : String(val)));
  }

  function renderHeader() {
    var titleEl = document.getElementById("report-title");
    var identity = DATA.identity || {};
    var displayName = identity.display_name || identity.game_id || DATA.session || "Session";
    titleEl.textContent = displayName + " — " + (DATA.session || "");

    var subtitle = document.getElementById("report-subtitle");
    var durationS = (OVERVIEW.duration_ms || 0) / 1000.0;
    subtitle.textContent =
      "game_id=" + (identity.game_id || "unknown") +
      " | duration=" + durationS.toFixed(1) + "s" +
      " | samples=" + (OVERVIEW.sample_count || 0) +
      " | engine=" + (DATA.engine_version || "N/D") +
      " | rules=" + (DATA.rules_version || "N/D");

    var badges = document.getElementById("header-badges");
    clearEl(badges);
    var tp = (DATA.metadata && DATA.metadata.target_process) || {};
    if (tp.launch_mode) {
      badges.appendChild(el("span", "badge", "mode: " + tp.launch_mode));
    }
    if (DATA.metadata && DATA.metadata.stop_reason) {
      var stopCls = DATA.metadata.stop_reason === "sigint" || DATA.metadata.stop_reason === "sigterm" ? "warn" : "ok";
      badges.appendChild(el("span", "badge " + stopCls, "stop: " + DATA.metadata.stop_reason));
    }
    if (tp.exit_code !== null && tp.exit_code !== undefined) {
      badges.appendChild(el("span", tp.exit_code === 0 ? "badge ok" : "badge danger", "exit_code: " + tp.exit_code));
    }
    if (tp.exit_signal !== null && tp.exit_signal !== undefined) {
      badges.appendChild(el("span", "badge danger", "exit_signal: " + tp.exit_signal));
    }
    if (OVERVIEW.is_short) {
      badges.appendChild(el("span", "badge warn", "short session (< 5m)"));
    }
    if (SAMPLES.downsampled) {
      badges.appendChild(el("span", "badge muted", "samples bucketed: " + SAMPLES.point_count + "/" + SAMPLES.raw_count));
    }
    var frSum = OVERVIEW.frames;
    if (frSum && frSum.dropped_anomalous_frames > 0) {
      badges.appendChild(el("span", "badge warn", "sanitized outliers: " + frSum.dropped_anomalous_frames));
    }
    if (frSum && frSum.fast_frame_warning) {
      badges.appendChild(el("span", "badge warn", "fast frames <5ms: " + fmt(frSum.fast_frame_share_pct, 1) + "%"));
    }
  }

  function renderKpis() {
    var container = document.getElementById("kpi-strip");
    clearEl(container);
    var m = OVERVIEW.metrics || {};
    var fr = OVERVIEW.frames || null;

    function addKpi(label, mainVal, subVal) {
      var card = el("div", "card");
      card.appendChild(el("div", "kpi-label", label));
      card.appendChild(el("div", "kpi-main", mainVal));
      card.appendChild(el("div", "kpi-sub", subVal));
      container.appendChild(card);
    }

    if (fr) {
      addKpi(
        "Frame Rate (avg / 1% low)",
        fmt(fr.fps_avg, 1) + " FPS",
        "1% low: " + fmt(fr.fps_1_low, 1) + " | 0.1% low: " + fmt(fr.fps_0_1_low, 1)
      );
      var droppedText = fr.dropped_anomalous_frames > 0 ? " | dropped: " + fr.dropped_anomalous_frames : "";
      addKpi(
        "Frametime (p50 / max)",
        fmt(fr.frametime_p50, 2) + " ms",
        "p95: " + fmt(fr.frametime_p95, 2) + " ms | stutters: " + fr.stutter_count + droppedText
      );
    } else {
      addKpi("Frame Rate (frames.csv)", "N/D", "No in-window frame time data");
    }

    var cpu = m.cpu_usage_percent;
    var cpuMaxCore = m.cpu_max_core_percent;
    var cpuTemp = m.cpu_temp_celsius;
    addKpi(
      "CPU Usage & Temp",
      cpu ? fmt(cpu.p50, 1) + "% p50" : "N/D",
      (cpuMaxCore ? "max core p95 " + fmt(cpuMaxCore.p95 !== null ? cpuMaxCore.p95 : cpuMaxCore.max, 1) + "%" : "max " + (cpu ? fmt(cpu.max, 1) + "%" : "N/D")) +
        " | temp max " + (cpuTemp ? fmt(cpuTemp.max, 1) + " C" : "N/D")
    );

    var gpu = m.gpu_usage_percent;
    var gpuTemp = m.gpu_temp_celsius;
    var gpuClock = m.gpu_clock_mhz;
    addKpi(
      "GPU Usage, Temp & Clock",
      gpu ? fmt(gpu.p50, 1) + "% p50" : "N/D",
      "temp max " + (gpuTemp ? fmt(gpuTemp.max, 1) + " C" : "N/D") +
        " | clk p50 " + (gpuClock ? fmtOptionalInt(gpuClock.p50) + " MHz" : "N/D")
    );

    var vram = m.vram_used_mb;
    var vramPct = m.vram_used_percent;
    var ram = m.ram_used_mb;
    addKpi(
      "VRAM & System RAM (max)",
      vram ? fmtOptionalInt(vram.max) + " MB" : "N/D",
      "VRAM% max " + (vramPct ? fmt(vramPct.max, 1) + "%" : "N/D") +
        " | RAM max " + (ram ? fmtOptionalInt(ram.max) + " MB" : "N/D")
    );
  }

  function renderContextCards() {
    var container = document.getElementById("context-cards");
    clearEl(container);
    var meta = DATA.metadata || {};
    var sys = meta.system || {};
    var gpu = meta.gpu || {};
    var tp = meta.target_process || {};
    var fp = DATA.fingerprint || {};

    var cardSys = el("div", "card");
    cardSys.appendChild(el("h2", "", "System & Hardware"));
    var kvSys = el("div", "kv-list");
    appendKvRow(kvSys, "CPU", sys.cpu_model);
    appendKvRow(kvSys, "RAM Total", sys.ram_total_mb ? sys.ram_total_mb + " MB" : null);
    appendKvRow(kvSys, "Swap Total", sys.swap_total_mb !== undefined && sys.swap_total_mb !== null ? sys.swap_total_mb + " MB" : null);
    if (sys.display && sys.display.connector) {
      var dispStr = sys.display.connector;
      if (sys.display.resolution) dispStr += " · " + sys.display.resolution;
      if (sys.display.max_refresh_hz !== undefined && sys.display.max_refresh_hz !== null) {
        dispStr += " @ " + fmt(sys.display.max_refresh_hz, 2) + " Hz max";
      }
      appendKvRow(kvSys, "Display", dispStr);
    }
    appendKvRow(kvSys, "Kernel", sys.kernel || fp.kernel);
    appendKvRow(kvSys, "Distro", sys.distro || fp.distro);
    cardSys.appendChild(kvSys);
    container.appendChild(cardSys);

    var cardGpu = el("div", "card");
    cardGpu.appendChild(el("h2", "", "GPU"));
    var kvGpu = el("div", "kv-list");
    appendKvRow(kvGpu, "Vendor", gpu.vendor);
    appendKvRow(kvGpu, "Model", gpu.name);
    appendKvRow(kvGpu, "Driver", gpu.driver_version || fp.gpu_driver);
    appendKvRow(kvGpu, "VRAM Total", gpu.vram_total_mb ? gpu.vram_total_mb + " MB" : null);
    cardGpu.appendChild(kvGpu);
    container.appendChild(cardGpu);

    var cardProc = el("div", "card");
    cardProc.appendChild(el("h2", "", "Target Process & Session"));
    var kvProc = el("div", "kv-list");
    appendKvRow(kvProc, "Process", tp.name);
    appendKvRow(kvProc, "PID / Exited", tp.pid !== undefined && tp.pid !== null ? tp.pid + " (exited=" + Boolean(tp.exited) + ")" : null);
    appendKvRow(kvProc, "Steam App ID", tp.steam_app_id);
    appendKvRow(kvProc, "Compat Tool", tp.compat_tool || fp.compat_tool);
    appendKvRow(kvProc, "Sample Interval", meta.sample_interval_ms ? meta.sample_interval_ms + " ms" : null);
    if (meta.write_timing) {
      var wt = meta.write_timing;
      appendKvRow(
        kvProc,
        "Write+Flush",
        wt.write_count + " writes | avg " + fmt(wt.avg_duration_us, 1) + " us | max " + fmt(wt.max_duration_us, 1) + " us"
      );
    }
    if (meta.engine_self_overhead) {
      var so = meta.engine_self_overhead;
      appendKvRow(
        kvProc,
        "Engine Self-Overhead",
        "CPU " + fmt(so.cpu_percent_of_wall, 2) + "% (" + fmt(so.total_cpu_ms, 1) + " ms) | RSS " +
          fmt(so.rss_mb, 1) + " MB | peak " + fmt(so.peak_rss_mb, 1) + " MB"
      );
    }
    cardProc.appendChild(kvProc);
    container.appendChild(cardProc);
  }

  var PANELS = [
    {
      id: "fps",
      title: "FPS (Time-Weighted Bins)",
      sourceLabel: "frames.csv (MangoHud)",
      source: "frames",
      defaultOn: true,
      height: 150,
      yMinZero: true,
      leftUnit: "FPS",
      series: [
        { key: "fps", label: "FPS avg", unit: " FPS", decimals: 1, color: "#3fcf8e" }
      ]
    },
    {
      id: "frametime",
      title: "Frametime & Stutters",
      sourceLabel: "frames.csv (MangoHud)",
      source: "frames",
      defaultOn: true,
      height: 150,
      yMinZero: true,
      leftUnit: "ms",
      series: [
        { key: "ft_p50", label: "FT p50", unit: " ms", decimals: 2, color: "#4fa3ff" },
        { key: "ft_max", label: "FT bin max", unit: " ms", decimals: 2, color: "#f5b942" }
      ]
    },
    {
      id: "cpu_usage",
      title: "CPU Usage (Aggregate & Max Core %)",
      sourceLabel: "/proc/stat",
      source: "samples",
      defaultOn: true,
      height: 140,
      fixedMin: 0,
      fixedMax: 100,
      leftUnit: "%",
      series: [
        { key: "cpu_usage_percent", label: "CPU %", unit: "%", decimals: 1, color: "#4fa3ff" },
        { key: "cpu_max_core_percent", label: "Max Core %", unit: "%", decimals: 1, color: "#3fd2d2" }
      ]
    },
    {
      id: "temps",
      title: "Temperatures (CPU & GPU °C)",
      sourceLabel: "hwmon + NVML",
      source: "samples",
      defaultOn: true,
      height: 150,
      yMinZero: false,
      leftUnit: "°C",
      series: [
        { key: "cpu_temp_celsius", label: "CPU Temp", unit: " °C", decimals: 1, color: "#f26b6b" },
        { key: "gpu_temp_celsius", label: "GPU Temp", unit: " °C", decimals: 1, color: "#ff9a52" }
      ]
    },
    {
      id: "gpu_usage",
      title: "GPU & VRAM Usage (%)",
      sourceLabel: "NVML",
      source: "samples",
      defaultOn: true,
      height: 140,
      fixedMin: 0,
      fixedMax: 100,
      leftUnit: "%",
      series: [
        { key: "gpu_usage_percent", label: "GPU %", unit: "%", decimals: 1, color: "#3fd2d2" },
        { key: "vram_used_percent", label: "VRAM %", unit: "%", decimals: 1, color: "#b185ff" }
      ]
    },
    {
      id: "gpu_clock_power",
      title: "GPU Clock (MHz) & Power (W)",
      sourceLabel: "NVML",
      source: "samples",
      defaultOn: true,
      height: 150,
      dualAxis: true,
      leftUnit: "MHz",
      rightUnit: "W",
      series: [
        { key: "gpu_clock_mhz", label: "Clock", unit: " MHz", decimals: 0, color: "#3fcf8e", axis: "left" },
        { key: "gpu_power_watts", label: "Power", unit: " W", decimals: 1, color: "#f5b942", axis: "right" }
      ]
    },
    {
      id: "throttle",
      title: "NVML Clock Throttle / Event Reasons (Bitmask)",
      sourceLabel: "NVML",
      source: "throttle",
      defaultOn: true,
      height: 136,
      series: [
        { key: "sw_thermal", label: "SwThermal (0x20)", mask: 0x20, color: "#f26b6b" },
        { key: "hw_thermal", label: "HwThermal (0x40)", mask: 0x40, color: "#ff4d6d" },
        { key: "power", label: "PowerCap (0x04/0x80)", mask: 0x84, color: "#f5b942" },
        { key: "hw_slowdown", label: "HwSlowdown (0x08)", mask: 0x08, color: "#ff9a52" },
        { key: "idle_clock", label: "Idle/Clock (0x01/0x02/0x400)", mask: 0x403, color: "#64748b" }
      ]
    },
    {
      id: "memory",
      title: "System RAM & Process RSS (MB)",
      sourceLabel: "/proc/meminfo + /proc/<pid>/status",
      source: "samples",
      defaultOn: false,
      height: 150,
      dualAxis: true,
      leftUnit: "MB",
      rightUnit: "MB",
      series: [
        { key: "ram_used_mb", label: "System RAM", unit: " MB", decimals: 0, color: "#3fcf8e", axis: "left" },
        { key: "swap_used_mb", label: "Swap Used", unit: " MB", decimals: 0, color: "#f5b942", axis: "left" },
        { key: "process_rss_mb", label: "Process RSS", unit: " MB", decimals: 1, color: "#b185ff", axis: "right" }
      ]
    },
    {
      id: "threads",
      title: "Process Threads",
      sourceLabel: "/proc/<pid>/status",
      source: "samples",
      defaultOn: false,
      height: 130,
      yMinZero: true,
      leftUnit: "thr",
      series: [
        { key: "process_threads", label: "Threads", unit: "", decimals: 0, color: "#ff9a52" }
      ]
    }
  ];

  function metricInfo(key) {
    var catalog = DATA.metric_catalog || {};
    return catalog[key] || { label: key, unit: "", source: "N/D" };
  }

  function seriesToggleKey(panelId, seriesKey) {
    return panelId + ":" + seriesKey;
  }

  function isSeriesEnabled(panelId, seriesKey) {
    var k = seriesToggleKey(panelId, seriesKey);
    return state.enabledSeries[k] !== false;
  }

  function panelGapThresholdS(panel) {
    if (panel.source === "frames") {
      var binMs = (FRAMES && FRAMES.bin_ms) ? FRAMES.bin_ms : 250;
      return Math.max(1.0, (binMs / 1000.0) * 1.5);
    }
    var stepS = SAMPLES.expected_step_s || 0.25;
    return Math.max(1.0, stepS * 2.5);
  }

  function panelHasData(panel) {
    if (panel.source === "frames") {
      return FRAMES !== null && Array.isArray(FRAMES.t_s) && FRAMES.t_s.length > 0;
    }
    if (panel.source === "throttle") {
      return hasData(SAMPLES.throttle_reasons);
    }
    var metrics = SAMPLES.metrics || {};
    for (var i = 0; i < panel.series.length; i++) {
      if (hasData(metrics[panel.series[i].key])) {
        return true;
      }
    }
    return false;
  }

  function computeGlobalTimeBounds() {
    var mins = [];
    var maxs = [];
    if (SAMPLES.t_s && SAMPLES.t_s.length > 0) {
      mins.push(SAMPLES.t_s[0]);
      maxs.push(SAMPLES.t_s[SAMPLES.t_s.length - 1]);
    }
    if (FRAMES && FRAMES.t_s && FRAMES.t_s.length > 0) {
      mins.push(FRAMES.t_s[0]);
      maxs.push(FRAMES.t_s[FRAMES.t_s.length - 1]);
    }
    for (var i = 0; i < EVENTS.length; i++) {
      mins.push(EVENTS[i].t_s);
      maxs.push(EVENTS[i].t_s);
    }
    if (mins.length === 0) {
      return { min: 0, max: 1 };
    }
    var minVal = Math.min.apply(null, mins);
    var maxVal = Math.max.apply(null, maxs);
    if (!(maxVal > minVal)) {
      maxVal = minVal + 1;
    }
    return { min: minVal, max: maxVal };
  }

  var globalBounds = computeGlobalTimeBounds();
  var state = {
    viewStart: globalBounds.min,
    viewEnd: globalBounds.max,
    hoverTime: null,
    selectedFindingIdx: null,
    enabledPanels: {},
    enabledSeries: {},
    canvases: {},
    dragState: null
  };

  for (var pIdx = 0; pIdx < PANELS.length; pIdx++) {
    var p = PANELS[pIdx];
    var available = panelHasData(p);
    p.available = available;
    state.enabledPanels[p.id] = available && p.defaultOn;
    for (var sIdx = 0; sIdx < p.series.length; sIdx++) {
      state.enabledSeries[seriesToggleKey(p.id, p.series[sIdx].key)] = true;
    }
  }

  function setZoomRange(startS, endS) {
    var span = globalBounds.max - globalBounds.min;
    var minSpan = Math.min(span, 0.5);
    var s = Math.max(globalBounds.min, startS);
    var e = Math.min(globalBounds.max, endS);
    if (e - s < minSpan) {
      var mid = (s + e) / 2.0;
      s = Math.max(globalBounds.min, mid - minSpan / 2.0);
      e = Math.min(globalBounds.max, s + minSpan);
      s = Math.max(globalBounds.min, e - minSpan);
    }
    state.viewStart = s;
    state.viewEnd = e;
    syncZoomSliders();
    renderAllCharts();
  }

  function syncZoomSliders() {
    var startSlider = document.getElementById("zoom-start-slider");
    var endSlider = document.getElementById("zoom-end-slider");
    var label = document.getElementById("zoom-range-label");
    var span = globalBounds.max - globalBounds.min;
    var startNorm = span > 0 ? Math.round(((state.viewStart - globalBounds.min) / span) * 1000) : 0;
    var endNorm = span > 0 ? Math.round(((state.viewEnd - globalBounds.min) / span) * 1000) : 1000;
    startSlider.value = String(startNorm);
    endSlider.value = String(endNorm);
    label.textContent = state.viewStart.toFixed(1) + "s - " + state.viewEnd.toFixed(1) + "s";
  }

  function renderControls() {
    var togglesEl = document.getElementById("panel-toggles");
    clearEl(togglesEl);
    for (var i = 0; i < PANELS.length; i++) {
      (function(panel) {
        var pill = el("label", "toggle-pill" + (panel.available ? "" : " disabled"));
        var checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.checked = Boolean(state.enabledPanels[panel.id]);
        checkbox.disabled = !panel.available;
        checkbox.addEventListener("change", function() {
          state.enabledPanels[panel.id] = checkbox.checked;
          rebuildChartDom();
          renderAllCharts();
        });
        pill.appendChild(checkbox);
        pill.appendChild(document.createTextNode(panel.available ? panel.title : panel.title + " (N/D)"));
        togglesEl.appendChild(pill);
      })(PANELS[i]);
    }

    var startSlider = document.getElementById("zoom-start-slider");
    var endSlider = document.getElementById("zoom-end-slider");
    startSlider.addEventListener("input", function() {
      var span = globalBounds.max - globalBounds.min;
      var nextStart = globalBounds.min + (Number(startSlider.value) / 1000.0) * span;
      if (nextStart >= state.viewEnd - 0.5) {
        nextStart = Math.max(globalBounds.min, state.viewEnd - 0.5);
      }
      setZoomRange(nextStart, state.viewEnd);
    });
    endSlider.addEventListener("input", function() {
      var span = globalBounds.max - globalBounds.min;
      var nextEnd = globalBounds.min + (Number(endSlider.value) / 1000.0) * span;
      if (nextEnd <= state.viewStart + 0.5) {
        nextEnd = Math.min(globalBounds.max, state.viewStart + 0.5);
      }
      setZoomRange(state.viewStart, nextEnd);
    });

    document.getElementById("btn-reset-zoom").addEventListener("click", function() {
      state.selectedFindingIdx = null;
      renderFindings();
      setZoomRange(globalBounds.min, globalBounds.max);
    });

    var r5Btn = document.getElementById("btn-focus-r5");
    if (PRE_EXIT && PRE_EXIT.rel_start_s !== undefined && PRE_EXIT.rel_end_s !== undefined) {
      r5Btn.disabled = false;
      r5Btn.addEventListener("click", function() {
        setZoomRange(PRE_EXIT.rel_start_s - 1.0, PRE_EXIT.rel_end_s + 0.5);
      });
    } else {
      r5Btn.disabled = true;
    }

    document.getElementById("btn-export-all-png").addEventListener("click", exportAllChartsPng);

    var noteEl = document.getElementById("timeline-note");
    var notes = [];
    if (FRAMES) {
      notes.push(
        "Frames: " + FRAMES.raw_frame_count + " valid frames grouped into " + FRAMES.bin_count +
        " bins (" + FRAMES.bin_ms + " ms); stutters >= " + FRAMES.stutter_threshold_ms.toFixed(2) + " ms."
      );
    } else {
      notes.push("Frames: N/D (no frames.csv data inside session window).");
    }
    if (SAMPLES.downsampled) {
      notes.push("Samples bucketed from " + SAMPLES.raw_count + " to " + SAMPLES.point_count + " points.");
    }
    notes.push("Hatched bands indicate N/D or timestamp gaps (lines are never bridged across missing data).");
    noteEl.textContent = notes.join(" ");
    syncZoomSliders();
  }

  function nearestIndex(times, target) {
    if (!Array.isArray(times) || times.length === 0) {
      return -1;
    }
    var lo = 0;
    var hi = times.length - 1;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (times[mid] < target) {
        lo = mid + 1;
      } else {
        hi = mid;
      }
    }
    if (lo > 0 && Math.abs(times[lo - 1] - target) < Math.abs(times[lo] - target)) {
      return lo - 1;
    }
    return lo;
  }

  function decodeThrottleBits(mask) {
    if (mask === null || mask === undefined || mask === 0) {
      return "None (0x00)";
    }
    var legend = DATA.nvml_bits || [];
    var names = [];
    var known = 0;
    for (var i = 0; i < legend.length; i++) {
      if ((mask & legend[i].bit) !== 0) {
        names.push(legend[i].name + "(" + legend[i].hex + ")");
        known |= legend[i].bit;
      }
    }
    var unknown = mask & ~known;
    if (unknown !== 0) {
      names.push("0x" + unknown.toString(16));
    }
    return names.join(", ");
  }

  function updateInspector() {
    var box = document.getElementById("hover-inspector");
    clearEl(box);
    if (state.hoverTime === null) {
      box.appendChild(
        el("span", "inspector-muted", "Hover over any chart for synchronized readout. Drag on a chart to zoom; double-click to reset.")
      );
      return;
    }

    var t = state.hoverTime;
    box.appendChild(el("span", "inspector-time", "t = +" + t.toFixed(2) + " s"));

    var sIdx = nearestIndex(SAMPLES.t_s, t);
    var metrics = SAMPLES.metrics || {};
    var viewSpan = Math.max(1.0, state.viewEnd - state.viewStart);
    var tol = Math.max(1.0, viewSpan * 0.03);

    if (sIdx >= 0 && Math.abs(SAMPLES.t_s[sIdx] - t) <= tol) {
      var specs = [
        ["CPU", "cpu_usage_percent", "%", 1],
        ["MaxCore", "cpu_max_core_percent", "%", 1],
        ["CPU T", "cpu_temp_celsius", "C", 1],
        ["RAM", "ram_used_mb", " MB", 0],
        ["RSS", "process_rss_mb", " MB", 1],
        ["GPU", "gpu_usage_percent", "%", 1],
        ["VRAM", "vram_used_percent", "%", 1],
        ["GPU T", "gpu_temp_celsius", "C", 1],
        ["Clock", "gpu_clock_mhz", " MHz", 0],
        ["Power", "gpu_power_watts", " W", 1]
      ];
      for (var i = 0; i < specs.length; i++) {
        var col = metrics[specs[i][1]];
        if (hasData(col)) {
          var v = col[sIdx];
          var txt = specs[i][0] + ": " + (v === null || v === undefined ? "N/D" : fmt(v, specs[i][3]) + specs[i][2]);
          box.appendChild(el("span", "inspector-item", txt));
        }
      }
      if (hasData(SAMPLES.throttle_reasons)) {
        var tr = SAMPLES.throttle_reasons[sIdx];
        var trText = tr === null || tr === undefined ? "N/D" : decodeThrottleBits(tr);
        var trCls = "badge muted";
        if (tr !== null && tr !== undefined && tr !== 0) {
          if ((tr & 0x60) !== 0) {
            trCls = "badge danger";
          } else if ((tr & 0x8c) !== 0) {
            trCls = "badge warn";
          }
        }
        box.appendChild(el("span", trCls, "Throttle: " + trText));
      }
    }

    if (FRAMES && FRAMES.t_s && FRAMES.t_s.length > 0) {
      var fIdx = nearestIndex(FRAMES.t_s, t);
      if (fIdx >= 0 && Math.abs(FRAMES.t_s[fIdx] - t) <= Math.max(tol, (FRAMES.bin_ms || 250) / 1000.0)) {
        box.appendChild(el("span", "inspector-item", "FPS: " + fmt(FRAMES.fps[fIdx], 1)));
        box.appendChild(el("span", "inspector-item", "FT p50/max: " + fmt(FRAMES.ft_p50[fIdx], 2) + "/" + fmt(FRAMES.ft_max[fIdx], 2) + " ms"));
        if (FRAMES.stutter_count[fIdx] > 0) {
          box.appendChild(el("span", "badge warn", "stutters: " + FRAMES.stutter_count[fIdx]));
        }
      }
    }
  }

  function rebuildChartDom() {
    var stack = document.getElementById("charts-stack");
    clearEl(stack);
    state.canvases = {};

    for (var i = 0; i < PANELS.length; i++) {
      var panel = PANELS[i];
      if (!state.enabledPanels[panel.id]) {
        continue;
      }

      var card = el("div", "chart-card");
      var head = el("div", "chart-head");
      var titleWrap = el("div", "chart-title-wrap");
      titleWrap.appendChild(el("div", "chart-title", panel.title));
      if (panel.sourceLabel) {
        titleWrap.appendChild(el("span", "chart-source", panel.sourceLabel));
      }
      head.appendChild(titleWrap);

      var actions = el("div", "chart-actions");
      var legend = el("div", "chart-legend");
      for (var s = 0; s < panel.series.length; s++) {
        (function(pnl, ser) {
          var arr = pnl.source === "throttle"
            ? SAMPLES.throttle_reasons
            : (pnl.source === "frames" ? (FRAMES ? FRAMES[ser.key] : null) : (SAMPLES.metrics || {})[ser.key]);
          var available = hasData(arr);
          var enabled = available && isSeriesEnabled(pnl.id, ser.key);
          var btn = document.createElement("button");
          btn.type = "button";
          btn.className = "series-toggle" + (enabled ? "" : " off");
          btn.disabled = !available;
          var info = pnl.source === "throttle" ? metricInfo("gpu_throttle_reasons") : metricInfo(ser.key);
          btn.title = "Source: " + info.source + (info.unit ? " | Unit: " + info.unit : "") + " — click to toggle";

          var dot = el("span", "legend-dot");
          dot.style.background = ser.color;
          btn.appendChild(dot);
          var unitTag = (ser.unit && pnl.source !== "throttle") ? " [" + ser.unit.trim() + "]" : "";
          var labelText = available ? (ser.label + unitTag) : (ser.label + " (N/D)");
          btn.appendChild(document.createTextNode(labelText));

          if (available) {
            btn.addEventListener("click", function() {
              var k = seriesToggleKey(pnl.id, ser.key);
              state.enabledSeries[k] = !isSeriesEnabled(pnl.id, ser.key);
              btn.className = "series-toggle" + (state.enabledSeries[k] ? "" : " off");
              renderPanel(state.canvases[pnl.id]);
            });
          }
          legend.appendChild(btn);
        })(panel, panel.series[s]);
      }

      actions.appendChild(legend);
      var exportBtn = el("button", "btn-mini", "PNG");
      exportBtn.type = "button";
      exportBtn.title = "Export this chart as PNG";
      (function(pnlId) {
        exportBtn.addEventListener("click", function() {
          exportPanelPng(pnlId);
        });
      })(panel.id);
      actions.appendChild(exportBtn);

      head.appendChild(actions);
      card.appendChild(head);

      var canvas = document.createElement("canvas");
      canvas.className = "timeline-canvas" + (panel.height < 110 ? " compact" : "");
      canvas.dataset.panelId = panel.id;
      attachCanvasInteractions(canvas);
      card.appendChild(canvas);

      if (panel.source === "throttle") {
        var summaryEl = el("div", "nvml-summary");
        var ns = DATA.nvml_summary || null;
        if (!ns) {
          summaryEl.appendChild(el("span", "", "NVML throttle summary: N/D"));
        } else if (!ns.reasons || ns.reasons.length === 0) {
          summaryEl.appendChild(
            el("span", "", "NVML throttle summary (" + ns.valid_samples + " valid samples): no bits asserted (all 0x00)")
          );
        } else {
          summaryEl.appendChild(
            el("span", "", "NVML raw summary (" + ns.any_nonzero_samples + "/" + ns.valid_samples + " non-zero):")
          );
          for (var nr = 0; nr < ns.reasons.length; nr++) {
            var reason = ns.reasons[nr];
            var cls = reason.category === "thermal" ? "badge danger" : ((reason.category === "power" || reason.category === "hw") ? "badge warn" : "badge muted");
            summaryEl.appendChild(
              el("span", cls, reason.name + " " + reason.hex + ": " + reason.sample_count + " (" + fmt(reason.pct, 1) + "%)")
            );
          }
        }
        card.appendChild(summaryEl);
      }

      stack.appendChild(card);
      state.canvases[panel.id] = { panel: panel, canvas: canvas };
    }
  }

  function attachCanvasInteractions(canvas) {
    var padLeft = 56;
    var padRight = 18;

    function clientXToTime(clientX) {
      var rect = canvas.getBoundingClientRect();
      var plotWidth = Math.max(1, rect.width - padLeft - padRight);
      var rel = Math.max(0, Math.min(1, (clientX - rect.left - padLeft) / plotWidth));
      return state.viewStart + rel * (state.viewEnd - state.viewStart);
    }

    canvas.addEventListener("mousemove", function(evt) {
      var rect = canvas.getBoundingClientRect();
      var x = evt.clientX - rect.left;
      if (state.dragState && state.dragState.canvas === canvas) {
        state.dragState.currentX = x;
      }
      state.hoverTime = clientXToTime(evt.clientX);
      updateInspector();
      renderAllCharts();
    });

    canvas.addEventListener("mouseleave", function() {
      if (!state.dragState) {
        state.hoverTime = null;
        updateInspector();
        renderAllCharts();
      }
    });

    canvas.addEventListener("mousedown", function(evt) {
      if (evt.button !== 0) {
        return;
      }
      var rect = canvas.getBoundingClientRect();
      state.dragState = {
        canvas: canvas,
        startX: evt.clientX - rect.left,
        currentX: evt.clientX - rect.left
      };
    });

    canvas.addEventListener("dblclick", function() {
      state.selectedFindingIdx = null;
      renderFindings();
      setZoomRange(globalBounds.min, globalBounds.max);
    });
  }

  window.addEventListener("mouseup", function(evt) {
    if (!state.dragState) {
      return;
    }
    var drag = state.dragState;
    state.dragState = null;
    var rect = drag.canvas.getBoundingClientRect();
    var padLeft = 56;
    var padRight = 18;
    var plotWidth = Math.max(1, rect.width - padLeft - padRight);
    var endX = evt.clientX - rect.left;
    if (Math.abs(endX - drag.startX) >= 8) {
      var x1 = Math.max(0, Math.min(plotWidth, Math.min(drag.startX, endX) - padLeft));
      var x2 = Math.max(0, Math.min(plotWidth, Math.max(drag.startX, endX) - padLeft));
      var span = state.viewEnd - state.viewStart;
      var t1 = state.viewStart + (x1 / plotWidth) * span;
      var t2 = state.viewStart + (x2 / plotWidth) * span;
      setZoomRange(t1, t2);
    } else {
      renderAllCharts();
    }
  });

  function drawFindingOverlays(ctx, padLeft, padTop, plotW, plotH, viewStart, viewEnd) {
    var ruleColors = {
      R1: "rgba(245, 185, 66, 0.14)",
      R2: "rgba(177, 133, 255, 0.14)",
      R3a: "rgba(255, 154, 82, 0.14)",
      R3b: "rgba(242, 107, 107, 0.16)",
      R4: "rgba(79, 163, 255, 0.14)",
      R6: "rgba(63, 210, 210, 0.15)",
      R7: "rgba(63, 207, 142, 0.15)"
    };
    var span = viewEnd - viewStart;
    for (var i = 0; i < FINDINGS.length; i++) {
      var f = FINDINGS[i];
      if (f.rel_end_s < viewStart || f.rel_start_s > viewEnd) {
        continue;
      }
      var x1 = padLeft + Math.max(0, (f.rel_start_s - viewStart) / span) * plotW;
      var x2 = padLeft + Math.min(1, (f.rel_end_s - viewStart) / span) * plotW;
      ctx.fillStyle = state.selectedFindingIdx === i
        ? "rgba(79, 163, 255, 0.28)"
        : (ruleColors[f.rule] || "rgba(79, 163, 255, 0.12)");
      ctx.fillRect(x1, padTop, Math.max(2, x2 - x1), plotH);
      if (state.selectedFindingIdx === i) {
        ctx.strokeStyle = "#4fa3ff";
        ctx.lineWidth = 1.5;
        ctx.strokeRect(x1, padTop, Math.max(2, x2 - x1), plotH);
      }
    }

    for (var e = 0; e < EVENTS.length; e++) {
      var ev = EVENTS[e];
      if (ev.t_s < viewStart || ev.t_s > viewEnd) {
        continue;
      }
      var ex = padLeft + ((ev.t_s - viewStart) / span) * plotW;
      ctx.save();
      ctx.strokeStyle = "#f26b6b";
      ctx.setLineDash([4, 3]);
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(ex, padTop);
      ctx.lineTo(ex, padTop + plotH);
      ctx.stroke();
      ctx.restore();
    }
  }

  function computeRange(arrays, times, viewStart, viewEnd, fixedMin, fixedMax, yMinZero) {
    if (fixedMin !== undefined && fixedMax !== undefined) {
      return { min: fixedMin, max: fixedMax };
    }
    var minVal = Infinity;
    var maxVal = -Infinity;
    for (var a = 0; a < arrays.length; a++) {
      var arr = arrays[a];
      if (!arr) {
        continue;
      }
      for (var i = 0; i < times.length; i++) {
        if (times[i] < viewStart || times[i] > viewEnd) {
          continue;
        }
        var v = arr[i];
        if (v !== null && v !== undefined && Number.isFinite(v)) {
          if (v < minVal) minVal = v;
          if (v > maxVal) maxVal = v;
        }
      }
    }
    if (!Number.isFinite(minVal) || !Number.isFinite(maxVal)) {
      return { min: 0, max: 1 };
    }
    if (yMinZero && minVal > 0) {
      minVal = 0;
    }
    var diff = maxVal - minVal;
    if (diff < 1e-6) {
      var pad = Math.max(1.0, Math.abs(maxVal) * 0.1);
      return { min: yMinZero ? 0 : minVal - pad, max: maxVal + pad };
    }
    return {
      min: yMinZero && minVal === 0 ? 0 : minVal - diff * 0.08,
      max: maxVal + diff * 0.1
    };
  }

  function collectGaps(times, arrays, viewStart, viewEnd, gapThresholdS) {
    var gaps = [];
    if (!Array.isArray(times) || times.length === 0) {
      return gaps;
    }
    var nullStart = null;
    var lastValidT = null;
    for (var i = 0; i < times.length; i++) {
      var t = times[i];
      if (t < viewStart || t > viewEnd) {
        continue;
      }
      var hasAny = false;
      for (var a = 0; a < arrays.length; a++) {
        var arr = arrays[a];
        if (arr && arr[i] !== null && arr[i] !== undefined && Number.isFinite(arr[i])) {
          hasAny = true;
          break;
        }
      }
      if (!hasAny) {
        if (nullStart === null) {
          nullStart = lastValidT !== null ? lastValidT : t;
        }
      } else {
        if (nullStart !== null) {
          gaps.push({ start: nullStart, end: t, label: "N/D" });
          nullStart = null;
        } else if (lastValidT !== null && (t - lastValidT) > gapThresholdS) {
          gaps.push({ start: lastValidT, end: t, label: "gap" });
        }
        lastValidT = t;
      }
    }
    if (nullStart !== null) {
      var endT = Math.min(viewEnd, times[times.length - 1]);
      if (endT >= nullStart) {
        gaps.push({ start: nullStart, end: endT, label: "N/D" });
      }
    }
    return gaps;
  }

  function drawGapOverlays(ctx, gaps, padLeft, padTop, plotW, plotH, viewStart, viewEnd) {
    if (!gaps || gaps.length === 0) {
      return;
    }
    var span = Math.max(1e-6, viewEnd - viewStart);
    for (var i = 0; i < gaps.length; i++) {
      var g = gaps[i];
      if (g.end < viewStart || g.start > viewEnd) {
        continue;
      }
      var x1 = padLeft + Math.max(0, (g.start - viewStart) / span) * plotW;
      var x2 = padLeft + Math.min(1, (g.end - viewStart) / span) * plotW;
      var w = Math.max(2, x2 - x1);
      ctx.save();
      ctx.beginPath();
      ctx.rect(x1, padTop, w, plotH);
      ctx.clip();
      ctx.fillStyle = "rgba(147, 161, 184, 0.11)";
      ctx.fillRect(x1, padTop, w, plotH);
      ctx.strokeStyle = "rgba(147, 161, 184, 0.24)";
      ctx.lineWidth = 1;
      for (var hx = x1 - plotH; hx < x2 + plotH; hx += 8) {
        ctx.beginPath();
        ctx.moveTo(hx, padTop + plotH);
        ctx.lineTo(hx + plotH, padTop);
        ctx.stroke();
      }
      ctx.restore();

      ctx.save();
      ctx.strokeStyle = "rgba(147, 161, 184, 0.38)";
      ctx.setLineDash([3, 3]);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(x1, padTop);
      ctx.lineTo(x1, padTop + plotH);
      ctx.moveTo(x2, padTop);
      ctx.lineTo(x2, padTop + plotH);
      ctx.stroke();
      ctx.restore();

      if (w >= 28) {
        ctx.save();
        ctx.fillStyle = "#93a1b8";
        ctx.font = "10px ui-monospace, monospace";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(g.label || "N/D", (x1 + x2) / 2.0, padTop + plotH / 2.0);
        ctx.restore();
      }
    }
  }

  function drawLineSeries(ctx, times, values, viewStart, viewEnd, padLeft, padTop, plotW, plotH, yMin, yMax, color, gapThresholdS) {
    if (!values || times.length === 0) {
      return;
    }
    var spanT = viewEnd - viewStart;
    var spanY = Math.max(1e-6, yMax - yMin);
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    ctx.lineWidth = 1.6;

    var inSegment = false;
    var segLen = 0;
    var lastPx = 0;
    var lastPy = 0;
    var prevT = null;

    ctx.beginPath();
    for (var i = 0; i < times.length; i++) {
      var t = times[i];
      if (t < viewStart || t > viewEnd) {
        if (inSegment && segLen === 1) {
          ctx.fillRect(lastPx - 1.5, lastPy - 1.5, 3, 3);
        }
        inSegment = false;
        segLen = 0;
        prevT = null;
        continue;
      }
      var v = values[i];
      if (v === null || v === undefined || !Number.isFinite(v)) {
        if (inSegment && segLen === 1) {
          ctx.fillRect(lastPx - 1.5, lastPy - 1.5, 3, 3);
        }
        inSegment = false;
        segLen = 0;
        prevT = null;
        continue;
      }
      var px = padLeft + ((t - viewStart) / spanT) * plotW;
      var py = padTop + plotH - ((v - yMin) / spanY) * plotH;
      var isGap = prevT !== null && gapThresholdS > 0 && (t - prevT) > gapThresholdS;
      if (!inSegment || isGap) {
        if (inSegment && segLen === 1) {
          ctx.fillRect(lastPx - 1.5, lastPy - 1.5, 3, 3);
        }
        ctx.moveTo(px, py);
        inSegment = true;
        segLen = 1;
      } else {
        ctx.lineTo(px, py);
        segLen++;
      }
      lastPx = px;
      lastPy = py;
      prevT = t;
    }
    ctx.stroke();
    if (inSegment && segLen === 1) {
      ctx.fillRect(lastPx - 2, lastPy - 2, 4, 4);
    }
  }

  function renderPanel(entry) {
    var panel = entry.panel;
    var canvas = entry.canvas;
    var rect = canvas.getBoundingClientRect();
    var cssW = Math.max(300, Math.round(rect.width));
    var cssH = panel.height;
    var dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(cssW * dpr);
    canvas.height = Math.round(cssH * dpr);

    var ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);

    var padLeft = panel.source === "throttle" ? 104 : 56;
    var padRight = panel.dualAxis ? 52 : 18;
    var padTop = 18;
    var padBottom = 22;
    var plotW = Math.max(10, cssW - padLeft - padRight);
    var plotH = Math.max(10, cssH - padTop - padBottom);
    var viewStart = state.viewStart;
    var viewEnd = state.viewEnd;
    var spanT = Math.max(1e-6, viewEnd - viewStart);
    var gapThresholdS = panelGapThresholdS(panel);

    ctx.clearRect(0, 0, cssW, cssH);

    // Horizontal grid
    ctx.strokeStyle = "#222a38";
    ctx.lineWidth = 1;
    for (var g = 0; g <= 4; g++) {
      var gy = padTop + (plotH * g) / 4.0;
      ctx.beginPath();
      ctx.moveTo(padLeft, gy);
      ctx.lineTo(padLeft + plotW, gy);
      ctx.stroke();
    }

    drawFindingOverlays(ctx, padLeft, padTop, plotW, plotH, viewStart, viewEnd);

    if (panel.source === "throttle") {
      var times = SAMPLES.t_s || [];
      var reasons = SAMPLES.throttle_reasons || [];
      var activeLanes = panel.series.filter(function(lane) {
        return isSeriesEnabled(panel.id, lane.key);
      });
      var gaps = collectGaps(times, [reasons], viewStart, viewEnd, gapThresholdS);
      drawGapOverlays(ctx, gaps, padLeft, padTop, plotW, plotH, viewStart, viewEnd);
      if (activeLanes.length === 0) {
        ctx.fillStyle = "#93a1b8";
        ctx.font = "12px ui-monospace, monospace";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText("All lanes hidden — click legend items above to show", padLeft + plotW / 2.0, padTop + plotH / 2.0);
      } else {
        var rowH = plotH / activeLanes.length;
        ctx.font = "10px ui-monospace, monospace";
        for (var r = 0; r < activeLanes.length; r++) {
          var lane = activeLanes[r];
          var ry = padTop + r * rowH;
          ctx.fillStyle = "#93a1b8";
          ctx.textAlign = "right";
          ctx.textBaseline = "middle";
          ctx.fillText(lane.label, padLeft - 6, ry + rowH / 2.0);

          ctx.fillStyle = lane.color;
          var runStartT = null;
          var runLastT = null;
          for (var i = 0; i < times.length; i++) {
            var t = times[i];
            if (t < viewStart || t > viewEnd) {
              continue;
            }
            var bits = reasons[i];
            var active = bits !== null && bits !== undefined && (bits & lane.mask) !== 0;
            if (active) {
              if (runStartT === null || (runLastT !== null && (t - runLastT) > gapThresholdS)) {
                if (runStartT !== null) {
                  var fx1 = padLeft + ((runStartT - viewStart) / spanT) * plotW;
                  var fx2 = padLeft + ((runLastT - viewStart) / spanT) * plotW;
                  ctx.fillRect(fx1, ry + 3, Math.max(3, fx2 - fx1), Math.max(4, rowH - 6));
                }
                runStartT = t;
              }
              runLastT = t;
            } else if (runStartT !== null) {
              var bx1 = padLeft + ((runStartT - viewStart) / spanT) * plotW;
              var bx2 = padLeft + ((runLastT - viewStart) / spanT) * plotW;
              ctx.fillRect(bx1, ry + 3, Math.max(3, bx2 - bx1), Math.max(4, rowH - 6));
              runStartT = null;
              runLastT = null;
            }
          }
          if (runStartT !== null) {
            var lx1 = padLeft + ((runStartT - viewStart) / spanT) * plotW;
            var lx2 = padLeft + ((runLastT - viewStart) / spanT) * plotW;
            ctx.fillRect(lx1, ry + 3, Math.max(3, lx2 - lx1), Math.max(4, rowH - 6));
          }
        }
      }
    } else {
      var times = panel.source === "frames" ? FRAMES.t_s : SAMPLES.t_s;
      var srcMap = panel.source === "frames" ? FRAMES : (SAMPLES.metrics || {});
      var enabledSeries = panel.series.filter(function(s) {
        return isSeriesEnabled(panel.id, s.key) && hasData(srcMap[s.key]);
      });
      var enabledArrays = enabledSeries.map(function(s) { return srcMap[s.key]; });
      var panelGaps = collectGaps(times, enabledArrays, viewStart, viewEnd, gapThresholdS);
      drawGapOverlays(ctx, panelGaps, padLeft, padTop, plotW, plotH, viewStart, viewEnd);

      if (enabledSeries.length === 0) {
        ctx.fillStyle = "#93a1b8";
        ctx.font = "12px ui-monospace, monospace";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText("All series hidden — click legend items above to show", padLeft + plotW / 2.0, padTop + plotH / 2.0);
      } else if (panel.dualAxis) {
        var leftSeries = enabledSeries.filter(function(s) { return s.axis === "left"; });
        var rightSeries = enabledSeries.filter(function(s) { return s.axis === "right"; });
        if (leftSeries.length > 0) {
          var leftRange = computeRange(
            leftSeries.map(function(s) { return srcMap[s.key]; }),
            times, viewStart, viewEnd, undefined, undefined, false
          );
          for (var ls = 0; ls < leftSeries.length; ls++) {
            drawLineSeries(ctx, times, srcMap[leftSeries[ls].key], viewStart, viewEnd, padLeft, padTop, plotW, plotH, leftRange.min, leftRange.max, leftSeries[ls].color, gapThresholdS);
          }
          drawYAxisTicks(ctx, padLeft, padTop, plotH, leftRange.min, leftRange.max, "left", panel.leftUnit);
        }
        if (rightSeries.length > 0) {
          var rightRange = computeRange(
            rightSeries.map(function(s) { return srcMap[s.key]; }),
            times, viewStart, viewEnd, undefined, undefined, false
          );
          for (var rs = 0; rs < rightSeries.length; rs++) {
            drawLineSeries(ctx, times, srcMap[rightSeries[rs].key], viewStart, viewEnd, padLeft, padTop, plotW, plotH, rightRange.min, rightRange.max, rightSeries[rs].color, gapThresholdS);
          }
          drawYAxisTicks(ctx, padLeft + plotW, padTop, plotH, rightRange.min, rightRange.max, "right", panel.rightUnit);
        }
      } else {
        var arrays = enabledSeries.map(function(s) { return srcMap[s.key]; });
        var range = computeRange(arrays, times, viewStart, viewEnd, panel.fixedMin, panel.fixedMax, panel.yMinZero);
        for (var s = 0; s < enabledSeries.length; s++) {
          drawLineSeries(ctx, times, arrays[s], viewStart, viewEnd, padLeft, padTop, plotW, plotH, range.min, range.max, enabledSeries[s].color, gapThresholdS);
        }
        if (panel.id === "frametime" && FRAMES && FRAMES.stutter_threshold_ms) {
          var thr = FRAMES.stutter_threshold_ms;
          if (thr >= range.min && thr <= range.max) {
            var ty = padTop + plotH - ((thr - range.min) / Math.max(1e-6, range.max - range.min)) * plotH;
            ctx.save();
            ctx.strokeStyle = "#f26b6b";
            ctx.setLineDash([5, 4]);
            ctx.beginPath();
            ctx.moveTo(padLeft, ty);
            ctx.lineTo(padLeft + plotW, ty);
            ctx.stroke();
            ctx.restore();
          }
        }
        drawYAxisTicks(ctx, padLeft, padTop, plotH, range.min, range.max, "left", panel.leftUnit);
      }
    }

    // X axis labels
    ctx.fillStyle = "#93a1b8";
    ctx.font = "11px ui-monospace, monospace";
    ctx.textBaseline = "top";
    for (var xTick = 0; xTick <= 4; xTick++) {
      var xt = viewStart + (spanT * xTick) / 4.0;
      var xp = padLeft + (plotW * xTick) / 4.0;
      ctx.textAlign = xTick === 0 ? "left" : (xTick === 4 ? "right" : "center");
      ctx.fillText("+" + xt.toFixed(1) + "s", xp, padTop + plotH + 4);
    }

    // Drag selection overlay
    if (state.dragState && state.dragState.canvas === canvas) {
      var xA = Math.max(padLeft, Math.min(padLeft + plotW, Math.min(state.dragState.startX, state.dragState.currentX)));
      var xB = Math.max(padLeft, Math.min(padLeft + plotW, Math.max(state.dragState.startX, state.dragState.currentX)));
      ctx.fillStyle = "rgba(79, 163, 255, 0.22)";
      ctx.fillRect(xA, padTop, Math.max(1, xB - xA), plotH);
    }

    // Synchronized crosshair
    if (state.hoverTime !== null && state.hoverTime >= viewStart && state.hoverTime <= viewEnd) {
      var hx = padLeft + ((state.hoverTime - viewStart) / spanT) * plotW;
      ctx.strokeStyle = "rgba(230, 237, 247, 0.65)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(hx, padTop);
      ctx.lineTo(hx, padTop + plotH);
      ctx.stroke();
    }
  }

  function drawYAxisTicks(ctx, xPos, padTop, plotH, minVal, maxVal, side, unitLabel) {
    ctx.fillStyle = "#93a1b8";
    ctx.font = "11px ui-monospace, monospace";
    ctx.textAlign = side === "left" ? "right" : "left";
    ctx.textBaseline = "middle";
    var offset = side === "left" ? -6 : 6;
    if (unitLabel) {
      ctx.fillText(unitLabel, xPos + offset, Math.max(8, padTop - 9));
    }
    for (var g = 0; g <= 2; g++) {
      var frac = 1.0 - g / 2.0;
      var val = minVal + (maxVal - minVal) * frac;
      var y = padTop + (plotH * g) / 2.0;
      var txt = Math.abs(val) >= 100 ? val.toFixed(0) : val.toFixed(1);
      ctx.fillText(txt, xPos + offset, y);
    }
  }

  function sanitizeFilenamePart(text) {
    return String(text || "session").replace(/[^a-zA-Z0-9._-]+/g, "_");
  }

  function triggerCanvasDownload(canvas, filename) {
    var link = document.createElement("a");
    link.download = filename;
    link.href = canvas.toDataURL("image/png");
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  }

  function exportPanelPng(panelId) {
    var entry = state.canvases[panelId];
    if (!entry) {
      return;
    }
    var panel = entry.panel;
    var srcCanvas = entry.canvas;
    var headerH = 44;
    var out = document.createElement("canvas");
    out.width = srcCanvas.width;
    out.height = srcCanvas.height + Math.round(headerH * (window.devicePixelRatio || 1));
    var dpr = window.devicePixelRatio || 1;
    var ctx = out.getContext("2d");
    ctx.fillStyle = "#0f131a";
    ctx.fillRect(0, 0, out.width, out.height);
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.fillStyle = "#e6edf7";
    ctx.font = "bold 13px system-ui, sans-serif";
    ctx.textBaseline = "top";
    ctx.fillText((DATA.session || "session") + " — " + panel.title, 12, 8);
    ctx.fillStyle = "#93a1b8";
    ctx.font = "11px ui-monospace, monospace";
    var srcText = panel.sourceLabel ? ("source=" + panel.sourceLabel + " | ") : "";
    ctx.fillText(srcText + "window=+" + state.viewStart.toFixed(1) + "s to +" + state.viewEnd.toFixed(1) + "s", 12, 26);
    ctx.restore();
    ctx.drawImage(srcCanvas, 0, Math.round(headerH * dpr));
    triggerCanvasDownload(out, sanitizeFilenamePart(DATA.session) + "_" + sanitizeFilenamePart(panel.id) + ".png");
  }

  function exportAllChartsPng() {
    var keys = Object.keys(state.canvases);
    if (keys.length === 0) {
      return;
    }
    var dpr = window.devicePixelRatio || 1;
    var padX = Math.round(14 * dpr);
    var headerH = Math.round(46 * dpr);
    var panelHeaderH = Math.round(24 * dpr);
    var gapH = Math.round(12 * dpr);
    var maxW = 0;
    var totalH = headerH;
    for (var i = 0; i < keys.length; i++) {
      var c = state.canvases[keys[i]].canvas;
      if (c.width > maxW) maxW = c.width;
      totalH += panelHeaderH + c.height + gapH;
    }
    var out = document.createElement("canvas");
    out.width = maxW + padX * 2;
    out.height = totalH + Math.round(10 * dpr);
    var ctx = out.getContext("2d");
    ctx.fillStyle = "#0f131a";
    ctx.fillRect(0, 0, out.width, out.height);

    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.fillStyle = "#e6edf7";
    ctx.font = "bold 15px system-ui, sans-serif";
    ctx.textBaseline = "top";
    ctx.fillText("Telemetry Report — " + (DATA.session || "session"), 14, 10);
    ctx.fillStyle = "#93a1b8";
    ctx.font = "11px ui-monospace, monospace";
    ctx.fillText("window=+" + state.viewStart.toFixed(1) + "s to +" + state.viewEnd.toFixed(1) + "s | " + keys.length + " panels", 14, 29);
    ctx.restore();

    var y = headerH;
    for (var j = 0; j < keys.length; j++) {
      var entry = state.canvases[keys[j]];
      ctx.save();
      ctx.scale(dpr, dpr);
      ctx.fillStyle = "#e6edf7";
      ctx.font = "bold 12px system-ui, sans-serif";
      ctx.textBaseline = "top";
      var label = entry.panel.title + (entry.panel.sourceLabel ? "  [" + entry.panel.sourceLabel + "]" : "");
      ctx.fillText(label, 14, y / dpr + 5);
      ctx.restore();
      y += panelHeaderH;
      ctx.drawImage(entry.canvas, padX, y);
      y += entry.canvas.height + gapH;
    }
    triggerCanvasDownload(out, sanitizeFilenamePart(DATA.session) + "_all_charts.png");
  }

  function renderAllCharts() {
    var keys = Object.keys(state.canvases);
    for (var i = 0; i < keys.length; i++) {
      renderPanel(state.canvases[keys[i]]);
    }
  }

  function renderRuleStatus() {
    var container = document.getElementById("rule-status-container");
    clearEl(container);
    var table = el("table");
    var thead = el("thead");
    var hr = el("tr");
    hr.appendChild(el("th", "", "Rule"));
    hr.appendChild(el("th", "", "Status"));
    hr.appendChild(el("th", "", "Details / Reason"));
    thead.appendChild(hr);
    table.appendChild(thead);

    var tbody = el("tbody");
    for (var i = 0; i < RULE_STATUS.length; i++) {
      var rs = RULE_STATUS[i];
      var tr = el("tr");
      tr.appendChild(el("td", "", rs.rule));
      tr.appendChild(el("td", "", rs.status + (rs.detail ? " (" + rs.detail + ")" : "")));
      var note = rs.reason || "";
      if (rs.segment_slopes_mb_per_min) {
        var seg = rs.segment_slopes_mb_per_min;
        note = "slopes MB/min: early=" + fmt(seg.early, 2) + ", middle=" + fmt(seg.middle, 2) + ", late=" + fmt(seg.late, 2);
      }
      tr.appendChild(el("td", "", note || "-"));
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    container.appendChild(table);
  }

  function renderR5AndEvents() {
    var r5Container = document.getElementById("r5-container");
    clearEl(r5Container);
    if (!PRE_EXIT) {
      var r5Rule = RULE_STATUS.find(function(r) { return r.rule === "R5"; });
      var msg = r5Rule ? "R5 (" + r5Rule.status + "): " + (r5Rule.reason || "No pre-exit summary.") : "No R5 summary.";
      r5Container.appendChild(el("div", "section-note", msg));
    } else {
      var kv = el("div", "kv-list");
      appendKvRow(kv, "Window", "+" + fmt(PRE_EXIT.rel_start_s, 1) + "s to +" + fmt(PRE_EXIT.rel_end_s, 1) + "s (" + fmt((PRE_EXIT.window_duration_ms || 0) / 1000.0, 1) + "s)");
      if (PRE_EXIT.exit_code !== undefined && PRE_EXIT.exit_code !== null) {
        appendKvRow(kv, "Exit Code", PRE_EXIT.exit_code);
      }
      if (PRE_EXIT.exit_signal !== undefined && PRE_EXIT.exit_signal !== null) {
        appendKvRow(kv, "Exit Signal", PRE_EXIT.exit_signal);
      }
      appendKvRow(kv, "Note", Array.isArray(PRE_EXIT.caveats) ? PRE_EXIT.caveats.join(" ") : "");
      r5Container.appendChild(kv);

      var m = PRE_EXIT.metrics || {};
      var keys = Object.keys(m);
      if (keys.length > 0) {
        var tableWrap = el("div", "table-wrap");
        tableWrap.style.marginTop = "8px";
        var table = el("table");
        var thead = el("thead");
        var hr = el("tr");
        hr.appendChild(el("th", "", "Metric"));
        hr.appendChild(el("th", "", "Unit"));
        hr.appendChild(el("th", "", "Source"));
        hr.appendChild(el("th", "num", "Min"));
        hr.appendChild(el("th", "num", "Avg"));
        hr.appendChild(el("th", "num", "Max"));
        hr.appendChild(el("th", "num", "N"));
        thead.appendChild(hr);
        table.appendChild(thead);
        var tbody = el("tbody");
        for (var i = 0; i < keys.length; i++) {
          var row = m[keys[i]];
          var info = metricInfo(keys[i]);
          var tr = el("tr");
          tr.appendChild(el("td", "", keys[i]));
          tr.appendChild(el("td", "", info.unit || "-"));
          tr.appendChild(el("td", "", info.source || "N/D"));
          tr.appendChild(el("td", "num", fmt(row.min, 2)));
          tr.appendChild(el("td", "num", fmt(row.avg, 2)));
          tr.appendChild(el("td", "num", fmt(row.max, 2)));
          tr.appendChild(el("td", "num", row.sample_count));
          tbody.appendChild(tr);
        }
        table.appendChild(tbody);
        tableWrap.appendChild(table);
        r5Container.appendChild(tableWrap);
      }
    }

    var evContainer = document.getElementById("events-container");
    clearEl(evContainer);
    if (EVENTS.length === 0) {
      evContainer.appendChild(el("div", "section-note", "No events recorded in events.csv."));
      return;
    }
    var table = el("table");
    var thead = el("thead");
    var hr = el("tr");
    hr.appendChild(el("th", "", "Time"));
    hr.appendChild(el("th", "", "Event"));
    hr.appendChild(el("th", "", "Details"));
    thead.appendChild(hr);
    table.appendChild(thead);
    var tbody = el("tbody");
    for (var j = 0; j < EVENTS.length; j++) {
      (function(ev) {
        var tr = el("tr", "clickable-row");
        tr.appendChild(el("td", "", "+" + fmt(ev.t_s, 2) + "s"));
        tr.appendChild(el("td", "", ev.event));
        tr.appendChild(el("td", "", ev.details || "-"));
        tr.addEventListener("click", function() {
          setZoomRange(ev.t_s - 5.0, ev.t_s + 2.0);
        });
        tbody.appendChild(tr);
      })(EVENTS[j]);
    }
    table.appendChild(tbody);
    evContainer.appendChild(table);
  }

  function formatFindingSummary(f) {
    var ev = f.evidence || {};
    if (ev.threshold) {
      var parts = [
        ev.metric + " " + ev.threshold.operator + " " + ev.threshold.value,
        "qual_min=" + fmt(ev.qualifying_min !== undefined ? ev.qualifying_min : ev.min, 2),
        "range_min=" + fmt(ev.range_min !== undefined ? ev.range_min : ev.min, 2),
        "avg=" + fmt(ev.avg, 2),
        "max=" + fmt(ev.max, 2)
      ];
      if (ev.bridged_gaps > 0) {
        parts.push("bridged_gaps=" + ev.bridged_gaps + " (" + fmt((ev.bridged_duration_ms || 0) / 1000.0, 1) + "s)");
      }
      if (ev.window_stutters !== undefined) {
        parts.push("window_stutters=" + ev.window_stutters + ", window_fps=" + fmt(ev.window_fps_avg, 1));
      }
      if (ev.thermal_throttle_samples !== undefined) {
        parts.push("thermal_throttle=" + ev.thermal_throttle_samples + "/" + ev.throttle_samples + " (" + fmt(ev.thermal_throttle_pct, 1) + "%)");
      }
      return parts.join(" | ");
    }
    if (ev.slope_mb_per_min !== undefined) {
      return "slope=" + fmt(ev.slope_mb_per_min, 2) + " MB/min | gain=" + fmt(ev.net_gain_mb, 2) + " MB";
    }
    return "";
  }

  function renderFindings() {
    var container = document.getElementById("findings-container");
    clearEl(container);
    if (FINDINGS.length === 0) {
      container.appendChild(el("div", "section-note", "No diagnostic findings triggered for this session."));
      return;
    }

    for (var i = 0; i < FINDINGS.length; i++) {
      (function(idx, f) {
        var box = el("div", "finding-item" + (state.selectedFindingIdx === idx ? " active" : ""));
        var top = el("div", "finding-top");
        top.appendChild(el("div", "finding-title", f.rule + ": " + f.hypothesis));
        var badge = el("span", f.confidence === "medium" ? "badge warn" : "badge muted", "confidence: " + f.confidence);
        top.appendChild(badge);
        box.appendChild(top);

        var durS = ((f.end_ms - f.start_ms) / 1000.0).toFixed(1);
        box.appendChild(el(
          "div",
          "finding-details",
          "Window +" + fmt(f.rel_start_s, 1) + "s to +" + fmt(f.rel_end_s, 1) + "s (" + durS + "s) — " + formatFindingSummary(f)
        ));

        if (Array.isArray(f.caveats) && f.caveats.length > 0) {
          var ul = el("ul", "caveats-list");
          for (var c = 0; c < f.caveats.length; c++) {
            ul.appendChild(el("li", "", f.caveats[c]));
          }
          box.appendChild(ul);
        }

        box.addEventListener("click", function() {
          state.selectedFindingIdx = idx;
          renderFindings();
          var pad = Math.max(2.0, (f.rel_end_s - f.rel_start_s) * 0.15);
          setZoomRange(f.rel_start_s - pad, f.rel_end_s + pad);
        });
        container.appendChild(box);
      })(i, FINDINGS[i]);
    }
  }

  function renderOverviewTableAndTags() {
    var container = document.getElementById("overview-table-container");
    clearEl(container);
    var metrics = OVERVIEW.metrics || {};
    var names = Object.keys(metrics);
    if (names.length === 0) {
      container.appendChild(el("div", "section-note", "No valid continuous metric samples."));
    } else {
      var table = el("table");
      var thead = el("thead");
      var hr = el("tr");
      hr.appendChild(el("th", "", "Metric"));
      hr.appendChild(el("th", "", "Unit"));
      hr.appendChild(el("th", "", "Source"));
      hr.appendChild(el("th", "num", "p5"));
      hr.appendChild(el("th", "num", "p50"));
      hr.appendChild(el("th", "num", "p95"));
      hr.appendChild(el("th", "num", "Max"));
      hr.appendChild(el("th", "num", "Valid"));
      hr.appendChild(el("th", "", "% Above"));
      thead.appendChild(hr);
      table.appendChild(thead);

      var tbody = el("tbody");
      for (var i = 0; i < names.length; i++) {
        var name = names[i];
        var st = metrics[name];
        var info = metricInfo(name);
        var tr = el("tr");
        tr.appendChild(el("td", "", name));
        tr.appendChild(el("td", "", info.unit || "-"));
        tr.appendChild(el("td", "", info.source || "N/D"));
        tr.appendChild(el("td", "num", fmt(st.p5, 2)));
        tr.appendChild(el("td", "num", fmt(st.p50, 2)));
        tr.appendChild(el("td", "num", fmt(st.p95, 2)));
        tr.appendChild(el("td", "num", fmt(st.max, 2)));
        tr.appendChild(el("td", "num", st.valid_samples));
        var pctText = "-";
        if (st.pct_above) {
          var labels = Object.keys(st.pct_above);
          pctText = labels.map(function(lbl) {
            return ">=" + lbl + ": " + fmt(st.pct_above[lbl], 1) + "%";
          }).join(", ");
        }
        tr.appendChild(el("td", "", pctText));
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      container.appendChild(table);
    }

    var tagsEl = document.getElementById("tags-container");
    clearEl(tagsEl);
    var tags = DATA.tags || {};
    var tagKeys = Object.keys(tags);
    if (tagKeys.length === 0) {
      tagsEl.appendChild(el("div", "section-note", "No manual tags recorded in tags.json."));
    } else {
      var wrap = el("div", "badges");
      for (var k = 0; k < tagKeys.length; k++) {
        wrap.appendChild(el("span", "badge", tagKeys[k] + "=" + tags[tagKeys[k]]));
      }
      tagsEl.appendChild(wrap);
    }
  }

  renderHeader();
  renderKpis();
  renderContextCards();
  renderControls();
  rebuildChartDom();
  renderRuleStatus();
  renderR5AndEvents();
  renderFindings();
  renderOverviewTableAndTags();
  renderAllCharts();

  window.addEventListener("resize", renderAllCharts);
})();
</script>
</body>
</html>
"""


def _safe_json_for_html(payload: dict[str, Any]) -> str:
    """Serialize payload strictly without NaN and escape HTML script breakout sequences."""
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _estimate_expected_step_s(session: Session, t_s: list[float]) -> float:
    """Estimate expected sampling cadence (seconds) from timestamps or session metadata."""
    if len(t_s) >= 2:
        deltas = sorted(
            t_s[i] - t_s[i - 1]
            for i in range(1, len(t_s))
            if (t_s[i] - t_s[i - 1]) > 0.0
        )
        if deltas:
            return _percentile(deltas, 50.0)
    meta = session.metadata if isinstance(session.metadata, dict) else {}
    raw_interval = meta.get("sample_interval_ms")
    if (
        raw_interval is not None
        and not isinstance(raw_interval, bool)
        and isinstance(raw_interval, (int, float))
        and math.isfinite(raw_interval)
        and raw_interval > 0
    ):
        return float(raw_interval) / 1000.0
    return 0.25


def _summarize_nvml_reasons(session: Session) -> dict[str, Any] | None:
    """Compute exact raw-sample NVML throttle reason counts before any downsampling."""
    raw = session.metrics.get("gpu_throttle_reasons")
    if not raw:
        return None
    valid = [int(val) for val in raw if math.isfinite(val) and val >= 0.0]
    if not valid:
        return None

    valid_count = len(valid)
    thermal_mask = NVML_THROTTLE_SW_THERMAL | NVML_THROTTLE_HW_THERMAL
    any_nonzero = sum(1 for bits in valid if bits > 0)
    thermal_samples = sum(1 for bits in valid if (bits & thermal_mask) != 0)

    known_mask = 0
    reasons_out: list[dict[str, Any]] = []
    for entry in _NVML_THROTTLE_LEGEND:
        bit = int(entry["bit"])
        known_mask |= bit
        count = sum(1 for bits in valid if (bits & bit) != 0)
        if count > 0:
            reasons_out.append(
                {
                    "bit": bit,
                    "hex": entry["hex"],
                    "name": entry["name"],
                    "category": entry["category"],
                    "sample_count": count,
                    "pct": round((count * 100.0) / valid_count, 2),
                }
            )

    unknown_count = sum(1 for bits in valid if (bits & ~known_mask) != 0)
    if unknown_count > 0:
        reasons_out.append(
            {
                "bit": 0,
                "hex": "other",
                "name": "Other",
                "category": "other",
                "sample_count": unknown_count,
                "pct": round((unknown_count * 100.0) / valid_count, 2),
            }
        )

    return {
        "valid_samples": valid_count,
        "any_nonzero_samples": any_nonzero,
        "thermal_samples": thermal_samples,
        "reasons": reasons_out,
    }


def _downsample_samples(
    session: Session,
    base_ms: int,
    *,
    max_sample_points: int = DEFAULT_MAX_SAMPLE_POINTS,
    target_buckets: int = DEFAULT_SAMPLE_BUCKETS,
) -> dict[str, Any]:
    """Prepare sample time-series preserving None gaps and bitmask OR aggregation."""
    raw_count = len(session.timestamps_ms)
    if raw_count == 0:
        return {
            "raw_count": 0,
            "point_count": 0,
            "downsampled": False,
            "expected_step_s": round(_estimate_expected_step_s(session, []), 3),
            "t_s": [],
            "metrics": {},
            "throttle_reasons": [],
        }

    metric_items = [
        (name, values)
        for name, values in session.metrics.items()
        if any(math.isfinite(val) for val in values)
    ]

    if raw_count <= max_sample_points:
        t_s = [round((ts - base_ms) / 1000.0, 3) for ts in session.timestamps_ms]
        metrics_out: dict[str, list[float | None]] = {}
        throttle_out: list[int | None] = []
        for name, values in metric_items:
            if name == "gpu_throttle_reasons":
                throttle_out = [
                    int(val) if math.isfinite(val) and val >= 0.0 else None
                    for val in values
                ]
            else:
                metrics_out[name] = [
                    round(val, 3) if math.isfinite(val) else None
                    for val in values
                ]
        return {
            "raw_count": raw_count,
            "point_count": raw_count,
            "downsampled": False,
            "expected_step_s": round(_estimate_expected_step_s(session, t_s), 3),
            "t_s": t_s,
            "metrics": metrics_out,
            "throttle_reasons": throttle_out,
        }

    buckets = max(1, target_buckets)
    t_s_bucketed: list[float] = []
    metrics_bucketed: dict[str, list[float | None]] = {
        name: [] for name, _ in metric_items if name != "gpu_throttle_reasons"
    }
    has_throttle = any(name == "gpu_throttle_reasons" for name, _ in metric_items)
    throttle_bucketed: list[int | None] = []

    for bucket_idx in range(buckets):
        start = (bucket_idx * raw_count) // buckets
        end = ((bucket_idx + 1) * raw_count) // buckets
        if start >= end:
            continue

        mid_ts = (session.timestamps_ms[start] + session.timestamps_ms[end - 1]) / 2.0
        t_s_bucketed.append(round((mid_ts - base_ms) / 1000.0, 3))

        for name, values in metric_items:
            chunk = values[start:end]
            if name == "gpu_throttle_reasons":
                valid_bits = [int(val) for val in chunk if math.isfinite(val) and val >= 0.0]
                if valid_bits:
                    combined = 0
                    for bits in valid_bits:
                        combined |= bits
                    throttle_bucketed.append(combined)
                else:
                    throttle_bucketed.append(None)
            else:
                valid = [val for val in chunk if math.isfinite(val)]
                metrics_bucketed[name].append(
                    round(sum(valid) / len(valid), 3) if valid else None
                )

    return {
        "raw_count": raw_count,
        "point_count": len(t_s_bucketed),
        "downsampled": True,
        "expected_step_s": round(_estimate_expected_step_s(session, t_s_bucketed), 3),
        "t_s": t_s_bucketed,
        "metrics": metrics_bucketed,
        "throttle_reasons": throttle_bucketed if has_throttle else [],
    }


def _bin_frames_series(
    scoped_frames: FrameSeries | None,
    frames_summary: dict[str, Any] | None,
    base_ms: int,
    *,
    target_bins: int = DEFAULT_FRAME_BINS,
) -> dict[str, Any] | None:
    """Aggregate sanitized in-window frames into lightweight chart bins preserving stutters."""
    if scoped_frames is None or frames_summary is None or not scoped_frames.timestamps_ms:
        return None

    timestamps = scoped_frames.timestamps_ms
    frametimes = scoped_frames.frametimes_ms
    start_ms = timestamps[0]
    span_ms = max(1, timestamps[-1] - start_ms)
    bin_ms = max(250, math.ceil(span_ms / max(1, target_bins)))
    stutter_threshold_ms = float(frames_summary["stutter_threshold_ms"])

    grouped: dict[int, list[float]] = {}
    for ts, ft in zip(timestamps, frametimes):
        bin_idx = (ts - start_ms) // bin_ms
        grouped.setdefault(bin_idx, []).append(ft)

    t_s: list[float] = []
    fps_vals: list[float] = []
    ft_p50_vals: list[float] = []
    ft_max_vals: list[float] = []
    frame_counts: list[int] = []
    stutter_counts: list[int] = []

    for bin_idx in sorted(grouped):
        bin_ft = grouped[bin_idx]
        total_ft = sum(bin_ft)
        if total_ft <= 0.0:
            continue
        sorted_ft = sorted(bin_ft)
        mid_ms = (
            start_ms
            if timestamps[-1] == start_ms
            else start_ms + (bin_idx * bin_ms) + (bin_ms / 2.0)
        )
        t_s.append(round((mid_ms - base_ms) / 1000.0, 3))
        frame_counts.append(len(bin_ft))
        fps_vals.append(round((1000.0 * len(bin_ft)) / total_ft, 2))
        ft_p50_vals.append(round(_percentile(sorted_ft, 50.0), 2))
        ft_max_vals.append(round(sorted_ft[-1], 2))
        stutter_counts.append(sum(1 for ft in bin_ft if ft >= stutter_threshold_ms))

    if not t_s:
        return None

    return {
        "raw_frame_count": len(timestamps),
        "bin_count": len(t_s),
        "bin_ms": bin_ms,
        "stutter_threshold_ms": stutter_threshold_ms,
        "t_s": t_s,
        "fps": fps_vals,
        "ft_p50": ft_p50_vals,
        "ft_max": ft_max_vals,
        "frame_count": frame_counts,
        "stutter_count": stutter_counts,
    }


def build_html_payload(
    session: Session,
    report: dict[str, Any] | None = None,
    *,
    max_sample_points: int = DEFAULT_MAX_SAMPLE_POINTS,
    target_frame_bins: int = DEFAULT_FRAME_BINS,
) -> dict[str, Any]:
    """Assemble the complete JSON payload embedded in the interactive HTML report."""
    resolved_report = report if report is not None else analyze_session(session)
    identity = game_id(session)
    fingerprint = config_fingerprint(session)
    window = session_time_window(session)
    base_ms = (
        session.timestamps_ms[0]
        if session.timestamps_ms
        else (window[0] if window is not None else 0)
    )

    scoped_frames, _ = _sanitize_session_frames(session)
    frames_summary = resolved_report.get("overview", {}).get("frames")

    findings_out: list[dict[str, Any]] = []
    for finding in resolved_report.get("findings", []):
        copied = dict(finding)
        copied["rel_start_s"] = round((finding["start_ms"] - base_ms) / 1000.0, 3)
        copied["rel_end_s"] = round((finding["end_ms"] - base_ms) / 1000.0, 3)
        findings_out.append(copied)

    pre_exit = resolved_report.get("pre_exit_summary")
    pre_exit_out: dict[str, Any] | None = None
    if isinstance(pre_exit, dict):
        pre_exit_out = dict(pre_exit)
        pre_exit_out["rel_start_s"] = round((pre_exit["start_ms"] - base_ms) / 1000.0, 3)
        pre_exit_out["rel_end_s"] = round((pre_exit["end_ms"] - base_ms) / 1000.0, 3)

    events_out = [
        {
            "timestamp_ms": ev.timestamp_ms,
            "t_s": round((ev.timestamp_ms - base_ms) / 1000.0, 3),
            "event": ev.event,
            "details": ev.details,
        }
        for ev in session.events
    ]

    meta = session.metadata if isinstance(session.metadata, dict) else {}
    return {
        "schema_version": resolved_report.get("schema_version", 1),
        "rules_version": resolved_report.get("rules_version"),
        "engine_version": meta.get("engine_version"),
        "session": session.session_id,
        "base_timestamp_ms": base_ms,
        "identity": {
            "game_id": identity.game_id,
            "display_name": identity.display_name,
        },
        "fingerprint": {
            "gpu_driver": fingerprint.gpu_driver,
            "kernel": fingerprint.kernel,
            "distro": fingerprint.distro,
            "compat_tool": fingerprint.compat_tool,
        },
        "metadata": meta,
        "tags": dict(session.tags),
        "overview": resolved_report["overview"],
        "rule_status": resolved_report["rule_status"],
        "findings": findings_out,
        "pre_exit_summary": pre_exit_out,
        "events": events_out,
        "samples": _downsample_samples(
            session,
            base_ms,
            max_sample_points=max_sample_points,
        ),
        "frames_series": _bin_frames_series(
            scoped_frames,
            frames_summary,
            base_ms,
            target_bins=target_frame_bins,
        ),
        "nvml_bits": _NVML_THROTTLE_LEGEND,
        "nvml_summary": _summarize_nvml_reasons(session),
        "metric_catalog": _METRIC_CATALOG,
    }


def render_html_report(
    session: Session,
    report: dict[str, Any] | None = None,
) -> str:
    """Render a single self-contained interactive HTML report string."""
    payload = build_html_payload(session, report=report)
    title = html.escape(f"Telemetry Report — {session.session_id}", quote=True)
    safe_json = _safe_json_for_html(payload)
    return _HTML_TEMPLATE.replace("__TITLE__", title).replace("__DATA_JSON__", safe_json)


def default_html_output_path(session: Session) -> Path:
    """Return the default HTML report output path next to the session's samples file."""
    if session.samples_path.name == "samples.csv":
        return session.session_dir / "report.html"
    return session.samples_path.with_name(f"{session.samples_path.stem}_report.html")


def write_html_report(
    session: Session,
    output_path: str | Path | None = None,
    report: dict[str, Any] | None = None,
) -> Path:
    """Render and atomically write the self-contained HTML report."""
    target = Path(output_path) if output_path is not None else default_html_output_path(session)
    if target.parent:
        target.parent.mkdir(parents=True, exist_ok=True)
    rendered = render_html_report(session, report=report)

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(rendered)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate a self-contained interactive HTML report for a Telemetry Analyzer session."
    )
    parser.add_argument(
        "session_path",
        nargs="?",
        help="session folder or samples CSV (default: newest in sessions/)",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="output HTML file path (default: report.html inside the session folder)",
    )
    parser.add_argument(
        "--sessions-dir",
        default="sessions",
        help="root directory used when resolving newest session (default: sessions)",
    )
    parser.add_argument(
        "--auto-import-mangohud",
        action="store_true",
        help="auto-discover and import frames.csv from --mangohud-dir when missing",
    )
    parser.add_argument(
        "--mangohud-dir",
        metavar="DIR",
        help=(
            f"directory containing MangoHud CSV logs (implies --auto-import-mangohud; "
            f"default: ${DEFAULT_MANGOHUD_DIR_ENV} or ~/.local/share/mangohud-logs)"
        ),
    )
    args = parser.parse_args(argv)

    try:
        session = load_session(args.session_path, sessions_dir=args.sessions_dir)
    except (FileNotFoundError, ValueError) as exc:
        sys.exit(str(exc))

    if args.auto_import_mangohud or args.mangohud_dir is not None:
        frames_path = session.session_dir / "frames.csv"
        if session.samples_path.name == "samples.csv" and not frames_path.exists():
            try:
                mangohud_path = discover_mangohud_csv(session, args.mangohud_dir)
                frames_path, written_count, discarded, dropped_anomalous = import_mangohud_frames(
                    session, mangohud_path
                )
                session = load_session(session.session_dir, sessions_dir=args.sessions_dir)
            except (FileNotFoundError, OSError, ValueError) as exc:
                sys.exit(str(exc))
            import_notes: list[str] = []
            if discarded > 0:
                import_notes.append(f"discarded {discarded} out-of-window frames")
            if dropped_anomalous > 0:
                import_notes.append(f"dropped {dropped_anomalous} anomalous frames")
            suffix = f"; {'; '.join(import_notes)}" if import_notes else ""
            print(
                f"Auto-imported {frames_path} from {mangohud_path.name} "
                f"({written_count} frames{suffix})"
            )

    out_path = write_html_report(session, output_path=args.output)
    size_bytes = out_path.stat().st_size
    print(f"Wrote {out_path} ({size_bytes} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
