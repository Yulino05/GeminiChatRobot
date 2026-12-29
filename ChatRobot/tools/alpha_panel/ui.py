"""MUAI Local Alpha 控制面板纯离线前端模板渲染器。

职责：
- 使用纯标准库生成单文件、100% 离线的 HTML5 + 内联 CSS + 原生 JS「星光陪伴」风格控制面板。
- 提供全部 5 个 Alpha 视图分区：总控与状态、实时日志、配置中心、记忆审批入口、时间线与自检摘要。
- 所有前端请求仅访问本机 `/api/*` JSON 接口并附带 CSRF 校验头；敏感配置字段默认留空且严禁回写掩码占位符。

明确不负责：
- 不启动 HTTP 服务、不调用 Supervisor IPC、不读写 `.env` 或任何 SQLite 数据库。
- 不引入任何外网 CDN、第三方前端框架或构建工具链。

对外入口：
- `PANEL_CSRF_HEADER`、`PANEL_CSRF_VALUE`、`SENSITIVE_MASK_PLACEHOLDER`、`PANEL_SECTIONS`、`render_alpha_panel_html`
"""

from __future__ import annotations

import html
import json

from tools.alpha_panel.theme import (
    ORBIT_RINGS_SVG,
    SHIELD_ICON_SVG,
    STAR_EMBLEM_SVG,
    STARLIGHT_THEME_CSS,
    TAB_ICONS,
    WAVE_ICON_SVG,
)

PANEL_CSRF_HEADER = "X-MUAI-Panel"
PANEL_CSRF_VALUE = "1"
SENSITIVE_MASK_PLACEHOLDER = "********"

PANEL_SECTIONS: tuple[tuple[str, str], ...] = (
    ("overview", "总控与状态"),
    ("logs", "实时日志"),
    ("config", "配置中心"),
    ("memory-approvals", "记忆审批入口"),
    ("timeline-health", "时间线与自检摘要"),
)

