"""Markdown -> Substack ProseMirror via markdown-it-py.

Implements Post.from_markdown() using a real CommonMark parser (markdown-it-py)
plus the standard footnote plugin, with a small renderer that walks the syntax
tree into Substack's node schema.

Node construction goes through ``substack.nodes`` so the (undocumented) schema
lives in exactly one place.

Footnotes: Substack numbers footnote anchors by their position in the document
and pairs them one-to-one, in order, with the footnote blocks at the end (it
ignores any explicit number and does not support one block serving several
anchors). So each reference is emitted as its own sequentially-numbered anchor,
and a matching footnote block is appended for each -- a definition referenced
more than once is duplicated, which mirrors how Substack's own editor behaves.
"""

from __future__ import annotations

import base64
import copy
import json
import re
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode
from mdit_py_plugins.attrs import attrs_plugin
from mdit_py_plugins.container import container_plugin
from mdit_py_plugins.dollarmath import dollarmath_plugin
from mdit_py_plugins.footnote import footnote_plugin
from mdit_py_plugins.subscript import sub_plugin
from mdit_py_plugins.superscript import superscript_plugin

from substack import nodes
from substack.nodes import MarkType, NodeType

_MARK_FOR = {
    "strong": {"type": MarkType.STRONG},
    "em": {"type": MarkType.EM},
    "s": {"type": MarkType.STRIKETHROUGH},
    "sup": {"type": MarkType.SUPERSCRIPT},
    "sub": {"type": MarkType.SUBSCRIPT},
}


def parse_node_marker(comment_content: str) -> dict | None:
    """
    Parse a python-substack-node:v1 comment marker and return the parsed JSON dictionary.

    If it is not a python-substack-node:v1 marker, returns None.
    If it is an attempted marker but is corrupt/malformed, raises ValueError.
    """
    clean = comment_content.strip()
    match = re.match(
        r"^<!--\s*python-substack-node:v1\s+([A-Za-z0-9_-]+=*)\s*-->$", clean
    )
    if not match:
        if "python-substack-node:v1" in clean:
            raise ValueError("Corrupt marker format")
        return None

    encoded = match.group(1)

    try:
        padding = len(encoded) % 4
        if padding:
            encoded += "=" * (4 - padding)
        decoded_bytes = base64.urlsafe_b64decode(encoded.encode("ascii"))
    except Exception as exc:
        raise ValueError("Invalid URL-safe base64 in marker") from exc

    try:
        decoded_str = decoded_bytes.decode("utf-8")
    except Exception as exc:
        raise ValueError("Invalid UTF-8 in marker") from exc

    try:
        data = json.loads(decoded_str)
    except Exception as exc:
        raise ValueError("Invalid JSON in marker") from exc

    if not isinstance(data, dict):
        raise ValueError("Marker payload is not a top-level JSON object")

    node_type = data.get("type")
    if not isinstance(node_type, str) or not node_type:
        raise ValueError("Marker payload has missing or empty 'type'")

    return data


