import base64
import html
import json
import logging
import os
import re
import tempfile
from typing import Dict, List, Optional, Tuple

from .constants import BRANCH_COLORS, COLOR_ROOT_OUTLINE
from .layout import compute_root_child_angles
from .models import MindMapModel, Node

logger = logging.getLogger(__name__)

# py_mind_memo でサポートするマークアップタグ（GraphicsEngine.MARKUP_PATTERN と同一仕様）
MARKUP_PATTERN = re.compile(r'(<br/?>|<b>|</b>|<i>|</i>|<u>|</u>|<c:#[0-9a-fA-F]{6}>|</c>)')

_TEMPLATE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "assets",
    "export",
    "viewer.html",
)


def sanitize_default_filename(raw_text: str, max_len: int = 20) -> str:
    """ルートトピックのテキストからファイル名に安全なデフォルト文字列を生成する。"""
    # マークアップタグを除去 (e.g. <b>...</b>)
    name = re.sub(r'<[^>]+>', '', raw_text or "")
    # 改行、タブ、スペース、禁止文字をアンダースコアに置換
    name = re.sub(r'[\s\\/:*?"<>|]+', '_', name)
    # 前後のアンダースコアを除去
    default_name = name.strip('_')

    if len(default_name) > max_len:
        default_name = default_name[:max_len]

    return default_name


def strip_markup(text: str) -> str:
    """許可されたマークアップタグを除去し、タイトル表示用のプレーンテキストを返す。"""
    if not text:
        return ""
    parts = MARKUP_PATTERN.split(text)
    plain_parts: List[str] = []
    for part in parts:
        if not part:
            continue
        if part in ("<br>", "<br/>"):
            plain_parts.append(" ")
        elif MARKUP_PATTERN.fullmatch(part):
            continue
        else:
            plain_parts.append(part)
    plain = "".join(plain_parts)
    plain = re.sub(r'[\r\n\t]+', ' ', plain)
    plain = re.sub(r' {2,}', ' ', plain).strip()
    return plain


def render_rich_text_to_html(text: str) -> str:
    """py_mind_memo のマークアップ文字列を XSS 安全な HTML へ変換する。

    許可タグ (<b>, <i>, <u>, <c:#RRGGBB>, <br>) のみを HTML タグに変換し、
    それ以外のテキストはすべて html.escape でエスケープする。
    未閉じ・交差ネストもスタックで整合性を保ちながら閉じる。
    """
    if not text:
        return ""

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    parts = MARKUP_PATTERN.split(normalized)

    # スタック要素: (tag_kind, open_html, close_html)
    open_stack: List[Tuple[str, str, str]] = []
    out: List[str] = []

    def close_kind(target_kind: str) -> None:
        # スタック上に target_kind が存在する場合のみ閉じる（交差タグは一時的に閉じて再オープン）
        idx = -1
        for i in range(len(open_stack) - 1, -1, -1):
            if open_stack[i][0] == target_kind:
                idx = i
                break
        if idx == -1:
            return
        reopen: List[Tuple[str, str, str]] = []
        while len(open_stack) - 1 > idx:
            item = open_stack.pop()
            out.append(item[2])
            reopen.append(item)
        target = open_stack.pop()
        out.append(target[2])
        for item in reversed(reopen):
            out.append(item[1])
            open_stack.append(item)

    for part in parts:
        if not part:
            continue
        if part == "<b>":
            entry = ("b", "<strong>", "</strong>")
            open_stack.append(entry)
            out.append(entry[1])
        elif part == "</b>":
            close_kind("b")
        elif part == "<i>":
            entry = ("i", "<em>", "</em>")
            open_stack.append(entry)
            out.append(entry[1])
        elif part == "</i>":
            close_kind("i")
        elif part == "<u>":
            entry = ("u", "<u>", "</u>")
            open_stack.append(entry)
            out.append(entry[1])
        elif part == "</u>":
            close_kind("u")
        elif part.startswith("<c:") and part.endswith(">"):
            color_hex = part[3:-1]
            if re.fullmatch(r'#[0-9a-fA-F]{6}', color_hex):
                entry = ("c", f'<span style="color:{color_hex}">', "</span>")
                open_stack.append(entry)
                out.append(entry[1])
        elif part == "</c>":
            close_kind("c")
        elif part in ("<br>", "<br/>"):
            out.append("<br>")
        else:
            escaped = html.escape(part, quote=True)
            out.append(escaped.replace("\n", "<br>"))

    while open_stack:
        out.append(open_stack.pop()[2])

    return "".join(out)


def _detect_image_mime(raw_bytes: bytes) -> str:
    """画像バイト列のマジックバイトから MIME タイプを推定する。"""
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _resolve_node_image_data_uri(node: Node) -> Optional[str]:
    """ノードの画像データを Data URI として解決する。

    書き出し元 PC に元画像 (image_path) が存在する場合は高解像度の元画像を埋め込み、
    存在しない・読み込めない場合は JSON 内の縮小画像 (image_data) にフォールバックする。
    ローカルパス自体は出力に含めない。
    """
    if node.image_path and os.path.isfile(node.image_path):
        try:
            with open(node.image_path, "rb") as f:
                raw_bytes = f.read()
            if raw_bytes:
                mime = _detect_image_mime(raw_bytes)
                b64 = base64.b64encode(raw_bytes).decode("ascii")
                return f"data:{mime};base64,{b64}"
        except OSError as e:
            logger.warning(
                "Failed to read original image for node %s; falling back to embedded thumbnail: %s",
                node.id,
                e,
            )

    if node.image_data:
        cleaned = "".join(node.image_data.split())
        if cleaned:
            return f"data:image/png;base64,{cleaned}"

    return None


