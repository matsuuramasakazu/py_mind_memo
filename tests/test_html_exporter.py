import base64
import json
import os
import re
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from py_mind_memo.constants import BRANCH_COLORS
from py_mind_memo.html_exporter import (
    export_model_to_html,
    export_model_to_html_file,
    render_rich_text_to_html,
    sanitize_default_filename,
    strip_markup,
)
from py_mind_memo.models import MindMapModel, Reference
from py_mind_memo.view import MindMapView


def _extract_embedded_json(html_content: str) -> dict:
    match = re.search(
        r'<script type="application/json" id="mindmap-data">(.*?)</script>',
        html_content,
        re.DOTALL,
    )
    if not match:
        raise AssertionError("Embedded mindmap-data JSON script tag not found")
    return json.loads(match.group(1))


class TestRichTextAndHelpers(unittest.TestCase):
    def test_sanitize_default_filename(self):
        self.assertEqual(sanitize_default_filename("Normal Title"), "Normal_Title")
        self.assertEqual(sanitize_default_filename("<b>Bold</b>/File:Name"), "Bold_File_Name")
        self.assertEqual(
            sanitize_default_filename("VeryLongTitleThatExceedsTwentyCharacters"),
            "VeryLongTitleThatExc",
        )
        self.assertEqual(sanitize_default_filename("<b></b>"), "")

    def test_strip_markup(self):
        self.assertEqual(
            strip_markup("<b>重要</b>な<c:#FF0000>項目</c><br/>2行目\n3行目"),
            "重要な項目 2行目 3行目",
        )
        self.assertEqual(strip_markup("<script>alert(1)</script>"), "<script>alert(1)</script>")

    def test_render_rich_text_supported_tags_and_nesting(self):
        rendered = render_rich_text_to_html(
            "<b>太字</b> <i>斜体</i> <u>下線</u> <c:#FF00AA>色付き</c><br/>改行\n次行"
        )
        self.assertEqual(
            rendered,
            '<strong>太字</strong> <em>斜体</em> <u>下線</u> '
            '<span style="color:#FF00AA">色付き</span><br>改行<br>次行',
        )

        # 入れ子・交差・未閉じタグでも閉じタグ整合性を保つ
        self.assertEqual(
            render_rich_text_to_html("<b><i>二重"),
            "<strong><em>二重</em></strong>",
        )
        self.assertEqual(
            render_rich_text_to_html("<b><i>交差</b>終了</i>"),
            "<strong><em>交差</em></strong><em>終了</em>",
        )

    def test_render_rich_text_xss_escaping(self):
        malicious = '<script>alert("xss")</script><img src=x onerror=alert(1)><c:#ZZZZZZ>bad</c>'
        rendered = render_rich_text_to_html(malicious)
        self.assertNotIn("<script>", rendered)
        self.assertNotIn("<img", rendered)
        self.assertNotIn("style=", rendered)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", rendered)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", rendered)


