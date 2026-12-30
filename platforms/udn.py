"""udn 讀書館搜尋（免登入、無 Cloudflare）。

端點（皆為 GET，回 {"status": 200, "data": ...}）：
- 搜尋：https://reading.udn.com/udnLibService/libraryProduct/v4/searchBookData/{siteId}?kw=&opt=0&page=1&amount=
  只有 fid／iid／name／copy／maxCopy，沒有作者、出版社、ISBN。
- 詳情：.../libraryProduct/v4/getAllProductDetailData/{siteId}/B/{iid}（前端要求帶 X-Source: udnHead）
  有 author／publisher／isbn／copy／maxCopy。
- 書籍頁（前端路由 /{siteId}/{sort}/{iid}）：https://reading.udn.com/udnlib/{siteId}/B/{iid}
併發同館同書（例如「台／臺」雙查詢）會透過 in-flight coalescing 合併重複的詳情請求。
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from . import _http
from ._types import Book, PlatformResult, make_book

API = "https://reading.udn.com/udnLibService/libraryProduct/v4"
_DETAIL_HEADERS = {"X-Source": "udnHead"}

# In-flight detail coalescing keyed by (client id, site code, book iid).
_inflight_details: dict[tuple[int, str, Any], asyncio.Task[dict[str, Any]]] = {}


async def _get(c: httpx.AsyncClient, url: str, **kw: Any) -> dict[str, Any]:
    j = (await _http.request(c, "GET", url, **kw)).json()
    if j.get("status") != 200:
        raise RuntimeError(f"udn status {j.get('status')}: {j.get('msg')}")
    return j["data"]


async def _get_detail(c: httpx.AsyncClient, code: str, iid: Any) -> dict[str, Any]:
    """Fetch book detail, coalescing concurrent in-flight requests for the same (client, site, iid)."""
    key = (id(c), code, iid)
    task = _inflight_details.get(key)
    if task is None or task.done():
        task = asyncio.create_task(
            _get(c, f"{API}/getAllProductDetailData/{code}/B/{iid}", headers=_DETAIL_HEADERS)
        )
        _inflight_details[key] = task
        task.add_done_callback(lambda t, k=key: _inflight_details.pop(k, None) if _inflight_details.get(k) is t else None)
    return await asyncio.shield(task)


def _status(d: dict[str, Any]) -> str | None:
    if d.get("hasCopy") == "Y":
        return f"可借 {d['copy']}/{d['maxCopy']}"
    return f"已借出（共 {d['maxCopy']} 冊）" if d.get("maxCopy") else None


async def search(keyword: str, max_results: int) -> PlatformResult:
    if max_results <= 0:
        return {"books": [], "errors": []}
    c = _http.shared("udn")

    async def one(lib: dict[str, Any]) -> list[Book]:
        code = lib["code"]
        found = await _get(
            c,
            f"{API}/searchBookData/{code}",
            params={"kw": keyword, "opt": 0, "page": 1, "amount": max_results},
        )
        products = found["products"][:max_results]
        if not products:
            return []
        # 同館各書的詳情同時打；任一本失敗整館進 errors（不靜默）
        details = await asyncio.gather(*(_get_detail(c, code, p["iid"]) for p in products))
        lib_name = lib["name"]
        return [
            make_book(
                platform="udn",
                library=lib_name,
                title=d["title"],
                author=d.get("author") or None,
                publisher=d.get("publisher") or None,
                isbn=(d.get("isbn") or "").replace("-", "") or None,
                url=f"https://reading.udn.com/udnlib/{code}/B/{p['iid']}",
                status=_status(d),
            )
            for p, d in zip(products, details)
        ]

    return await _http.per_library(_http.libraries("udn"), one, sem=_http.semaphore("udn"))
