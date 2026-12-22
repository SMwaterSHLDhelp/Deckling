"""Small web lookup for the running game. No browser, no API key required."""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import ipaddress
import json
import os
import random
import re
import time
import urllib.parse
import urllib.robotparser
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any

from .http_util import USER_AGENT, check_url

SEARCH_PROVIDERS = ("duckduckgo", "searxng", "brave", "tavily", "serper")
PREFERRED_HOSTS = (
    "fandom.com",
    "wiki.gg",
    "pcgamingwiki.com",
    "steamcommunity.com",
    "steampowered.com",
)
CACHE_SECONDS = 24 * 60 * 60
MIN_INTERVAL = 1.5
SEARCH_TIMEOUT = 8
PAGE_TIMEOUT = 8
ROBOTS_TIMEOUT = 4
MAX_PAGE_BYTES = 400_000
MAX_TEXT = 5500
CACHE_TEXT = 24_000
MAX_RESULTS = 6
MAX_REDIRECTS = 3
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

Fetch = Callable[..., tuple[int, bytes]]
Sleep = Callable[[float], None]


def normalize_web(raw: Any) -> dict[str, Any]:
    prefs = {
        "enabled": True,
        "provider": "duckduckgo",
        "searxng_url": "",
        "brave_key": "",
        "tavily_key": "",
        "serper_key": "",
    }
    if isinstance(raw, dict):
        if "enabled" in raw:
            prefs["enabled"] = bool(raw["enabled"])
        provider = str(raw.get("provider") or "").strip().lower()
        if provider in SEARCH_PROVIDERS:
            prefs["provider"] = provider
        prefs["searxng_url"] = str(raw.get("searxng_url") or "").strip()[:300]
        for key in ("brave_key", "tavily_key", "serper_key"):
            if key in raw and raw[key] is not None:
                prefs[key] = str(raw[key]).strip()[:400]
    return prefs


def public_web(raw: Any) -> dict[str, Any]:
    prefs = normalize_web(raw)
    return {
        "enabled": prefs["enabled"],
        "provider": prefs["provider"],
        "searxng_url": prefs["searxng_url"],
        "has_brave_key": bool(prefs["brave_key"]),
        "has_tavily_key": bool(prefs["tavily_key"]),
        "has_serper_key": bool(prefs["serper_key"]),
    }


