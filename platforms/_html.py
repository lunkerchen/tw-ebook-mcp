"""Fast C-backed HTML parsing helpers built on lxml.html.

Replaces BeautifulSoup(html, "html.parser") with lxml.html + precompiled XPath,
cutting HTML parse latency by ~9-10x and avoiding event-loop stalls on large pages.
"""

from __future__ import annotations

import re

from lxml import etree
from lxml import html as lxml_html

_WS_RE = re.compile(r"\s+")


def parse_html(raw: str) -> lxml_html.HtmlElement | None:
    """Parse an HTML string into an HtmlElement, returning None for blank input."""
    if not raw or not raw.strip():
        return None
    try:
        return lxml_html.document_fromstring(raw)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError):
        return None


def compile_xpath(expr: str) -> etree.XPath:
    """Compile an XPath expression once at module import time."""
    return etree.XPath(expr)


def has_class_pred(cls: str) -> str:
    """Return an XPath predicate matching an element whose @class contains `cls`."""
    return f"contains(concat(' ', normalize-space(@class), ' '), ' {cls} ')"


def first(nodes: list) -> lxml_html.HtmlElement | None:
    """Return the first node in an XPath result list, or None."""
    return nodes[0] if nodes else None


def text_of(el: lxml_html.HtmlElement | None) -> str:
    """Return stripped text of an element (matching BeautifulSoup get_text(strip=True))."""
    if el is None:
        return ""
    return "".join(s.strip() for s in el.itertext() if s.strip())


def spaced_text(el: lxml_html.HtmlElement | None) -> str:
    """Return whitespace-collapsed text joined by spaces (matching get_text(' ', strip=True))."""
    if el is None:
        return ""
    parts = [s.strip() for s in el.itertext()]
    return _WS_RE.sub(" ", " ".join(p for p in parts if p)).strip()


def prev_text(el: lxml_html.HtmlElement) -> str | None:
    """Return the immediately preceding text node before `el` inside its parent, or None."""
    prev = el.getprevious()
    if prev is not None:
        return prev.tail
    parent = el.getparent()
    return parent.text if parent is not None else None
