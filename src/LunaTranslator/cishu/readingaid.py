"""
LunaTranslator custom dictionary: compact "reading aid" popup.

Goal: one glance, no clicking. For the hovered token it shows
  * conjugated words  -> the conjugated meaning ("not running"), the form chain, base meaning
  * particles         -> what the particle is doing *in this sentence* (context rules)
  * a short context phrase (governing verb / object) with its translation

Sources: ichi.moe (segmentation + conjugation data), Google gtx endpoint (short phrase EN).
No external Python deps; ichi.moe HTML is parsed with a tiny tree builder below.
"""

import contextlib
import html
import re
import threading
import unicodedata
from urllib.parse import quote
from cishu.cishubase import cishubase
from myutils import jp_conjugator


# --------------------------------------------------------------------------- #
# Default Settings (overridden by config.json -> cishu.readingaid.args)
# --------------------------------------------------------------------------- #
FONT_SIZE = 14  # Default base font size in px (10–28)
LINE_HEIGHT = 1.5  # Default line spacing multiplier (1.0–2.5)
SHOW_FONT_BUTTONS = True  # Show tiny A- / A+ size buttons in the top-right of the popup
AUDIO_PLAYS_CONTEXT = False
PREFETCH_SENTENCE = (
    True  # Pre-fetch active sentence clauses into _clause_cache in background
)
BRIDGE_WRITING = "yokogaki"  # Default leftmost-column Japanese writing mode ("yokogaki" | "tategaki")
_BATCH = threading.local()  # Thread-local flag for Sentence Breakdown batch callers


# --------------------------------------------------------------------------- #
# Tiny HTML tree (avoids fragile nested-regex parsing of ichi.moe markup)
# --------------------------------------------------------------------------- #
_STRIP_RE = re.compile(
    r"<script\b.*?</script>|<style\b.*?</style>|<!--.*?-->", re.S | re.I
)
_TOKEN_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)([^>]*?)(/?)>|([^<]+)", re.S)
_VOID = {"br", "img", "input", "meta", "link", "hr", "source", "wbr"}


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag, attrs, parent):
        self.tag = tag
        self.attrs = attrs
        self.children = []
        self.parent = parent

    def attr(self, name):
        m = re.search(r'\b%s="([^"]*)"' % name, self.attrs)
        return html.unescape(m.group(1)) if m else ""

    def has_class(self, cls):
        return cls in self.attr("class").split()

    def _match(self, tag, cls):
        return (tag is None or self.tag == tag) and (cls is None or self.has_class(cls))

    def elems(self, tag=None, cls=None):
        for c in self.children:
            if isinstance(c, _Node) and c._match(tag, cls):
                yield c

    def find_all(self, tag=None, cls=None):
        for c in self.children:
            if isinstance(c, _Node):
                if c._match(tag, cls):
                    yield c
                yield from c.find_all(tag, cls)

    def first(self, tag=None, cls=None, direct=False):
        return next(self.elems(tag, cls) if direct else self.find_all(tag, cls), None)

    def text(self):
        return "".join(c.text() if isinstance(c, _Node) else c for c in self.children)


def _parse_html(text):
    root = _Node("root", "", None)
    cur = root
    for m in _TOKEN_RE.finditer(_STRIP_RE.sub("", text)):
        closing, tag, attrs, selfclose, txt = m.groups()
        if txt is not None:
            cur.children.append(txt)
            continue
        tag = tag.lower()
        if closing:
            n = cur
            while n is not root and n.tag != tag:
                n = n.parent
            if n is not root:
                cur = n.parent
            continue
        node = _Node(tag, attrs, cur)
        cur.children.append(node)
        if not selfclose and tag not in _VOID:
            cur = node
    return root


def _clean(s):
    return html.unescape(re.sub(r"\s+", " ", s or "")).strip()


def _split_head(head):
    head = re.sub(r"^\d+\.\s*", "", _clean(head))
    m = re.match(r"(.*?)\s*【(.*?)】", head)
    if m:
        return {
            "surface": m.group(1).replace(" ", ""),
            "reading": m.group(2).replace(" ", ""),
        }
    return {"surface": head.replace(" ", ""), "reading": ""}


# --------------------------------------------------------------------------- #
# Conjugation labels -> plain English hints
# --------------------------------------------------------------------------- #
# (ichi.moe conj-type prefix, short name, positive hint, negative hint)
_CONJ = [
    ("Causative-Passive", "causative-passive", "be made to ~", "not be made to ~"),
    ("Causative", "causative", "make / let ~", "not make / let ~"),
    ("Passive", "passive", "be ~ed / comes to be ~ed", "not be ~ed"),
    ("Potential", "potential", "can ~", "can't ~"),
    ("Volitional", "volitional", "let's ~ / will ~", "won't ~"),
    ("Imperative", "imperative", "~! (command)", "don't ~!"),
    ("Provisional", "~eba", "if ~", "if not ~"),
    ("Conditional", "~tara", "if / when ~", "if not ~"),
    ("Alternative", "~tari", "~ and so on", "not ~ and so on"),
    ("Conjunctive", "te-form", "~ and / ~ing", "without ~ing / not ~ and"),
    ("Continuative", "stem", "~ and… (written link)", "not ~ and…"),
    ("Past", "past", "~ed", "didn't ~"),
    ("Non-past", "", "", "doesn't ~ / not ~"),
    ("Adverbial", "adverb form", "~ly", "not ~ly"),
    ("Adjective Stem", "~sa noun", "~ness", ""),
    ("Negative Stem", "negative stem", "", ""),
]


def _conj_label(ctype, neg, formal):
    for key, name, pos_hint, neg_hint in _CONJ:
        if ctype.startswith(key):
            hint = neg_hint if neg else pos_hint
            label = name + (" + neg" if neg and name else ("negative" if neg else ""))
            if formal:
                label = (label + " + polite").strip(" +")
            if not label and not hint:
                return ""
            return "{} ({})".format(label, hint) if label and hint else (label or hint)
    return ctype + (" negative" if neg else "")


def _conj_text(entry):
    """All conjugation layers of one entry, inner → outer; alternatives joined with 'or'."""
    layers = []
    for alts in entry["conj"]:
        labels = [l for l in (_conj_label(*p[:3]) for p in alts) if l]
        if labels:
            layers.append(" or ".join(dict.fromkeys(labels)))
    return " → ".join(layers)


def _verb_class(c):
    if not c or _is_particle(c):
        return ""
    tags = _tags(c)
    parts = c.get("parts") or []
    if not any(t.startswith("v") for t in tags) and parts:
        tags = _tags(parts[0])
    if any(t.startswith("v1") for t in tags):
        return "Ichidan"
    if any(t.startswith("v5") for t in tags):
        return "Godan"
    if "vk" in tags:
        return "Kuru verb"
    if (
        "vs-i" in tags
        or "vs-s" in tags
        or (
            "vs" in tags
            and (
                c.get("conj")
                or any(
                    _base(p) in ("する", "為る")
                    or p.get("conj")
                    or (_tags(p) & {"vs-i", "vs-s"})
                    for p in parts
                )
            )
        )
    ):
        return "Suru verb"
    return ""


def _conj_lemma_reading(c, wcls):
    parts = c.get("parts") or []
    if wcls == "Suru verb" and parts:
        p0 = parts[0]
        stem = _base(p0) or p0.get("surface", "")
        stem_rd = (
            _split_head(p0["base"]).get("reading", "")
            if p0.get("base")
            else p0.get("reading", "")
        )
        lemma = stem if stem.endswith("する") else (stem + "する")
        reading = (
            (stem_rd if stem_rd.endswith("する") else (stem_rd + "する"))
            if stem_rd
            else ""
        )
        return lemma, reading

    if not c.get("base") and parts:
        p0 = parts[0]
        lemma = _base(p0) or p0.get("surface", "")
        reading = (
            _split_head(p0["base"]).get("reading", "")
            if p0.get("base")
            else p0.get("reading", "")
        )
        return lemma, reading

    lemma = _base(c) or c.get("surface", "")
    reading = (
        _split_head(c["base"]).get("reading", "")
        if c.get("base")
        else c.get("reading", "")
    )
    if wcls == "Suru verb" and lemma and not lemma.endswith("する"):
        lemma += "する"
        if reading and not reading.endswith("する"):
            reading += "する"
    return lemma, reading


def _conj_button_html(c):
    if not c:
        return ""
    wcls = _verb_class(c)
    if not wcls:
        tags = _tags(c)
        if "adj-i" in tags or "adj-ix" in tags:
            wcls = "i-adj"
    if not jp_conjugator.is_conjugatable(wcls):
        return ""

    lemma, reading = _conj_lemma_reading(c, wcls)
    if not lemma:
        return ""
    senses = c.get("senses") or (
        c["parts"][0].get("senses", []) if c.get("parts") else []
    )
    gloss_parts = [s["gloss"] for s in senses[:2] if s.get("gloss")]
    gloss = "; ".join(gloss_parts)
    if len(gloss) > 110:
        gloss = gloss[:107].rsplit(";", 1)[0].rstrip() + "…"

    return (
        ' <button type="button" '
        'data-lemma="{lemma}" data-reading="{rd}" data-wcls="{wc}" data-gloss="{gl}" '
        'onclick="event.stopPropagation();'
        "var f=(window.LUNAJSObject&&window.LUNAJSObject.luna_open_conjugations)||window.luna_open_conjugations;"
        'if(f)f(this.dataset.lemma,this.dataset.reading,this.dataset.wcls,this.dataset.gloss);" '
        "onmouseenter=\"this.style.opacity='1'\" onmouseleave=\"this.style.opacity='.8'\" "
        'title="Show conjugations ({wc})" '
        'style="font-size:.78em;padding:1px 6px;border-radius:4px;'
        "border:1px solid currentColor;background:transparent;color:inherit;"
        'opacity:.8;cursor:pointer;vertical-align:middle;">Conjugations</button>'
    ).format(
        lemma=html.escape(lemma, quote=True),
        rd=html.escape(reading or "", quote=True),
        wc=html.escape(wcls, quote=True),
        gl=html.escape(gloss, quote=True),
    )


def _verb_badge_html(vcls):
    if not vcls:
        return ""
    return (
        ' <span style="font-size:.78em;padding:1px 5px;border-radius:4px;'
        'border:1px solid currentColor;opacity:.75;vertical-align:middle;">{}</span>'
    ).format(html.escape(vcls))