def parse_image_marker(comment_content: str) -> dict | None:
    clean = comment_content.strip()
    match = re.match(
        r"^<!--\s*python-substack-image:(v1|v2)\s+([A-Za-z0-9_-]+=*)\s*-->$", clean
    )
    if not match:
        if "python-substack-image:" in clean:
            raise ValueError("Corrupt image marker format")
        return None
    version_str, encoded = match.group(1), match.group(2)
    encoded += "=" * (-len(encoded) % 4)
    try:
        decoded_bytes = base64.urlsafe_b64decode(encoded.encode("ascii"))
    except Exception as exc:
        raise ValueError("Invalid image marker") from exc
    try:
        attrs = json.loads(decoded_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError("Invalid image marker") from exc
    if not isinstance(attrs, dict):
        raise ValueError("Invalid image marker attributes")

    if version_str == "v1":
        if any(key in {"src", "alt", "href", "isProcessing"} for key in attrs):
            raise ValueError("Invalid image marker attributes")
        return {"version": 1, "src": None, "attrs": attrs}

    if version_str == "v2":
        if "src" not in attrs or not isinstance(attrs["src"], str):
            raise ValueError("Invalid image marker attributes")
        if any(key in {"alt", "href", "isProcessing"} for key in attrs):
            raise ValueError("Invalid image marker attributes")
        preserved = {k: v for k, v in attrs.items() if k != "src"}
        return {"version": 2, "src": attrs["src"], "attrs": preserved}

    return None


def _make_parser() -> MarkdownIt:
    return (
        MarkdownIt("commonmark")
        .use(footnote_plugin)
        # Pandoc-style delimiters: no whitespace just inside the dollars and no
        # digit just outside them, so paired currency amounts ("$5 ... $10")
        # stay plain text instead of becoming math.
        .use(dollarmath_plugin, allow_space=False, allow_digits=False)
        .use(sub_plugin)
        .use(superscript_plugin)
        .use(container_plugin, name="pullquote")
        .use(container_plugin, name="callout")
        # Pandoc-style span attributes, `[text]{style="color:#hex"}`, for text
        # color and highlight. Restricted to spans only (`after=()`) so a
        # stray `{...}` after an image, link or inline code is left as text.
        .use(attrs_plugin, after=(), spans=True)
        .enable("strikethrough")
    )


def _coalesce(out_nodes: List[Dict]) -> List[Dict]:
    """Merge adjacent text nodes that carry identical marks (e.g. softbreaks)."""
    merged: List[Dict] = []
    for node in out_nodes:
        if (
            merged
            and node.get("type") == NodeType.TEXT
            and merged[-1].get("type") == NodeType.TEXT
            and node.get("marks") == merged[-1].get("marks")
        ):
            merged[-1]["text"] += node["text"]
        else:
            merged.append(node)
    return merged


def _style_marks(attrs: Dict) -> List[Dict]:
    """Map a span's `style` attribute to textStyle/highlight marks.

    Only `color` and `background-color` declarations are recognized; any
    other declaration is ignored rather than rejected, since `{...}` spans
    are also used (via the attrs plugin) for plain CSS-style attributes in
    general, not just color. The last nonempty declaration for each property
    wins, so each style contributes at most one mark of its type.
    """
    style = attrs.get("style", "")
    marks: Dict[str, Dict] = {}
    for declaration in style.split(";"):
        prop, _, value = declaration.partition(":")
        prop, value = prop.strip().lower(), value.strip()
        if not value:
            continue
        if prop == "color":
            marks[MarkType.TEXT_STYLE] = nodes.text_style_mark(value)
        elif prop == "background-color":
            marks[MarkType.HIGHLIGHT] = nodes.highlight_mark(value)
    return list(marks.values())


def _render_inline(node: SyntaxTreeNode, marks: List[Dict], ctx: Dict) -> List[Dict]:
    """Render an inline subtree into a flat list of text / anchor nodes."""
    out: List[Dict] = []
    for child in node.children:
        t = child.type
        if t == "text":
            if child.content:
                out.append(nodes.text(child.content, marks))
        elif t == "code_inline":
            out.append(nodes.text(child.content, marks + [nodes.code_mark()]))
        elif t == "math_inline":
            out.append(nodes.latex_inline(child.content.strip()))
        elif t in _MARK_FOR:
            out.extend(_render_inline(child, marks + [_MARK_FOR[t]], ctx))
        elif t == "link":
            href = child.attrs.get("href", "")
            out.extend(_render_inline(child, marks + [nodes.link_mark(href)], ctx))
        elif t == "span":
            # Replace inherited styles without mutating the parent/sibling marks.
            span_marks = {mark["type"]: mark for mark in marks}
            span_marks.update(
                (mark["type"], mark) for mark in _style_marks(child.attrs)
            )
            out.extend(_render_inline(child, list(span_marks.values()), ctx))
        elif t in ("softbreak", "hardbreak"):
            out.append(nodes.text(" ", marks))
        elif t == "footnote_ref":
            # Number anchors by document position and record which definition each
            # one points to, so matching blocks can be emitted 1:1 afterwards.
            ctx["order"].append(child.meta["id"])
            out.append(nodes.footnote_anchor(len(ctx["order"])))
        elif t == "image":
            # Inline images are rare in this schema; fall back to alt text.
            alt = child.attrs.get("alt") or "".join(
                c.content for c in child.children if c.type == "text"
            )
            if alt:
                out.append(nodes.text(alt, marks))
        elif t == "html_inline":
            if "python-substack-image:" in child.content:
                raise ValueError("Image marker must immediately follow an image")
            marker_data = parse_node_marker(child.content)
            if marker_data is not None:
                out.append(marker_data)
    return _coalesce(out)


def _only_image(inline: SyntaxTreeNode) -> Optional[SyntaxTreeNode]:
    """If an inline node is just an image (optionally wrapped in a link), return it."""
    kids = [c for c in inline.children if c.type != "softbreak"]
    if len(kids) == 1 and kids[0].type == "image":
        return kids[0]
    if len(kids) == 1 and kids[0].type == "link":
        inner = [c for c in kids[0].children if c.type != "softbreak"]
        if len(inner) == 1 and inner[0].type == "image":
            img = inner[0]
            img._link_href = kids[0].attrs.get("href")  # type: ignore[attr-defined]
            return img
    return None


def _uploaded_image_details(uploaded: Dict) -> Dict:
    """Pick the image's real size and type out of Substack's upload response."""
    details: Dict = {}
    width, height = uploaded.get("imageWidth"), uploaded.get("imageHeight")
    # Only trust the dimensions as a pair: a lone or malformed value would
    # distort the image, which is worse than the placeholder size.
    if all(type(value) is int and value > 0 for value in (width, height)):
        details["width"], details["height"] = width, height
    if type(uploaded.get("bytes")) is int:
        details["size_bytes"] = uploaded["bytes"]
    if isinstance(uploaded.get("contentType"), str):
        details["mime_type"] = uploaded["contentType"]
    return details


def _captioned_image(img: SyntaxTreeNode, api, markdown_dir=None) -> Dict:
    src = img.attrs.get("src", "")
    details: Dict = {}
    if api is not None and (
        urlsplit(src).scheme.lower() not in ("http", "https")
        and not src.startswith("//")
    ):
        # Markdown destinations encode spaces and non-ASCII characters as URLs.
        path = Path(unquote(src)).expanduser()
        if not path.is_file() and src.startswith("/"):
            # Preserve legacy root-relative asset paths only when they resolve
            # to a real file; an existing absolute path always takes precedence.
            relative = Path(unquote(src[1:]))
            if relative.is_file():
                path = relative
        if not path.is_file() and markdown_dir is not None:
            # A relative path that is not in the working directory may be
            # relative to the Markdown file it was written in.
            beside_markdown = Path(markdown_dir) / path
            if beside_markdown.is_file():
                path = beside_markdown
        if not path.is_file():
            raise FileNotFoundError(f"Local image file not found: {path}")
        try:
            uploaded = api.get_image(str(path))
            url = uploaded.get("url")
            if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                raise ValueError("Upload did not return an HTTP image URL")
        except Exception as exc:
            raise ValueError(f"Failed to upload local image: {path}") from exc
        src = url
        details = _uploaded_image_details(uploaded)
    # markdown-it stores the image alt text as the node's content, not in attrs.
    alt = img.content or img.attrs.get("alt") or None
    # Standard markdown image title `![alt](src "caption")` maps to Substack's caption node.
    title = img.attrs.get("title") or None
    caption = [nodes.text(title)] if title else None
    return nodes.captioned_image(
        src,
        alt=alt,
        href=getattr(img, "_link_href", None),
        caption=caption,
        **details,
    )


def _render_block(node: SyntaxTreeNode, api, ctx: Dict) -> List[Dict]:
    """Render a block-level node into zero or more Substack nodes."""
    t = node.type

    if t == "html_block":
        marker_data = parse_node_marker(node.content)
        if marker_data is not None:
            return [marker_data]
        return []

    if t == "paragraph":
        inline = node.children[0]
        img = _only_image(inline)
        if img is not None:
            return [_captioned_image(img, api, ctx.get("markdown_dir"))]
        return [nodes.paragraph(_render_inline(inline, [], ctx))]

    if t == "heading":
        level = int(node.tag[1])
        return [nodes.heading(_render_inline(node.children[0], [], ctx), level=level)]

    if t == "hr":
        return [nodes.horizontal_rule()]

    if t in ("fence", "code_block"):
        return [
            nodes.code_block(
                node.content.rstrip("\n"), language=node.info.strip() or None
            )
        ]

    if t == "blockquote":
        paras: List[Dict] = []
        for child in node.children:
            paras.extend(_render_block(child, api, ctx))
        return [nodes.blockquote(paras)]

    if t == "bullet_list":
        return [nodes.bullet_list(_render_list_items(node, api, ctx))]

    if t == "ordered_list":
        return [nodes.ordered_list(_render_list_items(node, api, ctx))]

    # "$$...$$ (label)" tokenizes as math_block_label; Substack has no equation
    # labels, so it renders like an unlabeled block.
    if t in ("math_block", "math_block_label"):
        return [nodes.latex_block(node.content.strip())]

    if t == "container_pullquote":
        return [nodes.pullquote(_render_container_body(node, api, ctx))]

    if t == "container_callout":
        return [nodes.callout_block(_render_container_body(node, api, ctx))]

    # footnote_block is handled separately in markdown_to_doc; ignore it here.
    return []


def _render_container_body(node: SyntaxTreeNode, api, ctx: Dict) -> List[Dict]:
    body: List[Dict] = []
    for child in node.children:
        body.extend(_render_block(child, api, ctx))
    return body


def _render_list_items(list_node: SyntaxTreeNode, api, ctx: Dict) -> List[Dict]:
    items = []
    for li in list_node.children:
        content: List[Dict] = []
        for child in li.children:
            content.extend(_render_block(child, api, ctx))
        items.append({"type": NodeType.LIST_ITEM, "content": content})
    return items


def _footnote_definitions(
    tree: SyntaxTreeNode, api, markdown_dir=None
) -> Dict[int, List[Dict]]:
    """Map each footnote id to its rendered block content."""
    definitions: Dict[int, List[Dict]] = {}
    for node in tree.children:
        if node.type != "footnote_block":
            continue
        for fn in node.children:
            # A footnote's own content should not register anchors of its own.
            local_ctx = {"order": [], "markdown_dir": markdown_dir}
            content: List[Dict] = []
            for child in fn.children:
                content.extend(_render_block(child, api, local_ctx))
            definitions[fn.meta["id"]] = content
    return definitions


def markdown_to_doc(
    markdown_content: str,
    api=None,
    track_markers: Optional[List] = None,
    markdown_dir=None,
) -> List[Dict]:
    """Convert Markdown into a list of Substack ProseMirror block nodes.

    ``markdown_dir`` is the folder of the file the Markdown came from. A
    relative local image path that is not found in the working directory is
    then looked up in that folder.
    """
    tree = SyntaxTreeNode(_make_parser().parse(markdown_content))

    definitions = _footnote_definitions(tree, api, markdown_dir)

    ctx: Dict = {"order": [], "markdown_dir": markdown_dir}
    out: List[Dict] = []
    last_was_image = False
    last_image_idx: Optional[int] = None

    for node in tree.children:
        if node.type == "footnote_block":
            last_was_image = False
            continue
        if node.type == "html_block":
            marker = parse_image_marker(node.content)
            if marker is not None:
                if not last_was_image or last_image_idx is None:
                    raise ValueError("Image marker must immediately follow an image")
                last_was_image = False
                out[last_image_idx]["content"][0]["attrs"].update(marker["attrs"])
                out[last_image_idx]["content"][0]["attrs"]["isProcessing"] = False
                if track_markers is not None:
                    track_markers[-1] = marker
                continue
            last_was_image = False

        rendered = _render_block(node, api, ctx)
        if rendered:
            for blk in rendered:
                out.append(blk)
                if blk.get("type") == NodeType.CAPTIONED_IMAGE:
                    last_was_image = True
                    last_image_idx = len(out) - 1
                    if track_markers is not None:
                        track_markers.append(None)
                else:
                    last_was_image = False
        else:
            last_was_image = False

    # Emit one footnote block per reference, in anchor order, numbered to match.
    for number, footnote_id in enumerate(ctx["order"], start=1):
        content = copy.deepcopy(definitions.get(footnote_id, []))
        out.append(nodes.footnote(number, content))

    return out
