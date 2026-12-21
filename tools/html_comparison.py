"""Generate a self-contained, offline interactive HTML comparison report."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from tools.comparison import compare_groups
from tools.diagnostics import _sanitize_session_frames, analyze_session, compute_overview
from tools.html_report import (
    DEFAULT_FRAME_BINS,
    DEFAULT_MAX_SAMPLE_POINTS,
    DEFAULT_SAMPLE_BUCKETS,
    _METRIC_CATALOG,
    _NVML_THROTTLE_LEGEND,
    _bin_frames_series,
    _downsample_samples,
    _safe_json_for_html,
    _summarize_nvml_reasons,
)
from tools.session_io import (
    Session,
    config_fingerprint,
    game_id,
    load_session,
    session_time_window,
)

_COMPARISON_HTML_TEMPLATE = """<!DOCTYPE html>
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
  --a-color: #4fa3ff;
  --a-soft: rgba(79, 163, 255, 0.14);
  --b-color: #ff9a52;
  --b-soft: rgba(255, 154, 82, 0.14);
  --ok: #3fcf8e;
  --warn: #f5b942;
  --danger: #f26b6b;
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
  max-width: 1400px;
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
.badge.a { border-color: rgba(79, 163, 255, 0.55); color: var(--a-color); }
.badge.b { border-color: rgba(255, 154, 82, 0.55); color: var(--b-color); }
.badge.muted { color: var(--muted); }
.grid {
  display: grid;
  gap: 12px;
  margin-bottom: 16px;
}
.grid-kpis { grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); }
.grid-2 { grid-template-columns: repeat(auto-fit, minmax(380px, 1fr)); }
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 14px 16px;
}
.card h2, .card h3 {
  margin: 0 0 10px;
  font-size: 13px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}