_JS_TEMPLATE = """
(() => {
  "use strict";
  const CSRF_HEADER = __CSRF_HEADER__;
  const CSRF_VALUE = __CSRF_VALUE__;
  const MASK_PLACEHOLDER = __MASK_PLACEHOLDER__;
  const state = { logs: [], logTimer: null, configSchema: [], configValues: {} };
  const $ = (id) => document.getElementById(id);

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function showError(code, message) {
    $("error-banner-text").textContent = "[" + (code || "error") + "] " + (message || "请求失败");
    $("error-banner").classList.remove("hidden");
  }

  function updatePendingRestart(pending) {
    $("pending-restart-banner").classList.toggle("hidden", !pending);
  }

  async function apiRequest(path, options) {
    const opts = options || {};
    const method = opts.method || "GET";
    const headers = {};
    headers[CSRF_HEADER] = CSRF_VALUE;
    if (method !== "GET") headers["Content-Type"] = "application/json";
    try {
      const resp = await fetch(path, {
        method,
        headers,
        body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
        credentials: "same-origin",
      });
      const data = await resp.json();
      if (!resp.ok || data.ok === false) {
        const err = data.error || {};
        showError(err.code || ("http_" + resp.status), err.message || "服务返回错误");
        return null;
      }
      $("error-banner").classList.add("hidden");
      return data.result !== undefined ? data.result : data;
    } catch (err) {
      showError("network_error", err && err.message ? err.message : "无法连接本机面板服务");
      return null;
    }
  }

  function renderStatus(data) {
    if (!data) {
      $("companion-caption").textContent = "等待连接到本机 Supervisor · 请先启动守护进程";
      $("companion-headline").textContent = "本机守护未连接";
      $("companion-tip-status").textContent = "当前状态：未检测到运行中的 Supervisor 发现文件";
      return;
    }
    const upper = String(data.state || "UNKNOWN").toUpperCase();
    const badge = $("status-badge");
    badge.className = upper === "RUNNING" ? "badge running"
      : (upper === "FAILED" || upper === "CRASHED") ? "badge failed"
      : (upper === "STARTING" || upper === "STOPPING" || upper === "RESTART_BACKOFF") ? "badge warn"
      : "badge";
    const statusLabels = {
      RUNNING: "在线中 · RUNNING",
      STOPPED: "待机中 · STOPPED",
      STARTING: "唤醒中 · STARTING",
      STOPPING: "收口中 · STOPPING",
      RESTART_BACKOFF: "退避重试 · BACKOFF",
      FAILED: "异常停机 · FAILED",
      CRASHED: "进程异常 · CRASHED",
    };
    badge.textContent = statusLabels[upper] || (data.state || "UNKNOWN");
    $("metric-pid").textContent = data.pid != null ? String(data.pid) : "-";
    $("metric-child-pid").textContent = data.child_pid != null ? String(data.child_pid) : "-";
    $("metric-crash-count").textContent = data.crash_count != null ? String(data.crash_count) : "0";
    $("metric-pending").textContent = data.pending_restart ? "是" : "否";
    if (upper === "RUNNING") {
      $("companion-caption").textContent = "随时在线陪伴 · 窗台守候中";
      $("companion-headline").textContent = "MUAI 正在稳定运行";
      $("companion-tip-status").textContent = data.pending_restart
        ? "当前状态：运行中（有待生效配置，请点击重启）✦"
        : "当前状态：已接入本机 Supervisor，运行状态良好 ✦";
    } else if (upper === "FAILED" || upper === "CRASHED") {
      $("companion-caption").textContent = "达到崩溃保护上限 · 需要人工确认恢复";
      $("companion-headline").textContent = "等待你查看日志并重启";
      $("companion-tip-status").textContent = "当前状态：已暂停自动拉起，请先查看「实时日志」排查原因";
    } else {
      $("companion-caption").textContent = "随时准备连线 · 窗台待命中";
      $("companion-headline").textContent = "点击下方按钮启动 MUAI";
      $("companion-tip-status").textContent = "当前状态：Supervisor 已就绪，随时可一键拉起主进程 ✦";
    }
    updatePendingRestart(Boolean(data.pending_restart));
  }

  async function loadStatus() { renderStatus(await apiRequest("/api/status")); }
  async function runAction(path) { renderStatus(await apiRequest(path, { method: "POST", body: {} })); }

  function renderLogs() {
    const level = $("log-level-filter").value;
    const box = $("log-list");
    box.replaceChildren();
    const filtered = state.logs.filter((x) => level === "ALL" || String(x.level || "").toUpperCase() === level);
    if (!filtered.length) { box.appendChild(el("div", "note", "暂无符合条件的脱敏日志。")); return; }
    filtered.forEach((item) => {
      const row = el("div", "log-row");
      const lvl = String(item.level || "INFO").toUpperCase();
      row.appendChild(el("span", "log-lvl " + lvl, "[" + lvl + "]"));
      row.appendChild(document.createTextNode(" " + String(item.message || "")));
      box.appendChild(row);
    });
  }

  async function loadLogs() {
    const res = await apiRequest("/api/logs");
    if (!res) return;
    state.logs = Array.isArray(res.items) ? res.items : [];
    renderLogs();
  }

  function formatAllowed(spec) {
    if (spec.allowed_range_or_values) return String(spec.allowed_range_or_values);
    if (Array.isArray(spec.allowed) && spec.allowed.length) return spec.allowed.join(" | ");
    const parts = [];
    if (spec.minimum != null) parts.push("min=" + spec.minimum);
    if (spec.maximum != null) parts.push("max=" + spec.maximum);
    return parts.length ? parts.join(", ") : "不限";
  }

  function renderConfigForm() {
    const container = $("config-groups");
    container.replaceChildren();
    const groups = new Map();
    state.configSchema.forEach((spec) => {
      const g = spec.group ? String(spec.group)
        : (spec.sensitive || spec.secret) ? "敏感凭证（需重启）"
        : spec.restart_required ? "连接与核心参数（需重启）" : "运行行为参数（可热重载）";
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(spec);
    });
    groups.forEach((specs, groupName) => {
      const wrap = el("div", "cfg-group");
      wrap.appendChild(el("h3", "", groupName));
      specs.forEach((spec) => {
        const valEntry = state.configValues[spec.key] || {};
        const isSensitive = Boolean(spec.sensitive || spec.secret || valEntry.is_sensitive);
        const hotReload = spec.hot_reload_supported !== undefined
          ? Boolean(spec.hot_reload_supported) : !Boolean(spec.restart_required);
        const field = el("div", "cfg-field");
        const head = el("div", "cfg-head");
        head.appendChild(el("span", "cfg-key", spec.key));
        const meta = [
          "类型: " + (spec.value_type || "string"),
          "默认: " + (spec.default !== undefined && spec.default !== "" ? spec.default : "(空)"),
          "范围: " + formatAllowed(spec),
          spec.restart_required ? "需重启生效" : (hotReload ? "支持热重载" : "启动生效"),
        ];
        head.appendChild(el("span", "cfg-meta", meta.join(" · ")));
        field.appendChild(head);
        if (isSensitive) {
          const msg = valEntry.has_value
            ? "当前状态：已配置（掩码 " + (valEntry.masked || MASK_PLACEHOLDER) + "）；留空保持原值不修改。"
            : "当前状态：未配置；如需设置请输入新值。";
          field.appendChild(el("div", "cfg-meta", msg));
        }
        let input;
        if (!isSensitive && Array.isArray(spec.allowed) && spec.allowed.length) {
          input = el("select", "cfg-input");
          spec.allowed.forEach((optVal) => {
            const opt = el("option", "", optVal);
            opt.value = optVal;
            if (String(valEntry.value ?? spec.default ?? "") === String(optVal)) opt.selected = true;
            input.appendChild(opt);
          });
        } else {
          input = el("input", "cfg-input");
          input.type = isSensitive ? "password" : "text";
          input.autocomplete = "off";
          if (isSensitive) {
            input.value = "";
            input.placeholder = valEntry.has_value
              ? "已配置(" + MASK_PLACEHOLDER + ")，输入新值才覆盖" : "输入新值（留空不提交）";
          } else {
            input.value = valEntry.value != null ? String(valEntry.value) : String(spec.default || "");
          }
        }
        input.dataset.key = spec.key;
        input.dataset.sensitive = isSensitive ? "1" : "0";
        field.appendChild(input);
        wrap.appendChild(field);
      });
      container.appendChild(wrap);
    });
  }

  async function loadConfig() {
    const res = await apiRequest("/api/config");
    if (!res) return;
    state.configSchema = Array.isArray(res.schema) ? res.schema : [];
    state.configValues = res.values && typeof res.values === "object" ? res.values : {};
    renderConfigForm();
  }

  async function saveConfig(event) {
    event.preventDefault();
    const values = {};
    document.querySelectorAll("#config-groups .cfg-input").forEach((input) => {
      const key = input.dataset.key;
      if (input.dataset.sensitive === "1") {
        const trimmed = input.value.trim();
        if (!trimmed || trimmed === MASK_PLACEHOLDER) return;
        values[key] = trimmed;
      } else {
        values[key] = input.value;
      }
    });
    const res = await apiRequest("/api/config", { method: "POST", body: { values } });
    if (!res) return;
    const needRestart = Boolean(res.restart_required || res.pending_restart);
    const notice = $("config-save-notice");
    notice.textContent = needRestart
      ? "配置已保存并生成备份。包含需重启生效的字段，请前往总控页面执行重启。"
      : "配置已保存并生成备份，无需重启即可生效。";
    notice.className = needRestart ? "banner warn" : "banner info";
    updatePendingRestart(needRestart);
    await loadConfig();
  }

  async function loadMemoryApprovals() {
    const res = await apiRequest("/api/memory-approvals");
    $("memory-approvals-detail").textContent = (res && res.message)
      ? String(res.message)
      : "Alpha Supervisor IPC 当前未暴露记忆审批 RPC，控制面板严禁直连业务 SQLite。";
  }

  async function loadTimelineHealth() {
    const health = await apiRequest("/api/health");
    const healthBox = $("health-summary");
    healthBox.replaceChildren();
    if (health) {
      const st = health.status || {};
      [
        "配置自检: " + (health.config || "unknown"),
        "运行状态: " + (st.state || "UNKNOWN"),
        "Supervisor PID: " + (st.pid != null ? st.pid : "-"),
        "MUAI 子进程 PID: " + (st.child_pid != null ? st.child_pid : "-"),
        "待重启标记: " + (st.pending_restart ? "是" : "否"),
      ].forEach((line) => healthBox.appendChild(el("div", "note", line)));
    }
    const summary = await apiRequest("/api/timeline-summary");
    const list = $("timeline-events");
    list.replaceChildren();
    const events = summary && (summary.events || summary.items) ? (summary.events || summary.items) : [];
    if (!events.length) {
      list.appendChild(el("li", "", "暂无最近 Supervisor 生命周期事件。"));
    } else {
      events.forEach((ev) => {
        const text = typeof ev === "string" ? ev : "[" + (ev.level || "INFO") + "] " + (ev.message || JSON.stringify(ev));
        list.appendChild(el("li", "", text));
      });
    }
  }

  function switchSection(sectionId) {
    document.querySelectorAll("nav.tabs button").forEach((btn) => {
      btn.setAttribute("aria-selected", btn.dataset.section === sectionId ? "true" : "false");
    });
    document.querySelectorAll("main section.section").forEach((sec) => {
      sec.hidden = sec.id !== "section-" + sectionId;
    });
    const loaders = {
      overview: loadStatus,
      logs: loadLogs,
      config: loadConfig,
      "memory-approvals": loadMemoryApprovals,
      "timeline-health": loadTimelineHealth,
    };
    if (loaders[sectionId]) loaders[sectionId]();
  }

  function toggleTheme() {
    const root = document.documentElement;
    const nextDark = root.dataset.theme !== "dark";
    root.dataset.theme = nextDark ? "dark" : "light";
    $("btn-theme-toggle").textContent = nextDark ? "浅色奶油" : "深色星夜";
  }

  document.querySelectorAll("nav.tabs button").forEach((b) => {
    b.addEventListener("click", () => switchSection(b.dataset.section));
  });
  $("btn-theme-toggle").addEventListener("click", toggleTheme);
  $("btn-start").addEventListener("click", () => runAction("/api/start"));
  $("btn-stop").addEventListener("click", () => runAction("/api/stop"));
  $("btn-restart").addEventListener("click", () => runAction("/api/restart"));
  $("btn-banner-restart").addEventListener("click", () => runAction("/api/restart"));
  $("btn-refresh-status").addEventListener("click", loadStatus);
  $("btn-footer-refresh").addEventListener("click", loadStatus);
  $("btn-footer-restart").addEventListener("click", () => runAction("/api/restart"));
  $("btn-refresh-logs").addEventListener("click", loadLogs);
  $("log-level-filter").addEventListener("change", renderLogs);
  $("log-auto-refresh").addEventListener("change", (e) => {
    if (state.logTimer) { clearInterval(state.logTimer); state.logTimer = null; }
    if (e.target.checked) state.logTimer = setInterval(loadLogs, 3000);
  });
  $("config-form").addEventListener("submit", saveConfig);
  $("btn-reload-config").addEventListener("click", loadConfig);
  $("btn-refresh-health").addEventListener("click", loadTimelineHealth);
  loadStatus();
})();
"""


