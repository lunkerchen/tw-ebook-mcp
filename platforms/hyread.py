"""HyRead 平台：Camoufox（anti-detection Firefox）headless 過 Cloudflare Turnstile，查 HyRead One 與各館子網域。

camoufox 延遲到 _new_page() 才 import：沒裝時整個 MCP 仍可啟動，search() 回 errors。
HTML 解析邏輯抽離至 platforms/_hyread_parse.py（lxml.html）。
"""

from __future__ import annotations

import asyncio
import functools
import json
import math
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

from ._hyread_parse import (
    cover_isbn as _cover_isbn,
    hyread_host as _hyread_host,
    is_challenged as _is_challenged,
    parse_detail as _parse_detail,
    parse_results as _parse_results,
    parse_results_page as _parse_results_page,
)
from ._types import PlatformResult, make_book

BASE_URL = "https://one.ebook.hyread.com.tw"
_BASE_HOST = "one.ebook.hyread.com.tw"
_LIBIDS_PATH = Path(__file__).parent.parent / "libids.json"
PROFILE_DIR = str(Path.home() / ".hermes" / "hyread-mcp" / "camoufox-profile")
_TOTALPAGE_RE = re.compile(r"""id=["']totalpage["'][^>]*>\s*(\d+)""")

# 全台公共圖書館 HyRead 子網域（社群 Library00.txt + 名稱對照）
LIBRARIES = [
    ("klccab", "基隆市文化局"), ("taichunggov", "臺中市立圖書館"), ("ncl", "國家圖書館"),
    ("tycccgov", "桃園市立圖書館"), ("hcmlgov", "新竹市圖書館"), ("hchcc", "新竹縣公共圖書館"),
    ("miaolilib", "苗栗縣立圖書館"), ("cabcygov", "嘉義市政府文化局"), ("tnml", "臺南市立圖書館"),
    ("cclttct", "臺東縣政府文化處"), ("matsucc", "連江縣公共圖書館"), ("phhcc", "澎湖縣圖書館"),
    ("shlinlib", "秀林鄉立圖書館"), ("ilccb", "宜蘭縣政府文化局"), ("hsinrong", "欣榮紀念圖書館"),
    ("hccc", "花蓮縣文化局"), ("jianlib", "花蓮縣吉安鄉立圖書館"), ("hualienlib", "花蓮縣花蓮市立圖書館"),
    ("kinmen", "金門縣文化局"), ("mlcg", "苗栗市立圖書館"), ("sanwan", "苗栗縣三灣鄉立圖書館"),
    ("dahu", "苗栗縣大湖鄉立圖書館"), ("gungguan", "苗栗縣公館鄉立圖書館"), ("xihu", "苗栗縣西湖鄉立圖書館"),
    ("nanchuang", "苗栗縣南庄鄉立圖書館"), ("houlong", "苗栗縣後龍鎮立圖書館"), ("yuanli", "苗栗縣苑裡鎮立圖書館"),
    ("tungshiau", "苗栗縣通霄鎮立圖書館"), ("zaociao", "苗栗縣造橋鄉立圖書館"), ("stan", "苗栗縣獅潭鄉圖書館"),
    ("toufenlib", "苗栗縣頭份市立圖書館"), ("ksml", "高雄市立圖書館"), ("sinchenlib", "苗栗縣頭屋鄉立圖書館"),
    ("chcedu", "彰化雲端電子書庫"), ("bocach", "彰化縣公共圖書館"),
    ("tpml", "臺北市立圖書館"), ("tphcc", "新北市立圖書館"),
    ("ntledu", "國立臺灣圖書館"), ("lieyu", "金門縣烈嶼鄉公所"), ("ylccb", "雲林縣公共圖書館"),
    ("nthccgov", "南投縣公共圖書館"), ("pthggov", "屏東縣公共圖書館"),
]