class TestHtmlExporter(unittest.TestCase):
    def setUp(self):
        self.model = MindMapModel("<b>プロジェクト計画</b>")
        self.c1 = self.model.add_node(self.model.root, "要件定義")
        self.c2 = self.model.add_node(self.model.root, "設計")
        self.c3 = self.model.add_node(self.model.root, "実装")
        self.gc1 = self.model.add_node(self.c1, "詳細タスク")
        self.c1.collapsed = True

    def test_export_self_contained_html_structure(self):
        html_str = export_model_to_html(self.model)

        self.assertIn("<!DOCTYPE html>", html_str)
        self.assertIn("<title>プロジェクト計画</title>", html_str)
        # 外部ネットワークリソースの読み込みがないこと
        self.assertNotRegex(html_str, r'<(?:script|link)\b[^>]+https?://')

        payload = _extract_embedded_json(html_str)
        root = payload["root"]
        self.assertEqual(root["plain_text"], "プロジェクト計画")
        self.assertEqual(root["text_html"], "<strong>プロジェクト計画</strong>")
        self.assertEqual(len(root["children"]), 3)

        # 折りたたみ状態の保持
        c1_data = root["children"][0]
        self.assertTrue(c1_data["collapsed"])
        self.assertEqual(len(c1_data["children"]), 1)

        # 系統色と左右配置（n=3: [60°, 120°, 240°] -> right, right, left）
        self.assertEqual(root["children"][0]["branch_color"], BRANCH_COLORS[0])
        self.assertEqual(root["children"][1]["branch_color"], BRANCH_COLORS[1])
        self.assertEqual(root["children"][2]["branch_color"], BRANCH_COLORS[2])
        self.assertEqual(root["children"][0]["direction"], "right")
        self.assertEqual(root["children"][1]["direction"], "right")
        self.assertEqual(root["children"][2]["direction"], "left")
        # 孫は親と同じ色・方向を継承
        self.assertEqual(c1_data["children"][0]["branch_color"], BRANCH_COLORS[0])
        self.assertEqual(c1_data["children"][0]["direction"], "right")

    def test_script_breakout_in_text_is_escaped(self):
        self.model.add_node(self.model.root, "</script><script>alert(1)</script>")
        html_str = export_model_to_html(self.model)

        # HTML 内の script タグが破壊されず JSON を正しくパースできること
        self.assertNotIn("</script><script>alert(1)", html_str)
        payload = _extract_embedded_json(html_str)
        texts = [c["plain_text"] for c in payload["root"]["children"]]
        self.assertIn("</script><script>alert(1)</script>", texts)

    def test_image_embedding_prefers_original_file_and_strips_local_paths(self):
        # 最小限の PNG ヘッダを持つダミーバイト列
        original_png_bytes = b"\x89PNG\r\n\x1a\nORIGINAL_HIGH_RES_DATA"
        thumb_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nTHUMB").decode("ascii")
        icon_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nICON").decode("ascii")

        with tempfile.TemporaryDirectory() as tmpdir:
            orig_path = os.path.join(tmpdir, "secret_user_folder_image.png")
            with open(orig_path, "wb") as f:
                f.write(original_png_bytes)

            self.c1.image_path = orig_path
            self.c1.image_data = thumb_b64
            self.c1.icon_path = os.path.join(tmpdir, "secret_icon.png")
            self.c1.icon_data = icon_b64

            # 不在パスの場合は thumbnail にフォールバック
            missing_path = os.path.join(tmpdir, "nonexistent_secret.png")
            self.c2.image_path = missing_path
            self.c2.image_data = thumb_b64

            html_str = export_model_to_html(self.model)

            # ローカルファイルパスがHTMLに一切漏洩しないこと
            self.assertNotIn(orig_path, html_str)
            self.assertNotIn("secret_user_folder_image.png", html_str)
            self.assertNotIn("secret_icon.png", html_str)
            self.assertNotIn("nonexistent_secret.png", html_str)

            payload = _extract_embedded_json(html_str)
            c1_data = payload["root"]["children"][0]
            c2_data = payload["root"]["children"][1]

            expected_orig_uri = (
                "data:image/png;base64,"
                + base64.b64encode(original_png_bytes).decode("ascii")
            )
            self.assertEqual(c1_data["image_data_uri"], expected_orig_uri)
            self.assertEqual(c1_data["icon_data_uri"], f"data:image/png;base64,{icon_b64}")
            self.assertEqual(c2_data["image_data_uri"], f"data:image/png;base64,{thumb_b64}")
            self.assertNotIn("image_path", c1_data)
            self.assertNotIn("icon_path", c1_data)

    def test_references_serialization_filters_dangling_refs(self):
        valid_ref = Reference(self.c1.id, self.c3.id)
        dangling_ref = Reference(self.c1.id, "missing-node-id")
        self.model.references.extend([valid_ref, dangling_ref])

        html_str = export_model_to_html(self.model)
        payload = _extract_embedded_json(html_str)

        self.assertEqual(len(payload["references"]), 1)
        self.assertEqual(payload["references"][0]["source_id"], self.c1.id)
        self.assertEqual(payload["references"][0]["target_id"], self.c3.id)

    def test_export_model_to_html_file_atomic_write(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "exported.html")
            export_model_to_html_file(self.model, out_path)

            self.assertTrue(os.path.isfile(out_path))
            with open(out_path, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("<!DOCTYPE html>", content)
            # 一時ファイルが残っていないこと
            self.assertEqual(os.listdir(tmpdir), ["exported.html"])

    def test_export_model_to_html_file_cleans_up_temp_on_replace_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "exported.html")
            with patch("py_mind_memo.html_exporter.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    export_model_to_html_file(self.model, out_path)
            self.assertEqual(os.listdir(tmpdir), [])


class TestViewExportHtml(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.patchers = [
            patch("py_mind_memo.view.GraphicsEngine"),
            patch("py_mind_memo.view.LayoutEngine"),
            patch("py_mind_memo.view.DragDropHandler"),
            patch("py_mind_memo.view.KeyboardNavigator"),
            patch("py_mind_memo.view.MindMapView.render"),
            patch("py_mind_memo.view.MindMapView._start_auto_save_timer"),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in self.patchers:
            p.stop()
        self.root.destroy()

    def test_on_export_html_shows_status_message_on_success(self):
        view = MindMapView(self.root)
        with patch.object(view.persistence, "on_export_html", return_value="C:/tmp/sample.html"), \
             patch.object(view, "show_status_message") as mock_status:
            ret = view.on_export_html()
        self.assertEqual(ret, "break")
        mock_status.assert_called_once_with("HTMLを書き出しました: sample.html", timeout=3000)

    def test_on_export_html_cancel_does_not_show_status(self):
        view = MindMapView(self.root)
        with patch.object(view.persistence, "on_export_html", return_value=None), \
             patch.object(view, "show_status_message") as mock_status:
            ret = view.on_export_html()
        self.assertEqual(ret, "break")
        mock_status.assert_not_called()

    def test_menu_contains_export_item_and_read_only_excludes_binding(self):
        view = MindMapView(self.root)
        menubar_name = self.root.cget("menu")
        menubar = self.root.nametowidget(menubar_name)
        filemenu = self.root.nametowidget(menubar.entrycget("File", "menu"))
        labels = []
        end_idx = filemenu.index("end")
        for i in range(end_idx + 1):
            if filemenu.type(i) == "command":
                labels.append(filemenu.entrycget(i, "label"))
        self.assertIn("Export as HTML... (Ctrl+E)", labels)
        self.assertTrue(bool(self.root.bind("<Control-e>")))

        ro_top = tk.Toplevel(self.root)
        ro_top.withdraw()
        try:
            MindMapView(ro_top, read_only=True)
            self.assertEqual(ro_top.bind("<Control-e>"), "")
        finally:
            ro_top.destroy()


if __name__ == "__main__":
    unittest.main()
