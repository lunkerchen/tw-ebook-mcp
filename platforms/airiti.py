"""華藝 iRead eBooks 圖書館版（<code>.airitibooks.com）搜尋，免登入、無 CAPTCHA（2026-12-08 實測 tpml／ilccb）。

端點：GET https://<code>.airitibooks.com/Search/SearchResult   回應：HTML（無 JSON API）
參數（從站上 FilterMode_Search.js 的 initialFilter() 表單提交逆推）：
  p=1                頁碼
  ps=30              每頁筆數
  o=6                originWebPage.簡易查詢
  s=1                1 = 條列式（含作者、出版社；0 = 書封式，只有書名）
  BreadCrumbPath=檢索結果頁
  sl[i].k / .fn / .fl / .t / .fq   第 i 個條件：關鍵字／欄位／邏輯(0=AND)／類型(0=精確,1=模糊)／fq=false
    sl[0]: k=1 fn=27(書籍範圍) = 1(本館全部館藏)
    sl[1]: k=1 fn=28(書籍狀態) = 1(單位館)
    sl[2]: k=<關鍵字> fn=1(所有欄位_不含全文) t=1
回應：有結果 → div.searchResultSet 內每本 div.productList#<publicationID>；
      無結果 → 只有 div.noResultSet（有結果的頁面也帶一個隱藏的 noResultSet，要先判斷 searchResultSet）；兩者都沒有 = 頁面結構變了，拋例外。
書籍頁：/Publication/Details?publicationID=<id>。
只有一筆結果時，搜尋會 302 直接跳到該書詳目頁（2026-12-08 nlpi 查「村上春樹」實測），改用 parse_detail() 解析。
限制：列表頁沒有 ISBN 與借閱狀態（要逐本進詳目頁才有），isbn、status 固定 None；
      每館只取第 1 頁，最多 30 筆。
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlencode

from . import _http
from ._html import compile_xpath, first, has_class_pred, parse_html, spaced_text, text_of
from ._types import Book, PlatformResult, make_book

PAGE_SIZE = 30

_AUTHOR_ROLE_RE = re.compile(r"\s*\([^)]*\)\s*$")
_ISBN_STRIP_RE = re.compile(r"[^0-9Xx]")

_XP_RESULT_SET = compile_xpath(f"//*[{has_class_pred('searchResultSet')}]")
_XP_NO_RESULT = compile_xpath(f"//*[{has_class_pred('noResultSet')}]")
_XP_PRODUCTS = compile_xpath(f".//*[{has_class_pred('productList')}]")
_XP_H2_A = compile_xpath(".//h2//a")
_XP_PUB_A = compile_xpath(f".//*[{has_class_pred('pubName')}]//a")
_XP_AUTHOR_SPANS = compile_xpath(f".//*[{has_class_pred('authorName')}]//span")
_XP_DETAIL_TITLE = compile_xpath(f"//*[{has_class_pred('bookBioContainer')}]//h2")
_XP_PUBLISH_CONTENT = compile_xpath(f"//*[{has_class_pred('publishContent')}]")
_XP_PUBLISH_ROWS = compile_xpath(f".//*[{has_class_pred('publishList')}]")
_XP_BIO_TITLE = compile_xpath(f".//*[{has_class_pred('bioInfoTitle')}]")


def _params(keyword: str) -> str:
    fields = ((27, 1, 0), (28, 1, 0), (1, keyword, 1))  # (fn, k, t)
    q: list[tuple[str, Any]] = [("p", 1), ("ps", PAGE_SIZE), ("o", 6), ("s", 1), ("BreadCrumbPath", "檢索結果頁")]
    for i, (fn, k, t) in enumerate(fields):
        q.extend(((f"sl[{i}].k", k), (f"sl[{i}].fn", fn), (f"sl[{i}].fl", 0), (f"sl[{i}].t", t), (f"sl[{i}].fq", "false")))
    return urlencode(q)


def _authors(container: Any) -> str | None:
    names = (_AUTHOR_ROLE_RE.sub("", text_of(s)) for s in _XP_AUTHOR_SPANS(container))
    return "、".join(x for x in names if x and x != ";") or None


def parse(html: str, lib: dict[str, Any], base: str, max_results: int) -> list[Book]:
    doc = parse_html(html)
    if doc is None:
        raise ValueError("找不到 .searchResultSet／.noResultSet，頁面結構可能已變")
    rs = first(_XP_RESULT_SET(doc))
    if rs is None:
        if first(_XP_NO_RESULT(doc)) is not None:
            return []
        raise ValueError("找不到 .searchResultSet／.noResultSet，頁面結構可能已變")
    books: list[Book] = []
    lib_name = lib["name"]
    for p in _XP_PRODUCTS(rs)[:max_results]:
        a = first(_XP_H2_A(p))
        href = a.get("href") if a is not None else None
        if a is None or not href:
            raise ValueError("productList 內找不到書名連結")
        pub = first(_XP_PUB_A(p))
        books.append(
            make_book(
                platform="airiti",
                library=lib_name,
                title=text_of(a),
                author=_authors(p),
                publisher=text_of(pub) if pub is not None else None,
                url=f"{base}{href}",
            )
        )
    return books


def parse_detail(html: str, lib: dict[str, Any], url: str) -> list[Book]:
    """單筆結果時搜尋會 302 到詳目頁：解析成一本書（詳目頁有 ISBN）。"""
    doc = parse_html(html)
    if doc is None:
        raise ValueError("詳目頁找不到書名，頁面結構可能已變")
    title = first(_XP_DETAIL_TITLE(doc))
    title_text = text_of(title)
    if not title_text:
        raise ValueError("詳目頁找不到書名，頁面結構可能已變")
    content = first(_XP_PUBLISH_CONTENT(doc))
    scope = content if content is not None else doc
    fields: dict[str, Any] = {}
    for row in _XP_PUBLISH_ROWS(scope):
        label = first(_XP_BIO_TITLE(row))
        if label is not None:
            fields[text_of(label)] = row
    pub = first(_XP_PUB_A(scope))
    isbn_row = fields.get("ISBN")
    isbn = _ISBN_STRIP_RE.sub("", spaced_text(isbn_row).replace("ISBN", "")) if isbn_row is not None else ""
    return [
        make_book(
            platform="airiti",
            library=lib["name"],
            title=title_text,
            author=_authors(scope),
            publisher=text_of(pub) if pub is not None else None,
            isbn=isbn.upper() or None,
            url=url,
        )
    ]


async def search(keyword: str, max_results: int) -> PlatformResult:
    if max_results <= 0:
        return {"books": [], "errors": []}
    c = _http.shared("airiti")
    query = _params(keyword)

    async def one(lib: dict[str, Any]) -> list[Book]:
        base = f"https://{lib['code']}.airitibooks.com"
        r = await _http.request(c, "GET", f"{base}/Search/SearchResult?{query}")
        if r.url.path.lower() == "/publication/details":
            return parse_detail(r.text, lib, str(r.url))[:max_results]
        return parse(r.text, lib, base, max_results)

    return await _http.per_library(_http.libraries("airiti"), one, sem=_http.semaphore("airiti"))
