"""MUAI Local Alpha 控制面板「星光陪伴」纯离线视觉主题与内联图标常量。

职责：
- 提供暖奶油纸感 + 薰衣草紫强调色的完整内联 CSS 样式表（支持亮/暗切换，默认暖奶油浅色）。
- 提供导航栏、状态栏与星轨头像框使用的纯离线内联 SVG 片段（严格使用显式闭合标签，兼容标准库 HTMLParser）。

明确不负责：
- 不包含后端业务逻辑、IPC 调用或任何外网 CDN/URL 引用。

对外入口：
- `STARLIGHT_THEME_CSS`、`TAB_ICONS`、`STAR_EMBLEM_SVG`、`SHIELD_ICON_SVG`、`WAVE_ICON_SVG`、`ORBIT_RINGS_SVG`
"""

from __future__ import annotations

STAR_EMBLEM_SVG = (
    '<svg class="ico-star" viewBox="0 0 24 24" aria-hidden="true">'
    '<path d="M12 2L14.4 9.6L22 12L14.4 14.4L12 22L9.6 14.4L2 12L9.6 9.6Z" fill="currentColor"></path>'
    "</svg>"
)

SHIELD_ICON_SVG = (
    '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">'
    '<path d="M12 3L5 6V11.5C5 16.2 8 20.1 12 21.5C16 20.1 19 16.2 19 11.5V6L12 3Z" '
    'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"></path>'
    '<path d="M9.2 12.2L11.1 14.1L15 10.2" fill="none" stroke="currentColor" '
    'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"></path>'
    "</svg>"
)

WAVE_ICON_SVG = (
    '<svg class="ico-wave" viewBox="0 0 24 24" aria-hidden="true">'
    '<line x1="4" y1="10" x2="4" y2="14" stroke="currentColor" stroke-width="2" stroke-linecap="round"></line>'
    '<line x1="8" y1="6" x2="8" y2="18" stroke="currentColor" stroke-width="2" stroke-linecap="round"></line>'
    '<line x1="12" y1="4" x2="12" y2="20" stroke="currentColor" stroke-width="2" stroke-linecap="round"></line>'
    '<line x1="16" y1="7" x2="16" y2="17" stroke="currentColor" stroke-width="2" stroke-linecap="round"></line>'
    '<line x1="20" y1="10" x2="20" y2="14" stroke="currentColor" stroke-width="2" stroke-linecap="round"></line>'
    "</svg>"
)

ORBIT_RINGS_SVG = (
    '<svg class="orbit-svg" viewBox="0 0 320 260" aria-hidden="true">'
    '<ellipse cx="160" cy="130" rx="132" ry="62" transform="rotate(-18 160 130)" '
    'fill="none" stroke="currentColor" stroke-opacity="0.22" stroke-width="1.2"></ellipse>'
    '<ellipse cx="160" cy="130" rx="108" ry="48" transform="rotate(14 160 130)" '
    'fill="none" stroke="currentColor" stroke-opacity="0.18" stroke-width="1" stroke-dasharray="4 5"></ellipse>'
    '<circle cx="160" cy="130" r="96" fill="none" stroke="currentColor" stroke-opacity="0.14" stroke-width="1"></circle>'
    '<path d="M44 82L47 90L55 93L47 96L44 104L41 96L33 93L41 90Z" fill="currentColor" fill-opacity="0.55"></path>'
    '<path d="M274 156L276.5 162.5L283 165L276.5 167.5L274 174L271.5 167.5L265 165L271.5 162.5Z" '
    'fill="currentColor" fill-opacity="0.48"></path>'
    '<circle cx="246" cy="70" r="3" fill="currentColor" fill-opacity="0.42"></circle>'
    '<circle cx="72" cy="192" r="2.5" fill="currentColor" fill-opacity="0.35"></circle>'
    "</svg>"
)

