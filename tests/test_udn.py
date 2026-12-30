"""platforms/udn.py 離線測試（假 transport + 真實回應 fixture，不連網）。"""
import asyncio
import json
from pathlib import Path

import httpx

from platforms import _http, udn

_http.BACKOFF = 0
FX = Path(__file__).parent / "fixtures"
load = lambda n: json.loads((FX / n).read_text(encoding="utf-8"))
LIBS = [{"code": "tpml", "name": "臺北市立圖書館"}, {"code": "slow", "name": "逾時館"}, {"code": "bad", "name": "壞館"}]


def handler(req):
    site = req.url.path.split("/")[-1] if "searchBookData" in req.url.path else req.url.path.split("/")[-3]
    if site == "slow":
        raise httpx.ReadTimeout("t")
    if site == "bad":
        return httpx.Response(200, json={"status": 500, "msg": "boom", "data": None})
    if "searchBookData" in req.url.path:
        assert req.url.params["kw"] == "村上春樹" and req.url.params["amount"] in ("1", "5")
        return httpx.Response(200, json=load("udn_search.json"))
    assert req.headers["X-Source"] == "udnHead"
    return httpx.Response(200, json=load(f"udn_detail_{req.url.path.split('/')[-1]}.json"))


_http.libraries = lambda p: LIBS
_real = _http.client
_http.client = lambda **kw: _real(transport=httpx.MockTransport(handler))

r = asyncio.run(udn.search("村上春樹", 5))
b = [x for x in r["books"] if x["library"] == "臺北市立圖書館"]
assert len(b) == 2, r
assert b[0] == {
    "platform": "udn", "library": "臺北市立圖書館", "title": "村上春樹超短篇小說100%解謎", "author": "原善",
    "publisher": "聯合文學", "isbn": "9789863233442", "url": "https://reading.udn.com/udnlib/tpml/B/165570",
    "status": "可借 4/5",
}, b[0]
assert b[1]["isbn"] is None and b[1]["status"] == "可借 5/5" and b[1]["author"] == "村上春樹" and b[1]["url"].endswith("/tpml/B/97147"), b[1]
# 逾時館與 status!=200 的館進 errors，正常館的書照常回傳
assert sorted(e["library"] for e in r["errors"]) == ["壞館", "逾時館"], r["errors"]
assert "udn status 500" in next(e for e in r["errors"] if e["library"] == "壞館")["error"], r["errors"]
# 每館最多 max_results 筆
assert len(asyncio.run(udn.search("村上春樹", 1))["books"]) == 1

# 併發同館同書（如「台／臺」雙查詢）：in-flight coalescing 讓同一本詳情只打一次 API
detail_calls = []


def slow_handler(req):
    if "searchBookData" in req.url.path:
        return httpx.Response(200, json=load("udn_search.json"))
    iid = req.url.path.split("/")[-1]
    detail_calls.append(iid)
    return httpx.Response(200, json=load(f"udn_detail_{iid}.json"))


async def test_coalesce():
    _http.libraries = lambda p: [LIBS[0]]
    _http.client = lambda **kw: _real(transport=httpx.MockTransport(slow_handler))
    orig_req = _http.request

    async def delayed_request(*a, **k):
        await asyncio.sleep(0.01)
        return await orig_req(*a, **k)

    _http.request = delayed_request
    try:
        r1, r2 = await asyncio.gather(udn.search("台灣", 5), udn.search("臺灣", 5))
    finally:
        _http.request = orig_req
    assert len(r1["books"]) == 2 and len(r2["books"]) == 2
    # 兩個併發搜尋各有 2 本同 iid：合併後總共只打 2 次詳情，而非 4 次
    assert sorted(detail_calls) == ["165570", "97147"], detail_calls


asyncio.run(test_coalesce())
print("ok")