# --------------------------------------------------------------------------- #
# Word classification helpers
# --------------------------------------------------------------------------- #
_NOUN_TAGS = {
    "n",
    "pn",
    "n-adv",
    "n-t",
    "n-suf",
    "n-pref",
    "adj-no",
    "adj-na",
    "pref",
    "suf",
}
_PRED_TAGS = {"adj-i", "adj-ix", "aux-v", "aux-adj", "cop", "cop-da"}
_ADV_TAGS = {"adv", "adv-to", "on-mim", "int"}
_FINAL = {"ね", "よ", "か", "かな", "な", "ぞ", "ぜ", "わ", "さ", "よね", "の"}
_CASE = {"が", "を", "に", "で", "へ", "と", "から", "まで", "より", "は", "も"}
_THROUGH_VERBS = {
    "出る",
    "通る",
    "渡る",
    "歩く",
    "走る",
    "飛ぶ",
    "離れる",
    "曲がる",
    "越える",
    "過ぎる",
    "去る",
    "降りる",
}
_QUOTE_VERBS = (
    "言",
    "いう",
    "云",
    "思",
    "考え",
    "聞",
    "答え",
    "叫",
    "呟",
    "つぶや",
    "書",
    "感じ",
    "呼",
    "名乗",
)
_MOVE_VERBS = ("行", "い", "来", "く", "帰", "かえ", "戻", "もど")

_PARTICLES = {
    "から",
    "まで",
    "に",
    "で",
    "を",
    "が",
    "は",
    "も",
    "の",
    "と",
    "へ",
    "より",
    "しか",
    "だけ",
    "ばかり",
    "さえ",
    "こそ",
    "ので",
    "のに",
    "けど",
    "けれど",
    "けれども",
    "ながら",
    "ね",
    "よ",
    "か",
    "かな",
    "な",
    "ぞ",
    "ぜ",
    "わ",
    "さ",
    "って",
    "や",
    "とか",
    "など",
    "ほど",
    "くらい",
    "ぐらい",
    "ずつ",
    "でも",
    "なら",
    "よね",
    "かしら",
    "だ",
    "です",
    "だった",
    "でした",
    "である",
    "んだ",
    "のだ",
    "んです",
    "のです",
    "ん",
    "には",
    "では",
    "とは",
    "からは",
    "し",
    "じゃない",
    "ではない",
    "だろう",
    "でしょう",
    "だから",
    "なんて",
    "ですか",
    "だって",
    "ように",
    "ような",
    "みたい",
    "もん",
}


def _tags(c):
    t = set()
    for s in c["senses"][:2]:
        t.update(x.strip() for x in s["pos"].strip("[]").split(",") if x.strip())
    return t


def _conj_types(c):
    out = [p[0] for alts in c["conj"] for p in alts]
    for part in c.get("parts", []):
        out += _conj_types(part)
    return out


def _kind(c):
    """noun | pred | te | prt | adv | num | exp | None"""
    if c is None:
        return None
    types = _conj_types(c)
    if types:
        if all(t.startswith("Adjective Stem") for t in types):
            return "noun"
        if all(t.startswith("Adverbial") for t in types):
            return "adv"
        if any(t.startswith("Conjunctive") for t in types) and c["surface"].endswith(
            ("て", "で")
        ):
            return "te"
        return "pred"
    if c.get("parts"):
        return "pred"
    tags = _tags(c)
    if "prt" in tags:
        return "prt"
    if tags & {"num", "ctr"}:
        return "num"
    if tags & _NOUN_TAGS:
        return "noun"
    if any(x.startswith("v") for x in tags) or tags & _PRED_TAGS:
        return "pred"
    if tags & _ADV_TAGS:
        return "adv"
    if "exp" in tags:
        return "exp"
    if c["surface"] in _PARTICLES:
        return "prt"
    return "noun"


def _is_neg(c):
    if any(p[1] for alts in c["conj"] for p in alts):
        return True
    if any(_is_neg(p) for p in c.get("parts", [])):
        return True
    return c["surface"].endswith(
        ("ない", "なかった", "ません", "ず", "ぬ", "ねえ", "ねぇ")
    )


def _has_conj(c, prefix):
    return any(t.startswith(prefix) for t in _conj_types(c)) if c else False


def _base(c):
    if not c:
        return ""
    return _split_head(c["base"])["surface"] if c.get("base") else c["surface"]


def _is_particle(c):
    return c is not None and (c["surface"] in _PARTICLES or _kind(c) == "prt")


# --------------------------------------------------------------------------- #
# Bridging cards (live particle roles, slots, translation diffs)
# --------------------------------------------------------------------------- #
# Internal roles pick a slot rule and a note template; roles never render as tags.
# Templates are the only fixed strings; {left}, {right}, {filled}, and {recv} hold live English.
# --------------------------------------------------------------------------- #
# Localized phrase units, native patterns, ending wrappers, and swap checks
# --------------------------------------------------------------------------- #
# Fused grammar patterns matched across consecutive non-gap rows (surface tuple, requires_after_te, meaning).
# Pattern units never carry [i-adj]/[Godan] or [Conjugations] badges.
_NATIVE_PATTERNS = (
    (("方", "が", "良い"), False, '"had better..." / "had better not..."'),
    (("方", "が", "いい"), False, '"had better..." / "had better not..."'),
    (("方が", "良い"), False, '"had better..." / "had better not..."'),
    (("方が", "いい"), False, '"had better..." / "had better not..."'),
    (
        ("こと", "に", "なってる"),
        False,
        '"ended up becoming..." / "turned into a state of..."',
    ),
    (
        ("こと", "に", "なっている"),
        False,
        '"ended up becoming..." / "turned into a state of..."',
    ),
    (
        ("ことに", "なってる"),
        False,
        '"ended up becoming..." / "turned into a state of..."',
    ),
    (
        ("ことに", "なっている"),
        False,
        '"ended up becoming..." / "turned into a state of..."',
    ),
    (
        ("ことになってる",),
        False,
        '"ended up becoming..." / "turned into a state of..."',
    ),
    (
        ("ことになっている",),
        False,
        '"ended up becoming..." / "turned into a state of..."',
    ),
    (("こと", "に", "なる"), False, '"turns out to be..." / "decided that..."'),
    (("こと", "に", "なった"), False, '"ended up..." / "it was decided that..."'),
    (("かも", "しれない"), False, '"might be..." / "may..."'),
    (("かも", "しれません"), False, '"might be..." / "may..."'),
    (("かもしれない",), False, '"might be..." / "may..."'),
    (("かもしれません",), False, '"might be..." / "may..."'),
    (("なければ", "ならない"), False, '"must..." / "have to..."'),
    (("なければならない",), False, '"must..." / "have to..."'),
    (("なきゃ",), False, '"must..." / "have to..."'),
    (("なくちゃ",), False, '"must..." / "have to..."'),
    (("こと", "が", "できる"), False, '"can / able to..."'),
    (("ことが", "できる"), False, '"can / able to..."'),
    (("ことができる",), False, '"can / able to..."'),
    (("こと", "が", "ある"), False, '"sometimes / have experienced..."'),
    (("ことが", "ある"), False, '"sometimes / have experienced..."'),
    (("ことがある",), False, '"sometimes / have experienced..."'),
    (("てみる",), False, '"try …ing"'),
    (("みる",), True, '"try …ing"'),
    (("てしまう",), False, '"end up …ing / completely …"'),
    (("しまう",), True, '"end up …ing / completely …"'),
    (("ちゃう",), True, '"end up …ing / completely …"'),
    (("じゃう",), True, '"end up …ing / completely …"'),
)
# Stacked or single sentence endings rendered with "…" wrappers and zero gtx calls.
_ENDING_WRAPPERS = {
    "んじゃないかしら": ('"isn\'t it that …, I wonder?"', "soft suggestion"),
    "んじゃないかな": ('"isn\'t it that …, I wonder?"', "soft suggestion"),
    "んじゃないか": ('"isn\'t it that …?"', ""),
    "んじゃない": ('"isn\'t it that …?"', ""),
    "んですわ": ('"it\'s that …"', "polite, soft emphasis"),
    "んですか": ('"is it that …?"', "polite"),
    "んです": ('"it\'s that …"', "polite, explains"),
    "のです": ('"it\'s that …"', "polite, explains"),
    "んだね": ('"so it\'s that …, right?"', "checks agreement"),
    "んだよ": ('"it\'s that …, you know"', "assertive"),
    "んだ": ('"it\'s that …"', "explains"),
    "のだ": ('"it\'s that …"', "explains"),
    "ですね": ('"is …, right?"', ""),
    "だね": ('"is …, right?"', ""),
    "ですよ": ('"is …, you know"', "polite"),
    "だよ": ('"is …, you know"', ""),
    "ですか": ('"is …?"', "polite"),
    "じゃないか": ('"isn\'t it …?"', ""),
    "じゃない": ('"isn\'t it …?"', ""),
    "ではない": ('"is not …"', ""),
    "だろう": ('"… probably"', ""),
    "でしょう": ('"… probably / right?"', "polite"),
    "よね": ('"…, right?"', "checks agreement"),
    "ね": ('"…, don\'t you?"', "checks agreement"),
    "よ": ('"…, you know"', "assertive"),
    "ぞ": ('"…!"', "strong assertion"),
    "ぜ": ('"…, you know"', "casual assertion"),
    "な": ('"…, huh"', "thinking aloud"),
    "わ": ('"…"', "soft emphasis"),
    "か": ('"…?"', ""),
    "かな": ('"I wonder if …"', ""),
    "かしら": ('"I wonder if …"', "soft"),
    "の": ('"it\'s that …"', "soft explanation"),
    "ん": ('"it\'s that …"', "explains"),
    "です": ('"is …"', "polite"),
    "だ": ('"is …"', ""),
    "だった": ('"was …"', ""),
    "でした": ('"was …"', "polite"),
    "って": ('"they say …"', ""),
    "だって": ('"they say …"', ""),
}
_CLAUSE_HANDOFF_WRAPPERS = {
    "けど": '"…, but …"',
    "けれど": '"…, but …"',
    "けれども": '"…, but …"',
    "のに": '"even though …, …"',
    "から": '"because …, …"',
    "ので": '"because …, …"',
    "ように": '"so that …, …"',
    "し": '"…, and besides …"',
    "なら": '"if …, …"',
    "だから": '"so / therefore, …"',
    "では": '"well then, …"',
}
_ENDING_ROLES = {
    "copula",
    "neg_copula",
    "conjecture",
    "ending_agree",
    "ending_assert",
    "ending_question",
    "ending_explain",
    "ending_emph",
    "hearsay",
    "surprise",
    "prohibit",
}
_SLOT_ROLES = {
    "topic",
    "contrast",
    "topic_target",
    "object",
    "path",
    "target",
    "outcome",
    "purpose",
    "agent",
    "causee",
    "place",
    "doer",
    "with_and",
    "or_choice",
    "embedded_q",
    "quote",
    "cond",
    "conditional",
    "source",
    "after_te",
    "compare",
    "until",
    "also",
    "not_even",
    "only",
    "simile_adv",
}
_HANDOFF_ROLES = {"but", "because", "list_reason", "so_therefore"}
_SWAP_PARTICLES = ("を", "に", "で", "が", "は")
_SWAP_ELIGIBLE_ROLES = {
    "object",
    "path",
    "target",
    "outcome",
    "place",
    "doer",
    "topic",
    "contrast",
}


class _Row:
    """One atomic token span: an ichi.moe card or an uncovered gap, in clause reading order."""

    __slots__ = ("start", "end", "surface", "card", "card_idx", "role")

    def __init__(self, start, end, surface, card=None, card_idx=None):
        self.start = start
        self.end = end
        self.surface = surface
        self.card = card
        self.card_idx = card_idx
        self.role = "gap"


