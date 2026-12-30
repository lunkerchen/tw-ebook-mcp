"""Pure HTML parsing and validation helpers for HyRead pages (lxml.html backed)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin, urlparse

from ._html import compile_xpath, first, has_class_pred, parse_html, spaced_text

_BOOK_ID_RE = re.compile(r"[?&]id=(\d+)")
_NOT_THE_BOOK = ("說書", "有聲書", "試讀")  # 這些封面帶的是原書 ISBN，但內容不是原書：不取 ISBN，免得併進原書

_XP_SEARCH_BOOKLIST = compile_xpath("//*[@id='searchbooklist']")
_XP_BOOK_LIST = compile_xpath(f"//*[{has_class_pred('bookList')}]")
_XP_BOOK_LINKS = compile_xpath(".//a[contains(@href, 'bookDetail.jsp')]")
_XP_IMG = compile_xpath(".//img")
_XP_BOOK_TITLE = compile_xpath(f".//*[{has_class_pred('book-title')}]")

_XP_DETAIL_LI = compile_xpath("//li")
_XP_FIRST_SPAN = compile_xpath(".//span")
_XP_NOTE_P = compile_xpath(f"//p[{has_class_pred('note')}]")
_XP_SCROLTABLE_TR = compile_xpath(f"//table[{has_class_pred('scroltable')}]//tr")
_XP_TD = compile_xpath(".//td")
_XP_DETAILBUY_MENUDIV = compile_xpath(
    f"//*[{has_class_pred('detailbuy')}]//*[{has_class_pred('menudiv')}]"
)
_XP_FIRST_A = compile_xpath(".//a")
_XP_COLLAPSE = compile_xpath(f".//*[{has_class_pred('collapse')}]")

_DETAIL_TITLE_XPS = (
    compile_xpath(f"//h3[{has_class_pred('name')}]"),
    compile_xpath("//h1"),
    compile_xpath(f"//*[{has_class_pred('bookTitle')}]"),
    compile_xpath("//h3"),
    compile_xpath(f"//*[{has_class_pred('title')}]"),
)
_DETAIL_AUTHOR_XPS = (
    compile_xpath(f"//*[{has_class_pred('author')}]"),
    compile_xpath("//*[contains(@class, 'author')]"),
)
_DETAIL_PUBLISHER_XPS = (
    compile_xpath(f"//*[{has_class_pred('publisher')}]"),
    compile_xpath("//*[contains(@class, 'publisher')]"),
)
_DETAIL_ISBN_XPS = (
    compile_xpath(f"//*[{has_class_pred('isbn')}]"),
    compile_xpath("//*[contains(@class, 'isbn')]"),
)


def hyread_host(url: str) -> str | None:
    """只放行 https://*.ebook.hyread.com.tw；其餘回 None（不讓 agent 把瀏覽器導去任意網址）。"""
    try:
        u = urlparse(url)
        host = u.hostname or ""
    except ValueError:  # 例如 https://[broken/x
        return None
    return host if u.scheme == "https" and host.endswith(".ebook.hyread.com.tw") else None


def is_challenged(html: str) -> bool:
    return (
        ("請稍候" in html and "正在執行安全驗證" in html)
        or "<title>Just a moment...</title>" in html
        or "_cf_chl_opt" in html
    )


def cover_isbn(src: str, url: str) -> str | None:
    """封面檔名是 <書 id><ISBN13><時間>.jpg：去掉書 id 後的 13 碼要 978/979 開頭、檢查碼正確，否則 None。"""
    m = _BOOK_ID_RE.search(url)
    name = src.rsplit("/", 1)[-1]
    if not m or not name.startswith(m.group(1)):
        return None
    d = name[len(m.group(1)):][:13]  # 不在檔名裡搜尋：書 id 含 978/979 時會跨 id 湊出假 ISBN
    ok = len(d) == 13 and d.isdigit() and d[:3] in ("978", "979")
    return d if ok and sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(d)) % 10 == 0 else None


