"""台灣雲端書庫（遠流 ebookservice.tw）搜尋 adapter，逐縣市站查詢。

端點：GET https://www.ebookservice.tw/api/1.00/search/web/{code}/2/{size}/{page}?q=<keyword>
書籍頁：https://www.ebookservice.tw/{path}/book/{id}（path 為網址路徑碼，臺北市 code=tpe、path=tp）。
搜尋回應沒有可借冊數，status 一律 None。
"""

from __future__ import annotations

import html
from typing import Any

from . import _http
from ._types import Book, PlatformResult, make_book

API = "https://www.ebookservice.tw/api/1.00/search/web/{code}/2/{size}/1"


def _unescape(text: str) -> str:
    while (unescaped := html.unescape(text)) != text:  # API 偶有雙重編碼（&amp;#33;）
        text = unescaped
    return text


async def search(keyword: str, max_results: int) -> PlatformResult:
    if max_results <= 0:
        return {"books": [], "errors": []}
    c = _http.shared("ebookservice")

    async def one(lib: dict[str, Any]) -> list[Book]:
        r = await _http.request(c, "GET", API.format(code=lib["code"], size=max_results), params={"q": keyword})
        data = r.json()
        if data.get("success") is not True:
            raise RuntimeError(f"API success={data.get('success')!r}")
        books: list[Book] = []
        lib_name = lib["name"]
        lib_path = lib["path"]
        for hit in data["payload"]["hits"]["hit"][:max_results]:
            fields = hit["fields"]
            isbns = fields.get("isbn") or ()
            books.append(
                make_book(
                    platform="ebookservice",
                    library=lib_name,
                    title=_unescape(fields["title"]),
                    author="、".join(fields.get("creators") or ()) or None,
                    publisher=fields.get("publisher"),
                    isbn=isbns[0].replace("-", "") if isbns else None,
                    url=f"https://www.ebookservice.tw/{lib_path}/book/{hit['id']}",
                )
            )
        return books

    return await _http.per_library(_http.libraries("ebookservice"), one, sem=_http.semaphore("ebookservice"))
