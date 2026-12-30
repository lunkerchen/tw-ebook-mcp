"""跨平台一鍵搜尋：並行查五個平台，依 ISBN／正規化書名與作者以 O(1) 索引合併同一本書。"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from platforms import PRIORITY, TAI_SPLIT, UNCAPPED, airiti, ebookservice, hyread, pubu, udn

PLATFORMS = {"hyread": hyread, "ebookservice": ebookservice, "udn": udn, "airiti": airiti, "pubu": pubu}
PLATFORM_TIMEOUT = 180
WHOLE = "（整個平台）"

_ISBN_STRIP_RE = re.compile(r"[^0-9X]")
_NOTE_RE = re.compile(r"\([^)]*[附贈][^)]*\)")  # NFKC 後全形括號已是半形；含「附／贈」才是說明，(1) 這種集數不動
_COLON_RE = re.compile(r"[：:]")
_PAREN_RE = re.compile(r"\([^)]*\)")
_AUTHOR_SPLIT_RE = re.compile(r"[、,;/]")
_HOLDING_KEYS = ("platform", "library", "url", "status")


def _isbn(s: Any) -> str | None:
    """只有 10 碼、或 978/979 開頭的 13 碼才算 ISBN；ISSN、977 期刊條碼等視為沒有。"""
    if not s:
        return None
    d = _ISBN_STRIP_RE.sub("", str(s).upper())
    return d if len(d) == 10 or (len(d) == 13 and d[:3] in ("978", "979")) else None


def _norm_nfkc(s: str) -> str | None:
    """Normalize a string that is already NFKC-normalized."""
    if not s:
        return None
    s = s.lower().replace("臺", "台")
    return "".join(c for c in s if unicodedata.category(c)[0] in "LN") or None


def _norm(s: str | None) -> str | None:
    if not s:
        return None
    return _norm_nfkc(unicodedata.normalize("NFKC", s))


def _strip(title: str | None) -> str:
    return _NOTE_RE.sub("", unicodedata.normalize("NFKC", title or ""))


def _main(title: str | None, minlen: int = 4) -> str | None:
    """第一個「：:」之前的主書名（合併用，太短會誤併，預設 ≥ 4 字）。"""
    m = _norm_nfkc(_COLON_RE.split(_strip(title), 1)[0])
    return m if m and len(m) >= minlen else None


def _sub(title: str | None) -> str | None:
    """去掉說明後、第一個「：:」之後的副標；沒有副標回 None。"""
    parts = _COLON_RE.split(_strip(title), 1)
    return _norm_nfkc(parts[1]) if len(parts) > 1 else None


def _authors(a: str | None) -> frozenset[str]:
    """去掉括號內容、依「、，,;；/」拆成多位，正規化成不可變集合；沒有作者回空集合。"""
    if not a:
        return frozenset()
    cleaned = _PAREN_RE.sub("", unicodedata.normalize("NFKC", a))
    return frozenset(n for part in _AUTHOR_SPLIT_RE.split(cleaned) if (n := _norm_nfkc(part)))


@dataclass(slots=True)
class _BookKey:
    isbn: str | None
    full: str | None
    strip: str | None
    main: str | None
    sub: str | None
    authors: frozenset[str]


def _make_key(b: dict[str, Any]) -> _BookKey:
    """Precompute all normalized fields for a book once (single NFKC pass on title)."""
    isbn = _isbn(b.get("isbn"))
    title = b.get("title")
    if title:
        nfkc = unicodedata.normalize("NFKC", title)
        full = _norm_nfkc(nfkc)
        stripped_raw = _NOTE_RE.sub("", nfkc)
        strip = _norm_nfkc(stripped_raw) if stripped_raw != nfkc else full
        parts = _COLON_RE.split(stripped_raw, 1)
        main_raw = _norm_nfkc(parts[0])
        main = main_raw if main_raw and len(main_raw) >= 4 else None
        sub = _norm_nfkc(parts[1]) if len(parts) > 1 else None
    else:
        full = strip = main = sub = None
    return _BookKey(isbn=isbn, full=full, strip=strip, main=main, sub=sub, authors=_authors(b.get("author")))


@dataclass(slots=True)
class _Group:
    idx: int
    isbn: str | None
    fulls: set[str] = field(default_factory=set)
    strips: set[str] = field(default_factory=set)
    mains: set[str] = field(default_factory=set)
    subs: set[str] = field(default_factory=set)
    authors: set[str] = field(default_factory=set)
    books: list[dict[str, Any]] = field(default_factory=list)


def _same(g: _Group, key: _BookKey) -> bool:
    if key.full is None:
        return False
    if key.full in g.fulls:  # 完整書名相同：作者相符、或任一方沒有作者
        return not key.authors or not g.authors or not key.authors.isdisjoint(g.authors)
    if key.authors.isdisjoint(g.authors):  # 以下都要求雙方有作者且相符
        return False
    # 去掉附贈說明後書名相同；或一方去說明後的書名等於另一方的主書名（雙方各有不同副標則不會相等）
    if key.sub and any(x != key.sub for x in g.subs):  # 組內已有副標不同的書（含經由只有系列名的橋書併入的），不併
        return False
    return (
        (key.strip is not None and key.strip in g.strips)
        or (key.main is not None and key.main in g.strips)
        or (key.strip is not None and len(key.strip) >= 4 and key.strip in g.mains)
    )


def _level(title: str | None, kw_norm: str | None) -> int:
    if not kw_norm:
        return 0
    if not title:
        return 3
    nfkc = unicodedata.normalize("NFKC", title)
    t = _norm_nfkc(nfkc) or ""
    if kw_norm == t:
        return 1
    main1 = _norm_nfkc(_COLON_RE.split(_NOTE_RE.sub("", nfkc), 1)[0])
    if kw_norm == main1:
        return 1
    return 2 if kw_norm in t else 3


def merge_books(books: list[dict[str, Any]], keyword: str | None = None) -> list[dict[str, Any]]:
    rank = {p: i for i, p in enumerate(PRIORITY)}
    default_rank = len(rank)
    sorted_books = sorted(books, key=lambda b: rank.get(b.get("platform"), default_rank))  # stable
    keys = [_make_key(b) for b in sorted_books]

    groups: list[_Group] = []
    by_isbn: dict[str, _Group] = {}
    by_full: dict[str, list[_Group]] = {}
    by_strip: dict[str, list[_Group]] = {}
    by_main: dict[str, list[_Group]] = {}

    def add(g: _Group, b: dict[str, Any], key: _BookKey) -> None:
        g.books.append(b)
        if key.sub:
            g.subs.add(key.sub)
        if key.full and key.full not in g.fulls:
            g.fulls.add(key.full)
            by_full.setdefault(key.full, []).append(g)
        if key.strip and key.strip not in g.strips:
            g.strips.add(key.strip)
            by_strip.setdefault(key.strip, []).append(g)
        if key.main and key.main not in g.mains:
            g.mains.add(key.main)
            by_main.setdefault(key.main, []).append(g)
        if key.authors:
            g.authors.update(key.authors)

    # a. 有 ISBN 的依 ISBN 分組；ISBN 不同就是不同版本，不因書名合併
    no_isbn: list[tuple[dict[str, Any], _BookKey]] = []
    for b, key in zip(sorted_books, keys):
        if key.isbn is None:
            no_isbn.append((b, key))
            continue
        g = by_isbn.get(key.isbn)
        if g is None:
            g = by_isbn[key.isbn] = _Group(idx=len(groups), isbn=key.isbn)
            groups.append(g)
        add(g, b, key)

    # b. 無 ISBN：透過倒排索引以 O(1) 找出候選組；idx 較小者優先（有 ISBN 的組全在前面）
    for b, key in no_isbn:
        best: _Group | None = None
        if key.full is not None:
            buckets = (
                by_full.get(key.full),
                by_strip.get(key.strip) if key.strip else None,
                by_strip.get(key.main) if key.main else None,
                by_main.get(key.strip) if key.strip and len(key.strip) >= 4 else None,
            )
            for bucket in buckets:
                if not bucket:
                    continue
                for g in bucket:
                    if best is not None and g.idx >= best.idx:
                        continue
                    if _same(g, key):
                        best = g
        if best is None:
            best = _Group(idx=len(groups), isbn=None)
            groups.append(best)
        add(best, b, key)

    kw_norm = _norm(keyword)
    out = []
    for g in groups:
        g_books = g.books
        title = next((b["title"] for b in g_books if b.get("title")), None)
        author = next((b["author"] for b in g_books if b.get("author")), None)
        publisher = next((b["publisher"] for b in g_books if b.get("publisher")), None)
        isbn = next((b["isbn"] for b in g_books if b.get("isbn")), None)
        out.append(
            {
                "title": title,
                "author": author,
                "publisher": publisher,
                "isbn": isbn,
                "holdings": [{k: b.get(k) for k in _HOLDING_KEYS} for b in g_books],
            }
        )
    out.sort(key=lambda x: (_level(x["title"], kw_norm), -len(x["holdings"]), x["title"] or ""))
    return out


async def search_all(
    keyword: str,
    platforms: list[str] | None = None,
    max_per_library: int = 5,
    max_results: int = 20,
) -> dict[str, Any]:
    names = list(dict.fromkeys(platforms)) if platforms is not None else list(PLATFORMS)
    unknown = [n for n in names if n not in PLATFORMS]
    if unknown:
        return {"error": f"未知平台：{', '.join(unknown)}，可用：{', '.join(PLATFORMS)}"}

    async def one(name: str) -> dict[str, Any]:
        # hyread 是單一入口、一次回全部且依出版時間排序：整批交給合併，排序後才截斷，否則舊的原書會被切掉
        n = None if name in UNCAPPED else max_per_library
        kws = [keyword]
        if name in TAI_SPLIT:
            kws = list(dict.fromkeys((keyword.replace("臺", "台"), keyword.replace("台", "臺"))))
        rs = await asyncio.wait_for(asyncio.gather(*(PLATFORMS[name].search(k, n) for k in kws)), PLATFORM_TIMEOUT)
        books: dict[tuple[str, str], dict[str, Any]] = {}
        errors: list[dict[str, Any]] = []
        seen_errors: set[tuple[Any, Any]] = set()
        for r in rs:
            for b in r.get("books", ()):  # 兩種寫法查到同館同一筆只算一次
                books.setdefault((b["library"], b["url"]), b)
            for e in r.get("errors", ()):
                ek = (e.get("library"), e.get("error"))
                if ek not in seen_errors:
                    seen_errors.add(ek)
                    errors.append(e)
        return {**rs[0], "books": list(books.values()), "errors": errors}

    results = await asyncio.gather(*(one(n) for n in names), return_exceptions=True)
    books: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for name, r in zip(names, results):
        if isinstance(r, BaseException):
            msg = f"逾時（{PLATFORM_TIMEOUT} 秒）" if isinstance(r, asyncio.TimeoutError) else f"{type(r).__name__}: {r}"
            errors.append({"platform": name, "library": WHOLE, "error": msg})
            continue
        books.extend(r.get("books", ()))
        errors.extend({"platform": name, **e} for e in r.get("errors", ()))
        skipped.extend({"platform": name, **s} for s in r.get("skipped", ()))
    merged = merge_books(books, keyword)
    return {
        "keyword": keyword,
        "count": len(merged),
        "books": merged[:max_results],
        "errors": errors,
        "skipped": skipped,
        "platforms_queried": names,
    }
