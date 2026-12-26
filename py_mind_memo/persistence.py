import json
from tkinter import filedialog, messagebox
from typing import Optional

from .html_exporter import export_model_to_html_file, sanitize_default_filename

class PersistenceHandler:
    """ファイルの保存・読み込みを管理するクラス"""
    def __init__(self, model, render_callback, history=None):
        self.model = model
        self.render_callback = render_callback
        self.history = history
        self.current_file_path = None

    def on_save(self, event=None):
        if self.current_file_path:
            return self._write_to_file(self.current_file_path)
        else:
            return self.on_save_as(event)

    def on_save_as(self, event=None):
        default_name = sanitize_default_filename(self.model.root.text)
        
        file_path = filedialog.asksaveasfilename(
            defaultextension=".json",
            initialfile=default_name,
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")]
        )
        
        if file_path:
            return self._write_to_file(file_path)
        return False

    def on_export_html(self, event=None) -> Optional[str]:
        """現在のマインドマップを自己完結した単一HTMLファイルとして書き出す。

        通常の保存状態 (current_file_path, is_modified, history) は変更しない。
        """
        default_name = sanitize_default_filename(self.model.root.text) or "mindmap"

        file_path = filedialog.asksaveasfilename(
            defaultextension=".html",
            initialfile=default_name,
            filetypes=[("HTML files", "*.html"), ("All files", "*.*")]
        )

        if not file_path:
            return None

        try:
            export_model_to_html_file(self.model, file_path)
            return file_path
        except Exception as e:
            messagebox.showerror("Error", f"Failed to export HTML to {file_path}: {e}")
            return None

    def _write_to_file(self, file_path):
        """共通のファイル書き込み処理"""
        try:
            data = self.model.save()
            self._perform_write_to_file(file_path, data)
            self.current_file_path = file_path
            self.model.is_modified = False
            if self.history:
                self.history.mark_saved()
            return True
        except Exception as e:
            messagebox.showerror("Error", f"Failed to save to {file_path}: {e}")
            return False

    def _perform_write_to_file(self, file_path, data):
        """アトミックな書き込みを行う。一時ファイルを作成し、成功時のみ置換する。"""
        import tempfile
        import os

        dir_name = os.path.dirname(os.path.abspath(file_path))
        # ターゲットと同じディレクトリに一時ファイルを作成
        fd, temp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=4)
                f.flush()
                os.fsync(f.fileno())
            # アトミックに置換
            os.replace(temp_path, file_path)
        except Exception:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            raise

    def on_open(self, event=None):
        file_path = filedialog.askopenfilename(
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")]
        )
        if file_path:
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.model.load(data)
                self.model.is_modified = False
                if self.history:
                    self.history.clear()
                self.current_file_path = file_path
                self.render_callback(root_node=self.model.root)
            except Exception as e:
                messagebox.showerror("Error", f"Failed to load from {file_path}: {e}")

    def on_open_template(self, file_path):
        if file_path:
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.model.load(data)
                self.model.is_modified = True
                if self.history:
                    self.history.clear(is_saved=False)
                self.current_file_path = None
                self.render_callback(root_node=self.model.root)
            except Exception as e:
                messagebox.showerror("Error", f"Failed to load template from {file_path}: {e}")

    def open_from_path(self, file_path):
        """指定されたパスからファイルをロードする（編集フラグを変更しない読み込み専用用途向け）。"""
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.model.load(data)
            self.model.is_modified = False
            if self.history:
                self.history.clear()
            self.current_file_path = None
            self.render_callback(root_node=self.model.root)
        except Exception as e:
            messagebox.showerror("Error", f"Failed to load from {file_path}: {e}")