def _host(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")


def blocked_host(host: str) -> bool:
    name = (host or "").lower().rstrip(".")
    if not name or name == "localhost" or name.endswith(".localhost") or name.endswith(".local"):
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return False
    return (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def _connection(parts: urllib.parse.SplitResult, timeout: float) -> http.client.HTTPConnection:
    host = parts.hostname or ""
    if parts.scheme == "https":
        return http.client.HTTPSConnection(host, parts.port or 443, timeout=timeout)
    return http.client.HTTPConnection(host, parts.port or 80, timeout=timeout)


def _path_of(parts: urllib.parse.SplitResult) -> str:
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return path


def fetch_url(
    url: str,
    timeout: float,
    max_bytes: int,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    method: str = "GET",
) -> tuple[int, bytes]:
    """Fetch one public URL, following a few redirects. Status codes are returned, not raised."""
    fetch_url.set_cookies = []  # type: ignore[attr-defined]
    current = url
    payload = body
    verb = method.upper()
    for _hop in range(MAX_REDIRECTS + 1):
        parts = check_url(current)
        if blocked_host(parts.hostname or ""):
            raise ValueError("That address is not a public web page")
        outgoing = {"User-Agent": USER_AGENT, "Accept": "text/html,application/json;q=0.9,*/*;q=0.8"}
        if headers and verb == method.upper() and current == url:
            outgoing.update(headers)
        if payload is not None:
            outgoing["Content-Length"] = str(len(payload))
        conn = _connection(parts, timeout)
        try:
            conn.request(verb, _path_of(parts), body=payload, headers=outgoing)
            response = conn.getresponse()
            status = response.status
            if status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location") or ""
                response.read(1024)
                if not location:
                    raise ValueError("The site redirected without a destination")
                current = urllib.parse.urljoin(current, location)
                payload = None
                verb = "GET"
                continue
            raw = b""
            while len(raw) < max_bytes:
                chunk = response.read(min(8192, max_bytes - len(raw)))
                if not chunk:
                    break
                raw += chunk
            encoding = (response.getheader("Content-Encoding") or "").lower()
            if "gzip" in encoding or raw[:2] == b"\x1f\x8b":
                try:
                    raw = gzip.decompress(raw)
                except (OSError, EOFError, gzip.BadGzipFile):
                    pass
            cookies: list[str] = []
            for value in response.msg.get_all("Set-Cookie") or []:
                pair = str(value).split(";", 1)[0].strip()
                if "=" in pair:
                    cookies.append(pair)
            fetch_url.set_cookies = cookies  # type: ignore[attr-defined]
            return status, raw
        finally:
            conn.close()
    raise ValueError("The site redirected too many times")


_VOID = {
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
_SKIP_TAGS = {
    "script",
    "style",
    "noscript",
    "template",
    "svg",
    "iframe",
    "canvas",
    "nav",
    "header",
    "footer",
    "form",
    "button",
    "dialog",
    "select",
    "textarea",
}
_SKIP_ROLES = {"navigation", "banner", "contentinfo", "complementary", "search"}
_BOILER_EXACT = {
    "mw-navigation",
    "mw-jump-link",
    "mw-jump",
    "mw-editsection",
    "mw-editsection-bracket",
    "navbox",
    "navbox-inner",
    "vertical-navbox",
    "catlinks",
    "printfooter",
    "fandom-community-header",
    "global-navigation",
    "right-rail",
    "page-footer",
    "license-description",
    "toc",
    "vector-toc",
    "sidebar",
    "breadcrumb",
    "breadcrumbs",
    "cookie",
    "cookies",
    "cookie-banner",
    "advert",
    "advertisement",
    "ads",
    "comments",
    "comment-section",
    "related",
    "related-pages",
    "wds-community-header",
    "wiki-page-header",
    "page-header__languages",
    "mw-indicators",
    "mw-references-wrap",
    "reference",
    "noprint",
    "mw-empty-elt",
}
_BOILER_PREFIX = (
    "navbox",
    "mw-editsection",
    "cookie",
    "advert",
    "breadcrumb",
    "related-",
    "comments-",
)
_TITLE_TAIL = re.compile(
    r"\s+[\|\-–—:]\s+(?:Fandom|wiki\.gg|PCGamingWiki|Steam Community|Wikipedia|Fextralife).*$",
    re.I,
)
_HEADING = re.compile(r"^(#{1,3})\s+(.*)$")
_STOP = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "what",
    "where",
    "when",
    "how",
    "does",
    "into",
    "your",
    "about",
    "have",
    "has",
    "are",
    "was",
    "were",
    "you",
    "game",
    "wiki",
    "page",
}


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict[str, str] | None = None, parent: _Node | None = None) -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list[_Node | str] = []
        self.parent = parent


class _TreeParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("document")
        self._stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open(tag, attrs, self_closing=tag in _VOID)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open(tag, attrs, self_closing=True)

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID:
            return
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if data:
            self._stack[-1].children.append(data)

    def _open(self, tag: str, attrs: list[tuple[str, str | None]], self_closing: bool) -> None:
        self._auto_close(tag)
        node = _Node(tag, {key: value or "" for key, value in attrs}, self._stack[-1])
        self._stack[-1].children.append(node)
        if not self_closing:
            self._stack.append(node)

    def _auto_close(self, tag: str) -> None:
        current = self._stack[-1].tag
        pairs = {
            "p": {"p"},
            "li": {"li"},
            "dt": {"dt", "dd"},
            "dd": {"dt", "dd"},
            "tr": {"tr"},
            "td": {"td", "th"},
            "th": {"td", "th"},
            "option": {"option"},
        }
        if current in pairs.get(tag, set()) and len(self._stack) > 1:
            self._stack.pop()


def _classes(node: _Node) -> set[str]:
    return {part for part in (node.attrs.get("class") or "").lower().split() if part}


def _ident(node: _Node) -> str:
    return (node.attrs.get("id") or "").strip().lower()


def _role(node: _Node) -> str:
    return (node.attrs.get("role") or "").strip().lower()


def _is_infobox(node: _Node) -> bool:
    classes = _classes(node)
    ident = _ident(node)
    if ident in {"infobox", "portable-infobox"}:
        return True
    return bool(classes & {"infobox", "portable-infobox", "infobox-wrapper", "pi-item"})


def _boiler_token(token: str) -> bool:
    name = token.lower().strip()
    if not name:
        return False
    if name in _BOILER_EXACT:
        return True
    return any(name.startswith(prefix) for prefix in _BOILER_PREFIX)


def _skip_node(node: _Node) -> bool:
    if node.tag in _SKIP_TAGS:
        return True
    if node.tag == "aside" and not _is_infobox(node) and "portable-infobox" not in _classes(node):
        return True
    if _role(node) in _SKIP_ROLES and not _is_infobox(node):
        return True
    if _boiler_token(_ident(node)):
        return True
    return any(_boiler_token(token) for token in _classes(node))


def _walk(node: _Node) -> list[_Node]:
    found = [node]
    for child in node.children:
        if isinstance(child, _Node):
            found.extend(_walk(child))
    return found


def _find(root: _Node, pred: Callable[[_Node], bool]) -> _Node | None:
    for node in _walk(root):
        if pred(node):
            return node
    return None


def _find_all(root: _Node, pred: Callable[[_Node], bool]) -> list[_Node]:
    return [node for node in _walk(root) if pred(node)]


def _text_of(node: _Node | str, *, skip_chrome: bool = True) -> str:
    if isinstance(node, str):
        return node
    if skip_chrome and node.tag != "document" and _skip_node(node):
        return ""
    if node.tag == "br":
        return "\n"
    parts: list[str] = []
    for child in node.children:
        parts.append(_text_of(child, skip_chrome=skip_chrome))
    return "".join(parts)


def _clean(value: str) -> str:
    return " ".join(str(value or "").split())


def _main_content(root: _Node) -> _Node:
    checks: tuple[Callable[[_Node], bool], ...] = (
        lambda node: _ident(node) == "mw-content-text",
        lambda node: "mw-parser-output" in _classes(node),
        lambda node: "guide" in _classes(node) or _ident(node) == "guide",
        lambda node: node.tag == "main",
        lambda node: node.tag == "article",
        lambda node: _role(node) == "main",
        lambda node: node.tag == "body",
    )
    for pred in checks:
        found = _find(root, pred)
        if found is not None:
            return found
    subsections = _find_all(root, lambda node: "subsection" in _classes(node))
    if subsections:
        wrapper = _Node("div")
        wrapper.children = list(subsections)
        return wrapper
    return root


def _page_title(root: _Node) -> str:
    og = _find(root, lambda node: node.tag == "meta" and (node.attrs.get("property") or "").lower() == "og:title")
    heading = _find(root, lambda node: node.tag == "h1")
    title_node = _find(root, lambda node: node.tag == "title")
    candidates = [
        _clean(og.attrs.get("content") or "") if og else "",
        _clean(_text_of(heading, skip_chrome=False)) if heading else "",
        _clean(_text_of(title_node, skip_chrome=False)) if title_node else "",
    ]
    for raw in candidates:
        title = _TITLE_TAIL.sub("", raw).strip()
        if title:
            return title[:160]
    return ""


def _page_description(root: _Node) -> str:
    for key, attr in (("name", "description"), ("property", "og:description")):
        node = _find(root, lambda item, key=key, attr=attr: item.tag == "meta" and (item.attrs.get(key) or "").lower() == attr)
        if node:
            text = _clean(node.attrs.get("content") or "")
            if text:
                return text[:400]
    return ""


def _cell_text(node: _Node) -> str:
    return _clean(_text_of(node).replace("\n", " "))


def _table_rows(table: _Node) -> list[list[str]]:
    rows: list[list[str]] = []
    for node in _walk(table):
        if node is table or node.tag != "tr" or _skip_node(node):
            continue
        cells = [_cell_text(child) for child in node.children if isinstance(child, _Node) and child.tag in {"td", "th"}]
        if any(cells):
            rows.append(cells)
    return rows


def _is_layout_table(table: _Node, rows: list[list[str]]) -> bool:
    classes = _classes(table)
    if classes & {"navbox", "navbox-inner", "vertical-navbox", "metadata", "ambox", "tmbox"}:
        return True
    if not rows:
        return True
    filled = [cell for row in rows for cell in row if cell]
    if len(filled) < 2:
        return True
    width = max((len(row) for row in rows), default=0)
    return width <= 1 and not _is_infobox(table)


def _markdown_table(rows: list[list[str]]) -> str:
    width = max(len(row) for row in rows)
    padded = [row + [""] * (width - len(row)) for row in rows]
    header = padded[0]
    body = padded[1:] or [[""] * width]
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    for row in body:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _infobox_lines(node: _Node) -> list[str]:
    lines: list[str] = []
    title = _find(node, lambda item: "pi-title" in _classes(item) or item.tag in {"caption", "h2"})
    if title:
        label = _clean(_text_of(title))
        if label:
            lines.append(label)
    for item in _find_all(node, lambda child: "pi-data" in _classes(child) or child.tag == "tr"):
        if item.tag == "tr":
            headers = [_cell_text(child) for child in item.children if isinstance(child, _Node) and child.tag == "th"]
            cells = [_cell_text(child) for child in item.children if isinstance(child, _Node) and child.tag == "td"]
            if headers and cells and headers[0] and cells[0]:
                lines.append(f"{headers[0]}: {cells[0]}")
            elif len(cells) >= 2 and cells[0] and cells[1]:
                lines.append(f"{cells[0]}: {cells[1]}")
            continue
        label_node = _find(item, lambda child: "pi-data-label" in _classes(child))
        value_node = _find(item, lambda child: "pi-data-value" in _classes(child))
        label = _cell_text(label_node) if label_node else ""
        value = _cell_text(value_node) if value_node else ""
        if label and value:
            lines.append(f"{label}: {value}")
    seen: set[str] = set()
    unique: list[str] = []
    for line in lines:
        if line not in seen:
            seen.add(line)
            unique.append(line)
    return unique


class _Markdown:
    def __init__(self) -> None:
        self.blocks: list[str] = []
        self._list: list[tuple[str, int]] = []

    def add(self, block: str) -> None:
        text = block.strip("\n")
        if text:
            self.blocks.append(text)

    def render(self, node: _Node) -> None:
        if _skip_node(node) and not _is_infobox(node):
            return
        if _is_infobox(node) and (node.tag in {"table", "aside", "div", "section"} or "portable-infobox" in _classes(node)):
            lines = _infobox_lines(node)
            if lines:
                self.add("\n".join(lines))
            return
        classes = _classes(node)
        if node.tag in {"h1", "h2", "h3", "h4", "h5", "h6"} or "subsectiontitle" in classes or "sectiontitle" in classes:
            level = min(int(node.tag[1]), 3) if node.tag.startswith("h") and node.tag[1:].isdigit() else 2
            text = _clean(_text_of(node))
            if text:
                self.add("#" * level + " " + text)
            return
        if node.tag == "pre":
            code = _text_of(node, skip_chrome=False).strip("\n")
            if code.strip():
                self.add("```\n" + code.rstrip() + "\n```")
            return
        if node.tag == "table":
            rows = _table_rows(node)
            if not _is_layout_table(node, rows):
                self.add(_markdown_table(rows))
            return
        if node.tag in {"ul", "ol"}:
            self._render_list(node, ordered=node.tag == "ol", depth=0)
            return
        if node.tag in {"p", "blockquote", "figcaption", "dd", "dt"}:
            text = self._inline(node)
            if text:
                self.add(text)
            return
        if node.tag == "hr":
            return
        for child in node.children:
            if isinstance(child, str):
                text = _clean(child)
                if text:
                    self.add(text)
            else:
                self.render(child)

    def _render_list(self, node: _Node, *, ordered: bool, depth: int) -> None:
        index = 1
        items: list[str] = []
        for child in node.children:
            if not isinstance(child, _Node) or child.tag != "li" or _skip_node(child):
                continue
            body_parts: list[str] = []
            nested: list[_Node] = []
            for part in child.children:
                if isinstance(part, _Node) and part.tag in {"ul", "ol"}:
                    nested.append(part)
                elif isinstance(part, _Node):
                    rendered = _Markdown()
                    rendered.render(part)
                    body_parts.append(" ".join(rendered.blocks) if rendered.blocks else _clean(_text_of(part)))
                else:
                    body_parts.append(part)
            text = _clean(" ".join(body_parts))
            mark = f"{index}." if ordered else "-"
            indent = "  " * depth
            if text:
                items.append(f"{indent}{mark} {text}")
            for nest in nested:
                nested_md = _Markdown()
                nested_md._render_list(nest, ordered=nest.tag == "ol", depth=depth + 1)
                items.extend(nested_md.blocks)
            index += 1
        if items:
            self.add("\n".join(items))

    def _inline(self, node: _Node) -> str:
        parts: list[str] = []
        for child in node.children:
            if isinstance(child, str):
                parts.append(child)
                continue
            if _skip_node(child):
                continue
            if child.tag == "br":
                parts.append("\n")
            elif child.tag == "code":
                code = _clean(_text_of(child, skip_chrome=False))
                if code:
                    parts.append(f"`{code}`")
            elif child.tag in {"ul", "ol", "table", "pre"}:
                nested = _Markdown()
                nested.render(child)
                if nested.blocks:
                    parts.append("\n" + "\n".join(nested.blocks) + "\n")
            else:
                parts.append(self._inline(child))
        joined = "".join(parts)
        lines = [_clean(line) for line in joined.splitlines()]
        return "\n".join(line for line in lines if line)


def _hint_terms(*hints: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for hint in hints:
        for word in re.findall(r"[a-z0-9]{3,}", str(hint or "").lower()):
            if word in _STOP or word in seen:
                continue
            seen.add(word)
            found.append(word)
    return found


def _split_sections(text: str) -> list[tuple[str, str]]:
    sections: list[tuple[str, str]] = []
    heading = ""
    body: list[str] = []
    for line in text.splitlines():
        match = _HEADING.match(line)
        if match:
            if heading or body:
                sections.append((heading, "\n".join(body).strip()))
            heading = line
            body = []
        else:
            body.append(line)
    if heading or body:
        sections.append((heading, "\n".join(body).strip()))
    return sections


def _join_section(heading: str, body: str) -> str:
    if heading and body:
        return heading + "\n" + body
    return heading or body


def excerpt_text(text: str, limit: int = MAX_TEXT, query: str = "", focus: str = "") -> str:
    blob = (text or "").strip()
    if limit <= 0 or len(blob) <= limit:
        return blob
    note = "\n\n[Truncated. Remaining sections omitted.]"
    budget = max(200, limit - len(note))
    sections = _split_sections(blob)
    if len(sections) <= 1:
        cut = blob[:budget].rsplit("\n", 1)[0].strip() or blob[:budget]
        return cut + note
    terms = _hint_terms(query, focus)
    intro_heading, intro_body = sections[0]
    used = len(_join_section(intro_heading, intro_body))
    ranked: list[tuple[int, int, str]] = []
    for index, (heading, body) in enumerate(sections[1:], start=1):
        block = _join_section(heading, body)
        haystack = f"{heading}\n{body}".lower()
        score = 0
        for term in terms:
            score += haystack.count(term) * (3 if term in heading.lower() else 1)
        ranked.append((score, index, block))
    if terms:
        ranked.sort(key=lambda item: (-item[0], item[1]))
    chosen = {0}
    for score, index, block in ranked:
        if terms and score <= 0 and used > budget // 3:
            continue
        extra = len(block) + 2
        if used + extra > budget:
            continue
        chosen.add(index)
        used += extra
    ordered = [_join_section(heading, body) for heading, body in sections]
    picked = [ordered[index] for index in range(len(ordered)) if index in chosen and ordered[index]]
    result = "\n\n".join(picked).strip()
    if len(result) > budget:
        result = result[:budget].rsplit("\n", 1)[0].strip() or result[:budget]
    if len(result) < len(blob):
        return result + note
    return result[:limit]


def extract_text(page: str, limit: int = MAX_TEXT, query: str = "", focus: str = "") -> tuple[str, str]:
    parser = _TreeParser()
    try:
        parser.feed(page or "")
        parser.close()
    except Exception:
        return "", ""
    root = parser.root
    title = _page_title(root)
    description = _page_description(root)
    main = _main_content(root)
    writer = _Markdown()
    writer.render(main)
    chunks: list[str] = []
    if description and description.lower() not in "\n".join(writer.blocks).lower():
        chunks.append(description)
    chunks.extend(writer.blocks)
    text = "\n\n".join(chunk for chunk in chunks if chunk).strip()
    if not text:
        fallback = _clean(_text_of(main))
        text = fallback
    return title, excerpt_text(text, limit=limit, query=query, focus=focus)


class _DuckParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._href = ""
        self._title: list[str] = []
        self._snippet: list[str] = []
        self._mode = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        classes = values.get("class", "")
        if tag == "a" and ("result__a" in classes or "result-link" in classes):
            self._flush()
            self._href = values.get("href", "")
            self._mode = "title"
        elif "result__snippet" in classes or "result-snippet" in classes:
            self._mode = "snippet"

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._mode == "title":
            self._mode = ""
        if tag in {"td", "a"} and self._mode == "snippet":
            self._mode = ""

    def handle_data(self, data: str) -> None:
        if self._mode == "title":
            self._title.append(data)
        elif self._mode == "snippet":
            self._snippet.append(data)

    def _flush(self) -> None:
        if self._href:
            self.results.append(
                {
                    "title": " ".join("".join(self._title).split()),
                    "url": _duck_target(self._href),
                    "snippet": " ".join("".join(self._snippet).split()),
                }
            )
        self._href = ""
        self._title = []
        self._snippet = []

    def close(self) -> None:
        self._flush()
        super().close()


def _duck_target(href: str) -> str:
    parsed = urllib.parse.urlsplit(href)
    query = urllib.parse.parse_qs(parsed.query)
    if "uddg" in query and query["uddg"]:
        return query["uddg"][0]
    if href.startswith("//"):
        return "https:" + href
    return href


def _browser_headers(referer: str = "") -> dict[str, str]:
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def _blocked_page(page: str) -> bool:
    lowered = page.lower()
    if "unfortunately, bots" in lowered or "anomaly-modal" in lowered:
        return True
    if "captcha" in lowered and "result__a" not in lowered and "b_algo" not in lowered:
        return True
    return False


def _bing_target(href: str) -> str:
    text = urllib.parse.unquote(href.replace("&amp;", "&"))
    if text.startswith("http") and "bing.com/ck/" not in text:
        return text
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(text).query)
    token = (query.get("u") or [""])[0]
    if token.startswith("a1"):
        payload = token[2:]
        payload += "=" * (-len(payload) % 4)
        try:
            decoded = base64.b64decode(payload).decode("utf-8", "replace")
        except (ValueError, UnicodeError):
            return ""
        if decoded.startswith("http"):
            return decoded
    return ""


def parse_bing(page: str) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for block in re.findall(r'<li class="b_algo".*?</li>', page, re.I | re.S):
        match = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.I | re.S)
        if not match:
            continue
        url = _bing_target(match.group(1))
        title = " ".join(re.sub(r"<[^>]+>", "", match.group(2)).split())
        if not url.startswith("http") or url in seen:
            continue
        seen.add(url)
        snippet_match = re.search(r'<p[^>]*>(.*?)</p>', block, re.I | re.S)
        snippet = " ".join(re.sub(r"<[^>]+>", " ", snippet_match.group(1)).split()) if snippet_match else ""
        found.append({"title": title, "url": url, "snippet": snippet})
        if len(found) >= MAX_RESULTS:
            break
    return found