_browser_state: tuple[Any, Any] | None = None  # (AsyncCamoufox, context) — keep the context manager alive
_loop_locks: dict[tuple[str, int], asyncio.Lock] = {}
_one_page: Any = None  # 常駐在 HyRead One 首頁的分頁：搜尋在頁內 POST，不必每次開頁、過挑戰
_one_gen = 0  # 每次成功重開常駐分頁遞增，避免併發遇挑戰時重複導覽首頁
_blocked_until = 0.0  # Cloudflare 1015 限流到何時（epoch 秒）；期間不再送請求，免得延長封鎖


def _lock(name: str) -> asyncio.Lock:
    """Return an event-loop-scoped Lock (avoids Python 3.12 cross-loop RuntimeError on contention)."""
    loop_id = id(asyncio.get_running_loop())
    key = (name, loop_id)
    lock = _loop_locks.get(key)
    if lock is None:
        for old in [k for k in _loop_locks if k[0] == name and k[1] != loop_id]:
            _loop_locks.pop(old, None)
        lock = _loop_locks[key] = asyncio.Lock()
    return lock

IDLE_CLOSE = 600  # 秒：最後一次使用後閒置這麼久就關掉 Camoufox（常駐約 1–1.5 GB）；下次 HyRead 搜尋多約 5 秒重開
_idle_task: asyncio.Task[None] | None = None


def _touch() -> None:
    """每次用到瀏覽器就重新計時。"""
    global _idle_task
    if _idle_task is not None and not _idle_task.done():
        _idle_task.cancel()
    _idle_task = asyncio.get_running_loop().create_task(_close_when_idle())


async def _close_when_idle() -> None:
    global _browser_state, _one_page, _idle_task
    try:
        await asyncio.sleep(IDLE_CLOSE)
        async with _lock("browser"):
            state, _browser_state, _one_page = _browser_state, None, None
        if state:
            try:
                await state[0].__aexit__(None, None, None)
            except Exception:
                pass
    finally:
        if _idle_task is asyncio.current_task():
            _idle_task = None


class RateLimited(Exception):
    """Cloudflare 1015：這個 IP 被 HyRead 限流。重試無效，只能等。"""


def _check_blocked() -> None:
    wait = _blocked_until - time.time()
    if wait > 0:
        raise RateLimited(f"HyRead 限流中（Cloudflare 1015），約 {math.ceil(wait / 60)} 分鐘後恢復")


def _note_rate_limit(status: int, html: str, retry_after: str = "") -> None:
    """回應是限流頁就記下解除時間並拋 RateLimited。"""
    global _blocked_until
    if status == 429 or "error code: 1015" in html.lower() or "used Cloudflare to restrict access" in html:
        _blocked_until = time.time() + (int(retry_after) if str(retry_after).isdigit() else 600)
        _check_blocked()


async def _new_page() -> Any:
    """開新分頁；瀏覽器未啟動或已死就（重）啟動。"""
    global _browser_state
    _touch()
    async with _lock("browser"):  # 併發呼叫不可各自啟動 Camoufox 搶同一個 profile
        if _browser_state:
            try:
                return await _browser_state[1].new_page()
            except Exception:  # 瀏覽器已關閉或崩潰 → 收掉重啟
                try:
                    await _browser_state[0].__aexit__(None, None, None)
                except Exception:
                    pass
                _browser_state = None
        from camoufox.async_api import AsyncCamoufox  # 延遲 import：未安裝時不影響其他平台

        cmfx = AsyncCamoufox(headless=True, persistent_context=True, user_data_dir=PROFILE_DIR)
        _browser_state = (cmfx, await cmfx.__aenter__())
        return await _browser_state[1].new_page()


async def _content(page: Any) -> str:
    try:
        return await page.content()
    except Exception:
        return ""  # 導覽中（挑戰通過後會重新載入）