class _Unit:
    """One flat localized row in the popup table, in exact Japanese reading order."""

    __slots__ = ("rows", "kind", "slot", "target", "src", "en", "cue", "badge_card")

    def __init__(self, rows, kind="phrase"):
        self.rows = rows
        self.kind = (
            kind  # "phrase" | "verb" | "adj" | "pattern" | "handoff" | "ending" | "gap"
        )
        self.slot = None
        self.target = None
        self.src = ""
        self.en = ""
        self.cue = ""
        self.badge_card = None  # standalone verb or standalone i-adj card only; None for patterns/na-adj/endings


_POS2_CATEGORIES = {
    "格助詞",
    "係助詞",
    "副助詞",
    "接続助詞",
    "終助詞",
    "準体助詞",
    "並立助詞",
    "助動詞",
    "形状詞",
    "連体詞",
}
_COPULAS = {"だ", "です", "だった", "でした", "である"}
_EXPLAIN_ENDINGS = {"んだ", "のだ", "んです", "のです"}
_PUNCT_BREAK = "、。！？!?"
_NORM_STRIP = ".,!?;:\"'()[]{}…—–-"


def _mecab_spans(clause, tokens):
    spans = []
    cursor = 0
    for tok in tokens or ():
        word = getattr(tok, "word", "") or ""
        if not word:
            continue
        idx = clause.find(word, cursor)
        if idx < 0:
            continue
        raw_info = getattr(tok, "info", None)
        info = list(raw_info) if isinstance(raw_info, (list, tuple, set)) else []
        spans.append((idx, idx + len(word), getattr(tok, "wordclass", "") or "", info))
        cursor = idx + len(word)
    return spans


def _row_pos(row, spans):
    pos1 = set()
    pos2 = set()
    for a, b, wc, info in spans:
        if a < row.end and b > row.start:
            if wc:
                pos1.add(wc)
                if wc in _POS2_CATEGORIES:
                    pos2.add(wc)
            for item in info:
                if item in _POS2_CATEGORIES:
                    pos2.add(item)
    return pos1, pos2


def _is_dict_form_pred(card):
    if _kind(card) != "pred" or _is_neg(card):
        return False
    conj = card.get("conj") or []
    if not conj:
        return True
    return all(
        p[0].startswith("Non-past") and not p[1] and not p[2]
        for alts in conj
        for p in alts
    )


def _role(rows, i, spans):
    row = rows[i]
    card = row.card
    if card is None:
        return "gap"

    surface = row.surface
    prev_row = next(
        (rows[j] for j in range(i - 1, -1, -1) if rows[j].card is not None), None
    )
    next_i = next(
        (j for j in range(i + 1, len(rows)) if rows[j].card is not None), None
    )
    next_row = rows[next_i] if next_i is not None else None
    next_head = next(
        (
            r
            for r in rows[i + 1 :]
            if r.card is not None
            and _kind(r.card) in ("pred", "te")
            and r.surface not in _COPULAS
            and r.surface not in _EXPLAIN_ENDINGS
        ),
        None,
    )
    next_head_card = next_head.card if next_head is not None else None
    next_head_base = _base(next_head_card) if next_head_card is not None else ""
    has_later_neg = any(r.card is not None and _is_neg(r.card) for r in rows[i + 1 :])
    pos1, pos2 = _row_pos(row, spans)
    prev_kind = _kind(prev_row.card) if prev_row is not None else None
    next_kind = _kind(next_row.card) if next_row is not None else None

    if surface == "お" and ("接頭辞" in pos1 or next_kind == "noun"):
        return "polite_prefix"
    if surface == "もう":
        return "anymore" if has_later_neg else "already"
    if surface == "まだ":
        return "not_yet" if has_later_neg else "still"
    if surface == "という":
        return "noun_link" if next_kind == "noun" else "quote"
    if surface in ("こと", "もの", "もん") and prev_kind in ("pred", "te"):
        if next_row is None or next_row.surface in ("だ", "です", "だった", "でしょう"):
            return "ending_explain"
        return "nominalizer"
    if surface == "ような" or (
        surface == "みたい" and next_row is not None and next_row.surface == "な"
    ):
        return "simile_link"
    if surface == "ように" or (surface == "みたい" and next_kind in ("pred", "te")):
        return "simile_adv"
    if surface == "みたい":
        return "conjecture"
    if surface in ("じゃない", "ではない"):
        return "neg_copula"
    if surface in ("だろう", "でしょう"):
        return "conjecture"
    if surface == "だから":
        return "so_therefore"
    if surface == "ですか":
        return "ending_question"
    if surface in _EXPLAIN_ENDINGS:
        return "ending_explain"
    if _kind(card) in ("pred", "te") and surface not in _COPULAS:
        return "head"
    if "連体詞" in pos2 or surface in (
        "この",
        "その",
        "あの",
        "こんな",
        "そんな",
        "あんな",
    ):
        return "noun_link"
    if not _is_particle(card) and not (pos1 & {"助詞", "助動詞"}):
        return "content"

    if (
        surface in ("の", "ん")
        and next_row is not None
        and next_row.surface
        in (
            "だ",
            "です",
            "だった",
            "でしょう",
        )
    ):
        return "ending_explain"
    if surface == "ん" and _is_neg(card):
        return "head"
    if surface in ("の", "ん") and (
        "準体助詞" in pos2
        or (next_row is not None and next_row.surface in ("が", "を", "は", "も"))
    ):
        return "nominalizer"
    if surface in ("の", "ん") and ("終助詞" in pos2 or next_row is None):
        trail_end = next_i if next_i is not None else len(rows)
        if any(
            ("?" in r.surface or "？" in r.surface)
            for r in rows[i + 1 : trail_end]
            if r.card is None
        ):
            return "ending_question"
        return "ending_explain"
    if (
        surface == "の"
        and next_kind in ("pred", "te")
        and next_i is not None
        and any(
            r.card is not None and _kind(r.card) in ("noun", "num")
            for r in rows[next_i + 1 :]
        )
    ):
        return "doer_link"
    if surface in ("の", "ん"):
        return "noun_link"

    if surface == "には":
        return "topic_target"
    if surface == "では" and prev_row is None:
        return "so_therefore"
    if surface in ("とは", "なんて") and next_row is None:
        return "surprise"
    if surface in ("は", "では", "とは", "からは", "なんて"):
        if any(r.role == "topic" for r in rows[:i]):
            return "contrast"
        return "topic"
    if surface == "だって":
        if prev_row is None:
            return "because"
        if next_row is None:
            return "hearsay"
        return "also"
    if surface == "って":
        if next_row is None:
            return "hearsay"
        if next_head_base.startswith(_QUOTE_VERBS):
            return "quote"
        if next_kind in ("pred", "te"):
            return "topic"
        return "quote"
    if surface == "も":
        return "not_even" if has_later_neg else "also"
    if surface in ("だけ", "しか", "ばかり"):
        return "only"

    if surface == "を":
        if _has_conj(next_head_card, "Causative"):
            return "causee"
        if next_head_base in _THROUGH_VERBS:
            return "path"
        return "object"
    if surface in ("に", "へ"):
        prev_pos2 = _row_pos(prev_row, spans)[1] if prev_row is not None else set()
        if "助動詞" in pos2 or "形状詞" in prev_pos2:
            return "adverb"
        if _has_conj(next_head_card, "Passive"):
            return "agent"
        if _has_conj(next_head_card, "Causative"):
            return "causee"
        if prev_kind in ("pred", "te") and next_head_base.startswith(_MOVE_VERBS):
            return "purpose"
        if next_head_base in ("なる", "成る", "する", "為る"):
            return "outcome"
        return "target"
    if surface == "で":
        if "助動詞" in pos2:
            return "copula"
        if prev_row is None:
            return "so_therefore"
        return "place"
    if surface == "が":
        if (
            "接続助詞" in pos2
            or prev_kind in ("pred", "te")
            or (
                prev_row is not None
                and prev_row.role in ("copula", "neg_copula", "conjecture")
            )
        ):
            return "but"
        return "doer"
    if surface == "と":
        if next_head_base.startswith(_QUOTE_VERBS):
            return "quote"
        if prev_kind == "adv":
            return "adverb"
        if prev_kind in ("pred", "te"):
            return "cond"
        return "with_and"
    if surface in ("や", "とか"):
        return "with_and"
    if surface == "から":
        if prev_kind == "te":
            return "after_te"
        if prev_kind == "pred" or (
            prev_row is not None
            and prev_row.role in ("copula", "neg_copula", "conjecture")
        ):
            return "because"
        return "source"
    if surface == "より":
        return "compare"
    if surface == "まで":
        return "until"

    if surface == "し" and (
        prev_kind in ("pred", "te")
        or (
            prev_row is not None
            and prev_row.role in ("copula", "neg_copula", "conjecture")
        )
    ):
        return "list_reason"
    if surface == "なら":
        return "conditional"
    if surface in ("けど", "けれど", "けれども", "のに"):
        return "but"
    if surface == "ので":
        return "because"
    if surface == "でも":
        return "but" if prev_row is None else "also"
    if surface in _COPULAS:
        return "copula"
    if surface == "な" and (next_kind in ("noun", "num") or "助動詞" in pos2):
        return "noun_link"
    if surface == "か" and next_row is not None:
        return "embedded_q" if prev_kind in ("pred", "te") else "or_choice"

    if surface in ("ね", "よね"):
        return "ending_agree"
    if surface in ("よ", "ぞ", "ぜ"):
        return "ending_assert"
    if surface in ("か", "かな", "かしら"):
        return "ending_question"
    if surface == "な" and prev_row is not None and _is_dict_form_pred(prev_row.card):
        return "prohibit"
    if surface in ("な", "わ", "さ"):
        return "ending_emph"

    return "content"


def _split_rows(clause, cards):
    rows = []
    cursor = 0
    for idx, card in enumerate(cards):
        surface = card.get("surface") or ""
        if not surface:
            continue
        found = clause.find(surface, cursor)
        if found < 0:
            continue
        if cursor < found:
            rows.append(_Row(cursor, found, clause[cursor:found]))
        rows.append(_Row(found, found + len(surface), surface, card=card, card_idx=idx))
        cursor = found + len(surface)
    if cursor < len(clause):
        rows.append(_Row(cursor, len(clause), clause[cursor:]))
    return rows


def _is_badgeable_card(card):
    # return True only for standalone verbs (Godan/Ichidan/Suru/Kuru) and real standalone i-adjectives
    # reject None, na-adjectives (好き), slang without a conjugator lemma (やべー), and pattern/copula cards
    # check _verb_class(card) is non-empty AND _conj_lemma_reading(card, vcls) succeeds
    pass


def _match_native_pattern(rows, start_i):
    # inspect consecutive non-gap rows starting at start_i against _NATIVE_PATTERNS (longest match first)
    # skip patterns whose requires_after_te flag is True unless the nearest preceding non-gap row has _kind == "te"
    # return (consumed_row_indices, pattern_meaning) on match, else None
    pass