def parse_duckduckgo(page: str) -> list[dict[str, str]]:
    parser = _DuckParser()
    try:
        parser.feed(page)
        parser.close()
    except Exception:
        return []
    return [item for item in parser.results if item["url"].startswith("http")]


def _rank(url: str) -> int:
    host = _host(url)
    for index, domain in enumerate(PREFERRED_HOSTS):
        if host == domain or host.endswith("." + domain):
            return index
    return len(PREFERRED_HOSTS)


def prefer_game_sources(results: list[dict[str, str]]) -> list[dict[str, str]]:
    decorated = list(enumerate(results))
    decorated.sort(key=lambda item: (_rank(item[1].get("url") or ""), item[0]))
    return [item for _index, item in decorated]


def _clip(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


class WebClient:
    """Search and page fetch with a disk cache, robots.txt, and a per-host pause."""

    def __init__(
        self,
        cache_dir: str,
        settings: dict[str, Any] | None = None,
        fetch: Fetch | None = None,
        sleep: Sleep | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.cache_dir = cache_dir
        self.settings = normalize_web(settings)
        self.fetch = fetch or fetch_url
        self.sleep = sleep or time.sleep
        self.clock = clock or time.monotonic
        self.sources: list[dict[str, str]] = []
        self._seen: dict[str, float] = {}
        self.enabled = bool(self.settings["enabled"])
        self.last_error = ""
        self.last_backend = ""
        self._cookies: dict[str, str] = {}

    def search(self, query: str, now: float | None = None) -> list[dict[str, str]]:
        text = " ".join(str(query or "").split())[:300]
        if not text or not self.enabled:
            return []
        stamp = time.time() if now is None else now
        self.last_error = ""
        self.last_backend = ""
        cached = self._read_cache("search", self._search_key(text), stamp)
        if isinstance(cached, list):
            results = [item for item in cached if isinstance(item, dict)]
            self._remember(results)
            self.last_backend = "saved results"
            return results
        try:
            results = self._search_live(text)
        except Exception as exc:
            self.last_error = " ".join(str(exc).split())[:300]
            return []
        results = prefer_game_sources(results)[:MAX_RESULTS]
        cleaned = [
            {"title": _clip(item.get("title"), 140), "url": item.get("url") or "", "snippet": _clip(item.get("snippet"), 280)}
            for item in results
            if str(item.get("url") or "").startswith("http")
        ]
        if cleaned:
            self._write_cache("search", self._search_key(text), cleaned, stamp)
            self._remember(cleaned)
        return cleaned

    def fetch_page(self, url: str, now: float | None = None, query: str = "", focus: str = "") -> dict[str, str]:
        target = str(url or "").strip()
        hint = " ".join(part for part in (query, focus) if str(part or "").strip())
        if not self.enabled:
            return {"url": target, "title": "", "text": ""}
        stamp = time.time() if now is None else now
        cached = self._read_cache("page", target, stamp)
        if isinstance(cached, dict) and cached.get("text"):
            self._remember([cached])
            text = excerpt_text(str(cached.get("text") or ""), MAX_TEXT, query=hint)
            return {"url": target, "title": str(cached.get("title") or ""), "text": text}
        try:
            final, _status, body = self._get_public(target, PAGE_TIMEOUT, MAX_PAGE_BYTES)
        except Exception as exc:
            return {"url": target, "title": "", "text": str(exc)[:200]}
        if not self._robots_allow(final):
            return {"url": final, "title": "", "text": "Skipped. This site's robots.txt disallows automated reading."}
        title, full = extract_text(body.decode("utf-8", "replace"), limit=CACHE_TEXT)
        page = {"url": final, "title": title, "text": full}
        if full:
            self._write_cache("page", target, page, stamp)
            self._remember([page])
        return {"url": final, "title": title, "text": excerpt_text(full, MAX_TEXT, query=hint)}

    def auto(self, game: str, question: str, now: float | None = None) -> str:
        """Snippets for a model that cannot call tools. Empty when lookup is off or nothing useful came back."""
        if not self.enabled:
            return ""
        name = _clip(game, 120)
        ask = _clip(question, 180)
        if not ask and not name:
            return ""
        query = f"{name} {ask}".strip()
        results = self.search(query, now=now)
        if not results:
            return ""
        lines = ["Web lookup (short excerpts):"]
        for item in results[:4]:
            lines.append(f"- {item['title']} — {item['url']}")
            if item.get("snippet"):
                lines.append(f"  {item['snippet']}")
        top = str(results[0].get("url") or "")
        if top.startswith("http"):
            page = self.fetch_page(top, now=now, query=query)
            excerpt = str(page.get("text") or "").strip()
            if excerpt and "robots.txt" not in excerpt and not excerpt.startswith("The site"):
                title = str(page.get("title") or results[0].get("title") or top)
                lines.append(f"Excerpt from {title}:")
                lines.append(excerpt)
        return "\n".join(lines)[:2200]

    def _search_key(self, query: str) -> str:
        provider = self.settings["provider"]
        extra = self.settings["searxng_url"] if provider == "searxng" else ""
        return f"{provider}\n{extra}\n{query.lower()}"

    def _search_live(self, query: str) -> list[dict[str, str]]:
        provider = self.settings["provider"]
        if provider == "searxng":
            return self._searxng(query)
        if provider == "brave":
            return self._brave(query)
        if provider == "tavily":
            return self._tavily(query)
        if provider == "serper":
            return self._serper(query)
        return self._keyless(query)

    def _keyless(self, query: str) -> list[dict[str, str]]:
        """DuckDuckGo, then Bing. HTTP 202 and empty pages are failures, not results."""
        encoded = urllib.parse.urlencode({"q": query})
        steps: tuple[tuple[str, str, str], ...] = (
            ("DuckDuckGo", "https://html.duckduckgo.com/html/?" + encoded, "https://html.duckduckgo.com/"),
            ("DuckDuckGo lite", "https://lite.duckduckgo.com/lite/?" + encoded, "https://lite.duckduckgo.com/"),
            ("Bing", "https://www.bing.com/search?" + encoded, "https://www.bing.com/"),
        )
        errors: list[str] = []
        for label, url, referer in steps:
            page, problem = self._fetch_search(url, referer)
            if problem:
                errors.append(f"{label}: {problem}")
                continue
            results = parse_bing(page) if label == "Bing" else parse_duckduckgo(page)
            if results:
                self.last_backend = label
                return results
            errors.append(f"{label}: no results")
        detail = errors[-1] if errors else "no results"
        raise ValueError(
            f"Web lookup failed ({detail}). Add a SearXNG URL, or a Brave or Tavily key, in Privacy and Web."
        )

    def _fetch_search(self, url: str, referer: str) -> tuple[str, str]:
        headers = _browser_headers(referer)
        last = "no response"
        for attempt in range(2):
            if attempt:
                self.sleep(random.uniform(0.2, 0.7))
            try:
                _url, status, body = self._get_public(url, SEARCH_TIMEOUT, MAX_PAGE_BYTES, headers=headers)
            except Exception as exc:
                last = " ".join(str(exc).split())[:180]
                continue
            if status == 202 or status >= 400:
                last = f"HTTP {status}"
                continue
            page = body.decode("utf-8", "replace")
            if _blocked_page(page):
                last = "bot check"
                continue
            return page, ""
        return "", last

    def _searxng(self, query: str) -> list[dict[str, str]]:
        base = self.settings["searxng_url"].rstrip("/")
        if not base:
            raise ValueError("Add a SearXNG URL in settings")
        url = base + "/search?" + urllib.parse.urlencode({"q": query, "format": "json", "categories": "general"})
        _url, _status, body = self._get_public(url, SEARCH_TIMEOUT, MAX_PAGE_BYTES)
        payload = json.loads(body.decode("utf-8", "replace") or "{}")
        found = []
        for item in payload.get("results") or []:
            if isinstance(item, dict) and item.get("url"):
                found.append({"title": item.get("title") or "", "url": item["url"], "snippet": item.get("content") or ""})
        return found

    def _brave(self, query: str) -> list[dict[str, str]]:
        key = self.settings["brave_key"]
        if not key:
            raise ValueError("Add a Brave API key in settings")
        url = "https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode({"q": query, "count": MAX_RESULTS})
        _url, _status, body = self._get_public(url, SEARCH_TIMEOUT, MAX_PAGE_BYTES, headers={"X-Subscription-Token": key})
        payload = json.loads(body.decode("utf-8", "replace") or "{}")
        rows = ((payload.get("web") or {}).get("results") or []) if isinstance(payload, dict) else []
        return [
            {"title": item.get("title") or "", "url": item.get("url") or "", "snippet": item.get("description") or ""}
            for item in rows
            if isinstance(item, dict)
        ]

    def _tavily(self, query: str) -> list[dict[str, str]]:
        key = self.settings["tavily_key"]
        if not key:
            raise ValueError("Add a Tavily API key in settings")
        payload = json.dumps({"api_key": key, "query": query, "max_results": MAX_RESULTS}).encode("utf-8")
        _url, _status, body = self._get_public(
            "https://api.tavily.com/search",
            SEARCH_TIMEOUT,
            MAX_PAGE_BYTES,
            headers={"Content-Type": "application/json"},
            body=payload,
            method="POST",
        )
        data = json.loads(body.decode("utf-8", "replace") or "{}")
        return [
            {"title": item.get("title") or "", "url": item.get("url") or "", "snippet": item.get("content") or ""}
            for item in (data.get("results") or [])
            if isinstance(item, dict)
        ]

    def _serper(self, query: str) -> list[dict[str, str]]:
        key = self.settings["serper_key"]
        if not key:
            raise ValueError("Add a Serper API key in settings")
        payload = json.dumps({"q": query, "num": MAX_RESULTS}).encode("utf-8")
        _url, _status, body = self._get_public(
            "https://google.serper.dev/search",
            SEARCH_TIMEOUT,
            MAX_PAGE_BYTES,
            headers={"X-API-KEY": key, "Content-Type": "application/json"},
            body=payload,
            method="POST",
        )
        data = json.loads(body.decode("utf-8", "replace") or "{}")
        return [
            {"title": item.get("title") or "", "url": item.get("link") or "", "snippet": item.get("snippet") or ""}
            for item in (data.get("organic") or [])
            if isinstance(item, dict)
        ]

    def _get_public(
        self,
        url: str,
        timeout: float,
        max_bytes: int,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        method: str = "GET",
    ) -> tuple[str, int, bytes]:
        host = _host(url)
        if blocked_host(host):
            raise ValueError("That address is not a public web page")
        self._pace(host)
        outgoing = dict(headers or {})
        cookie = self._cookie_header()
        if cookie:
            outgoing["Cookie"] = cookie
        status, raw = self.fetch(url, timeout, max_bytes, headers=outgoing, body=body, method=method)
        self._absorb_cookies()
        if status >= 400:
            raise ValueError(f"The site returned HTTP {status}")
        return url, status, raw

    def _cookie_header(self) -> str:
        return "; ".join(f"{name}={value}" for name, value in self._cookies.items())

    def _absorb_cookies(self) -> None:
        for pair in getattr(self.fetch, "set_cookies", []) or []:
            if not isinstance(pair, str) or "=" not in pair:
                continue
            name, value = pair.split("=", 1)
            name = name.strip()
            if name:
                self._cookies[name[:80]] = value.strip()[:300]

    def _pace(self, host: str) -> None:
        now = self.clock()
        last = self._seen.get(host)
        if last is not None:
            wait = MIN_INTERVAL - (now - last)
            if wait > 0:
                self.sleep(min(wait, 2))
        self._seen[host] = self.clock()

    def _robots_allow(self, url: str) -> bool:
        host = _host(url)
        cached = self._read_cache("robots", host, time.time())
        lines: list[str]
        if isinstance(cached, dict) and isinstance(cached.get("body"), str):
            lines = cached["body"].splitlines()
        else:
            scheme = "https" if url.startswith("https") else "http"
            robots_url = urllib.parse.urlunsplit((scheme, host, "/robots.txt", "", ""))
            try:
                if blocked_host(host):
                    return False
                self._pace(host)
                status, raw = self.fetch(robots_url, ROBOTS_TIMEOUT, 64_000)
            except Exception:
                return False
            if status == 404:
                text = "User-agent: *\nAllow: /\n"
            elif status >= 400:
                return False
            else:
                text = raw.decode("utf-8", "replace") or "User-agent: *\nAllow: /\n"
            self._write_cache("robots", host, {"body": text[:64_000]}, time.time())
            lines = text.splitlines()
        parser = urllib.robotparser.RobotFileParser()
        parser.parse(lines)
        return parser.can_fetch(USER_AGENT, url)

    def _remember(self, rows: list[dict[str, Any]]) -> None:
        seen = {item["url"] for item in self.sources}
        for item in rows:
            url = str(item.get("url") or "")
            if not url.startswith("http") or url in seen:
                continue
            self.sources.append({"title": _clip(item.get("title") or url, 140), "url": url})
            seen.add(url)
            if len(self.sources) >= MAX_RESULTS:
                break

    def _path(self, kind: str, key: str) -> str:
        digest = hashlib.sha256(f"{kind}\n{key}".encode()).hexdigest()
        return os.path.join(self.cache_dir, f"{kind}-{digest}.json")

    def _read_cache(self, kind: str, key: str, now: float) -> Any:
        path = self._path(kind, key)
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or now - float(data.get("fetched_at") or 0) > CACHE_SECONDS:
            return None
        return data.get("value")

    def _write_cache(self, kind: str, key: str, value: Any, now: float) -> None:
        os.makedirs(self.cache_dir, exist_ok=True)
        os.chmod(self.cache_dir, 0o700)
        path = self._path(kind, key)
        temporary = path + ".partial"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump({"fetched_at": now, "value": value}, handle)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        os.chmod(path, 0o600)
