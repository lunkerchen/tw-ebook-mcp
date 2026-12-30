"""Pubu 電子書圖書館（計次借閱）免登入館藏搜尋。

流程（每館一個獨立、常駐的 client，session cookie 就是「目前是哪一館」；綁過的館之後只需第 3 步）：
1. GET  https://www.pubu.com.tw/library/<code>/login
   公開登入頁，form action 為 /app/<館內部 id>/login，從這裡取得內部 id（不寫死）。
   這裡只讀 id，不送出登入。
2. GET  https://www.pubu.com.tw/library/<id>
   伺服器把該館綁到 session（只訪問 /library/<code>/ 不會綁，搜尋會一律回「找不到」）。
3. GET  https://www.pubu.com.tw/library/search?query=<關鍵字>&rows=<12|24|36|48|120>
   回 HTML；結果在 ul#search-list-content > li，每筆有書名、作者、出版、可閱讀數。

書籍連結用 https://www.pubu.com.tw/library/bookInfo/<id>/<書號>（與文化部跨平台搜尋相同）。
清單頁沒有 ISBN（只在詳細頁），為避免每本多一次請求，isbn 一律 None。

連結與 marker 的館代碼大小寫會和 libraries.json 不同（miaoli 對 MIAOLI），一律忽略大小寫比對。

需要登入的館（ilccb、phhcc：館首頁直接轉到登入頁）：libraries.json 標 login_required，
不發任何請求，列入回傳的 skipped，不算 errors。若沒標記的館沒綁到 session
（搜尋頁的 #logoutRedirectUrl 是空的），視為失敗進 errors，不繞過。
"""

from __future__ import annotations

import asyncio
import re
import weakref
from typing import Any

import httpx

from . import _http
from ._html import compile_xpath, first, has_class_pred, parse_html, prev_text, spaced_text, text_of
from ._types import Book, PlatformResult, make_book

BASE = "https://www.pubu.com.tw"
ROWS = (12, 24, 36, 48, 120)  # 伺服器接受的每頁筆數

_LIB_ID_RE = re.compile(r"/app/([0-9a-f]+)/login")
_XP_MARKER = compile_xpath("//*[@id='logoutRedirectUrl']")
_XP_LIST = compile_xpath("//ul[@id='search-list-content']")
_XP_BODY = compile_xpath("//body")
_XP_TIP_A = compile_xpath(f".//*[{has_class_pred('tip_title')}]//a[@alt]")
_XP_CONTENT_A = compile_xpath(f".//*[{has_class_pred('searchResultContent')}]/a")
_XP_INFO_FONTS = compile_xpath(
    f".//*[{has_class_pred('searchResultContent')}]//*[{has_class_pred('info')}]//font"
)
_XP_LIMIT_P = compile_xpath(f".//p[{has_class_pred('tip_list')} and {has_class_pred('js-limit')}]")


class NotBound(ValueError):
    pass


def _lib_id(html: str) -> str:
    m = _LIB_ID_RE.search(html)
    if not m:
        raise ValueError("找不到館內部 id（登入頁結構改變）")
    return m.group(1)


def _books(html: str, lib: dict[str, Any], lib_id: str, limit: int) -> list[Book]:
    code = lib["code"]
    doc = parse_html(html)
    if doc is None:
        raise NotBound("搜尋頁沒有綁到該館 session（該館可能需登入才能搜尋）")
    # 沒綁到這一館時，頁面長得和「查無」一樣，只有這個欄位會是空的
    marker = first(_XP_MARKER(doc))
    if marker is None or not text_of(marker).lower().endswith(f"/library/{code}/login".lower()):
        raise NotBound("搜尋頁沒有綁到該館 session（該館可能需登入才能搜尋）")
    ul = first(_XP_LIST(doc))
    if ul is None:
        body = first(_XP_BODY(doc))
        if "找不到相關項目" in text_of(body if body is not None else doc):
            return []
        raise ValueError("回應結構不符：找不到結果清單")
    alt_re = re.compile(rf"/library/{re.escape(code)}/(?:ebook|magazine)/(\d+)", re.I)
    books: list[Book] = []
    lib_name = lib["name"]
    for li in ul.findall("li"):
        a = first(_XP_TIP_A(li))
        title = first(_XP_CONTENT_A(li))
        m = alt_re.fullmatch(a.get("alt", "")) if a is not None else None
        if not (m and title is not None):
            raise ValueError("回應結構不符：書目缺連結或書名，或連結不屬於該館")
        info: dict[str, str] = {}
        for f in _XP_INFO_FONTS(li):
            label = prev_text(f)
            if isinstance(label, str):
                info[label.strip().rstrip("：")] = text_of(f)
        limit_p = first(_XP_LIMIT_P(li))
        books.append(
            make_book(
                platform="pubu",
                library=lib_name,
                title=text_of(title),
                author=info.get("作者") or None,
                publisher=info.get("出版") or None,
                url=f"{BASE}/library/bookInfo/{lib_id}/{m.group(1)}",
                status=spaced_text(limit_p) if limit_p is not None else None,
            )
        )
        if len(books) >= limit:
            break
    return books


