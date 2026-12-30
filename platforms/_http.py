"""各平台共用的 HTTP 與逐館並行查詢（連線逾時 5 秒、讀取 15 秒、重試 2 次、同平台並行 20）。"""

from __future__ import annotations

import asyncio
import functools
import importlib.util
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from ._types import Book, LibraryError, PlatformResult

TIMEOUT = 15.0
CONNECT_TIMEOUT = 5.0
RETRIES = 2
CONCURRENCY = 20  # 實測 5→20：ebookservice 0.54→0.17 秒、udn 0.97→0.47、airiti 1.89→1.22（2026-12-08）；請求總數不變
BACKOFF = 0.5  # 秒，第 n 次重試等 BACKOFF*n
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"
_LIBRARIES_PATH = Path(__file__).parent.parent / "libraries.json"
_HAS_H2 = importlib.util.find_spec("h2") is not None

# 預設 httpx keepalive 只有 20，但 ebookservice(23)、udn(21) 皆超過 20 館：拉高上限避免每次熱查重做 TLS 交握
_DEFAULT_LIMITS = httpx.Limits(max_connections=60, max_keepalive_connections=40, keepalive_expiry=60.0)


def client(**kw: Any) -> httpx.AsyncClient:
    """Create a configured httpx.AsyncClient with tuned connection pool and split timeouts."""
    kw.setdefault("timeout", httpx.Timeout(TIMEOUT, connect=CONNECT_TIMEOUT))
    kw.setdefault("limits", _DEFAULT_LIMITS)
    kw.setdefault("follow_redirects", True)
    kw.setdefault("headers", {"User-Agent": UA})
    if _HAS_H2 and "transport" not in kw:
        kw.setdefault("http2", True)
    return httpx.AsyncClient(**kw)


async def request(c: httpx.AsyncClient, method: str, url: str, **kw: Any) -> httpx.Response:
    """連線錯誤、連線逾時、5xx 重試最多 RETRIES 次；4xx 與讀取逾時直接拋出。"""
    for attempt in range(RETRIES + 1):
        try:
            r = await c.request(method, url, **kw)
            r.raise_for_status()
            return r
        except httpx.ReadTimeout:  # 伺服器已收到、只是回得慢（Pubu 實測單次可達 47 秒）：重試只會讓等待加倍
            raise
        except httpx.HTTPStatusError as e:
            if e.response.status_code < 500 or attempt == RETRIES:
                raise
        except httpx.TransportError:
            if attempt == RETRIES:
                raise
        await asyncio.sleep(BACKOFF * (attempt + 1))
    raise AssertionError("unreachable")


_shared: dict[tuple[str, int, Any], httpx.AsyncClient] = {}
_semaphores: dict[tuple[str, int, int], asyncio.Semaphore] = {}


def shared(key: str) -> httpx.AsyncClient:
    """MCP server 是常駐程序：同一 key 重用同一個 client（連線池、cookie），省掉每次的 TLS 交握與登入步驟。

    依 event loop 與目前的 client() 工廠分開快取：測試換掉 client() 或換 loop 時會拿到新的 client。
    """
    loop = asyncio.get_running_loop()
    k = (key, id(loop), client)
    c = _shared.get(k)
    if c is None or c.is_closed:
        for old in [x for x in _shared if x[0] == key and x != k]:  # 舊 loop／舊工廠的 client 不再用
            old_client = _shared.pop(old)
            if not old_client.is_closed and old[1] == id(loop):
                loop.create_task(old_client.aclose())
        c = _shared[k] = client()
    return c


def semaphore(key: str, limit: int = CONCURRENCY) -> asyncio.Semaphore:
    """Return an event-loop-scoped shared Semaphore so concurrent calls to the same platform share its cap."""
    loop_id = id(asyncio.get_running_loop())
    k = (key, loop_id, limit)
    sem = _semaphores.get(k)
    if sem is None:
        for old in [x for x in _semaphores if x[0] == key and x[1] != loop_id]:
            _semaphores.pop(old, None)
        sem = _semaphores[k] = asyncio.Semaphore(limit)
    return sem


async def close_all() -> None:
    """Close all shared HTTP clients belonging to the running event loop."""
    loop_id = id(asyncio.get_running_loop())
    to_close = [k for k in _shared if k[1] == loop_id]
    clients = [_shared.pop(k) for k in to_close]
    await asyncio.gather(*(c.aclose() for c in clients if not c.is_closed), return_exceptions=True)


@functools.lru_cache(maxsize=1)
def _load_all_libraries() -> dict[str, tuple[dict[str, Any], ...]]:
    raw = json.loads(_LIBRARIES_PATH.read_text(encoding="utf-8"))
    return {k: tuple(v) for k, v in raw.items()}


def libraries(platform: str) -> list[dict[str, Any]]:
    """libraries.json 裡該平台的館清單：[{"code", "name", ...}]（記憶體快取，免每次讀檔）。"""
    return list(_load_all_libraries()[platform])


async def per_library(
    libs: list[dict[str, Any]],
    fn: Callable[[dict[str, Any]], Awaitable[list[Book]]],
    *,
    sem: asyncio.Semaphore | None = None,
) -> PlatformResult:
    """對每館呼叫 fn(lib) -> list[Book]，並行上限 CONCURRENCY；單館失敗進 errors，不影響其他館。"""
    gate = sem if sem is not None else asyncio.Semaphore(CONCURRENCY)

    async def one(lib: dict[str, Any]) -> tuple[dict[str, Any], list[Book], str | None]:
        async with gate:
            try:
                return lib, await fn(lib), None
            except Exception as e:  # 查失敗不可當成查無
                return lib, [], f"{type(e).__name__}: {e}"[:200]

    books: list[Book] = []
    errors: list[LibraryError] = []
    for lib, found, err in await asyncio.gather(*(one(lib) for lib in libs)):
        books.extend(found)
        if err:
            errors.append({"library": lib["name"], "error": err})
    return {"books": books, "errors": errors}