TAB_ICONS: dict[str, str] = {
    "overview": (
        '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">'
        '<rect x="3.5" y="3.5" width="7" height="7" rx="1.8" fill="none" stroke="currentColor" stroke-width="1.8"></rect>'
        '<rect x="13.5" y="3.5" width="7" height="7" rx="1.8" fill="none" stroke="currentColor" stroke-width="1.8"></rect>'
        '<rect x="3.5" y="13.5" width="7" height="7" rx="1.8" fill="none" stroke="currentColor" stroke-width="1.8"></rect>'
        '<rect x="13.5" y="13.5" width="7" height="7" rx="1.8" fill="none" stroke="currentColor" stroke-width="1.8"></rect>'
        "</svg>"
    ),
    "logs": (
        '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">'
        '<rect x="4" y="4" width="16" height="16" rx="2.5" fill="none" stroke="currentColor" stroke-width="1.8"></rect>'
        '<line x1="8" y1="9" x2="16" y2="9" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"></line>'
        '<line x1="8" y1="13" x2="16" y2="13" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"></line>'
        '<line x1="8" y1="17" x2="12.5" y2="17" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"></line>'
        "</svg>"
    ),
    "config": (
        '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">'
        '<circle cx="12" cy="12" r="3.2" fill="none" stroke="currentColor" stroke-width="1.8"></circle>'
        '<path d="M12 3.5V5.5M12 18.5V20.5M3.5 12H5.5M18.5 12H20.5'
        'M6 6L7.4 7.4M16.6 16.6L18 18M18 6L16.6 7.4M7.4 16.6L6 18" '
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round"></path>'
        "</svg>"
    ),
    "memory-approvals": (
        '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">'
        '<path d="M5 5.5A2.5 2.5 0 0 1 7.5 3H19V19H7.5A2.5 2.5 0 0 0 5 21V5.5Z" '
        'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"></path>'
        '<line x1="9" y1="8" x2="15.5" y2="8" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"></line>'
        '<line x1="9" y1="12" x2="14" y2="12" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"></line>'
        "</svg>"
    ),
    "timeline-health": (
        '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">'
        '<line x1="6" y1="18" x2="6" y2="12" stroke="currentColor" stroke-width="2" stroke-linecap="round"></line>'
        '<line x1="12" y1="18" x2="12" y2="7" stroke="currentColor" stroke-width="2" stroke-linecap="round"></line>'
        '<line x1="18" y1="18" x2="18" y2="10" stroke="currentColor" stroke-width="2" stroke-linecap="round"></line>'
        '<line x1="4" y1="20" x2="20" y2="20" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"></line>'
        "</svg>"
    ),
}