def _units(clause, rows):
    # group reading-order rows into flat localized _Unit rows; joined rows across units equal clause once
    units = []
    # walk row index i from 0 to len(rows)
    for _ in range(0):
        # skip leading gap rows into the next unit (or attach trailing gaps to the previous unit)
        # 1. check _match_native_pattern(rows, i) -> emit _Unit(kind="pattern", en=meaning, badge_card=None)
        # 2. check trailing ending stack: if every remaining non-gap row from i to end (or before 、。！？!?)
        #    has role in _ENDING_ROLES -> consume all consecutive ending rows into one _Unit(kind="ending")
        # 3. check clause handoff: if rows[i].role in _HANDOFF_ROLES or surface in _CLAUSE_HANDOFF_WRAPPERS
        #    (and role != "source" for から) -> emit standalone _Unit(kind="handoff", en=wrapper, badge_card=None)
        #    pulling an immediately following comma gap row (、) into the same unit
        # 4. check nominalized verb: if rows[i].role == "head" and next non-gap row is nominalizer の
        #    -> merge verb + の + optional immediate case/topic particle (が/を/は/も) into one _Unit(kind="verb")
        #    with badge_card=rows[i].card (if _is_badgeable_card) and src=clause[start:end] (e.g. 読むのが -> reading)
        # 5. check quoted verb: if rows[i].role == "quote" (surface と) and next non-gap row is a head verb
        #    whose base starts with _QUOTE_VERBS -> merge と + verb into one _Unit(kind="verb", badge_card=verb.card)
        # 6. check standalone verb or standalone i-adj: if rows[i].role == "head" or _is_badgeable_card(rows[i].card)
        #    -> emit _Unit(kind="verb" or "adj", badge_card=card if badgeable, src=row.surface)
        # 7. otherwise accumulate noun/modifier/particle phrase rows into one _Unit(kind="phrase"):
        #    keep noun_link, polite_prefix, simile_link, content, already/anymore/still/not_yet, adverb, na-adj+な together
        #    close phrase after doer_link (私 の) so the following relative verb starts its own unit
        #    close phrase after a slot-role particle stack (あなた は, 多く の 時間 を, 彼 には, こと だけ を, 昨日 より)
        #      recording unit.slot = closing role
        #    close phrase immediately before a native pattern, verb/adj, ending stack, handoff, or punctuation gap
        #    set unit.src = clause[first.start : last_non_gap.end] stripped of trailing spaces/commas
        pass
    # merge any gap-only units into adjacent units so no standalone punctuation row floats by itself
    return units


def _attach_units(units, rows):
    # find indices of receiving units (kind in ("verb", "adj", "pattern")) in reading order
    for ui, unit in enumerate(units):
        # skip when unit.slot is None
        # topic / contrast / topic_target -> target is the last later receiving unit in the clause
        # every other slot role -> target is the first later receiving unit in the clause
        # if no later receiving unit exists -> leave unit.target = None (surfaces in broken-input waiting footer)
        pass


def _compose_ending(unit, rows):
    # build (en_wrapper, cue) for an "ending" unit with zero gtx calls and zero abstract labels ("mood"/"framing")
    # join non-gap row surfaces -> look up exact match in _ENDING_WRAPPERS first
    # fallback for unmapped stacks: combine the primary ending's "…" wrapper (question/explain/copula/agree/assert)
    #   with at most two concise tone cues ("polite", "soft emphasis", "checks agreement", "assertive", "explains")
    # return (wrapper_text, cue_text)
    pass


def _format_unit_en(unit, rows, raw_en):
    # lightly polish a localized phrase/verb/adj unit's short gtx translation without repeating other units
    # read closing non-gap row (surface p, role)
    # if unit.kind == "phrase" and role == "topic" and raw_en does not already start with "as for "
    #   -> return "as for " + raw_en.rstrip(" ,.") + ", …"
    # if unit.kind == "phrase" and role == "doer_link" (私 の before verb) -> return raw_en + " (who …)"
    # if unit.kind == "phrase" and unit.slot is not None and unit.target is None
    #   -> set unit.cue = "no verb answers " + p (so broken input flags the dangling particle cleanly)
    # return raw_en
    pass


def _unit_slot_ri(unit, rows):
    # return the last non-gap row index of unit when unit.slot is not None, else None
    pass


def _swap_variants_units(clause, rows, units):
    # generate particle-swap clauses for unanswered slot units (max 2 waiting units)
    out = []
    for unit in units:
        # skip when unit.target is not None or unit.slot not in _SWAP_ELIGIBLE_ROLES
        # locate slot_ri = _unit_slot_ri(unit, rows) and surface p
        # splice each alt in _SWAP_PARTICLES (skipping p) into clause[row.start:row.end]
        # append (slot_ri, variants) and stop after 2 waiting units
        pass
    return out


# --------------------------------------------------------------------------- #
# ichi.moe entry parsing
# --------------------------------------------------------------------------- #
def _senses(ol):
    out = []
    if ol is None:
        return out
    for li in ol.elems("li"):
        pos = note = gloss = ""
        for sp in li.elems("span"):
            if sp.has_class("pos-desc"):
                pos = _clean(sp.text())
            elif sp.has_class("sense-info-note"):
                note = sp.attr("title")
            elif sp.has_class("gloss-desc"):
                gloss = _clean(sp.text())
        if gloss:
            out.append({"pos": pos, "note": note, "gloss": gloss})
    return out


def _parse_entry(dd):
    direct_senses = _senses(dd.first("ol", "gloss-definitions", direct=True))
    e = {
        "senses": list(direct_senses),
        "conj": [],
        "base": "",
        "suffix": "",
        "parts": [],
    }

    sx = dd.first("span", "suffix-desc", direct=True)
    if sx:
        e["suffix"] = _clean(sx.text()).strip("[]")

    conjs = dd.first("div", "conjugations", direct=True)
    if conjs:
        inner_conj = []
        for cj in conjs.elems("div", "conjugation"):
            props = []
            for pr in cj.elems("div", "conj-prop"):
                ctype = (
                    _clean(pr.first("span", "conj-type").text())
                    if pr.first("span", "conj-type")
                    else ""
                )
                props.append(
                    (
                        ctype,
                        pr.first("span", "conj-negative") is not None,
                        pr.first("span", "conj-formal") is not None,
                    )
                )
            if props:
                e["conj"].append(props)
            g = cj.first("div", "conj-gloss", direct=True)
            dl = g.first("dl", direct=True) if g else None
            if dl:
                bdt, bdd = dl.first("dt", direct=True), dl.first("dd", direct=True)
                if bdt and not e["base"]:
                    e["base"] = _clean(bdt.text())
                if bdd:
                    inner = _parse_entry(bdd)
                    if not e["senses"]:
                        e["senses"] = inner["senses"]
                    if inner["conj"] and not inner_conj:
                        inner_conj = inner["conj"]
                        e["base"] = inner["base"] or e["base"]
        e["conj"] = inner_conj + e["conj"]

        # When a primary standalone noun entry (e.g. 向こう [n]) also carries a secondary
        # Volitional homograph (向く -> 向こう), keep the noun reading and drop the Volitional noise.
        if direct_senses and e["conj"]:
            dtags = _tags({"senses": direct_senses})
            ctypes = [p[0] for alts in e["conj"] for p in alts]
            if (dtags & _NOUN_TAGS) and not (
                any(t.startswith("v") for t in dtags) or (dtags & _PRED_TAGS)
            ):
                if all(t.startswith("Volitional") for t in ctypes):
                    e["conj"] = []
                    e["base"] = ""

    comp = dd.first("dl", "compounds", direct=True)
    if comp:
        dt = None
        for el in comp.elems():
            if el.tag == "dt":
                dt = el
            elif el.tag == "dd" and dt is not None:
                part = _parse_entry(el)
                part.update(_split_head(dt.text()))
                e["parts"].append(part)
                dt = None
    return e


def _select_best_alt(pairs, preferred_reading=None):
    if not pairs:
        return None
    pref = _to_hira((preferred_reading or "").strip())
    distinct_readings = {
        _to_hira((p.get("reading") or "").strip())
        for p in pairs
        if (p.get("reading") or "").strip()
    }
    has_alt_readings = len(distinct_readings) > 1

    def _is_promotable(p):
        if p.get("parts"):
            return True
        if p.get("conj"):
            ctypes = [pr[0] for alts in p["conj"] for pr in alts]
            return bool(ctypes) and not all(t.startswith("Volitional") for t in ctypes)
        return False

    def _backfill_from_parts(entry):
        if not entry.get("parts"):
            return
        if not entry["senses"]:
            for part in entry["parts"]:
                if part.get("senses"):
                    entry["senses"] = list(part["senses"])
                    break
        if not entry["base"]:
            for part in entry["parts"]:
                if part.get("base"):
                    entry["base"] = part["base"]
                    break

    if pref and len(pairs) > 1:
        matching = [
            p for p in pairs if _to_hira((p.get("reading") or "").strip()) == pref
        ]
        if matching:
            chosen = next((p for p in matching if _is_promotable(p)), matching[0])
            c = dict(chosen)
            c["senses"] = list(c.get("senses") or [])
            _backfill_from_parts(c)
            c["alts"] = pairs
            c["has_alt_readings"] = has_alt_readings
            return c

    chosen = next((p for p in pairs if _is_promotable(p)), pairs[0])
    c = dict(chosen)
    c["senses"] = list(c.get("senses") or [])
    _backfill_from_parts(c)
    if chosen is not pairs[0] and pairs[0].get("senses"):
        existing = {s.get("gloss", "") for s in c["senses"]}
        for s in pairs[0]["senses"]:
            if s.get("gloss") and s["gloss"] not in existing:
                c["senses"].append(s)
                break
    c["alts"] = pairs
    c["has_alt_readings"] = has_alt_readings
    return c


def _reconcile_cards_with_mecab(clause, cards, mecab_tokens=None):
    if not clause or not cards:
        return cards
    if not any(
        c.get("has_alt_readings") and len(c.get("alts") or ()) > 1 for c in cards
    ):
        return cards

    if mecab_tokens is None:
        try:
            import gobject

            base = getattr(gobject, "base", None)
            mecab_inst = getattr(base, "mecab_", None) if base is not None else None
            if mecab_inst is None:
                return cards
            mecab_tokens = mecab_inst.safeparse(clause) or []
        except Exception:
            return cards
    if not mecab_tokens:
        return cards

    tok_spans = []
    pos = 0
    for tok in mecab_tokens:
        w = getattr(tok, "word", "") or ""
        if not w:
            continue
        idx = clause.find(w, pos)
        if idx >= 0:
            end = idx + len(w)
            tok_spans.append((idx, end, tok))
            pos = end

    reconciled = []
    cursor = 0
    for card in cards:
        surface = card.get("surface") or ""
        if not surface:
            reconciled.append(card)
            continue
        idx = clause.find(surface, cursor)
        if idx < 0:
            reconciled.append(card)
            continue
        card_start = idx
        card_end = idx + len(surface)
        cursor = card_end

        alts = card.get("alts") or ()
        if not (card.get("has_alt_readings") and len(alts) > 1):
            reconciled.append(card)
            continue

        matched = [
            (a, b, tok) for a, b, tok in tok_spans if a < card_end and b > card_start
        ]
        if (
            not matched
            or matched[0][0] != card_start
            or matched[-1][1] != card_end
            or sum(b - a for a, b, _ in matched) != card_end - card_start
        ):
            reconciled.append(card)
            continue

        contextual_reading = _to_hira(
            "".join(
                (getattr(tok, "kana", None) or getattr(tok, "word", "") or "")
                for _, _, tok in matched
            ).strip()
        )
        if contextual_reading and any(
            _to_hira((alt.get("reading") or "").strip()) == contextual_reading
            for alt in alts
        ):
            replaced = _select_best_alt(alts, preferred_reading=contextual_reading)
            if replaced is not None:
                if "part" in card:
                    replaced["part"] = card["part"]
                reconciled.append(replaced)
                continue
        reconciled.append(card)
    return reconciled


