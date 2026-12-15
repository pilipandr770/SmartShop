"""
Мінімальний allowlist-санітайзер HTML для тексту, що приходить ззовні
(API /api/v1, напр. чернетки блогу від ШІ-агента). Контент блогу
рендериться з `|safe`, тому все, що не в allowlist, викидається.
"""
from bs4 import BeautifulSoup, Comment

ALLOWED_TAGS = {
    "p", "br", "h2", "h3", "h4", "strong", "b", "em", "i", "u",
    "ul", "ol", "li", "blockquote", "a", "img", "figure", "figcaption",
    "table", "thead", "tbody", "tr", "th", "td", "hr", "code", "pre",
}
DROP_WITH_CONTENT = {"script", "style", "iframe", "object", "embed", "noscript", "template", "svg", "math", "form"}
ALLOWED_ATTRS = {
    "a": {"href", "title"},
    "img": {"src", "alt", "title", "width", "height"},
    "th": {"colspan", "rowspan"},
    "td": {"colspan", "rowspan"},
}


def _safe_url(value, allow_relative=True):
    v = (value or "").strip()
    low = v.lower()
    if low.startswith(("https://", "http://")):
        return v
    if allow_relative and v.startswith("/") and not v.startswith("//"):
        return v
    return None


def sanitize_html(html: str, max_len: int = 100_000) -> str:
    soup = BeautifulSoup((html or "")[:max_len], "html.parser")
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    for tag in soup.find_all(True):
        if tag.decomposed:
            continue
        name = tag.name.lower()
        if name in DROP_WITH_CONTENT:
            tag.decompose()
            continue
        if name not in ALLOWED_TAGS:
            tag.unwrap()
            continue
        allowed = ALLOWED_ATTRS.get(name, set())
        for attr in list(tag.attrs):
            if attr.lower() not in allowed:
                del tag.attrs[attr]
        if name == "a":
            url = _safe_url(tag.get("href"))
            if url:
                tag["href"] = url
                tag["rel"] = "nofollow noopener"
            elif "href" in tag.attrs:
                del tag.attrs["href"]
        if name == "img":
            url = _safe_url(tag.get("src"))
            if not url:
                tag.decompose()
                continue
            tag["src"] = url
    return str(soup)