def render_alpha_panel_html(title: str = "MUAI Local Alpha 控制面板") -> str:
    """渲染单文件、100% 离线的「星光陪伴」风格 MUAI Local Alpha 控制面板 HTML 页面。"""
    safe_title = html.escape(title, quote=True)
    tabs_html = "\n".join(
        f'      <button type="button" role="tab" data-section="{sec_id}" '
        f'aria-selected="{"true" if idx == 0 else "false"}">'
        f"{TAB_ICONS.get(sec_id, '')}<span>{html.escape(label)}</span></button>"
        for idx, (sec_id, label) in enumerate(PANEL_SECTIONS)
    )
    js_code = (
        _JS_TEMPLATE.replace("__CSRF_HEADER__", json.dumps(PANEL_CSRF_HEADER))
        .replace("__CSRF_VALUE__", json.dumps(PANEL_CSRF_VALUE))
        .replace("__MASK_PLACEHOLDER__", json.dumps(SENSITIVE_MASK_PLACEHOLDER))
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{safe_title}</title>
  <style>{STARLIGHT_THEME_CSS}</style>
</head>
<body>
  <div class="app-shell">
    <header class="hero">
      <div class="hero-art" aria-hidden="true"></div>
      <div class="hero-top">
        <div class="brand-row">
          {STAR_EMBLEM_SVG}
          <span class="brand-name">MUAI</span>
          <span class="soft-pill">Local Alpha 陪伴控制台</span>
        </div>
        <div class="hero-controls">
          <span class="soft-pill">127.0.0.1 本机回环</span>
          <button id="btn-theme-toggle" type="button" class="theme-toggle">深色星夜</button>
        </div>
      </div>
      <div class="hero-body">
        <div class="hero-title-row">
          <h1>{safe_title}</h1>
          <span id="status-badge" class="badge">UNKNOWN</span>
        </div>
        <div class="subtitle">还在等你唤醒呢，本机 Supervisor 守护已就绪 · 仅经 IPC 通信、不直连业务 SQLite</div>
      </div>
    </header>
    <nav class="tabs" role="tablist" aria-label="控制面板导航">
{tabs_html}
    </nav>
    <main>
      <div id="error-banner" class="banner error hidden" role="alert"><span id="error-banner-text"></span></div>
      <div id="pending-restart-banner" class="banner warn hidden" role="status">
        <span>检测到已保存但尚未生效的配置变更（pending_restart=true），需要重启 MUAI 使配置生效。</span>
        <button id="btn-banner-restart" type="button" class="btn primary">立即重启</button>
      </div>

      <section id="section-overview" class="section" data-section="overview">
        <div class="overview-grid">
          <div class="card companion-card">
            <div class="card-head">
              <span class="soft-pill">● Supervisor 托管</span>
              <span class="soft-pill">星光陪伴</span>
            </div>
            <div class="avatar-stage">
              {ORBIT_RINGS_SVG}
              <div class="avatar-ring">
                <div class="avatar-photo" role="img" aria-label="MUAI 角色形象"></div>
                <div class="avatar-dot-badge" aria-hidden="true">{WAVE_ICON_SVG}</div>
              </div>
            </div>
            <div id="companion-caption" class="companion-caption">随时准备连线 · 窗台待命中</div>
            <h2 id="companion-headline" class="companion-headline">总控与状态</h2>
            <div class="actions">
              <button id="btn-start" type="button" class="btn primary">启动 MUAI</button>
              <button id="btn-restart" type="button" class="btn">重启 MUAI</button>
              <button id="btn-stop" type="button" class="btn danger">停止 MUAI</button>
            </div>
          </div>

          <div class="card telemetry-card">
            <div class="card-head">
              <span class="card-head-title">{WAVE_ICON_SVG}<span>运行态势与守护详情</span></span>
              <button id="btn-refresh-status" type="button" class="btn ghost">刷新状态 ›</button>
            </div>
            <div class="grid">
              <div class="metric"><div class="label">Supervisor PID</div><div id="metric-pid" class="val">-</div></div>
              <div class="metric"><div class="label">MUAI Child PID</div><div id="metric-child-pid" class="val">-</div></div>
              <div class="metric"><div class="label">崩溃计数 (crash_count)</div><div id="metric-crash-count" class="val">0</div></div>
              <div class="metric"><div class="label">待重启 (pending_restart)</div><div id="metric-pending" class="val">否</div></div>
            </div>
            <div class="tip-box">
              <div class="tip-box-title">当前守护环境 / 控制提示</div>
              <p>所有启停、重启与配置保存均经本机回环 IPC 与 Supervisor 交互；关闭本页面不会中断后台运行的 MUAI 主进程。</p>
              <p id="companion-tip-status" class="tip-highlight">当前状态：正在检查本机 Supervisor 连接 ✦</p>
            </div>
          </div>
        </div>
      </section>

      <section id="section-logs" class="section" data-section="logs" hidden>
        <div class="card">
          <div class="card-head">
            <h2 style="margin: 0;">实时日志</h2>
            <div class="actions">
              <label for="log-level-filter" class="note">级别筛选：</label>
              <select id="log-level-filter" class="cfg-input" style="width: auto;">
                <option value="ALL">ALL</option>
                <option value="INFO">INFO</option>
                <option value="WARNING">WARNING</option>
                <option value="ERROR">ERROR</option>
              </select>
              <button id="btn-refresh-logs" type="button" class="btn">手动刷新</button>
              <label class="note"><input id="log-auto-refresh" type="checkbox"> 自动刷新 (3s)</label>
            </div>
          </div>
          <div id="log-list" class="log-box"></div>
        </div>
      </section>

      <section id="section-config" class="section" data-section="config" hidden>
        <div class="card">
          <h2>配置中心</h2>
          <p class="note">仅编辑白名单配置键；敏感字段留空不覆盖，严禁提交掩码占位符（{SENSITIVE_MASK_PLACEHOLDER}）。</p>
          <div id="config-save-notice" class="banner info hidden"></div>
          <form id="config-form">
            <div id="config-groups"></div>
            <div class="actions">
              <button id="btn-save-config" type="submit" class="btn primary">保存配置</button>
              <button id="btn-reload-config" type="button" class="btn">重新加载</button>
            </div>
          </form>
        </div>
      </section>

      <section id="section-memory-approvals" class="section" data-section="memory-approvals" hidden>
        <div class="card">
          <h2>记忆审批入口</h2>
          <div class="banner warn" role="status">
            <strong>当前版本未实现</strong>
            <span id="memory-approvals-detail">Alpha Supervisor IPC 当前未暴露记忆审批 RPC，控制面板严禁直连业务 SQLite。</span>
          </div>
          <p class="note">待后续版本在核心层与 Supervisor IPC 提供确定性记忆审批接口后再接入，本页面不提供任何伪造审批操作。</p>
        </div>
      </section>

      <section id="section-timeline-health" class="section" data-section="timeline-health" hidden>
        <div class="card">
          <div class="card-head">
            <h2 style="margin: 0;">时间线与自检摘要</h2>
            <button id="btn-refresh-health" type="button" class="btn ghost">刷新自检摘要 ›</button>
          </div>
          <div id="health-summary" class="tip-box" style="margin-bottom: 16px;"></div>
          <h3>最近 Supervisor 生命周期事件</h3>
          <ul id="timeline-events" class="event-list"></ul>
          <p class="note" style="margin-top: 12px;">说明：以上仅汇总 Supervisor 健康自检与脱敏生命周期日志，控制面板不直接查询业务时间线 SQLite 数据库。</p>
        </div>
      </section>
    </main>
    <footer class="status-footer">
      <div class="footer-trust">
        {SHIELD_ICON_SVG}
        <span>记忆与配置数据仅在本机保存 · 纯 127.0.0.1 回环控制</span>
      </div>
      <div class="actions">
        <button id="btn-footer-refresh" type="button" class="btn ghost">重新连接</button>
        <button id="btn-footer-restart" type="button" class="btn primary">重启生效</button>
      </div>
    </footer>
  </div>
  <script>{js_code}</script>
</body>
</html>
"""