def _parse_cards(page):
    root = _parse_html(page)
    cards = []
    for part_idx, row in enumerate(root.find_all("div", "gloss-row")):
        if row.has_class("hidden"):
            continue
        for g in row.find_all("div", "gloss"):
            alt = g.first("dl", "alternatives")
            if not alt:
                continue
            pairs = []
            cur_dt = None
            for el in alt.elems():
                if el.tag == "dt":
                    cur_dt = el
                elif el.tag == "dd" and cur_dt is not None:
                    ent = _parse_entry(el)
                    ent.update(_split_head(cur_dt.text()))
                    pairs.append(ent)
                    cur_dt = None
            if not pairs:
                continue

            c = _select_best_alt(pairs)
            c["part"] = part_idx
            cards.append(c)
    return cards


# --------------------------------------------------------------------------- #
# The dictionary
# --------------------------------------------------------------------------- #
_LABEL = '<span style="opacity:.55;font-size:.82em;display:inline-block;min-width:4.2em;">{} </span>'
_FONT_CTL = (
    '<span style="float:right;user-select:none;font-size:11px;opacity:.55;">'
    '<a href="javascript:void(0)" onclick="lunabareAdj(-1)" '
    'style="color:inherit;text-decoration:none;padding:0 4px;" title="Smaller font">A-</a>'
    '<a href="javascript:void(0)" onclick="lunabareAdj(1)" '
    'style="color:inherit;text-decoration:none;padding:0 4px;" title="Larger font">A+</a>'
    "</span>"
    "<script>"
    "function lunabareApply(d){"
    "var el=document.querySelector('.lunabare');if(!el)return;"
    "var base=parseInt(el.getAttribute('data-base-fs'))||14;"
    "var prevBase=parseInt(localStorage.getItem('lunabare_base_fs'));"
    "if(prevBase!==base){localStorage.setItem('lunabare_base_fs',base);localStorage.removeItem('lunabare_fs');}"
    "var saved=parseInt(localStorage.getItem('lunabare_fs'))||base;"
    "if(d){saved=Math.max(10,Math.min(28,saved+d));localStorage.setItem('lunabare_fs',saved);}"
    "el.style.fontSize=saved+'px';"
    "}"
    "function lunabareAdj(d){lunabareApply(d);}"
    "lunabareApply(0);"
    "</script>"
)


_RT_STYLE = "font-size:.6em;opacity:.8;"


def _is_kanji(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0xF900 <= code <= 0xFAFF
        or code == 0x3005
    )


def _to_hira(text: str) -> str:
    return "".join(
        chr(ord(ch) - 0x60) if 0x30A1 <= ord(ch) <= 0x30F6 else ch for ch in text
    )


def _ruby_html(surface: str, reading: str, underline: bool = False) -> str:
    reading = (reading or "").strip()
    if (
        not surface
        or not reading
        or reading == surface
        or not any(_is_kanji(ch) for ch in surface)
    ):
        out = html.escape(surface or "")
        return "<u>{}</u>".format(out) if underline else out

    runs = []
    for ch in surface:
        k = _is_kanji(ch)
        if runs and runs[-1][1] == k:
            runs[-1][0] += ch
        else:
            runs.append([ch, k])

    kanji_runs = sum(1 for _, is_k in runs if is_k)
    match = None
    if kanji_runs <= 8:
        pattern = "".join(
            "(.+?)" if is_k else re.escape(_to_hira(txt)) for txt, is_k in runs
        )
        match = re.fullmatch(pattern, _to_hira(reading))

    if match:
        parts = []
        group_idx = 1
        for run_text, run_is_kanji in runs:
            if run_is_kanji:
                start, end = match.span(group_idx)
                group_idx += 1
                parts.append(
                    '<ruby>{}<rt style="{}">{}</rt></ruby>'.format(
                        html.escape(run_text),
                        _RT_STYLE,
                        html.escape(reading[start:end]),
                    )
                )
            else:
                parts.append(html.escape(run_text))
        out = "".join(parts)
    else:
        out = '<ruby>{}<rt style="{}">{}</rt></ruby>'.format(
            html.escape(surface), _RT_STYLE, html.escape(reading)
        )

    return "<u>{}</u>".format(out) if underline else out


def _strip_punct(text: str) -> str:
    # Keep letters, kanji, kana, modifier letters (ー, 々), and digits so ichi.moe surfaces align across quotes/spaces.
    return "".join(
        ch
        for ch in (text or "")
        if unicodedata.category(ch)[0] not in ("P", "Z", "S", "C")
    )


def _ruby_align_cards(word: str, cards) -> str:
    pos = 0
    matched = 0
    parts = []
    for c in cards:
        surface = c.get("surface") or ""
        if not surface:
            continue
        idx = word.find(surface, pos)
        if idx >= 0:
            if idx > pos:
                parts.append(html.escape(word[pos:idx]))
            parts.append(_ruby_html(surface, c.get("reading", "")))
            pos = idx + len(surface)
            matched += 1

    if matched == 0:
        return html.escape(word)
    if pos < len(word):
        parts.append(html.escape(word[pos:]))
    return "".join(parts)


def _wrap_open(
    font_size=FONT_SIZE,
    line_height=LINE_HEIGHT,
    show_font_buttons=SHOW_FONT_BUTTONS,
):
    ctl = _FONT_CTL if show_font_buttons else ""
    return (
        '<div class="lunabare" data-base-fs="{fs}" '
        'style="padding:6px 8px;font-size:{fs}px;line-height:{lh};">{ctl}'
    ).format(fs=font_size, lh=line_height, ctl=ctl)