def parse_results_page(html: str, base: str) -> tuple[list[dict[str, Any]], bool]:
    """Parse a HyRead searchList HTML page once, returning (books, has_no_results_marker)."""
    doc = parse_html(html)
    if doc is None:
        return [], False
    # 分館結果頁的清單在 #searchbooklist（頁面其他區塊也有書籍連結）；one.ebook 沒有這個容器
    container = first(_XP_SEARCH_BOOKLIST(doc))
    scope = container if container is not None else doc
    base_slash = base + "/"
    titled: set[str] = set()
    books: dict[str, str] = {}  # url → title；同一本書有封面與書名兩個連結，同名不同版本則是不同 url
    isbns: dict[str, str] = {}
    for a in _XP_BOOK_LINKS(scope):
        url = urljoin(base_slash, a.get("href", ""))
        img = first(_XP_IMG(a))
        # 封面連結的文字只有 EPUB/PDF 格式標籤，不是書名：有 .book-title 用它，否則只有純文字連結才取文字
        name_el = first(_XP_BOOK_TITLE(a))
        if name_el is None and img is None:
            name_el = a
        title = spaced_text(name_el)
        alt = (img.get("alt") or "").strip() if img is not None else ""
        if img is not None:
            found_isbn = cover_isbn(img.get("src") or "", url)
            if found_isbn:
                isbns[url] = found_isbn
        if title not in ("", "#", "-") and url not in titled:  # 書名文字優先於封面 alt
            books[url] = title
            titled.add(url)
        elif alt not in ("", "#", "-"):
            books.setdefault(url, alt)
    out = [
        {"title": t, "url": u, "isbn": None if any(w in t for w in _NOT_THE_BOOK) else isbns.get(u)}
        for u, t in books.items()
    ]
    no_results = False
    if not out:
        listing = first(_XP_BOOK_LIST(doc))
        no_results = "查無" in spaced_text(listing)
    return out, no_results


def parse_results(html: str, base: str) -> list[dict[str, Any]]:
    """Parse a HyRead searchList page: books with title, detail URL and ISBN (from the cover file name)."""
    books, _ = parse_results_page(html, base)
    return books


def _pick(doc: Any, xpaths: tuple) -> str:
    for xp in xpaths:
        txt = spaced_text(first(xp(doc)))
        if txt:  # 分館頁有空的 <h1>
            return txt
    return ""


def parse_detail(html: str, url: str) -> dict[str, Any]:
    """Parse a bookDetail page（one.ebook 與各館子網域兩種版型）。"""
    doc = parse_html(html)
    if doc is None:
        return {"title": "", "author": "", "publisher": "", "published": "", "isbn": "", "url": url, "libraries": []}

    fields: dict[str, str] = {}
    for li in _XP_DETAIL_LI(doc):  # one.ebook：<li><span>作者：</span> ...</li>
        label = spaced_text(first(_XP_FIRST_SPAN(li)))
        if label.endswith("："):
            fields.setdefault(label.rstrip("："), spaced_text(li)[len(label):].strip())
    for p in _XP_NOTE_P(doc):  # 分館頁：<p class="note">作者：...</p>
        label, sep, value = spaced_text(p).partition("：")
        if sep:
            fields.setdefault(label, value)

    libs: list[dict[str, str]] = []
    for tr in _XP_SCROLTABLE_TR(doc):  # one.ebook：各館一列
        tds = _XP_TD(tr)
        if len(tds) >= 2:
            link = first(_XP_BOOK_LINKS(tr))
            href = link.get("href", "") if link is not None else ""
            libs.append(
                {
                    "library": spaced_text(tds[0]),
                    "status": spaced_text(tds[1]),
                    "url": urljoin(url, href) if href else "",
                }
            )
    for box in _XP_DETAILBUY_MENUDIV(doc):  # 分館頁：本館借閱狀態
        name = first(_XP_FIRST_A(box))
        status = first(_XP_COLLAPSE(box))
        if name is not None and status is not None:
            libs.append({"library": spaced_text(name), "status": spaced_text(status), "url": url})

    return {
        "title": _pick(doc, _DETAIL_TITLE_XPS),
        "author": fields.get("作者") or _pick(doc, _DETAIL_AUTHOR_XPS),
        "publisher": fields.get("出版社") or _pick(doc, _DETAIL_PUBLISHER_XPS),
        "published": fields.get("出版日期") or fields.get("出版年", ""),
        "isbn": fields.get("ISBN") or _pick(doc, _DETAIL_ISBN_XPS),
        "url": url,
        "libraries": libs,
    }