.kpi-card {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.kpi-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.kpi-label { font-size: 12px; color: var(--muted); }
.kpi-delta {
  font-size: 19px;
  font-weight: 700;
  font-family: var(--mono);
}
.kpi-ab {
  font-size: 12px;
  color: var(--muted);
  font-family: var(--mono);
}
.kpi-ab .va { color: var(--a-color); }
.kpi-ab .vb { color: var(--b-color); }
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
th, td {
  text-align: left;
  padding: 7px 9px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}
th {
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}
td.num, th.num {
  text-align: right;
  font-family: var(--mono);
}
td.mono { font-family: var(--mono); }
.limits-list {
  margin: 0;
  padding-left: 18px;
  font-size: 13px;
}
.limits-list li {
  margin-bottom: 6px;
  color: var(--text);
}
.filter-row {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}
.btn-group {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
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
  border-color: var(--a-color);
  background: var(--a-soft);
}
button.btn.active {
  border-color: var(--a-color);
  background: var(--a-soft);
  color: var(--a-color);
}
button.btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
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
.session-selectors {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}
.selector-box {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-family: var(--mono);
}
.selector-box select {
  background: var(--surface-alt);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 4px 8px;
  font-family: var(--mono);
  font-size: 12px;
  max-width: 280px;
}
.dot {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 50%;
}
.dot.a { background: var(--a-color); }
.dot.b { background: var(--b-color); }
.toggle-group {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.toggle-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 9px;
  border-radius: 6px;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  font-size: 12px;
  cursor: pointer;
  user-select: none;
}
.toggle-pill input { margin: 0; accent-color: var(--a-color); }
.toggle-pill.disabled {
  opacity: 0.45;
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
  accent-color: var(--a-color);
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
  gap: 8px 14px;
  align-items: center;
  min-height: 36px;
}
.inspector-time { color: var(--a-color); font-weight: 700; }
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
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
.chart-title-wrap {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.chart-title {
  font-size: 13px;
  font-weight: 600;
}
.chart-source {
  font-size: 11px;
  font-family: var(--mono);
  color: var(--muted);
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 1px 6px;
}
.chart-right {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  font-size: 11px;
  font-family: var(--mono);
  color: var(--muted);
}
.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
canvas.chart-canvas {
  display: block;
  width: 100%;
  height: 170px;
  cursor: crosshair;
}
.section-note {
  color: var(--muted);
  font-size: 12px;
}
.kv-list {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 4px 12px;
  font-size: 12px;
}
.kv-key { color: var(--muted); }
.kv-val { font-family: var(--mono); word-break: break-word; }
.finding-item {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 7px 10px;
  margin-bottom: 6px;
  font-size: 12px;
}
.finding-head {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 6px;
  font-weight: 600;
}
.mt-10 { margin-top: 10px; }
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <div>
      <h1 id="page-title">Session Comparison</h1>
      <div class="subtitle" id="page-subtitle"></div>
    </div>
    <div class="badges" id="header-badges"></div>
  </div>

  <div class="grid grid-kpis" id="kpi-grid"></div>

  <div class="grid grid-2">
    <div class="card">
      <h2>Context diff</h2>
      <div id="context-diff-container"></div>
    </div>
    <div class="card">
      <h2>Limits &amp; confounders</h2>
      <div id="limits-container"></div>
    </div>
  </div>

  <div class="card" style="margin-bottom: 16px;">
    <div class="filter-row">
      <h2 style="margin: 0;">Metric comparison</h2>
      <div class="btn-group" id="table-filters"></div>
    </div>
    <div id="metric-table-container"></div>
  </div>

  <div class="controls-bar">
    <div class="controls-row">
      <div class="session-selectors">
        <label class="selector-box"><span class="dot a"></span>A: <select id="select-a"></select></label>
        <label class="selector-box"><span class="dot b"></span>B: <select id="select-b"></select></label>
        <label class="toggle-pill"><input type="checkbox" id="show-a" checked> Show A</label>
        <label class="toggle-pill"><input type="checkbox" id="show-b" checked> Show B</label>
      </div>
      <div class="zoom-controls">
        <span>Start <input type="range" id="zoom-start" min="0" max="1000" value="0"></span>
        <span>End <input type="range" id="zoom-end" min="0" max="1000" value="1000"></span>
        <span id="zoom-label"></span>
        <button class="btn" id="reset-zoom" type="button">Reset zoom</button>
      </div>
    </div>
    <div class="toggle-group" id="panel-toggles"></div>
  </div>

  <div class="inspector" id="hover-inspector">
    <span class="inspector-muted">Hover any chart to inspect synchronized A vs B values; drag horizontally to zoom.</span>
  </div>

  <div class="charts-stack" id="charts-stack"></div>

  <div class="grid grid-2" id="session-details-grid"></div>
</div>

<script id="comparison-data" type="application/json">__DATA_JSON__</script>
<script>
(function () {
  "use strict";
  var DATA = JSON.parse(document.getElementById("comparison-data").textContent);

  var PANEL_DEFS = [
    { id: "fps", title: "FPS (time-weighted)", source: "frames", key: "fps", unit: "FPS", defaultOn: true },
    { id: "ft_p50", title: "Frametime p50", source: "frames", key: "ft_p50", unit: "ms", defaultOn: true },
    { id: "ft_max", title: "Frametime max", source: "frames", key: "ft_max", unit: "ms", defaultOn: false },
    { id: "gpu_usage", title: "GPU Usage", source: "samples", key: "gpu_usage_percent", unit: "%", defaultOn: true },
    { id: "gpu_clock", title: "GPU Clock", source: "samples", key: "gpu_clock_mhz", unit: "MHz", defaultOn: false },
    { id: "cpu_usage", title: "CPU Usage (Aggregate)", source: "samples", key: "cpu_usage_percent", unit: "%", defaultOn: true },
    { id: "cpu_max_core", title: "CPU Max Core", source: "samples", key: "cpu_max_core_percent", unit: "%", defaultOn: true },
    { id: "gpu_temp", title: "GPU Temp", source: "samples", key: "gpu_temp_celsius", unit: "°C", defaultOn: true },
    { id: "cpu_temp", title: "CPU Temp", source: "samples", key: "cpu_temp_celsius", unit: "°C", defaultOn: false },
    { id: "vram_pct", title: "VRAM Used %", source: "samples", key: "vram_used_percent", unit: "%", defaultOn: false },
    { id: "gpu_power", title: "GPU Power", source: "samples", key: "gpu_power_watts", unit: "W", defaultOn: false },
    { id: "ram_pct", title: "System RAM %", source: "samples", key: "ram_used_percent", unit: "%", defaultOn: false },
    { id: "swap_mb", title: "Swap Used", source: "samples", key: "swap_used_mb", unit: "MB", defaultOn: false },
    { id: "proc_rss", title: "Process RSS", source: "samples", key: "process_rss_mb", unit: "MB", defaultOn: false }
  ];

  var KPI_DEFS = [
    { metric: "frames", stat: "fps_avg", label: "FPS Avg", unit: "" },
    { metric: "frames", stat: "fps_1_low", label: "1% Low FPS", unit: "" },
    { metric: "frames", stat: "frametime_p50", label: "Frametime p50", unit: " ms" },
    { metric: "frames", stat: "stutter_count", label: "Stutters", unit: "" },
    { metric: "gpu_usage_percent", stat: "p50", label: "GPU Usage p50", unit: "%" },
    { metric: "gpu_temp_celsius", stat: "p50", label: "GPU Temp p50", unit: " °C" },
    { metric: "cpu_usage_percent", stat: "p50", label: "CPU Usage p50", unit: "%" },
    { metric: "cpu_max_core_percent", stat: "p50", label: "CPU Max Core p50", unit: "%" }
  ];

  var state = {
    idxA: 0,
    idxB: 0,
    showA: true,
    showB: true,
    tableFilter: "all",
    enabledPanels: {},
    zoomStart: 0,
    zoomEnd: 1,
    hoverT: null,
    dragPanel: null,
    dragStartX: 0,
    dragCurrX: 0
  };

  for (var p = 0; p < PANEL_DEFS.length; p++) {
    state.enabledPanels[PANEL_DEFS[p].id] = PANEL_DEFS[p].defaultOn;
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearEl(node) {
    if (node) node.replaceChildren();
  }

  function fmtNum(v, dec, suffix) {
    if (v === null || v === undefined || typeof v !== "number" || !isFinite(v)) {
      return "N/D";
    }
    return v.toFixed(dec === undefined ? 2 : dec) + (suffix || "");
  }

  function fmtSigned(v, dec, suffix) {
    if (v === null || v === undefined || typeof v !== "number" || !isFinite(v)) {
      return "N/D";
    }
    return (v >= 0 ? "+" : "") + v.toFixed(dec === undefined ? 2 : dec) + (suffix || "");
  }

  function getSelectedA() {
    return DATA.sessions_a[state.idxA] || DATA.sessions_a[0];
  }

  function getSelectedB() {
    return DATA.sessions_b[state.idxB] || DATA.sessions_b[0];
  }

  function getSeriesData(sess, def) {
    if (!sess) return null;
    if (def.source === "frames") {
      var fs = sess.frames_series;
      if (!fs || !fs[def.key] || !fs.t_s || fs.t_s.length === 0) return null;
      return { t: fs.t_s, v: fs[def.key], expectedStep: (fs.bin_ms || 1000) / 1000.0 };
    }
    var sm = sess.samples;
    if (!sm || !sm.metrics || !sm.metrics[def.key] || !sm.t_s || sm.t_s.length === 0) return null;
    var vals = sm.metrics[def.key];
    var anyValid = false;
    for (var i = 0; i < vals.length; i++) {
      if (vals[i] !== null && vals[i] !== undefined && isFinite(vals[i])) {
        anyValid = true;
        break;
      }
    }
    if (!anyValid) return null;
    return { t: sm.t_s, v: vals, expectedStep: sm.expected_step_s || 0.25 };
  }

  function maxDurationForSelection() {
    var sA = getSelectedA();
    var sB = getSelectedB();
    var dA = sA ? (sA.duration_ms || 0) / 1000.0 : 0;
    var dB = sB ? (sB.duration_ms || 0) / 1000.0 : 0;
    var m = Math.max(dA, dB);
    for (var i = 0; i < PANEL_DEFS.length; i++) {
      var da = getSeriesData(sA, PANEL_DEFS[i]);
      var db = getSeriesData(sB, PANEL_DEFS[i]);
      if (da && da.t.length > 0) m = Math.max(m, da.t[da.t.length - 1]);
      if (db && db.t.length > 0) m = Math.max(m, db.t[db.t.length - 1]);
    }
    return m > 0 ? m : 1;
  }

  function verdictBadgeClass(verdict) {
    if (verdict === "outside_spread") return "badge warn";
    if (verdict === "within_spread") return "badge ok";
    if (verdict === "insufficient_data") return "badge muted";
    return "badge";
  }

  function contextBadgeClass(status) {
    if (status === "identical") return "badge ok";
    if (status === "indeterminate") return "badge warn";
    if (status === "different") return "badge a";
    return "badge muted";
  }

  function catalogMeta(def) {
    var cat = DATA.metric_catalog || {};
    var info = cat[def.key] || {};
    var unit = info.unit || def.unit || "";
    var source = info.source || (def.source === "frames" ? "frames.csv" : "samples.csv");
    return { unit: unit, source: source };
  }

  function findDiff(metric, stat) {
    var diffs = DATA.metric_diffs || [];
    for (var i = 0; i < diffs.length; i++) {
      if (diffs[i].metric === metric && diffs[i].stat === stat) return diffs[i];
    }
    return null;
  }

  function renderHeader() {
    var title = DATA.display_name && DATA.display_name !== DATA.game_id
      ? DATA.display_name + " (" + DATA.game_id + ")"
      : DATA.game_id;
    document.getElementById("page-title").textContent = "Comparison — " + title;
    document.getElementById("page-subtitle").textContent =
      "mode=" + DATA.mode +
      " | Group A: " + DATA.groups.a.session_count + " session(s)" +
      " | Group B: " + DATA.groups.b.session_count + " session(s)";

    var badges = document.getElementById("header-badges");
    clearEl(badges);
    badges.appendChild(el("span", "badge", "evidence: " + DATA.evidence_level));
    badges.appendChild(el("span", contextBadgeClass(DATA.context_status), "context: " + DATA.context_status));
    if (DATA.included_short_sessions && DATA.included_short_sessions.length > 0) {
      badges.appendChild(el("span", "badge warn", "short sessions included: " + DATA.included_short_sessions.length));
    }
    badges.appendChild(el("span", "badge a", "A: " + DATA.groups.a.session_count));
    badges.appendChild(el("span", "badge b", "B: " + DATA.groups.b.session_count));
  }

  function renderKpis() {
    var grid = document.getElementById("kpi-grid");
    clearEl(grid);
    for (var i = 0; i < KPI_DEFS.length; i++) {
      var def = KPI_DEFS[i];
      var diff = findDiff(def.metric, def.stat);
      var card = el("div", "card kpi-card");
      var top = el("div", "kpi-top");
      top.appendChild(el("span", "kpi-label", def.label));
      if (diff) {
        top.appendChild(el("span", verdictBadgeClass(diff.verdict), diff.verdict));
      } else {
        top.appendChild(el("span", "badge muted", "N/D"));
      }
      card.appendChild(top);

      if (diff && diff.abs_diff !== null && diff.abs_diff !== undefined) {
        var relTxt = diff.rel_diff_pct !== null && diff.rel_diff_pct !== undefined
          ? " (" + fmtSigned(diff.rel_diff_pct, 2, "%") + ")"
          : "";
        card.appendChild(el("div", "kpi-delta", fmtSigned(diff.abs_diff, 2, def.unit) + relTxt));
      } else {
        card.appendChild(el("div", "kpi-delta", "N/D"));
      }

      var ab = el("div", "kpi-ab");
      var aVal = diff && diff.a ? fmtNum(diff.a.median, 2, def.unit) : "N/D";
      var bVal = diff && diff.b ? fmtNum(diff.b.median, 2, def.unit) : "N/D";
      ab.appendChild(el("span", "va", "A " + aVal));
      ab.appendChild(el("span", "", "  vs  "));
      ab.appendChild(el("span", "vb", "B " + bVal));
      card.appendChild(ab);
      grid.appendChild(card);
    }
  }

  function renderContextAndLimits() {
    var ctxEl = document.getElementById("context-diff-container");
    clearEl(ctxEl);
    var diffs = DATA.context_diff || [];
    if (diffs.length === 0) {
      var msg = DATA.context_status === "indeterminate"
        ? "No known differences; context equivalence is indeterminate (see Limits)."
        : "Identical known configuration context.";
      ctxEl.appendChild(el("div", "section-note", msg));
    } else {
      var table = el("table");
      var thead = el("thead");
      var hrow = el("tr");
      hrow.appendChild(el("th", "", "Field"));
      hrow.appendChild(el("th", "", "Group A"));
      hrow.appendChild(el("th", "", "Group B"));
      thead.appendChild(hrow);
      table.appendChild(thead);

      var tbody = el("tbody");
      for (var i = 0; i < diffs.length; i++) {
        var row = el("tr");
        row.appendChild(el("td", "mono", diffs[i].field));
        row.appendChild(el("td", "mono", diffs[i].a !== null && diffs[i].a !== undefined ? diffs[i].a : "N/D"));
        row.appendChild(el("td", "mono", diffs[i].b !== null && diffs[i].b !== undefined ? diffs[i].b : "N/D"));
        tbody.appendChild(row);
      }
      table.appendChild(tbody);
      ctxEl.appendChild(table);
    }

    var limEl = document.getElementById("limits-container");
    clearEl(limEl);
    var limits = DATA.limits || [];
    if (limits.length === 0) {
      limEl.appendChild(el("div", "section-note", "No additional limits recorded."));
    } else {
      var ul = el("ul", "limits-list");
      for (var j = 0; j < limits.length; j++) {
        ul.appendChild(el("li", "", limits[j]));
      }
      limEl.appendChild(ul);
    }
  }

  function renderTableFilters() {
    var wrap = document.getElementById("table-filters");
    clearEl(wrap);
    var defs = [
      { id: "all", label: "All" },
      { id: "frames", label: "Frames" },
      { id: "resources", label: "Resources" },
      { id: "outside", label: "Outside spread" }
    ];
    for (var i = 0; i < defs.length; i++) {
      (function (d) {
        var btn = el("button", "btn" + (state.tableFilter === d.id ? " active" : ""), d.label);
        btn.type = "button";
        btn.addEventListener("click", function () {
          state.tableFilter = d.id;
          renderTableFilters();
          renderMetricTable();
        });
        wrap.appendChild(btn);
      })(defs[i]);
    }
  }

  function renderMetricTable() {
    var container = document.getElementById("metric-table-container");
    clearEl(container);
    var allRows = DATA.metric_diffs || [];
    var rows = [];
    for (var i = 0; i < allRows.length; i++) {
      var r = allRows[i];
      if (state.tableFilter === "frames" && r.metric !== "frames") continue;
      if (state.tableFilter === "resources" && r.metric === "frames") continue;
      if (state.tableFilter === "outside" && r.verdict !== "outside_spread") continue;
      rows.push(r);
    }
    if (rows.length === 0) {
      container.appendChild(el("div", "section-note", "No metrics match the active filter."));
      return;
    }

    var cat = DATA.metric_catalog || {};
    var table = el("table");
    var thead = el("thead");
    var hr = el("tr");
    ["Metric", "Stat", "Source / Unit", "Group A", "Group B", "Delta", "Rel %", "Verdict"].forEach(function (h, idx) {
      hr.appendChild(el("th", idx >= 3 && idx <= 6 ? "num" : "", h));
    });
    thead.appendChild(hr);
    table.appendChild(thead);

    var tbody = el("tbody");
    for (var k = 0; k < rows.length; k++) {
      var row = rows[k];
      var tr = el("tr");
      var meta = cat[row.metric] || {};
      var srcUnit = row.metric === "frames"
        ? "frames.csv"
        : ((meta.source || "samples.csv") + (meta.unit ? " / " + meta.unit : ""));
      tr.appendChild(el("td", "mono", row.metric));
      tr.appendChild(el("td", "mono", row.stat));
      tr.appendChild(el("td", "section-note", srcUnit));
      tr.appendChild(el("td", "num", row.a ? fmtNum(row.a.median, 2) : "N/D"));
      tr.appendChild(el("td", "num", row.b ? fmtNum(row.b.median, 2) : "N/D"));
      tr.appendChild(el("td", "num", fmtSigned(row.abs_diff, 2)));
      tr.appendChild(el("td", "num", fmtSigned(row.rel_diff_pct, 2, "%")));
      var vtd = el("td");
      vtd.appendChild(el("span", verdictBadgeClass(row.verdict), row.verdict));
      tr.appendChild(vtd);
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    container.appendChild(table);
  }

  function populateSelectors() {
    var selA = document.getElementById("select-a");
    var selB = document.getElementById("select-b");
    clearEl(selA);
    clearEl(selB);
    for (var i = 0; i < DATA.sessions_a.length; i++) {
      var optA = el("option", "", DATA.sessions_a[i].session);
      optA.value = String(i);
      selA.appendChild(optA);
    }
    for (var j = 0; j < DATA.sessions_b.length; j++) {
      var optB = el("option", "", DATA.sessions_b[j].session);
      optB.value = String(j);
      selB.appendChild(optB);
    }
    selA.value = String(state.idxA);
    selB.value = String(state.idxB);

    selA.addEventListener("change", function () {
      state.idxA = parseInt(selA.value, 10) || 0;
      renderPanelToggles();
      rebuildCharts();
      renderAllCharts();
      renderSessionDetails();
      updateZoomLabel();
    });
    selB.addEventListener("change", function () {
      state.idxB = parseInt(selB.value, 10) || 0;
      renderPanelToggles();
      rebuildCharts();
      renderAllCharts();
      renderSessionDetails();
      updateZoomLabel();
    });
    document.getElementById("show-a").addEventListener("change", function (ev) {
      state.showA = !!ev.target.checked;
      renderAllCharts();
    });
    document.getElementById("show-b").addEventListener("change", function (ev) {
      state.showB = !!ev.target.checked;
      renderAllCharts();
    });

    var zStart = document.getElementById("zoom-start");
    var zEnd = document.getElementById("zoom-end");
    zStart.addEventListener("input", function () {
      var val = parseInt(zStart.value, 10) / 1000.0;
      state.zoomStart = Math.min(val, state.zoomEnd - 0.01);
      if (state.zoomStart < 0) state.zoomStart = 0;
      zStart.value = String(Math.round(state.zoomStart * 1000));
      updateZoomLabel();
      renderAllCharts();
    });
    zEnd.addEventListener("input", function () {
      var val = parseInt(zEnd.value, 10) / 1000.0;
      state.zoomEnd = Math.max(val, state.zoomStart + 0.01);
      if (state.zoomEnd > 1) state.zoomEnd = 1;
      zEnd.value = String(Math.round(state.zoomEnd * 1000));
      updateZoomLabel();
      renderAllCharts();
    });
    document.getElementById("reset-zoom").addEventListener("click", function () {
      state.zoomStart = 0;
      state.zoomEnd = 1;
      zStart.value = "0";
      zEnd.value = "1000";
      updateZoomLabel();
      renderAllCharts();
    });
  }

  function updateZoomLabel() {
    var maxT = maxDurationForSelection();
    var t0 = state.zoomStart * maxT;
    var t1 = state.zoomEnd * maxT;
    document.getElementById("zoom-label").textContent =
      "+" + t0.toFixed(1) + "s to +" + t1.toFixed(1) + "s";
  }

  function panelHasAnyData(def) {
    return !!(getSeriesData(getSelectedA(), def) || getSeriesData(getSelectedB(), def));
  }

  function renderPanelToggles() {
    var wrap = document.getElementById("panel-toggles");
    clearEl(wrap);
    for (var i = 0; i < PANEL_DEFS.length; i++) {
      (function (def) {
        var hasData = panelHasAnyData(def);
        var lbl = el("label", "toggle-pill" + (hasData ? "" : " disabled"));
        var cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = hasData && !!state.enabledPanels[def.id];
        cb.disabled = !hasData;
        cb.addEventListener("change", function () {
          state.enabledPanels[def.id] = !!cb.checked;
          rebuildCharts();
          renderAllCharts();
        });
        lbl.appendChild(cb);
        lbl.appendChild(document.createTextNode(hasData ? def.title : def.title + " (N/D)"));
        wrap.appendChild(lbl);
      })(PANEL_DEFS[i]);
    }
  }

  var chartCanvases = {};

  function rebuildCharts() {
    var stack = document.getElementById("charts-stack");
    clearEl(stack);
    chartCanvases = {};
    var sA = getSelectedA();
    var sB = getSelectedB();
    var anyVisible = false;

    for (var i = 0; i < PANEL_DEFS.length; i++) {
      (function (def) {
        if (!state.enabledPanels[def.id] || !panelHasAnyData(def)) return;
        anyVisible = true;
        var card = el("div", "chart-card");
        var head = el("div", "chart-head");
        var titleWrap = el("div", "chart-title-wrap");
        titleWrap.appendChild(el("span", "chart-title", def.title));
        var meta = catalogMeta(def);
        titleWrap.appendChild(el("span", "chart-source", meta.source + (meta.unit ? " · " + meta.unit : "")));
        head.appendChild(titleWrap);

        var right = el("div", "chart-right");
        var legA = el("span", "legend-item");
        legA.appendChild(el("span", "dot a"));
        legA.appendChild(document.createTextNode(sA ? sA.session : "A"));
        var legB = el("span", "legend-item");
        legB.appendChild(el("span", "dot b"));
        legB.appendChild(document.createTextNode(sB ? sB.session : "B"));
        right.appendChild(legA);
        right.appendChild(legB);

        var exportBtn = el("button", "btn", "Export PNG");
        exportBtn.type = "button";
        exportBtn.addEventListener("click", function () {
          exportPanelPng(def);
        });
        right.appendChild(exportBtn);
        head.appendChild(right);
        card.appendChild(head);

        var canvas = document.createElement("canvas");
        canvas.className = "chart-canvas";
        canvas.addEventListener("mousemove", function (ev) {
          var rect = canvas.getBoundingClientRect();
          var plotLeft = 58;
          var plotRight = rect.width - 14;
          var x = ev.clientX - rect.left;
          if (state.dragPanel === def.id) {
            state.dragCurrX = x;
            renderAllCharts();
            return;
          }
          if (plotRight <= plotLeft || x < plotLeft || x > plotRight) {
            state.hoverT = null;
          } else {
            var maxT = maxDurationForSelection();
            var tMin = state.zoomStart * maxT;
            var tMax = state.zoomEnd * maxT;
            state.hoverT = tMin + ((x - plotLeft) / (plotRight - plotLeft)) * (tMax - tMin);
          }
          updateInspector();
          renderAllCharts();
        });
        canvas.addEventListener("mouseleave", function () {
          if (state.dragPanel === null) {
            state.hoverT = null;
            updateInspector();
            renderAllCharts();
          }
        });
        canvas.addEventListener("mousedown", function (ev) {
          var rect = canvas.getBoundingClientRect();
          state.dragPanel = def.id;
          state.dragStartX = ev.clientX - rect.left;
          state.dragCurrX = state.dragStartX;
        });

        card.appendChild(canvas);
        stack.appendChild(card);
        chartCanvases[def.id] = { canvas: canvas, def: def };
      })(PANEL_DEFS[i]);
    }

    if (!anyVisible) {
      stack.appendChild(el("div", "card section-note", "No panels selected or available for the chosen sessions."));
    }
  }

  window.addEventListener("mouseup", function () {
    if (state.dragPanel === null) return;
    var entry = chartCanvases[state.dragPanel];
    state.dragPanel = null;
    if (!entry) {
      renderAllCharts();
      return;
    }
    var rect = entry.canvas.getBoundingClientRect();
    var plotLeft = 58;
    var plotRight = rect.width - 14;
    var x0 = Math.max(plotLeft, Math.min(state.dragStartX, state.dragCurrX));
    var x1 = Math.min(plotRight, Math.max(state.dragStartX, state.dragCurrX));
    if (plotRight > plotLeft && (x1 - x0) > 12) {
      var frac0 = (x0 - plotLeft) / (plotRight - plotLeft);
      var frac1 = (x1 - plotLeft) / (plotRight - plotLeft);
      var span = state.zoomEnd - state.zoomStart;
      var nextStart = state.zoomStart + frac0 * span;
      var nextEnd = state.zoomStart + frac1 * span;
      if (nextEnd - nextStart >= 0.01) {
        state.zoomStart = nextStart;
        state.zoomEnd = nextEnd;
        document.getElementById("zoom-start").value = String(Math.round(nextStart * 1000));
        document.getElementById("zoom-end").value = String(Math.round(nextEnd * 1000));
        updateZoomLabel();
      }
    }
    renderAllCharts();
  });

  function nearestValue(series, targetT) {
    if (!series || !series.t || series.t.length === 0) return null;
    var tArr = series.t;
    var vArr = series.v;
    var tol = Math.max(2.0, (series.expectedStep || 0.25) * 3.0);
    if (targetT < tArr[0] - tol || targetT > tArr[tArr.length - 1] + tol) return null;
    var lo = 0;
    var hi = tArr.length - 1;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (tArr[mid] < targetT) lo = mid + 1;
      else hi = mid;
    }
    var bestIdx = lo;
    if (lo > 0 && Math.abs(tArr[lo - 1] - targetT) <= Math.abs(tArr[lo] - targetT)) {
      bestIdx = lo - 1;
    }
    if (Math.abs(tArr[bestIdx] - targetT) > tol) return null;
    var val = vArr[bestIdx];
    return val === null || val === undefined || !isFinite(val) ? null : val;
  }

  function updateInspector() {
    var box = document.getElementById("hover-inspector");
    clearEl(box);
    if (state.hoverT === null) {
      box.appendChild(el("span", "inspector-muted", "Hover any chart to inspect synchronized A vs B values; drag horizontally to zoom."));
      return;
    }
    box.appendChild(el("span", "inspector-time", "t = +" + state.hoverT.toFixed(2) + "s"));
    var sA = getSelectedA();
    var sB = getSelectedB();
    for (var i = 0; i < PANEL_DEFS.length; i++) {
      var def = PANEL_DEFS[i];
      if (!state.enabledPanels[def.id] || !panelHasAnyData(def)) continue;
      var vA = state.showA ? nearestValue(getSeriesData(sA, def), state.hoverT) : null;
      var vB = state.showB ? nearestValue(getSeriesData(sB, def), state.hoverT) : null;
      var deltaStr = (vA !== null && vB !== null) ? " (Δ " + fmtSigned(vB - vA, 1) + ")" : "";
      var txt = def.title + ": A=" + fmtNum(vA, 1) + " / B=" + fmtNum(vB, 1) + deltaStr;
      box.appendChild(el("span", "", txt));
    }
  }

  function drawLineWithGaps(ctx, series, color, tMin, tMax, yMin, yMax, plotLeft, plotTop, plotW, plotH, shadeGaps) {
    if (!series || series.t.length === 0) return;
    var tArr = series.t;
    var vArr = series.v;
    var gapThreshold = Math.max(1.5, (series.expectedStep || 0.25) * 3.5);
    var spanT = Math.max(1e-6, tMax - tMin);
    var spanY = Math.max(1e-6, yMax - yMin);

    if (shadeGaps) {
      ctx.fillStyle = "rgba(147, 161, 184, 0.08)";
      var prevValidT = null;
      for (var g = 0; g < tArr.length; g++) {
        var gv = vArr[g];
        var gt = tArr[g];
        if (gv === null || gv === undefined || !isFinite(gv)) continue;
        if (prevValidT !== null && (gt - prevValidT) > gapThreshold) {
          var gx0 = plotLeft + ((Math.max(tMin, prevValidT) - tMin) / spanT) * plotW;
          var gx1 = plotLeft + ((Math.min(tMax, gt) - tMin) / spanT) * plotW;
          if (gx1 > gx0) ctx.fillRect(gx0, plotTop, gx1 - gx0, plotH);
        }
        prevValidT = gt;
      }
    }

    ctx.strokeStyle = color;
    ctx.lineWidth = 1.8;
    ctx.beginPath();
    var drawing = false;
    var lastT = null;
    for (var i = 0; i < tArr.length; i++) {
      var t = tArr[i];
      var v = vArr[i];
      if (v === null || v === undefined || !isFinite(v) || t < tMin || t > tMax) {
        drawing = false;
        continue;
      }
      if (lastT !== null && (t - lastT) > gapThreshold) {
        drawing = false;
      }
      var x = plotLeft + ((t - tMin) / spanT) * plotW;
      var y = plotTop + plotH - ((v - yMin) / spanY) * plotH;
      if (!drawing) {
        ctx.moveTo(x, y);
        drawing = true;
      } else {
        ctx.lineTo(x, y);
      }
      lastT = t;
    }
    ctx.stroke();
  }

  function renderAllCharts() {
    var sA = getSelectedA();
    var sB = getSelectedB();
    var maxT = maxDurationForSelection();
    var tMin = state.zoomStart * maxT;
    var tMax = Math.max(tMin + 0.5, state.zoomEnd * maxT);
    var dpr = window.devicePixelRatio || 1;

    var ids = Object.keys(chartCanvases);
    for (var idx = 0; idx < ids.length; idx++) {
      var entry = chartCanvases[ids[idx]];
      var canvas = entry.canvas;
      var def = entry.def;
      var cssW = Math.max(300, canvas.clientWidth || 800);
      var cssH = 170;
      canvas.width = Math.round(cssW * dpr);
      canvas.height = Math.round(cssH * dpr);

      var ctx = canvas.getContext("2d");
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.fillStyle = "#171d27";
      ctx.fillRect(0, 0, cssW, cssH);

      var plotLeft = 58;
      var plotTop = 10;
      var plotRight = cssW - 14;
      var plotBottom = cssH - 24;
      var plotW = Math.max(10, plotRight - plotLeft);
      var plotH = Math.max(10, plotBottom - plotTop);

      var serA = state.showA ? getSeriesData(sA, def) : null;
      var serB = state.showB ? getSeriesData(sB, def) : null;

      var yMin = Infinity;
      var yMax = -Infinity;
      [serA, serB].forEach(function (ser) {
        if (!ser) return;
        for (var i = 0; i < ser.t.length; i++) {
          var t = ser.t[i];
          var v = ser.v[i];
          if (t < tMin || t > tMax || v === null || v === undefined || !isFinite(v)) continue;
          if (v < yMin) yMin = v;
          if (v > yMax) yMax = v;
        }
      });

      if (!isFinite(yMin) || !isFinite(yMax)) {
        ctx.fillStyle = "#93a1b8";
        ctx.font = "12px ui-monospace, monospace";
        ctx.fillText("No valid data in zoomed interval", plotLeft + 12, plotTop + plotH / 2);
        continue;
      }

      if (yMin === yMax) {
        yMin = yMin - 1;
        yMax = yMax + 1;
      } else {
        var pad = (yMax - yMin) * 0.08;
        yMin = Math.max(0, yMin - pad);
        yMax = yMax + pad;
      }

      ctx.strokeStyle = "#2b3547";
      ctx.lineWidth = 1;
      ctx.font = "11px ui-monospace, monospace";
      ctx.fillStyle = "#93a1b8";
      ctx.textAlign = "right";
      ctx.textBaseline = "middle";
      for (var yTick = 0; yTick <= 4; yTick++) {
        var frac = yTick / 4;
        var yy = plotTop + plotH - frac * plotH;
        var yVal = yMin + frac * (yMax - yMin);
        ctx.beginPath();
        ctx.moveTo(plotLeft, yy);
        ctx.lineTo(plotRight, yy);
        ctx.stroke();
        ctx.fillText(yVal.toFixed(yVal >= 100 ? 0 : 1), plotLeft - 7, yy);
      }

      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      for (var xTick = 0; xTick <= 5; xTick++) {
        var xf = xTick / 5;
        var xx = plotLeft + xf * plotW;
        var xv = tMin + xf * (tMax - tMin);
        ctx.fillText("+" + xv.toFixed(0) + "s", xx, plotBottom + 6);
      }

      if (serA) drawLineWithGaps(ctx, serA, "#4fa3ff", tMin, tMax, yMin, yMax, plotLeft, plotTop, plotW, plotH, true);
      if (serB) drawLineWithGaps(ctx, serB, "#ff9a52", tMin, tMax, yMin, yMax, plotLeft, plotTop, plotW, plotH, false);

      if (state.dragPanel === def.id) {
        var dx0 = Math.max(plotLeft, Math.min(state.dragStartX, state.dragCurrX));
        var dx1 = Math.min(plotRight, Math.max(state.dragStartX, state.dragCurrX));
        ctx.fillStyle = "rgba(79, 163, 255, 0.18)";
        ctx.fillRect(dx0, plotTop, Math.max(0, dx1 - dx0), plotH);
      }

      if (state.hoverT !== null && state.hoverT >= tMin && state.hoverT <= tMax) {
        var hx = plotLeft + ((state.hoverT - tMin) / (tMax - tMin)) * plotW;
        ctx.strokeStyle = "rgba(230, 237, 247, 0.55)";
        ctx.setLineDash([4, 4]);
        ctx.beginPath();
        ctx.moveTo(hx, plotTop);
        ctx.lineTo(hx, plotBottom);
        ctx.stroke();
        ctx.setLineDash([]);
      }
    }
  }

  function exportPanelPng(def) {
    var entry = chartCanvases[def.id];
    if (!entry) return;
    var src = entry.canvas;
    var out = document.createElement("canvas");
    var padTop = 34;
    out.width = src.width;
    out.height = src.height + padTop;
    var ctx = out.getContext("2d");
    ctx.fillStyle = "#171d27";
    ctx.fillRect(0, 0, out.width, out.height);
    ctx.fillStyle = "#e6edf7";
    ctx.font = "bold 14px system-ui, sans-serif";
    var sA = getSelectedA();
    var sB = getSelectedB();
    ctx.fillText(
      def.title + " — A: " + (sA ? sA.session : "N/D") + " vs B: " + (sB ? sB.session : "N/D"),
      14,
      21
    );
    ctx.drawImage(src, 0, padTop);
    var link = document.createElement("a");
    link.download = "comparison_" + def.id + ".png";
    link.href = out.toDataURL("image/png");
    link.click();
  }

  function buildSessionDetailCard(label, badgeClass, sess) {
    var card = el("div", "card");
    var titleRow = el("div", "kpi-top");
    titleRow.appendChild(el("h2", "", label));
    titleRow.appendChild(el("span", badgeClass, sess ? sess.session : "N/D"));
    card.appendChild(titleRow);
    if (!sess) {
      card.appendChild(el("div", "section-note", "No session selected."));
      return card;
    }

    var kv = el("div", "kv-list");
    function addKv(k, v) {
      kv.appendChild(el("div", "kv-key", k));
      kv.appendChild(el("div", "kv-val", v));
    }
    addKv("Duration", fmtNum((sess.duration_ms || 0) / 1000.0, 1, " s") + " (" + (sess.sample_count || 0) + " samples)");
    if (sess.display && sess.display.connector) {
      var dTxt = sess.display.connector + (sess.display.resolution ? " · " + sess.display.resolution : "");
      if (sess.display.max_refresh_hz !== undefined && sess.display.max_refresh_hz !== null) {
        dTxt += " @ " + fmtNum(sess.display.max_refresh_hz, 2, " Hz max");
      }
      addKv("Display", dTxt);
    }
    addKv("Compat tool", (sess.fingerprint && sess.fingerprint.compat_tool) || "N/D");
    addKv("Driver", (sess.fingerprint && sess.fingerprint.gpu_driver) || "N/D");
    var tagKeys = Object.keys(sess.tags || {}).sort();
    addKv("Tags", tagKeys.length > 0 ? tagKeys.map(function (k) { return k + "=" + sess.tags[k]; }).join(", ") : "none");

    var so = sess.engine_self_overhead;
    if (so) {
      addKv("Engine CPU", fmtNum(so.cpu_percent_of_wall, 3, "%") + " (" + fmtNum(so.total_cpu_ms, 2, " ms") + ")");
      addKv("Engine RAM", "RSS " + fmtNum(so.rss_mb, 2, " MB") + ", peak " + fmtNum(so.peak_rss_mb, 2, " MB"));
    } else {
      addKv("Engine self-overhead", "N/D");
    }
    var wt = sess.write_timing;
    if (wt) {
      addKv("CSV write+flush", "avg " + fmtNum(wt.avg_duration_us, 1, " us") + ", max " + fmtNum(wt.max_duration_us, 1, " us"));
    }
    var nvml = sess.nvml_summary;
    if (nvml && nvml.valid_samples > 0) {
      addKv("NVML thermal bits", nvml.thermal_samples + "/" + nvml.valid_samples + " samples");
    } else {
      addKv("NVML throttle", "N/D");
    }
    card.appendChild(kv);

    var fHead = el("h3", "mt-10", "Findings (R1–R6)");
    card.appendChild(fHead);
    var findings = sess.findings || [];
    if (findings.length === 0) {
      card.appendChild(el("div", "section-note", "No findings triggered."));
    } else {
      for (var i = 0; i < findings.length; i++) {
        var f = findings[i];
        var box = el("div", "finding-item");
        var fh = el("div", "finding-head");
        fh.appendChild(el("span", "", f.rule + ": " + f.hypothesis));
        fh.appendChild(el("span", "badge muted", f.confidence));
        box.appendChild(fh);
        box.appendChild(el("div", "section-note", "+" + fmtNum(f.rel_start_s, 1, "s") + " to +" + fmtNum(f.rel_end_s, 1, "s")));
        card.appendChild(box);
      }
    }
    return card;
  }

  function renderSessionDetails() {
    var grid = document.getElementById("session-details-grid");
    clearEl(grid);
    grid.appendChild(buildSessionDetailCard("Selected Session A", "badge a", getSelectedA()));
    grid.appendChild(buildSessionDetailCard("Selected Session B", "badge b", getSelectedB()));
  }

  renderHeader();
  renderKpis();
  renderContextAndLimits();
  renderTableFilters();
  renderMetricTable();
  populateSelectors();
  updateZoomLabel();
  renderPanelToggles();
  rebuildCharts();
  renderAllCharts();
  renderSessionDetails();

  window.addEventListener("resize", renderAllCharts);
})();
</script>
</body>
</html>
"""


def _build_compact_session_payload(
    session: Session,
    *,
    max_sample_points: int = DEFAULT_MAX_SAMPLE_POINTS,
    target_frame_bins: int = DEFAULT_FRAME_BINS,
) -> dict[str, Any]:
    analysis = analyze_session(session)
    overview = analysis["overview"]
    fingerprint = config_fingerprint(session)
    window = session_time_window(session)
    base_ms = (
        session.timestamps_ms[0]
        if session.timestamps_ms
        else (window[0] if window is not None else 0)
    )

    scoped_frames, _ = _sanitize_session_frames(session)
    frames_summary = overview.get("frames")

    findings_out = [
        {
            "rule": f["rule"],
            "hypothesis": f["hypothesis"],
            "confidence": f["confidence"],
            "rel_start_s": round((f["start_ms"] - base_ms) / 1000.0, 3),
            "rel_end_s": round((f["end_ms"] - base_ms) / 1000.0, 3),
        }
        for f in analysis.get("findings", [])
    ]

    meta = session.metadata if isinstance(session.metadata, dict) else {}
    sys_meta = meta.get("system") if isinstance(meta.get("system"), dict) else {}
    return {
        "session": session.session_id,
        "base_timestamp_ms": base_ms,
        "duration_ms": overview["duration_ms"],
        "sample_count": overview["sample_count"],
        "is_short": overview["is_short"],
        "display": sys_meta.get("display") if isinstance(sys_meta.get("display"), dict) else None,
        "fingerprint": {
            "gpu_driver": fingerprint.gpu_driver,
            "kernel": fingerprint.kernel,
            "distro": fingerprint.distro,
            "compat_tool": fingerprint.compat_tool,
        },
        "tags": dict(session.tags),
        "overview_metrics": overview["metrics"],
        "overview_frames": frames_summary,
        "engine_self_overhead": meta.get("engine_self_overhead"),
        "write_timing": meta.get("write_timing"),
        "rule_status": analysis.get("rule_status", []),
        "findings": findings_out,
        "nvml_summary": _summarize_nvml_reasons(session),
        "samples": _downsample_samples(
            session,
            base_ms,
            max_sample_points=max_sample_points,
            target_buckets=DEFAULT_SAMPLE_BUCKETS,
        ),
        "frames_series": _bin_frames_series(
            scoped_frames,
            frames_summary,
            base_ms,
            target_bins=target_frame_bins,
        ),
    }


def build_comparison_html_payload(
    comparison_report: dict[str, Any],
    sessions_a: list[Session],
    sessions_b: list[Session],
    *,
    max_sample_points: int = DEFAULT_MAX_SAMPLE_POINTS,
    target_frame_bins: int = DEFAULT_FRAME_BINS,
) -> dict[str, Any]:
    """Assemble the complete JSON payload embedded in the HTML comparison report."""
    mode = comparison_report.get("mode")
    if mode not in ("pair", "configs"):
        raise ValueError(f"HTML comparison supports 'pair' or 'configs' mode, got {mode!r}.")
    if not sessions_a or not sessions_b:
        raise ValueError("Both sessions_a and sessions_b must contain at least one session.")

    return {
        "schema_version": comparison_report.get("schema_version", 1),
        "mode": mode,
        "game_id": comparison_report["game_id"],
        "display_name": comparison_report["display_name"],
        "evidence_level": comparison_report["evidence_level"],
        "context_status": comparison_report.get("context_status", "unknown"),
        "context_details": comparison_report.get("context_details"),
        "context_diff": comparison_report.get("context_diff", []),
        "included_short_sessions": comparison_report.get("included_short_sessions", []),
        "excluded_short_sessions": comparison_report.get("excluded_short_sessions", []),
        "groups": comparison_report["groups"],
        "metric_diffs": comparison_report.get("metric_diffs", []),
        "limits": comparison_report.get("limits", []),
        "sessions_a": [
            _build_compact_session_payload(
                s,
                max_sample_points=max_sample_points,
                target_frame_bins=target_frame_bins,
            )
            for s in sessions_a
        ],
        "sessions_b": [
            _build_compact_session_payload(
                s,
                max_sample_points=max_sample_points,
                target_frame_bins=target_frame_bins,
            )
            for s in sessions_b
        ],
        "metric_catalog": _METRIC_CATALOG,
        "nvml_bits": _NVML_THROTTLE_LEGEND,
    }


def render_comparison_html(
    comparison_report: dict[str, Any],
    sessions_a: list[Session],
    sessions_b: list[Session],
) -> str:
    """Render a self-contained offline interactive HTML comparison string."""
    payload = build_comparison_html_payload(comparison_report, sessions_a, sessions_b)
    label = comparison_report.get("display_name") or comparison_report.get("game_id") or "Comparison"
    title = html.escape(f"Telemetry Comparison — {label}", quote=True)
    safe_json = _safe_json_for_html(payload)
    return _COMPARISON_HTML_TEMPLATE.replace("__TITLE__", title).replace("__DATA_JSON__", safe_json)


def default_comparison_html_path(
    session_a: Session,
    session_b: Session,
    output_dir: Path,
) -> Path:
    """Return the default HTML comparison output path for a pair of sessions."""
    safe_gid = re.sub(r"[^A-Za-z0-9_.-]", "_", game_id(session_a).game_id) or "unknown"
    safe_a = re.sub(r"[^A-Za-z0-9_.-]", "_", session_a.session_id) or "a"
    safe_b = re.sub(r"[^A-Za-z0-9_.-]", "_", session_b.session_id) or "b"
    return output_dir / f"{safe_gid}_{safe_a}_vs_{safe_b}.html"


def write_comparison_html(
    comparison_report: dict[str, Any],
    sessions_a: list[Session],
    sessions_b: list[Session],
    output_path: str | Path,
) -> Path:
    """Render and atomically write the self-contained HTML comparison report."""
    target = Path(output_path)
    if target.parent:
        target.parent.mkdir(parents=True, exist_ok=True)
    rendered = render_comparison_html(comparison_report, sessions_a, sessions_b)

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
        description="Generate a self-contained interactive HTML comparison report for two sessions."
    )
    parser.add_argument("session_a", help="path to session A folder or samples CSV")
    parser.add_argument("session_b", help="path to session B folder or samples CSV")
    parser.add_argument(
        "-o",
        "--output",
        help="output HTML file path (default: <sessions-dir>/_comparisons/<game>_<a>_vs_<b>.html)",
    )
    parser.add_argument(
        "--sessions-dir",
        default="sessions",
        help="root directory used for default output path (default: sessions)",
    )
    parser.add_argument(
        "--include-short",
        action="store_true",
        help="allow comparing short sessions (< 5 min)",
    )
    args = parser.parse_args(argv)

    sessions_dir = Path(args.sessions_dir)
    try:
        session_a = load_session(args.session_a, sessions_dir=sessions_dir)
        session_b = load_session(args.session_b, sessions_dir=sessions_dir)
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError) as exc:
        sys.exit(str(exc))

    if session_a.samples_path.resolve() == session_b.samples_path.resolve():
        sys.exit(f"Cannot compare a session with itself: '{session_a.samples_path}'.")

    gid_a = game_id(session_a).game_id
    gid_b = game_id(session_b).game_id
    if gid_a != gid_b:
        sys.exit(f"Cannot compare sessions from different games: '{gid_a}' vs '{gid_b}'.")

    short_ids = [
        s.session_id for s in (session_a, session_b) if compute_overview(s)["is_short"]
    ]
    if short_ids and not args.include_short:
        joined = ", ".join(short_ids)
        sys.exit(
            f"Short session(s) (< 5 min) cannot be compared by default ({joined}); "
            "pass --include-short to override."
        )

    try:
        report = compare_groups(
            [session_a],
            [session_b],
            mode="pair",
            include_short=args.include_short,
        )
    except ValueError as exc:
        sys.exit(str(exc))

    output_path = (
        Path(args.output)
        if args.output
        else default_comparison_html_path(session_a, session_b, sessions_dir / "_comparisons")
    )
    out_path = write_comparison_html(report, [session_a], [session_b], output_path=output_path)
    print(f"Wrote {out_path} ({out_path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
