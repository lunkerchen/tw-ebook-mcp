"""platforms/_html.py 單元測試（lxml.html 解析與 helper 邊界條件）。"""

from platforms._html import compile_xpath, first, has_class_pred, parse_html, prev_text, spaced_text, text_of

assert parse_html("") is None
assert parse_html("   \n\t  ") is None

# Fragment with single root element: document_fromstring wraps it so XPath always finds it
doc = parse_html('<div class="bookList"><h3>  查無結果  </h3></div>')
assert doc is not None
xp_bl = compile_xpath(f"//*[{has_class_pred('bookList')}]")
bl = first(xp_bl(doc))
assert bl is not None and text_of(bl) == "查無結果" and spaced_text(bl) == "查無結果"

# Partial class name must NOT match has_class_pred
doc2 = parse_html('<div class="mybookListExtra">no</div><div class="a bookList b">yes</div>')
assert [text_of(el) for el in xp_bl(doc2)] == ["yes"]

# spaced_text collapses internal whitespace and separates adjacent tags cleanly
doc3 = parse_html('<div><font>借閱已滿</font>，目前 <em>8</em> 人預約</div>')
assert spaced_text(first(compile_xpath("//div")(doc3))) == "借閱已滿 ，目前 8 人預約"
assert text_of(None) == "" and spaced_text(None) == ""

# prev_text extracts preceding sibling tail or parent leading text
doc4 = parse_html('<div class="info">作者：<font>甲</font>&nbsp;出版：<font>乙</font></div>')
fonts = compile_xpath("//font")(doc4)
assert [prev_text(f).strip().rstrip("：") for f in fonts] == ["作者", "出版"]
assert [text_of(f) for f in fonts] == ["甲", "乙"]

print("ok")