async def _poll_for(page: Any, check: Any, timeout_ms: int, interval_ms: int = 500) -> str:
    """Poll until check(page, html) is truthy or timeout. Returns last html."""
    html = await _content(page)
    for _ in range(timeout_ms // interval_ms):
        if check(page, html):
            break
        await page.wait_for_timeout(interval_ms)
        html = await _content(page)
    return html


async def _open(page: Any, url: str, challenge_timeout_ms: int = 30000) -> str:
    """開頁；遇 Cloudflare 受管挑戰時等 Camoufox 自動通過（實測約 10 秒）。限流時拋 RateLimited。"""
    _check_blocked()
    resp = None
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception:
        pass  # 回傳當前內容讓呼叫者判斷（可能是挑戰頁）
    html = await _content(page)
    if resp is not None:
        _note_rate_limit(resp.status, html, (await resp.all_headers()).get("retry-after", ""))
    if not html or _is_challenged(html):
        html = await _poll_for(page, lambda p, h: h and not _is_challenged(h), timeout_ms=challenge_timeout_ms)
        try:  # 挑戰通過後會重新載入，等新頁面解析完再讀
            await page.wait_for_load_state("domcontentloaded", timeout=15000)
            html = await _content(page) or html
        except Exception:
            pass
        _note_rate_limit(0, html)  # 挑戰通過後可能落在 1015 限流頁
    return html


@functools.lru_cache(maxsize=1)
def _cached_libids() -> dict[str, str]:
    libids = json.loads(_LIBIDS_PATH.read_text(encoding="utf-8"))
    public = {k: v for k, v in libids.items() if k != "HyRead電子書店"}
    selected = dict(list(public.items())[:29])
    selected["HyRead電子書店"] = "0"
    return selected


def _load_libids() -> dict[str, str]:
    """館名 → libid 對照。伺服器上限 30 間：29 公共館（優先序）+ HyRead電子書店（記憶體快取）。"""
    return dict(_cached_libids())


async def _sync_mylibs(page: Any, libids: dict[str, str]) -> None:
    """查詢館存在 mylibs cookie：搜尋與詳情頁只看這些館，表單送的 searchLib 只會和它取交集（2026-12-09 實測）。

    網站介面用 myLib.jsp 每館一個請求寫入；連打 31 次會觸發 Cloudflare 1015 限流（2026-12-09 實測第 10 次起 429），
    所以直接寫入同格式的 cookie，不送任何請求。
    """
    mylibs = next((unquote(c["value"]) for c in await page.context.cookies(BASE_URL) if c["name"] == "mylibs"), "")
    if set(mylibs.split("#")) == set(libids.values()):
        return
    await page.context.add_cookies(
        [
            {
                "name": "mylibs",
                "value": quote("#".join(libids.values()), safe=""),
                "domain": _BASE_HOST,
                "path": "/",
                "expires": time.time() + 365 * 86400,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
        ]
    )


# ------------------------------------------------------------------ tools ---

async def _one(libids: dict[str, str] | None = None) -> Any:
    """取得常駐分頁（已在 HyRead One 首頁、已過 Cloudflare）；沒有或已關閉就開新的。"""
    global _one_page
    _touch()
    async with _lock("one"):
        if _one_page is None or _one_page.is_closed():
            _one_page = await _new_page()
        if urlparse(_one_page.url).hostname != _BASE_HOST:
            html = await _open(_one_page, BASE_URL + "/")
            if _is_challenged(html):
                raise RuntimeError("Cloudflare 驗證未通過")
        await _sync_mylibs(_one_page, libids if libids is not None else _cached_libids())  # cookie 已一致時不做事
        return _one_page


async def _reset_one_page(page: Any) -> None:
    """Safely close and discard the parked page under _one_lock if it is still the active one."""
    global _one_page
    async with _lock("one"):
        target = _one_page if (page is None or _one_page is page) else None
        if target is not None:
            _one_page = None
    if target is not None:
        try:
            await target.close()
        except Exception:
            pass


# 與首頁 searchFormSubmit() 送出的表單相同：keyword + searchLib（libid 以 # 串接，伺服器上限 30 館）
_POST_JS = """async (a) => {
    const r = await fetch('/searchList.jsp', {method: 'POST', body: new URLSearchParams({keyword: a.keyword, searchLib: a.lib})});
    return [r.status, r.headers.get('retry-after') || '', await r.text()];
}"""


async def hyread_search(keyword: str, max_results: int | None = 20) -> dict[str, Any]:
    """搜尋 HyRead One 統合入口（29 公共館 + 電子書店一次查詢）。回傳書籍清單。"""
    global _one_gen
    libids = _cached_libids()
    lib_param = "#".join(libids.values())
    try:
        _check_blocked()
        for attempt in range(2):
            page = None
            try:
                page = await _one(libids)
                gen = _one_gen
                status, retry, html = await page.evaluate(_POST_JS, {"keyword": keyword, "lib": lib_param})
            except RateLimited:
                raise
            except Exception as e:  # 分頁或瀏覽器掛了：丟掉常駐分頁重來一次
                if type(e).__name__ == "CamoufoxNotInstalled":  # 只裝套件沒下載瀏覽器，重試無用
                    return {
                        "keyword": keyword,
                        "error": "HyRead 未啟用：未安裝 Camoufox 瀏覽器（install.sh --no-hyread）",
                        "cf_blocked": False,
                    }
                await _reset_one_page(page)
                if attempt:
                    return {"keyword": keyword, "error": f"查詢失敗：{str(e)[:80]}", "cf_blocked": False}
                continue
            _note_rate_limit(status, html, retry)
            if status != 200 or _is_challenged(html):  # 挑戰過期：鎖內只重開一次首頁，其他併發直接重送
                async with _lock("one"):
                    if _one_page is page and _one_gen == gen:
                        await _open(page, BASE_URL + "/")
                        _one_gen += 1
                continue
            books, no_results = _parse_results_page(html, BASE_URL)
            if not books and not no_results:  # 不可把看不懂的頁面回報成 0 筆
                return {"keyword": keyword, "error": "結果頁格式不符", "cf_blocked": False}
            return {
                "keyword": keyword,
                "count": len(books),
                "books": books[:max_results],
                "cf_blocked": False,
                "libraries_queried": len(libids),
            }
    except RateLimited as e:
        return {"keyword": keyword, "error": str(e), "cf_blocked": True, "rate_limited": True}
    return {"keyword": keyword, "error": "Cloudflare 驗證未通過", "cf_blocked": True}


async def hyread_search_all_libraries(keyword: str, max_results: int = 3) -> dict[str, Any]:
    """搜尋全台公共圖書館 HyRead 館藏（42 個館藏站點串行掃描，約 2-3 分鐘）。

    回傳：哪些圖書館有這本書、書名、館內詳情連結。
    """
    quoted_kw = quote(keyword)

    async def scan_one(sub: str, name: str) -> dict[str, Any]:
        base = f"https://{sub}.ebook.hyread.com.tw"
        page = await _new_page()
        try:
            # 直接開結果頁（省掉 0.5–1MB 的首頁）；清單由 ajax 分批插入 #searchbooklist，等到與總筆數相符
            html = await _open(page, f"{base}/searchList.jsp?search_field=FullText&search_input={quoted_kw}")
            if _is_challenged(html):
                return {"library": name, "error": "CF challenge", "books": []}
            for attempt in range(2):
                try:
                    await page.wait_for_function(
                        """() => {
                        const t = document.querySelector('#totalpage');
                        if (!t) return false;
                        const links = document.querySelectorAll("#searchbooklist a[href*='bookDetail.jsp']");
                        const n = new Set([...links].map(a => a.getAttribute('href'))).size;
                        return n >= Math.min(parseInt(t.textContent) || 0, 30);  // 每頁 30 筆
                    }""",
                        timeout=8000,
                    )
                    break
                except Exception:
                    if attempt or _parse_results(await _content(page), base):
                        break
                    # 清單 ajax 偶爾回空（總筆數有、清單沒有），重載一次
                    await page.reload(wait_until="domcontentloaded", timeout=45000)
            html = await _content(page)
            total = _TOTALPAGE_RE.search(html)
            if not total:
                return {
                    "library": name,
                    "error": "CF challenge" if _is_challenged(html) else "no search result",
                    "books": [],
                }
            books = _parse_results(html, base)
            if int(total.group(1)) and not books:  # 不可把「沒載到」回報成「館內沒有」
                return {"library": name, "error": f"result list not loaded ({total.group(1)} hits)", "books": []}
            return {"library": name, "error": None, "books": books[:max_results]}
        except Exception as e:
            return {"library": name, "error": str(e)[:80], "books": []}
        finally:
            await page.close()

    # 串行 — HyRead 主機限流，並行即 timeout（ponytail: ceiling=串行；upgrade=若 HyRead 解除限流可 semaphore=2）
    results: list[dict[str, Any]] = []
    cf_streak = 0
    for sub, name in LIBRARIES:
        if cf_streak >= 3:  # IP 被 Cloudflare 擋時每站要等 30 秒，掃完會超過 MCP timeout 而整批沒結果
            results.append({"library": name, "error": "skipped: Cloudflare blocking", "books": []})
            continue
        r = await scan_one(sub, name)
        cf_streak = cf_streak + 1 if r["error"] == "CF challenge" else 0
        results.append(r)

    have = [r for r in results if r["books"]]
    return {
        "keyword": keyword,
        "total_libraries": len(LIBRARIES),
        "libraries_with_book": len(have),
        "results": have,
        "libraries_without": [r["library"] for r in results if not r["books"] and not r["error"]],
        "errors": [r for r in results if r["error"]],
    }


async def hyread_book_detail(url: str) -> dict[str, Any]:
    """取得書籍詳情：標題、作者、出版社、ISBN、各館可借狀態。"""
    host = _hyread_host(url)
    if not host:
        return {"url": url, "error": "只接受 https://*.ebook.hyread.com.tw 的網址"}
    page = await _new_page()
    try:
        if host == _BASE_HOST:
            await _sync_mylibs(page, _cached_libids())
        html = await _open(page, url)
        if host != _BASE_HOST:  # 分館頁的借閱狀態區塊可能晚於 DOM 出現
            try:
                await page.wait_for_function(
                    "() => (document.querySelector('.detailbuy .collapse') || {}).textContent?.trim()",
                    timeout=5000,
                )
            except Exception:
                pass
            html = await _content(page) or html
        return {**_parse_detail(html, url), "cf_blocked": _is_challenged(html)}
    except RateLimited as e:
        return {"url": url, "error": str(e), "cf_blocked": True, "rate_limited": True}
    finally:
        await page.close()


async def hyread_session_status() -> dict[str, Any]:
    """檢查 MCP 連線狀態：CF 是否放行。"""
    page = await _new_page()
    try:
        html = await _open(page, BASE_URL + "/")
        return {
            "ok": not _is_challenged(html),
            "cf_clearance": not _is_challenged(html),
            "max_libraries": len(LIBRARIES),
        }
    except RateLimited as e:
        return {"ok": False, "cf_clearance": False, "error": str(e), "rate_limited": True}
    finally:
        await page.close()


async def search(keyword: str, max_results: int | None) -> PlatformResult:
    """共用約定：{"books": [Book], "errors": [...]}。包 HyRead One 統合搜尋。"""
    try:
        import camoufox.async_api  # noqa: F401
    except ImportError:
        return {"books": [], "errors": [{"library": "HyRead", "error": "HyRead 未啟用：未安裝 Camoufox"}]}
    r = await hyread_search(keyword, max_results)
    if r.get("error"):  # 失敗不可變成 0 筆
        return {"books": [], "errors": [{"library": "HyRead", "error": r["error"]}]}
    books = [
        make_book(
            platform="hyread",
            library="HyRead One（30 館）",
            title=b["title"],
            isbn=b.get("isbn"),
            url=b["url"],
        )
        for b in r["books"]
    ]
    return {"books": books, "errors": []}
