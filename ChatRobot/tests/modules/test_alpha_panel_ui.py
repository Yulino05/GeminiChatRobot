"""MUAI Local Alpha 控制面板纯离线前端模板单测。"""

from __future__ import annotations

import unittest
from html.parser import HTMLParser

from tools.alpha_panel.ui import (
    PANEL_CSRF_HEADER,
    PANEL_CSRF_VALUE,
    PANEL_SECTIONS,
    SENSITIVE_MASK_PLACEHOLDER,
    render_alpha_panel_html,
)

_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


class _PanelHTMLInspector(HTMLParser):
    """使用标准库 HTMLParser 检查标签结构、属性与区块内元素。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.unmatched_end_tags: list[str] = []
        self.section_ids: set[str] = set()
        self.tab_sections: list[str] = []
        self.external_refs: list[tuple[str, str, str]] = []
        self.memory_section_buttons: int = 0
        self._in_memory_section = False
        self._memory_depth = 0
        self.title_text = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        if tag not in _VOID_TAGS:
            self.stack.append(tag)
        if tag == "title":
            self._in_title = True
        if tag == "section" and attr_map.get("id", "").startswith("section-"):
            sec_id = attr_map["id"].removeprefix("section-")
            self.section_ids.add(sec_id)
            if sec_id == "memory-approvals":
                self._in_memory_section = True
                self._memory_depth = 1
        elif self._in_memory_section and tag not in _VOID_TAGS:
            self._memory_depth += 1
        if self._in_memory_section and tag == "button":
            self.memory_section_buttons += 1
        if tag == "button" and attr_map.get("role") == "tab" and "data-section" in attr_map:
            self.tab_sections.append(attr_map["data-section"])
        for attr_name in ("src", "href"):
            val = attr_map.get(attr_name, "")
            if val:
                self.external_refs.append((tag, attr_name, val))

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if self._in_memory_section:
            self._memory_depth -= 1
            if self._memory_depth <= 0:
                self._in_memory_section = False
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()
        else:
            self.unmatched_end_tags.append(tag)

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_text += data


class AlphaPanelUiTests(unittest.TestCase):
    def test_exports_and_section_definitions(self) -> None:
        self.assertEqual(PANEL_CSRF_HEADER, "X-MUAI-Panel")
        self.assertEqual(PANEL_CSRF_VALUE, "1")
        self.assertEqual(SENSITIVE_MASK_PLACEHOLDER, "********")
        self.assertEqual(
            PANEL_SECTIONS,
            (
                ("overview", "总控与状态"),
                ("logs", "实时日志"),
                ("config", "配置中心"),
                ("memory-approvals", "记忆审批入口"),
                ("timeline-health", "时间线与自检摘要"),
            ),
        )

    def test_valid_html_structure_and_title_escaping(self) -> None:
        raw_title = 'MUAI <script>alert("x")</script> Panel'
        html_doc = render_alpha_panel_html(title=raw_title)
        self.assertTrue(html_doc.lstrip().startswith("<!DOCTYPE html>"))
        self.assertIn("<html", html_doc)
        self.assertIn("</html>", html_doc)
        self.assertNotIn('<script>alert("x")</script>', html_doc)

        inspector = _PanelHTMLInspector()
        inspector.feed(html_doc)
        inspector.close()
        self.assertEqual(inspector.stack, [])
        self.assertEqual(inspector.unmatched_end_tags, [])
        self.assertEqual(inspector.title_text, raw_title)

    def test_all_five_sections_and_labels_present(self) -> None:
        html_doc = render_alpha_panel_html()
        inspector = _PanelHTMLInspector()
        inspector.feed(html_doc)
        inspector.close()

        expected_ids = [sec_id for sec_id, _ in PANEL_SECTIONS]
        self.assertEqual(inspector.tab_sections, expected_ids)
        self.assertEqual(inspector.section_ids, set(expected_ids))
        for _, label in PANEL_SECTIONS:
            self.assertIn(label, html_doc)

    def test_zero_external_urls_offline(self) -> None:
        html_doc = render_alpha_panel_html()
        lowered = html_doc.lower()
        self.assertNotIn("http://", lowered)
        self.assertNotIn("https://", lowered)
        self.assertNotIn("//cdn", lowered)

        inspector = _PanelHTMLInspector()
        inspector.feed(html_doc)
        inspector.close()
        self.assertEqual(inspector.external_refs, [])

    def test_csrf_header_and_all_api_endpoints_referenced(self) -> None:
        html_doc = render_alpha_panel_html()
        self.assertIn(PANEL_CSRF_HEADER, html_doc)
        for endpoint in (
            "/api/status",
            "/api/start",
            "/api/stop",
            "/api/restart",
            "/api/logs",
            "/api/config",
            "/api/memory-approvals",
            "/api/health",
            "/api/timeline-summary",
        ):
            self.assertIn(endpoint, html_doc)

    def test_sensitive_mask_guard_and_xss_safe_rendering(self) -> None:
        html_doc = render_alpha_panel_html()
        self.assertIn(SENSITIVE_MASK_PLACEHOLDER, html_doc)
        self.assertIn("trimmed === MASK_PLACEHOLDER", html_doc)
        self.assertIn("pending_restart", html_doc)
        self.assertIn("restart_required", html_doc)
        self.assertNotIn("innerHTML", html_doc)
        self.assertIn("textContent", html_doc)

    def test_memory_approvals_not_implemented_without_fake_buttons(self) -> None:
        html_doc = render_alpha_panel_html()
        self.assertIn("当前版本未实现", html_doc)
        self.assertIn("SQLite", html_doc)

        inspector = _PanelHTMLInspector()
        inspector.feed(html_doc)
        inspector.close()
        self.assertEqual(inspector.memory_section_buttons, 0)


if __name__ == "__main__":
    unittest.main()