# WeakKeyDictionary avoids retaining closed AsyncClient objects across reconnects / tests.
# Maps client -> (lib_id, bind_generation) so concurrent re-binds coalesce cleanly.
_bound: weakref.WeakKeyDictionary[httpx.AsyncClient, tuple[str, int]] = weakref.WeakKeyDictionary()
_bind_locks: weakref.WeakKeyDictionary[httpx.AsyncClient, asyncio.Lock] = weakref.WeakKeyDictionary()
_bind_gen = 0


def _lock_for(c: httpx.AsyncClient) -> asyncio.Lock:
    lock = _bind_locks.get(c)
    if lock is None:
        lock = _bind_locks[c] = asyncio.Lock()
    return lock


async def _bind(c: httpx.AsyncClient, lib: dict[str, Any]) -> tuple[str, int]:
    global _bind_gen
    r = await _http.request(c, "GET", f"{BASE}/library/{lib['code']}/login")
    lib_id = _lib_id(r.text)
    await _http.request(c, "GET", f"{BASE}/library/{lib_id}")
    _bind_gen += 1
    state = (lib_id, _bind_gen)
    _bound[c] = state
    return state


async def _ensure_bound(c: httpx.AsyncClient, lib: dict[str, Any], stale_gen: int | None = None) -> tuple[str, int, bool]:
    """Ensure client `c` is bound to `lib`. Serializes concurrent binds/re-binds per client."""
    cur = _bound.get(c)
    if cur is not None and (stale_gen is None or cur[1] != stale_gen):
        return cur[0], cur[1], True
    async with _lock_for(c):
        cur = _bound.get(c)
        if cur is not None and (stale_gen is None or cur[1] != stale_gen):
            return cur[0], cur[1], True
        if stale_gen is not None:
            _bound.pop(c, None)
        lib_id, gen = await _bind(c, lib)
        return lib_id, gen, False


async def _search_one(lib: dict[str, Any], keyword: str, max_results: int) -> list[Book]:
    rows = next((r for r in ROWS if r >= max_results), ROWS[-1])
    c = _http.shared(f"pubu:{lib['code']}")  # 每館獨立 client：cookie 就是「目前綁哪一館」，不可共用
    lib_id, gen, reused = await _ensure_bound(c, lib)
    r = await _http.request(c, "GET", f"{BASE}/library/search", params={"query": keyword, "rows": rows})
    try:
        return _books(r.text, lib, lib_id, max_results)
    except NotBound:
        if not reused:
            raise
        # 常駐期間 session 過期：鎖內只重綁一次，其他同時過期的協程直接重用新 session
        lib_id, _, _ = await _ensure_bound(c, lib, stale_gen=gen)
        r = await _http.request(c, "GET", f"{BASE}/library/search", params={"query": keyword, "rows": rows})
        return _books(r.text, lib, lib_id, max_results)


async def search(keyword: str, max_results: int) -> PlatformResult:
    libs = _http.libraries("pubu")
    skipped = [{"library": lib["name"], "reason": "需登入才能搜尋"} for lib in libs if lib.get("login_required")]
    if max_results <= 0:
        out: PlatformResult = {"books": [], "errors": []}
        return {**out, "skipped": skipped} if skipped else out
    todo = [lib for lib in libs if not lib.get("login_required")]
    r = await _http.per_library(todo, lambda lib: _search_one(lib, keyword, max_results), sem=_http.semaphore("pubu"))
    return {**r, "skipped": skipped} if skipped else r