STARLIGHT_THEME_CSS = """
:root {
  --page-bg: #f3ede4;
  --shell-bg: #faf7f2;
  --surface: #ffffff;
  --surface-soft: #f7f2ea;
  --surface-lavender: #f4f1fc;
  --border: #ebe3d7;
  --border-strong: #ded3c3;
  --text: #2a2438;
  --text-soft: #5f5770;
  --muted: #8a8099;
  --accent: #6858dc;
  --accent-soft: #ece8fc;
  --accent-hover: #5545c9;
  --ok: #25855a;
  --ok-bg: #e7f6ee;
  --warn: #a16207;
  --warn-bg: #fef4df;
  --err: #c23b45;
  --err-bg: #fdecef;
  --shadow-shell: 0 22px 60px rgba(68, 52, 108, 0.11);
  --shadow-card: 0 6px 24px rgba(72, 58, 106, 0.05);
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  --serif: "Georgia", "Songti SC", "STSong", "Noto Serif SC", serif;
  --sans: system-ui, -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
}
:root[data-theme="dark"] {
  --page-bg: #110f19;
  --shell-bg: #181624;
  --surface: #211e30;
  --surface-soft: #29253b;
  --surface-lavender: #2b2645;
  --border: #332e47;
  --border-strong: #463f61;
  --text: #f2eefb;
  --text-soft: #cfc7e0;
  --muted: #988eb0;
  --accent: #8f80ff;
  --accent-soft: rgba(143, 128, 255, 0.16);
  --accent-hover: #7b6af8;
  --ok: #4fd193;
  --ok-bg: rgba(79, 209, 147, 0.14);
  --warn: #f6c453;
  --warn-bg: rgba(246, 196, 83, 0.14);
  --err: #ff8590;
  --err-bg: rgba(255, 133, 144, 0.14);
  --shadow-shell: 0 24px 64px rgba(0, 0, 0, 0.45);
  --shadow-card: 0 8px 24px rgba(0, 0, 0, 0.22);
}
* { box-sizing: border-box; }
body {
  margin: 0;
  min-height: 100vh;
  padding: 20px 16px;
  font-family: var(--sans);
  color: var(--text);
  line-height: 1.55;
  background:
    radial-gradient(circle at 12% 10%, rgba(154, 132, 245, 0.14), transparent 38%),
    radial-gradient(circle at 88% 14%, rgba(245, 208, 152, 0.22), transparent 40%),
    var(--page-bg);
}
.app-shell {
  max-width: 1120px;
  margin: 0 auto;
  background: var(--shell-bg);
  border: 1px solid var(--border);
  border-radius: 22px;
  box-shadow: var(--shadow-shell);
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
.ico, .ico-star, .ico-wave { width: 16px; height: 16px; flex-shrink: 0; vertical-align: -2px; }
.ico-star { width: 18px; height: 18px; color: var(--accent); }
.ico-wave { width: 18px; height: 18px; color: var(--accent); }

/* Hero Header */
header.hero {
  position: relative;
  min-height: 158px;
  padding: 18px 28px 22px;
  background: linear-gradient(115deg, var(--shell-bg) 0%, var(--shell-bg) 52%, #efe5f9 100%);
  border-bottom: 1px solid var(--border);
  overflow: hidden;
}
:root[data-theme="dark"] header.hero {
  background: linear-gradient(115deg, var(--shell-bg) 0%, var(--shell-bg) 52%, #292242 100%);
}
.hero-art {
  position: absolute;
  inset: 0 0 0 auto;
  width: 58%;
  background-image: url("/assets/hero.png");
  background-size: cover;
  background-position: right center;
  background-repeat: no-repeat;
  pointer-events: none;
}
.hero-art::before {
  content: "";
  position: absolute;
  inset: 0;
  background: linear-gradient(90deg, var(--shell-bg) 0%, rgba(250, 247, 242, 0.82) 26%, rgba(250, 247, 242, 0.12) 62%, transparent 100%);
}
:root[data-theme="dark"] .hero-art::before {
  background: linear-gradient(90deg, var(--shell-bg) 0%, rgba(24, 22, 36, 0.86) 28%, rgba(24, 22, 36, 0.25) 68%, rgba(24, 22, 36, 0.15) 100%);
}
.hero-top, .hero-body { position: relative; z-index: 1; }
.hero-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 14px;
}
.brand-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.brand-name { font-weight: 700; font-size: 16px; letter-spacing: 0.02em; }
.soft-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 12px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  background: rgba(255, 255, 255, 0.78);
  color: var(--text-soft);
  border: 1px solid var(--border);
  backdrop-filter: blur(8px);
}
:root[data-theme="dark"] .soft-pill { background: rgba(33, 30, 48, 0.76); }
.hero-controls { display: flex; align-items: center; gap: 8px; }
.theme-toggle {
  border: 1px solid var(--border);
  background: rgba(255, 255, 255, 0.82);
  color: var(--text-soft);
  border-radius: 10px;
  padding: 5px 11px;
  font-size: 12px;
  cursor: pointer;
  backdrop-filter: blur(8px);
}
:root[data-theme="dark"] .theme-toggle { background: rgba(33, 30, 48, 0.82); }
.theme-toggle:hover { border-color: var(--accent); color: var(--accent); }
.hero-title-row { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 6px; }
header.hero h1 {
  margin: 0;
  font-family: var(--serif);
  font-size: 30px;
  font-weight: 700;
  letter-spacing: -0.01em;
}
.subtitle { font-size: 13.5px; color: var(--text-soft); max-width: 540px; }

/* Status Badge */
.badge {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 4px 13px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  background: var(--surface-soft);
  color: var(--text-soft);
  border: 1px solid var(--border);
}
.badge::before {
  content: "";
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--muted);
}
.badge.running { background: var(--ok-bg); color: var(--ok); border-color: rgba(37, 133, 90, 0.28); }
.badge.running::before { background: var(--ok); box-shadow: 0 0 0 3px rgba(37, 133, 90, 0.18); }
.badge.warn { background: var(--warn-bg); color: var(--warn); border-color: rgba(161, 98, 7, 0.28); }
.badge.warn::before { background: var(--warn); }
.badge.failed { background: var(--err-bg); color: var(--err); border-color: rgba(194, 59, 69, 0.28); }
.badge.failed::before { background: var(--err); }

/* Horizontal Tab Bar */
nav.tabs {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding: 0 24px;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
}
nav.tabs button {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 7px;
  background: transparent;
  color: var(--text-soft);
  border: none;
  padding: 13px 14px;
  font-size: 13.5px;
  font-weight: 500;
  cursor: pointer;
  transition: color 0.16s ease;
}
nav.tabs button:hover { color: var(--accent); }
nav.tabs button[aria-selected="true"] { color: var(--accent); font-weight: 600; }
nav.tabs button[aria-selected="true"]::after {
  content: "";
  position: absolute;
  left: 12px;
  right: 12px;
  bottom: 0;
  height: 2.5px;
  border-radius: 99px;
  background: var(--accent);
}

/* Main Content & Banners */
main { padding: 22px 26px 26px; flex: 1; }
.banner {
  border-radius: 14px;
  padding: 12px 16px;
  margin-bottom: 16px;
  border: 1px solid var(--border);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  font-size: 13px;
}
.banner.hidden, .section[hidden] { display: none; }
.banner.error { background: var(--err-bg); border-color: rgba(194, 59, 69, 0.35); color: var(--err); }
.banner.warn { background: var(--warn-bg); border-color: rgba(161, 98, 7, 0.35); color: var(--warn); }
.banner.info { background: var(--surface-soft); color: var(--text-soft); }

/* Overview Two-Column Companion Layout */
.overview-grid { display: grid; grid-template-columns: minmax(300px, 1fr) minmax(320px, 1.08fr); gap: 18px; }
@media (max-width: 820px) { .overview-grid { grid-template-columns: 1fr; } .hero-art { width: 42%; opacity: 0.45; } }
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 18px;
  padding: 20px 22px;
  margin-bottom: 18px;
  box-shadow: var(--shadow-card);
}
.overview-grid .card { margin-bottom: 0; }
.card h2, .card h3 { margin: 0 0 12px; font-size: 16px; font-weight: 700; color: var(--text); }
.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 16px;
}
.card-head-title { display: inline-flex; align-items: center; gap: 8px; font-size: 16px; font-weight: 700; }

/* Left Companion Portrait Card */
.companion-card {
  background: linear-gradient(180deg, var(--surface) 0%, var(--surface-lavender) 100%);
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
}
.companion-card .card-head { width: 100%; margin-bottom: 4px; }
.avatar-stage {
  position: relative;
  width: 280px;
  height: 224px;
  display: flex;
  align-items: center;
  justify-content: center;
  margin: 4px 0 8px;
  color: var(--accent);
}
.orbit-svg { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; }
.avatar-ring {
  position: relative;
  width: 156px;
  height: 156px;
  border-radius: 50%;
  padding: 5px;
  background: linear-gradient(135deg, #c6baf8 0%, #f5e9dc 55%, #9b8cf5 100%);
  box-shadow: 0 12px 30px rgba(104, 88, 220, 0.22);
}
.avatar-photo {
  width: 100%;
  height: 100%;
  border-radius: 50%;
  background-color: var(--surface-lavender);
  background-image: url("/assets/avatar.png");
  background-size: cover;
  background-position: center top;
  border: 3px solid var(--surface);
}
.avatar-dot-badge {
  position: absolute;
  right: 4px;
  bottom: 4px;
  width: 38px;
  height: 38px;
  border-radius: 50%;
  background: var(--accent);
  color: #ffffff;
  border: 3px solid var(--surface);
  display: flex;
  align-items: center;
  justify-content: center;
  box-shadow: 0 4px 12px rgba(104, 88, 220, 0.35);
}
.companion-caption { font-size: 13px; color: var(--text-soft); margin-bottom: 4px; }
.companion-headline { font-size: 21px; font-weight: 700; margin: 0 0 16px; letter-spacing: -0.01em; }
.companion-card .actions { justify-content: center; }

/* Metrics & Warm Callout Box */
.grid { display: grid; grid-template-columns: repeat(2, minmax(120px, 1fr)); gap: 12px; margin-bottom: 16px; }
.metric {
  background: var(--surface-soft);
  border: 1px solid var(--border);
  border-radius: 13px;
  padding: 12px 14px;
}
.metric .label { font-size: 12px; color: var(--muted); }
.metric .val { font-size: 19px; font-weight: 700; font-family: var(--mono); margin-top: 4px; color: var(--text); }
.tip-box {
  background: var(--surface-soft);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 14px 16px;
  font-size: 13px;
  color: var(--text-soft);
}
.tip-box-title { font-weight: 700; color: var(--text); margin-bottom: 6px; font-size: 13.5px; }
.tip-box p { margin: 0 0 6px; }
.tip-box p:last-child { margin-bottom: 0; }
.tip-highlight { color: var(--accent); font-weight: 600; }

/* Buttons & Inputs */
.actions { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
button.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--text);
  border-radius: 11px;
  padding: 8px 16px;
  font-size: 13.5px;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.15s ease;
}
button.btn:hover { border-color: var(--accent); color: var(--accent); background: var(--surface-lavender); }
button.btn.primary {
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
  box-shadow: 0 4px 14px rgba(104, 88, 220, 0.25);
}
button.btn.primary:hover { background: var(--accent-hover); border-color: var(--accent-hover); color: #ffffff; }
button.btn.danger { border-color: rgba(194, 59, 69, 0.45); color: var(--err); background: var(--err-bg); }
button.btn.danger:hover { border-color: var(--err); background: var(--err); color: #ffffff; }
button.btn.ghost { background: var(--surface-soft); border-color: var(--border); padding: 6px 12px; font-size: 12.5px; }
button.btn:disabled { opacity: 0.55; cursor: not-allowed; }
.note, .cfg-meta { font-size: 12.5px; color: var(--muted); }

/* Logs, Config & Events */
.log-box {
  font-family: var(--mono);
  font-size: 12.5px;
  background: var(--surface-soft);
  border: 1px solid var(--border);
  border-radius: 13px;
  padding: 12px 14px;
  max-height: 430px;
  overflow: auto;
}
.log-row { padding: 4px 0; border-bottom: 1px dashed var(--border); white-space: pre-wrap; word-break: break-all; }
.log-row:last-child { border-bottom: none; }
.log-lvl { display: inline-block; min-width: 70px; font-weight: 700; }
.log-lvl.ERROR { color: var(--err); }
.log-lvl.WARNING { color: var(--warn); }
.log-lvl.INFO { color: var(--ok); }
.cfg-group { margin-bottom: 18px; }
.cfg-group h3 { font-size: 14px; color: var(--accent); margin-bottom: 10px; }
.cfg-field {
  border: 1px solid var(--border);
  border-radius: 13px;
  padding: 12px 14px;
  margin-bottom: 10px;
  background: var(--surface-soft);
}
.cfg-head { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; margin-bottom: 6px; }
.cfg-key { font-family: var(--mono); font-weight: 700; font-size: 13px; color: var(--text); }
.cfg-input {
  width: 100%;
  padding: 8px 12px;
  border-radius: 10px;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--text);
  font-family: var(--mono);
  font-size: 13px;
}
.cfg-input:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
ul.event-list { list-style: none; padding: 0; margin: 0; background: var(--surface-soft); border: 1px solid var(--border); border-radius: 13px; }
ul.event-list li { padding: 9px 14px; border-bottom: 1px solid var(--border); font-family: var(--mono); font-size: 12.5px; }
ul.event-list li:last-child { border-bottom: none; }

/* Bottom Anchored Bar */
footer.status-footer {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 13px 26px;
  background: var(--surface);
  border-top: 1px solid var(--border);
  font-size: 12.5px;
  color: var(--text-soft);
}
.footer-trust { display: inline-flex; align-items: center; gap: 7px; }
"""