def _resolve_node_icon_data_uri(node: Node) -> Optional[str]:
    """ノードのアイコンデータを Data URI として解決する（icon_path は出力しない）。"""
    icon_data = getattr(node, "icon_data", None)
    if icon_data:
        cleaned = "".join(icon_data.split())
        if cleaned:
            return f"data:image/png;base64,{cleaned}"
    return None


def _compute_root_child_layout_meta(root: Node) -> Dict[str, Tuple[str, int]]:
    """ルート直下の子ノードの左右方向と縦並び順を layout.py の規則に従って計算する。"""
    children = root.children
    n = len(children)
    if n == 0:
        return {}

    angles = compute_root_child_angles(n)
    right_pairs: List[Tuple[float, Node]] = []
    left_pairs: List[Tuple[float, Node]] = []

    for child, angle in zip(children, angles):
        if angle <= 180.0:
            right_pairs.append((angle, child))
        else:
            left_pairs.append((angle, child))

    right_pairs.sort(key=lambda t: t[0])
    left_pairs.sort(key=lambda t: t[0], reverse=True)

    meta: Dict[str, Tuple[str, int]] = {}
    for order, (_, node) in enumerate(right_pairs):
        meta[node.id] = ("right", order)
    for order, (_, node) in enumerate(left_pairs):
        meta[node.id] = ("left", order)
    return meta


def _serialize_node(
    node: Node,
    branch_color: str,
    direction: Optional[str],
    side_order: Optional[int],
    node_ids: set,
    root_child_meta: Dict[str, Tuple[str, int]],
) -> dict:
    """Node ツリーをビューア用のクリーンな辞書構造に変換する（ローカルパスは一切含めない）。"""
    node_ids.add(node.id)
    is_root = node.parent is None

    serialized_children = []
    for idx, child in enumerate(node.children):
        if is_root:
            child_color = BRANCH_COLORS[idx % len(BRANCH_COLORS)]
            child_dir, child_order = root_child_meta.get(child.id, ("right", idx))
        else:
            child_color = branch_color
            child_dir = direction
            child_order = idx

        serialized_children.append(
            _serialize_node(
                child,
                branch_color=child_color,
                direction=child_dir,
                side_order=child_order,
                node_ids=node_ids,
                root_child_meta=root_child_meta,
            )
        )

    payload = {
        "id": node.id,
        "text_html": render_rich_text_to_html(node.text),
        "plain_text": strip_markup(node.text),
        "direction": direction,
        "branch_color": branch_color,
        "collapsed": bool(node.collapsed),
        "image_data_uri": _resolve_node_image_data_uri(node),
        "icon_data_uri": _resolve_node_icon_data_uri(node),
        "children": serialized_children,
    }
    if side_order is not None:
        payload["side_order"] = side_order
    return payload


def _build_export_payload(model: MindMapModel) -> dict:
    """MindMapModel 全体からビューア埋め込み用のペイロードを構築する。"""
    node_ids = set()
    root_child_meta = _compute_root_child_layout_meta(model.root)
    root_payload = _serialize_node(
        model.root,
        branch_color=COLOR_ROOT_OUTLINE,
        direction=None,
        side_order=None,
        node_ids=node_ids,
        root_child_meta=root_child_meta,
    )

    valid_refs = [
        {
            "id": ref.id,
            "source_id": ref.source_id,
            "target_id": ref.target_id,
        }
        for ref in model.references
        if ref.source_id in node_ids and ref.target_id in node_ids
    ]

    return {
        "root": root_payload,
        "references": valid_refs,
    }


def _escape_json_for_html(json_str: str) -> str:
    """<script type="application/json"> 内に安全に埋め込むためのエスケープを行う。"""
    return (
        json_str
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _load_viewer_template() -> str:
    """HTML ビューアテンプレートを読み込む。"""
    with open(_TEMPLATE_PATH, "r", encoding="utf-8") as f:
        return f.read()


def export_model_to_html(model: MindMapModel) -> str:
    """MindMapModel を自己完結した単一 HTML 文字列へ変換する。"""
    template = _load_viewer_template()
    payload = _build_export_payload(model)
    title_plain = payload["root"]["plain_text"] or "Mind Map"
    title_escaped = html.escape(title_plain, quote=True)

    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    safe_json = _escape_json_for_html(raw_json)

    output = template.replace("__MINDMAP_TITLE__", title_escaped)
    output = output.replace("__MINDMAP_DATA_JSON__", safe_json, 1)
    return output


def export_model_to_html_file(model: MindMapModel, file_path: str) -> None:
    """MindMapModel を単一 HTML ファイルとしてアトミックに書き出す。"""
    html_content = export_model_to_html(model)
    dir_name = os.path.dirname(os.path.abspath(file_path))
    fd, temp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(html_content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, file_path)
    except Exception:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
        raise