class MyCishu(cishubase):
    backgroundparser = (
        "document.querySelectorAll('.lunabare').forEach((ele) => {"
        " ele.style.backgroundColor = {color}; });"
    )
    use_github_md_css = False

    def init(self):
        self.headers = {"User-Agent": "Mozilla/5.0"}
        self._clause_cache = {}
        self._tr_cache = {}
        self._tts_cache = {}
        self._last_context_text = ""
        self._cache_lock = threading.Lock()
        self._inflight = {}
        self._prefetch_gen = 0
        self._mecab_cache = {}
        self._bridge_cache = {}

    def _opt(self, key, default):
        cfg = self.rawconfig if isinstance(self.rawconfig, dict) else {}
        raw = cfg.get(key, default)
        if raw is None:
            raw = default
        if key == "bridge_writing":
            return "tategaki" if raw == "tategaki" else "yokogaki"
        if key == "font_size":
            try:
                return max(10, min(28, int(raw)))
            except (TypeError, ValueError):
                return default
        if key == "line_height":
            try:
                return max(1.0, min(2.5, float(raw)))
            except (TypeError, ValueError):
                return default
        if isinstance(default, bool):
            return bool(raw)
        return raw

    @staticmethod
    def _live_audio_plays_context():
        try:
            from myutils.config import globalconfig

            return bool(
                globalconfig.get("cishu", {})
                .get("readingaid", {})
                .get("args", {})
                .get("audio_plays_context", AUDIO_PLAYS_CONTEXT)
            )
        except Exception:
            return AUDIO_PLAYS_CONTEXT

    def _wrap_open(self):
        return _wrap_open(
            font_size=self._opt("font_size", FONT_SIZE),
            line_height=self._opt("line_height", LINE_HEIGHT),
            show_font_buttons=self._opt("show_font_buttons", SHOW_FONT_BUTTONS),
        )

    def result_cache_key(self, word, sentence=None, offset=None):
        with self._cache_lock:
            spoken = self._tts_cache.get((word, sentence, offset))
            if spoken is None:
                spoken = self._tts_cache.get((word, sentence, None))
        if spoken:
            self._last_context_text = spoken
            self._set_audio_target(word, sentence, spoken, offset=offset)
        return (
            word,
            sentence,
            offset,
            self._opt("font_size", FONT_SIZE),
            self._opt("line_height", LINE_HEIGHT),
            self._opt("show_font_buttons", SHOW_FONT_BUTTONS),
            self._opt("audio_plays_context", AUDIO_PLAYS_CONTEXT),
            self._opt("bridge_writing", BRIDGE_WRITING),
            bool(getattr(_BATCH, "on", False)),
            # include current main-bar translation snapshot (self._main_bar_hint(sentence))
            # so a late-arriving main-bar translation invalidates any cached gtx-fallback HTML
            str(self.rawconfig),
        )

    @staticmethod
    def _hook_music_btn(btn, host, get_ctx, gobject):
        """Replace IconButton's clicked_1 TTS handler while preserving clicked -> clicked_1."""
        if not btn or getattr(btn, "_lunabare_hooked", False):
            return
        sig = getattr(btn, "clicked_1", None) or getattr(btn, "clicked", None)
        if sig is None:
            return

        def _play(*_args):
            cur, sent, off = get_ctx()
            cur = (cur or "").strip()
            tts_map = getattr(gobject.base, "_lunabare_tts_map", None) or {}
            spoken = tts_map.get((cur, sent, off))
            if not spoken:
                spoken = tts_map.get((cur, sent, None))
            if not spoken and sent is None:
                # Fallback for clicks inside webview / manual lookup without sentence
                spoken = next(
                    (
                        v
                        for k, v in reversed(list(tts_map.items()))
                        if k and k[0] == cur
                    ),
                    None,
                )
            if not spoken:
                pair = getattr(host, "_lunabare_tts", None)
                if pair and cur in (pair[0], pair[1]) and pair[2] == sent:
                    spoken = pair[1]
            if MyCishu._live_audio_plays_context() and spoken:
                gobject.base.read_text(spoken)
            elif cur:
                gobject.base.read_text(cur)

        try:
            sig.disconnect()
        except Exception:
            pass
        sig.connect(_play)
        btn._lunabare_hooked = True

    @classmethod
    def _set_audio_target(cls, word, sentence, context_text, offset=None):
        """Route LunaTranslator's audio buttons (hover popup + main window) to read `context_text`."""
        target = (context_text or word or "").strip()
        if not target or not cls._live_audio_plays_context():
            return
        try:
            import gobject
        except Exception:
            return

        def _find_music_btn(container, skip=None):
            if container is None:
                return None
            lay = container.layout() if hasattr(container, "layout") else None
            widgets = []
            if lay is not None:
                for idx in range(lay.count()):
                    w = lay.itemAt(idx).widget()
                    if w is not None:
                        widgets.append(w)
            elif hasattr(container, "children"):
                widgets = list(container.children())
            clickables = [
                w
                for w in widgets
                if w is not skip
                and getattr(w, "_icon", None) != "fa.times"
                and getattr(w, "_ToolTip", None) != "关闭"
                and (hasattr(w, "clicked_1") or hasattr(w, "clicked"))
            ]
            for w in clickables:
                if (
                    "music" in str(getattr(w, "_icon", ""))
                    or getattr(w, "_ToolTip", None) == "语音合成"
                    or getattr(w, "_acc", None) == "语音合成"
                ):
                    return w
            return clickables[0] if clickables else None

        def _record(host):
            tts_map = getattr(gobject.base, "_lunabare_tts_map", None)
            if tts_map is None:
                tts_map = {}
                gobject.base._lunabare_tts_map = tts_map
            elif len(tts_map) > 128:
                tts_map.clear()
            tts_map[(word, sentence, offset)] = target
            tts_map[(word, sentence, None)] = target
            host._lunabare_tts = (word, target, sentence)

        def _apply():
            try:
                # 1. Hover / small dictionary popup (WordViewTooltip in flowsearchword.py)
                wt = getattr(gobject.base, "WordViewTooltip", None)
                if wt is not None and hasattr(wt, "view"):
                    _record(wt)
                    if cls._live_audio_plays_context():
                        btn = _find_music_btn(
                            getattr(wt, "wbutton", None),
                            skip=getattr(wt, "closebutton", None),
                        )
                        cls._hook_music_btn(
                            btn,
                            wt,
                            lambda wt=wt: (
                                getattr(wt.view, "currWord", ""),
                                getattr(wt.view, "save_sentence", None),
                                getattr(wt.view, "currOffset", None),
                            ),
                            gobject,
                        )

                # 2. Main dictionary window(s) (searchwordW in showword.py)
                base_sw = getattr(gobject.base, "searchwordW", None)
                if base_sw is not None:
                    windows = [base_sw] + list(getattr(base_sw, "cachenewwindow", []))
                    for sw in windows:
                        _record(sw)
                        if cls._live_audio_plays_context() and hasattr(
                            sw, "soundbutton"
                        ):
                            cls._hook_music_btn(
                                sw.soundbutton,
                                sw,
                                lambda sw=sw: (
                                    sw.searchtext.text()
                                    if hasattr(sw, "searchtext")
                                    else "",
                                    getattr(
                                        getattr(sw, "wordviewer", None),
                                        "save_sentence",
                                        None,
                                    ),
                                    getattr(
                                        getattr(sw, "wordviewer", None),
                                        "currOffset",
                                        None,
                                    ),
                                ),
                                gobject,
                            )
            except Exception:
                pass

        try:
            gobject.base.safeinvokefunction.emit(_apply)
        except Exception:
            _apply()

    # ---------------- network ----------------
    def _gtx(self, text):
        url = (
            "https://translate.googleapis.com/translate_a/single"
            "?client=gtx&sl=ja&tl=en&dt=t&q=" + quote(text)
        )
        try:
            data = self.proxysession.get(url, headers=self.headers, timeout=4).json()
            return "".join(seg[0] for seg in data[0] if seg[0]).strip()
        except Exception:
            return ""

    def _translate(self, texts):
        """Translate several short strings in parallel, with cache."""
        res, threads = {}, []
        for t in dict.fromkeys(x for x in texts if x):
            with self._cache_lock:
                if t in self._tr_cache:
                    res[t] = self._tr_cache[t]
                    continue

            def run(t=t):
                res[t] = self._gtx(t)

            th = threading.Thread(target=run, daemon=True)
            th.start()
            threads.append(th)
        for th in threads:
            th.join(5)
        with self._cache_lock:
            for t, v in list(res.items()):
                if v:
                    if len(self._tr_cache) > 256:
                        self._tr_cache.clear()
                    self._tr_cache[t] = v
        return res

    @contextlib.contextmanager
    def batch_render(self):
        prev = getattr(_BATCH, "on", False)
        _BATCH.on = True
        try:
            yield
        finally:
            _BATCH.on = prev

    def _mecab_tokens(self, clause):
        with self._cache_lock:
            if clause in self._mecab_cache:
                return self._mecab_cache[clause]
        tokens = []
        try:
            import gobject

            base = getattr(gobject, "base", None)
            mecab_inst = getattr(base, "mecab_", None) if base is not None else None
            if mecab_inst is not None:
                tokens = mecab_inst.safeparse(clause) or []
        except Exception:
            tokens = []
        with self._cache_lock:
            if len(self._mecab_cache) > 32:
                self._mecab_cache.clear()
            self._mecab_cache[clause] = tokens
        return tokens

    def _translate_batch(self, texts):
        """Translate many short strings in as few gtx requests as possible, with cache."""
        uniq = list(dict.fromkeys(x for x in texts if x))
        res = {}
        misses = []
        with self._cache_lock:
            for t in uniq:
                if t in self._tr_cache:
                    res[t] = self._tr_cache[t]
                else:
                    misses.append(t)

        if not misses:
            return res

        # Pack misses into newline-joined batches under the gtx GET URL length limit.
        groups = []
        cur_group = []
        cur_len = 0
        for t in misses:
            t_len = len(quote(t))
            sep_len = 3 if cur_group else 0  # "%0A"
            if cur_group and cur_len + sep_len + t_len > 1500:
                groups.append(cur_group)
                cur_group = [t]
                cur_len = t_len
            else:
                cur_group.append(t)
                cur_len += sep_len + t_len
        if cur_group:
            groups.append(cur_group)

        raw_out = [None] * len(groups)
        threads = []
        for gi, group in enumerate(groups):

            def run(gi=gi, group=group):
                raw_out[gi] = self._gtx("\n".join(group))

            th = threading.Thread(target=run, daemon=True)
            th.start()
            threads.append(th)
        for th in threads:
            th.join(5)

        fallback = []
        for gi, group in enumerate(groups):
            raw = raw_out[gi] or ""
            lines = raw.split("\n") if raw else []
            if len(lines) == len(group):
                for t, line in zip(group, lines):
                    res[t] = line.strip()
            else:
                fallback.extend(group)

        if fallback:
            res.update(self._translate(fallback))

        with self._cache_lock:
            for t in misses:
                v = res.get(t, "")
                if v:
                    if len(self._tr_cache) > 256:
                        self._tr_cache.clear()
                    self._tr_cache[t] = v
        return res

    @staticmethod
    def _split_sentences(text):
        # split raw Japanese or English text on sentence-ending runs ([!！?？。\n]+)
        # keep each non-empty trimmed segment with trailing punctuation normalized for exact matching
        pass

    @classmethod
    def _main_bar_translation(cls, clause, sentence=None):
        """Reuse LunaTranslator main-bar translation when clause matches a full active or recent sentence."""
        # import gobject lazily; return "" when gobject.base is absent
        # inspect candidate pairs: (base.currenttext, base.currenttranslate_1) first,
        #   then the last 12 entries of reversed(base.history.record.values()) using each entry's latest trans value
        # normalize clause by stripping whitespace and trailing sentence punctuation
        for _ in range(0):
            # skip pair when raw or trans is empty
            # if normalized clause equals normalized raw -> return trans.strip()
            # split raw and trans with _split_sentences
            # if len(raw_parts) == len(trans_parts) and normalized clause matches raw_parts[k]
            #   -> return trans_parts[k]
            pass
        return ""

    def _bridge(self, clause, cards):
        """Build flat localized-unit data for one clause: rows, units, localized English, and swaps."""
        # return cached dict from self._bridge_cache keyed by clause under self._cache_lock when present
        # build rows = _split_rows(clause, cards) and classify each row with _role(rows, i, spans)
        # group into flat localized units = _units(clause, rows) and wire links via _attach_units(units, rows)
        # compute swap_specs = _swap_variants_units(clause, rows, units)

        # translate in one _translate_batch call: clause (gtx fallback) + each phrase/verb/adj unit.src + swap clauses
        # skip gtx completely for "pattern", "handoff", and "ending" units (zero redundant translation calls)

        for unit in []:
            # if unit.kind == "ending" -> unit.en, unit.cue = _compose_ending(unit, rows)
            # elif unit.kind in ("pattern", "handoff") -> keep preset unit.en
            # else -> unit.en = _format_unit_en(unit, rows, tr.get(unit.src, ""))
            pass

        # filter swap_specs to up to 2 differing translations per waiting slot
        # store {rows, units, clause_en, swaps} in self._bridge_cache (clear when len > 32) and return it
        pass

    def _cards(self, clause):
        with self._cache_lock:
            if clause in self._clause_cache:
                return self._clause_cache[clause]
            wait_ev = self._inflight.get(clause)
            if wait_ev is None:
                ev = threading.Event()
                self._inflight[clause] = ev
            else:
                ev = None

        if wait_ev is not None:
            wait_ev.wait(6)
            with self._cache_lock:
                if clause in self._clause_cache:
                    return self._clause_cache[clause]
                if clause not in self._inflight:
                    ev = threading.Event()
                    self._inflight[clause] = ev

        try:
            page = self.proxysession.get(
                "https://ichi.moe/cl/qr/?q=" + quote(clause),
                headers=self.headers,
                timeout=5,
            ).text
            cards = _parse_cards(page)
            cards = _reconcile_cards_with_mecab(clause, cards)
            with self._cache_lock:
                if len(self._clause_cache) > 32:
                    self._clause_cache.clear()
                self._clause_cache[clause] = cards
            return cards
        finally:
            if ev is not None:
                with self._cache_lock:
                    if self._inflight.get(clause) is ev:
                        self._inflight.pop(clause, None)
                ev.set()

    def prefetch(self, sentence: str):
        if not self._opt("prefetch_sentence", PREFETCH_SENTENCE):
            return
        if not sentence or not sentence.strip():
            return
        seen = set()
        clauses = []
        for _start, _end, clause in self._clause_spans(sentence):
            if not clause or len(clause) > 120 or clause in seen:
                continue
            seen.add(clause)
            clauses.append(clause)
            if len(clauses) >= 4:
                break
        if not clauses:
            return
        with self._cache_lock:
            self._prefetch_gen += 1
            my_gen = self._prefetch_gen

        def _worker():
            for clause in clauses:
                with self._cache_lock:
                    if self._prefetch_gen != my_gen:
                        return
                    if clause in self._clause_cache or clause in self._inflight:
                        continue
                try:
                    cards = self._cards(clause)
                    if cards:
                        with self._cache_lock:
                            still_cur = self._prefetch_gen == my_gen
                        if still_cur:
                            self._bridge(clause, cards)
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True).start()

    # ---------------- helpers ----------------
    @staticmethod
    def _clause_spans(sentence):
        raw_pieces = []
        start = 0
        for m in re.finditer(r"[、。！？!?…\n]", sentence):
            end = m.end()
            if sentence[start:end].strip():
                raw_pieces.append((start, end))
            start = end
        if start < len(sentence) and sentence[start:].strip():
            raw_pieces.append((start, len(sentence)))

        spans = []
        i = 0
        while i < len(raw_pieces):
            a, b = raw_pieces[i]
            # Merge short (<5 non-punct char) pieces with their successor to match sentence_breakdown._split_subclauses.
            if len(re.sub(r"[、。！？!?…\s]", "", sentence[a:b])) < 5 and i + 1 < len(
                raw_pieces
            ):
                b = raw_pieces[i + 1][1]
                i += 2
            else:
                i += 1
            while a < b and sentence[a].isspace():
                a += 1
            m_trail = re.search(r"[、。！？!?…\s]+$", sentence[a:b])
            if m_trail:
                b -= len(m_trail.group(0))
            if a < b:
                spans.append((a, b, sentence[a:b]))
        return spans

    @classmethod
    def _clause_of(cls, word, sentence, offset=None):
        if not sentence:
            return word, None
        spans = cls._clause_spans(sentence)
        if not spans:
            return word, None

        if (
            isinstance(offset, int)
            and not isinstance(offset, bool)
            and 0 <= offset < len(sentence)
        ):
            for a, b, text in spans:
                if a <= offset < b:
                    return text, offset - a
            a, _b, text = min(
                spans,
                key=lambda sp: sp[0] - offset if offset < sp[0] else offset - sp[1] + 1,
            )
            return text, max(0, min(len(text), offset - a))

        if len(word) == 1 and "\u3040" <= word <= "\u30ff":
            pat = re.compile(
                rf"(?:^|[^ぁ-んァ-ヶー]){re.escape(word)}|{re.escape(word)}(?:$|[、。！？!?…\s])"
            )
            for _a, _b, text in spans:
                if pat.search(text):
                    return text, None

        for _a, _b, text in spans:
            if word in text:
                return text, None

        # UniDic-2.1.2 prototype/orthBase fallback (e.g. 落ちる -> 落ち, 為る -> し/する, 居る -> い)
        aliases = {
            "為る": ("する", "し", "せ", "さ"),
            "居る": ("いる", "い"),
            "有る": ("ある", "あっ"),
            "無い": ("ない", "なかっ"),
            "来る": ("くる", "来", "こ", "き"),
            "事": ("こと",),
            "物": ("もの",),
        }
        probes = list(aliases.get(word, ()))
        if len(word) >= 2:
            probes.append(word[:-1])
        if len(word) >= 4:
            probes.append(word[:-2])
        for probe in probes:
            if not probe:
                continue
            for _a, _b, text in spans:
                if probe in text:
                    return text, None

        return (spans[0][2], None) if len(spans) == 1 else (word, None)

    @staticmethod
    def _card_spans_in_clause(cards, clause):
        spans = []
        pos = 0
        for c in cards:
            surface = c.get("surface") or ""
            if clause and surface:
                idx = clause.find(surface, pos)
                if idx >= 0:
                    spans.append((idx, idx + len(surface)))
                    pos = idx + len(surface)
                    continue
            spans.append((pos, pos + len(surface)))
            pos += len(surface)
        return spans

    @classmethod
    def _locate(cls, cards, word, offset=None, clause=None):
        card_spans = (
            cls._card_spans_in_clause(cards, clause) if offset is not None else None
        )

        def _pick(candidates):
            if not candidates:
                return None
            if offset is None or len(candidates) == 1:
                return candidates[0]

            def _score(cand):
                lo, hi = cand
                a = card_spans[lo][0]
                b = card_spans[hi][1]
                contains = 0 if a <= offset < b else 1
                return (contains, abs(a - offset), hi - lo, lo)

            return min(candidates, key=_score)

        exact = [(i, i) for i, c in enumerate(cards) if c["surface"] == word]
        if exact:
            return _pick(exact)

        # Short pure-kana morpheme (e.g. こ in 聞こえてこなかった, た in 作った):
        # check compound part / predicate boundaries before matching mid-word kana in nouns/adverbs.
        if len(word) <= 2 and all(
            "\u3040" <= ch <= "\u30ff" or ch == "ー" for ch in word
        ):
            part_exact = [
                (i, i)
                for i, c in enumerate(cards)
                if any(p["surface"] == word for p in c["parts"])
            ]
            if part_exact:
                return _pick(part_exact)
            affix_hits = [
                (i, i)
                for i, c in enumerate(cards)
                if any(
                    p["surface"].startswith(word) or p["surface"].endswith(word)
                    for p in c["parts"]
                )
                or (
                    _kind(c) in ("pred", "te")
                    and (c["surface"].startswith(word) or c["surface"].endswith(word))
                )
            ]
            if affix_hits:
                return _pick(affix_hits)

        joined, spans = "", []
        for c in cards:
            spans.append((len(joined), len(joined) + len(c["surface"])))
            joined += c["surface"]
        if word:
            cands = []
            start = 0
            while True:
                pos = joined.find(word, start)
                if pos < 0:
                    break
                end = pos + len(word)
                idx = [i for i, (a, b) in enumerate(spans) if a < end and b > pos]
                if idx:
                    cand = (idx[0], idx[-1])
                    if cand not in cands:
                        cands.append(cand)
                start = pos + 1
            if cands:
                return _pick(cands)

        # Match after stripping punctuation/spaces omitted by ichi.moe (e.g. quotes or spaces in Look Up Sentence).
        norm_word = _strip_punct(word)
        norm_surfaces = [_strip_punct(c["surface"]) for c in cards]
        norm_joined, norm_spans = "", []
        for ns in norm_surfaces:
            norm_spans.append((len(norm_joined), len(norm_joined) + len(ns)))
            norm_joined += ns
        if norm_word:
            ncands = []
            start = 0
            while True:
                npos = norm_joined.find(norm_word, start)
                if npos < 0:
                    break
                nend = npos + len(norm_word)
                idx = [
                    i for i, (a, b) in enumerate(norm_spans) if a < nend and b > npos
                ]
                if idx:
                    cand = (idx[0], idx[-1])
                    if cand not in ncands:
                        ncands.append(cand)
                start = npos + 1
            if ncands:
                return _pick(ncands)

        # Fallback when ichi.moe omits an unknown token in the middle of word.
        if len(norm_word) >= 2:
            best = None
            for start_i in range(len(cards)):
                pos = 0
                matched_chars = 0
                first_idx = -1
                last_idx = -1
                for i in range(start_i, len(cards)):
                    ns = norm_surfaces[i]
                    if not ns:
                        continue
                    found = norm_word.find(ns, pos)
                    if found >= 0:
                        pos = found + len(ns)
                        matched_chars += len(ns)
                        if first_idx < 0:
                            first_idx = i
                        last_idx = i
                if first_idx >= 0:
                    cand = (matched_chars, -(last_idx - first_idx), first_idx, last_idx)
                    if best is None or cand > best:
                        best = cand
            if best is not None and best[0] >= 2 and best[0] * 2 >= len(norm_word):
                return best[2], best[3]

        base_hits = [
            (i, i)
            for i, c in enumerate(cards)
            if word == _base(c)
            or word in c["surface"]
            or any(word == _base(p) for p in c["parts"])
        ]
        if base_hits:
            return _pick(base_hits)
        return None

    @staticmethod
    def _window(cards, lo, hi, particle=None):
        """Pick a short, meaningful context phrase around cards[lo..hi]."""
        n, L, R = len(cards), lo, hi
        part_id = cards[lo].get("part", 0)

        def same_part(idx):
            return 0 <= idx < n and cards[idx].get("part", 0) == part_id

        def absorb_np(
            idx,
        ):  # pull in compound nouns (顎 + 先) and "Xの" modifiers (俺の顎先)
            while True:
                if same_part(idx - 1) and _kind(cards[idx - 1]) in ("noun", "num"):
                    idx -= 1
                elif (
                    same_part(idx - 2)
                    and cards[idx - 1]["surface"] == "の"
                    and _kind(cards[idx - 2]) in ("noun", "num")
                ):
                    idx -= 2
                else:
                    break
            return idx

        if particle:
            # Step left across stacked particles (e.g. に in にしか, から in からは) before absorbing the noun
            while (
                same_part(L - 1)
                and _kind(cards[L - 1]) == "prt"
                and cards[L - 1]["surface"] not in _FINAL
            ):
                L -= 1
            if same_part(L - 1) and _kind(cards[L - 1]) not in ("prt", None):
                L = absorb_np(L - 1)

            if particle == "の":
                if same_part(R + 1):
                    R += 1
                    while (
                        same_part(R + 1)
                        and _kind(cards[R]) in ("noun", "num")
                        and _kind(cards[R + 1]) in ("noun", "num")
                    ):
                        R += 1
            elif particle == "と" and lo > 0 and _kind(cards[lo - 1]) == "adv":
                pass  # adverbial ぽたりと is complete on its own
            elif particle not in _FINAL:
                for j in range(R + 1, min(n, R + 6)):  # up to the verb it belongs to
                    if not same_part(j):
                        break
                    if _kind(cards[j]) in ("pred", "te"):
                        R = j
                        break
                else:
                    if same_part(R + 1):
                        R += 1
        else:
            k = _kind(cards[lo])
            if k in ("noun", "num"):
                L = absorb_np(L)
                while same_part(R + 1) and _kind(cards[R + 1]) in ("noun", "num"):
                    R += 1
                if same_part(R + 1) and _is_particle(cards[R + 1]):
                    R += 1
            else:
                if (
                    _kind(cards[lo]) == "prt"
                    and same_part(L - 1)
                    and _kind(cards[L - 1]) not in ("prt", None)
                ):
                    L = absorb_np(L - 1)
                if same_part(L - 1) and _kind(cards[L - 1]) in ("adv", "num"):
                    L -= 1
                elif (
                    same_part(L - 3)
                    and _kind(cards[L - 1]) == "noun"
                    and cards[L - 2]["surface"] in _CASE
                ):
                    L -= 1
                if same_part(L - 2) and cards[L - 1]["surface"] in _CASE:
                    L = absorb_np(L - 2)
                if same_part(R + 1) and (
                    _is_particle(cards[R + 1]) or _kind(cards[R + 1]) == "exp"
                ):
                    R += 1
        return L, R

    @staticmethod
    def _senses_html(senses, limit=2):
        out = []
        for s in senses[:limit]:
            g = (
                s["gloss"]
                if len(s["gloss"]) <= 90
                else s["gloss"][:87].rsplit(";", 1)[0] + "…"
            )
            note = (
                ' <i style="opacity:.7">({})</i>'.format(html.escape(s["note"]))
                if s["note"]
                else ""
            )
            out.append(html.escape(g) + note)
        return " ; ".join(out)

    @staticmethod
    def _form_html(c):
        """'走って (te-form of 走る) + いない (ongoing ~ing · not)' style chain."""
        if c["parts"]:
            bits = []
            for i, p in enumerate(c["parts"]):
                info = []
                if p["suffix"]:
                    info.append(p["suffix"])
                ct = _conj_text(p)
                if ct:
                    info.append(ct)
                if i == 0 and p["senses"] and not ct:
                    info.append(p["senses"][0]["gloss"].split(";")[0])
                if p["base"] and _base(p) != p["surface"] and ct:
                    info.append("of " + _base(p))
                bits.append(
                    "<b>{}</b>{}".format(
                        html.escape(p["surface"]),
                        ' <span style="opacity:.75">({})</span>'.format(
                            html.escape(", ".join(info))
                        )
                        if info
                        else "",
                    )
                )
            return " + ".join(bits)
        ct = _conj_text(c)
        if not ct:
            return ""
        return "<b>{}</b> → {}".format(html.escape(_base(c)), html.escape(ct))

    def _context_html(self, cards, L, R, lo, hi, tr):
        if L == lo and R == hi:
            return ""
        parts = []
        for i in range(L, R + 1):
            parts.append(
                _ruby_html(
                    cards[i]["surface"],
                    cards[i].get("reading", ""),
                    underline=(lo <= i <= hi),
                )
            )
        jp = "".join(parts)
        en = tr.get("".join(c["surface"] for c in cards[L : R + 1]), "")
        return '<div style="margin-top:4px;opacity:.9;">{}{}{}</div>'.format(
            _LABEL.format("context"), jp, " → " + html.escape(en) if en else ""
        )

    # ---------------- renderers ----------------
    def _remember_tts(self, word, sentence, context_text, offset=None):
        with self._cache_lock:
            if len(self._tts_cache) > 128:
                self._tts_cache.clear()
            self._tts_cache[(word, sentence, offset)] = context_text
            self._tts_cache[(word, sentence, None)] = context_text
        self._last_context_text = context_text
        self._set_audio_target(word, sentence, context_text, offset=offset)

    def _render_particle(
        self, word, sentence, p, prev, nxt, after, cards, lo, hi, offset=None
    ):
        L, R = self._window(cards, lo, hi, particle=p)
        context_text = (
            "".join(x["surface"] for x in cards[L : R + 1])
            if (L, R) != (lo, hi)
            else ""
        )
        tr = self._translate([context_text] if context_text else [])
        self._remember_tts(word, sentence, context_text or p, offset=offset)

        out = [self._wrap_open()]
        out.append(
            '<div><b style="font-size:1.15em">{}</b></div>'.format(html.escape(p))
        )
        senses = cards[lo].get("senses") or []
        if senses:
            out.append(
                "<div>{}{}</div>".format(
                    _LABEL.format("means"), self._senses_html(senses, limit=2)
                )
            )
        out.append(self._context_html(cards, L, R, lo, hi, tr))
        out.append("</div>")
        return "".join(out)

    def _render_word(self, word, sentence, cards, i, offset=None):
        c = cards[i]
        L, R = self._window(cards, i, i)
        context_text = (
            "".join(x["surface"] for x in cards[L : R + 1]) if (L, R) != (i, i) else ""
        )
        tr = self._translate(
            [c["surface"], context_text] if context_text else [c["surface"]]
        )
        en = tr.get(c["surface"], "")
        self._remember_tts(word, sentence, context_text or c["surface"], offset=offset)

        out = [self._wrap_open()]
        head_tok = _ruby_html(c["surface"], c.get("reading", ""))
        head = '<b style="font-size:1.15em">{}</b>'.format(head_tok)
        head += _verb_badge_html(_verb_class(c))
        head += _conj_button_html(c)
        if en:
            head += " → <b>{}</b>".format(html.escape(en))
        out.append("<div>{}</div>".format(head))

        form = self._form_html(c)
        if form:
            out.append("<div>{}{}</div>".format(_LABEL.format("form"), form))
        if c["senses"]:
            label = "base" if (c["conj"] or c["parts"]) else "means"
            out.append(
                "<div>{}{}</div>".format(
                    _LABEL.format(label), self._senses_html(c["senses"])
                )
            )
        out.append(self._context_html(cards, L, R, i, i, tr))
        out.append("</div>")
        return "".join(out)

    def _render_selection(self, word, sentence, cards, lo, hi, offset=None):
        L, R = self._window(cards, lo, hi)
        context_text = (
            "".join(x["surface"] for x in cards[L : R + 1])
            if (L, R) != (lo, hi)
            else ""
        )
        tr = self._translate([word, context_text] if context_text else [word])
        en = tr.get(word, "")
        self._remember_tts(word, sentence, context_text or word, offset=offset)

        out = [self._wrap_open()]
        head_html = _ruby_align_cards(word, cards[lo : hi + 1])
        head = '<b style="font-size:1.15em">{}</b>'.format(head_html)
        if en:
            head += " → <b>{}</b>".format(html.escape(en))
        out.append("<div>{}</div>".format(head))

        for c in cards[lo : hi + 1]:
            if _is_particle(c):
                if c.get("senses"):
                    out.append(
                        '<div style="font-size:.9em;opacity:.85;"><b>{}</b> — {}</div>'.format(
                            html.escape(c["surface"]),
                            self._senses_html(c["senses"], limit=1),
                        )
                    )
                continue
            form = self._form_html(c)
            vbadge = _verb_badge_html(_verb_class(c))
            cbtn = _conj_button_html(c)
            if form or vbadge or cbtn:
                piece = "<b>{}</b>{}{}".format(html.escape(c["surface"]), vbadge, cbtn)
                if form:
                    piece += " — " + form
                out.append('<div style="font-size:.9em;">{}</div>'.format(piece))

        out.append(self._context_html(cards, L, R, lo, hi, tr))
        out.append("</div>")
        return "".join(out)

    def _render_bridge(self, word, sentence, clause, cards, lo, hi, offset=None):
        """Render top context translation plus flat localized-unit table with quiet hover pairing."""
        # writing = self._opt("bridge_writing", BRIDGE_WRITING)
        # data = self._bridge(clause, cards)
        # detect partial ranged selection: is_partial = (lo != hi and _strip_punct(word) != _strip_punct(clause))
        # resolve clause_en = self._main_bar_translation(clause, sentence) or data["clause_en"]
        # if is_partial -> translate word alone via self._translate([word]) for the selection head (never reuse full main-bar translation)
        # call self._remember_tts(word, sentence, word if is_partial else clause, offset=offset)
        # if no translation exists at all -> fall back to _render_selection (if lo != hi) or _render_word

        # compute focus_rows = {ri | rows[ri].card_idx in lo..hi}
        # select visible_units: when is_partial keep units overlapping focus_rows, else all units in reading order

        out = [self._wrap_open()]
        # open <div class="bc-root [bc-tategaki]" data-base-writing="{writing}">
        # embed scoped <style>:
        #   .bc-tategaki .bc-jp-tok{writing-mode:vertical-rl;text-orientation:upright;line-height:1.35;display:inline-block}
        #   .bc-row.bc-link-hi{background:rgba(128,128,128,.14);border-radius:3px;}
        #   (no <details> wrapper, no orphan "▼ →" summary, no per-token cumulative diff tags)

        # header line pinned at top with inline Tategaki / Yokogaki toggle persisted in localStorage "lunabare_writing":
        #   if is_partial: render _ruby_align_cards(word, cards[lo:hi+1]) + " → <b>sel_en</b>"
        #     plus subtle full-clause context line underneath when clause_en is present
        #   else: render _LABEL.format("context") + _ruby_align_cards(clause, cards) + " → <b>clause_en</b>"

        # render single flat 2-column table (width 100%, border-collapse, margin-top 6px)
        for ui, unit in enumerate([]):
            # tag <tr class="bc-row" data-u="{ui}" data-target="{unit.target or ''}"> for quiet hover pairing
            # left cell (white-space nowrap, vertical-align top, padding 3px 12px 3px 0):
            #   <span class="bc-jp-tok">space-joined _ruby_html of unit rows (underlined when ri in focus_rows)</span>
            # right cell (width 100%, vertical-align top, word-wrap break-word):
            #   html-escaped unit.en
            #   if unit.badge_card is not None -> append _verb_badge_html(_verb_class(badge_card)) + _conj_button_html(badge_card)
            #   if unit.cue is non-empty -> append dimmed parenthetical " ({cue})" (.86em, opacity .68)
            #   (zero _form_html conjugation essays; zero raw JMdict glosses leaked onto particles/endings)
            pass

        # attach tiny hover-pairing script on .bc-row elements:
        #   mouseenter highlights the row's data-target row and every row whose data-target equals data-u with .bc-link-hi
        #   mouseleave clears .bc-link-hi

        # footer "waiting" section (rendered only when at least one visible unit has unit.slot and unit.target is None)
        #   for each waiting unit: render _LABEL.format("waiting") + "{p} never reaches a verb"
        #   and up to 2 swap lines "with <b>{alt}</b> → {var_en}"
        out.append("</div>")
        return "".join(out)

    # ---------------- entry point ----------------
    def search(self, word: str, sentence=None, offset=None) -> str:
        word = (word or "").strip()
        if not word:
            return None

        clause, clause_offset = self._clause_of(word, sentence, offset=offset)
        try:
            cards = self._cards(clause)
        except Exception:
            cards = []
        hit = (
            self._locate(cards, word, offset=clause_offset, clause=clause)
            if cards
            else None
        )

        if not hit:
            en = self._translate([word]).get(word, "")
            self._remember_tts(word, sentence, word, offset=offset)
            return "{}<b>{}</b>{}</div>".format(
                self._wrap_open(),
                html.escape(word),
                " → " + html.escape(en) if en else "",
            )

        lo, hi = hit
        n = len(cards)

        if sentence and len(cards) > 1 and not getattr(_BATCH, "on", False):
            return self._render_bridge(
                word, sentence, clause, cards, lo, hi, offset=offset
            )

        if lo != hi:  # drag-selection spanning several chunks (e.g. にしか見えない)
            return self._render_selection(word, sentence, cards, lo, hi, offset=offset)

        c = cards[lo]
        if c["surface"] == word and _is_particle(c):
            return self._render_particle(
                word,
                sentence,
                word,
                cards[lo - 1] if lo else None,
                cards[lo + 1] if lo + 1 < n else None,
                cards[lo + 1 :],
                cards,
                lo,
                hi,
                offset=offset,
            )

        # particle that ichi.moe glued into a compound (e.g. 食べてから)
        if word in _PARTICLES and c["parts"]:
            for k, part in enumerate(c["parts"]):
                if part["surface"] == word and k > 0:
                    return self._render_particle(
                        word,
                        sentence,
                        word,
                        c["parts"][k - 1],
                        c["parts"][k + 1]
                        if k + 1 < len(c["parts"])
                        else (cards[lo + 1] if lo + 1 < n else None),
                        cards[lo + 1 :],
                        cards,
                        lo,
                        hi,
                        offset=offset,
                    )

        return self._render_word(word, sentence, cards, lo, offset=offset)

    def getUrl(self, word: str) -> str:
        return "https://ichi.moe/cl/qr/?q=" + quote(word)


# Alias for built-in cishu loader; sentence_breakdown imports MyCishu directly.
Cishu = MyCishu
