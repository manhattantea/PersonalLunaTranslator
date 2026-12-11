from collections import OrderedDict
import html
import re
import threading
from cishu.cishubase import cishubase
from myutils.utils import simplehtmlparser, localcachehelper, simplehtmlparser_all

_JPDB_LOCK = threading.Lock()
_JPDB_QUERY_CACHE: "OrderedDict[str, list]" = OrderedDict()
_JPDB_SURFACE_CACHE: "OrderedDict[str, dict]" = OrderedDict()
_JPDB_QUERY_MAX = 64
_JPDB_SURFACE_MAX = 256

_TAG_RE = re.compile(r"<[^>]+>")
_RT_RE = re.compile(r"<rt\b[^>]*>.*?</rt>", re.S | re.I)
_RUBY_RE = re.compile(r"<ruby\b[^>]*>(.*?)</ruby>", re.S | re.I)
_RESULT_BLOCK_RE = re.compile(
    r'<div\s+class="result\s+vocabulary[^"]*"[^>]*>(.*?)(?=<div\s+class="result\s+vocabulary|\Z)',
    re.S | re.I,
)
_SPELLING_RE = re.compile(
    r'<div\s+class="vocabulary-spelling"[^>]*>(.*?)</div>', re.S | re.I
)
_POS_RE = re.compile(
    r'<div\s+class="part-of-speech"[^>]*>(.*?)</div>\s*</div>', re.S | re.I
)
_DESC_RE = re.compile(r'<div\s+class="description"[^>]*>(.*?)</div>', re.S | re.I)


def _strip_tags(fragment: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", _TAG_RE.sub("", fragment or ""))).strip()


def _extract_surface_and_reading(spelling_html: str):
    if not spelling_html:
        return "", ""
    surface = _strip_tags(_RT_RE.sub("", spelling_html)).replace(" ", "")

    def _ruby_to_reading(match):
        inner = match.group(1)
        rts = re.findall(r"<rt\b[^>]*>(.*?)</rt>", inner, flags=re.S | re.I)
        if rts:
            return "".join(_strip_tags(rt) for rt in rts)
        return _strip_tags(inner)

    reading = _strip_tags(_RUBY_RE.sub(_ruby_to_reading, spelling_html)).replace(
        " ", ""
    )
    return surface, reading


def parse_jpdb_entries(html_text: str) -> list:
    """Extract lightweight {surface, reading, pos, glosses} dicts from jpdb.io search HTML."""
    if not html_text:
        return []
    entries = []
    seen = set()
    try:
        for m in _RESULT_BLOCK_RE.finditer(html_text):
            block = m.group(1)
            sp_m = _SPELLING_RE.search(block)
            if not sp_m:
                continue
            surface, reading = _extract_surface_and_reading(sp_m.group(1))
            if not surface or surface in seen:
                continue
            seen.add(surface)

            pos_list = []
            pos_m = _POS_RE.search(block)
            if pos_m:
                for p in re.findall(
                    r"<div[^>]*>(.*?)</div>", pos_m.group(1), flags=re.S | re.I
                ):
                    pt = _strip_tags(p)
                    if pt:
                        pos_list.append(pt)

            glosses = []
            for dm in _DESC_RE.finditer(block):
                g = re.sub(r"^\d+\.\s*", "", _strip_tags(dm.group(1))).strip()
                if g:
                    glosses.append(g)
                if len(glosses) >= 2:
                    break

            entries.append(
                {
                    "surface": surface,
                    "reading": reading,
                    "pos": pos_list,
                    "glosses": glosses,
                }
            )
    except Exception:
        return entries
    return entries


def _record_entries(query: str, entries: list):
    q = (query or "").strip()
    if not q:
        return
    with _JPDB_LOCK:
        _JPDB_QUERY_CACHE[q] = list(entries)
        _JPDB_QUERY_CACHE.move_to_end(q)
        while len(_JPDB_QUERY_CACHE) > _JPDB_QUERY_MAX:
            _JPDB_QUERY_CACHE.popitem(last=False)
        for ent in entries:
            surf = ent.get("surface") or ""
            if not surf:
                continue
            _JPDB_SURFACE_CACHE[surf] = ent
            _JPDB_SURFACE_CACHE.move_to_end(surf)
            while len(_JPDB_SURFACE_CACHE) > _JPDB_SURFACE_MAX:
                _JPDB_SURFACE_CACHE.popitem(last=False)


def get_cached_entry(surface: str):
    surf = (surface or "").strip()
    if not surf:
        return None
    with _JPDB_LOCK:
        ent = _JPDB_SURFACE_CACHE.get(surf)
        if ent is not None:
            _JPDB_SURFACE_CACHE.move_to_end(surf)
        return ent


def lookup_fallback(surface: str, proxysession=None, headers=None, timeout=3):
    """Return cached jpdb entry for `surface`, fetching once only on cache miss when session is given."""
    surf = (surface or "").strip()
    if not surf:
        return None
    cached = get_cached_entry(surf)
    if cached is not None:
        return cached
    with _JPDB_LOCK:
        if surf in _JPDB_QUERY_CACHE:
            entries = _JPDB_QUERY_CACHE[surf]
            return entries[0] if entries else None
    if proxysession is None:
        return None
    try:
        text = proxysession.get(
            "https://jpdb.io/search",
            params={"q": surf, "lang": "english"},
            headers=headers,
            timeout=timeout,
        ).text
        res = simplehtmlparser(text, "div", '<div class="results search">')
        if not res:
            res = simplehtmlparser(text, "div", '<div class="results details">')
        entries = parse_jpdb_entries(res or text)
        _record_entries(surf, entries)
        for ent in entries:
            if ent.get("surface") == surf:
                return ent
        return entries[0] if entries else None
    except Exception:
        _record_entries(surf, [])
        return None


class Cishu(cishubase):
    backgroundparser = "document.querySelectorAll('.lunajpdb').forEach((ele) => { ele.style.backgroundColor = {color} });"

    def init(self):
        self.style = localcachehelper("cishucss/jpdb_1")
        self.klass = "lunajpdb"

    def getUrl(self, word):
        return "https://jpdb.io/search?q={}&lang=english".format(word)

    def search(self, word: str):
        url = "https://jpdb.io/search"
        text = self.proxysession.get(url, params={"q": word, "lang": "english"}).text

        res = simplehtmlparser(text, "div", '<div class="results search">')
        if not res:
            res = simplehtmlparser(text, "div", '<div class="results details">')
        if not res:
            return
        if "<div" not in res[1:]:
            return
        _record_entries(word, parse_jpdb_entries(res))
        res = res.replace('<i class="ti ti-volume"></i>', "")  # 播音图标无法跨域访问
        res = re.sub('href="/(.*?)"', 'href="https://jpdb.io/\\1"', res)
        res = '<div class="{}"><div class="container bugfix" style="padding-top:16px;padding-bottom:16px;">{}</div></div>'.format(
            self.klass, res
        )
        res += "".join(simplehtmlparser_all(text, "script", "<script>"))
        csss = re.findall('<link rel="stylesheet" media="screen" href="(.*?)" />', text)
        cssall = ""
        for link in csss:
            link = "https://jpdb.io" + link
            if not self.style[link]:
                css = self.proxysession.get(link).text
                if css.startswith("@font-face"):
                    # 这个又大又没卵用
                    continue
                css = css.replace("width:100%;", "")
                css = self.parse_stylesheet(css, self.klass)
                self.style[link] = css

            cssall += self.style[link].replace(
                ".{}  .dark-mode".format(self.klass), ".dark-mode"
            )

        cssall = "<style>{}</style>".format(cssall)
        return res + cssall
