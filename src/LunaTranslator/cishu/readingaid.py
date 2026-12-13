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
FONT_JP_SCALE = 1.05  # Default Japanese word / piece font scale (0.50–2.50)
FONT_RUBY_SCALE = 0.60  # Default furigana (ruby) font scale (0.30–1.50)
FONT_GLOSS_SCALE = 1.00  # Default piece gloss font scale (0.50–2.50)
FONT_TRANS_SCALE = 1.00  # Default combined & header translation font scale (0.50–2.50)
FONT_HEADER_SCALE = (
    1.00  # Default top context / selection header font scale (0.50–2.50)
)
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

    surface = c.get("surface", "")
    conj_keys = jp_conjugator.conj_keys_from_card(c)
    return (
        ' <button type="button" '
        'data-lemma="{lemma}" data-reading="{rd}" data-wcls="{wc}" data-gloss="{gl}" '
        'data-surface="{surf}" data-conj="{ck}" '
        'onclick="event.stopPropagation();'
        "var f=(window.LUNAJSObject&&window.LUNAJSObject.luna_open_conjugations)||window.luna_open_conjugations;"
        'if(f)f(this.dataset.lemma,this.dataset.reading,this.dataset.wcls,this.dataset.gloss,this.dataset.surface,this.dataset.conj);" '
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
        surf=html.escape(surface or "", quote=True),
        ck=html.escape(conj_keys or "", quote=True),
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
_RECEPTIVE_VERBS = (
    "教わ",
    "おそわ",
    "習",
    "なら",
    "もら",
    "貰",
    "借り",
    "かり",
    "受け取",
    "うけと",
)
_CASE_AFTER_NOUN = {
    "から",
    "が",
    "を",
    "に",
    "は",
    "も",
    "の",
    "で",
    "へ",
    "まで",
    "より",
    "と",
}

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
    for s in c.get("senses", [])[:2]:
        t.update(re.findall(r"[a-zA-Z0-9-]+", s.get("pos") or ""))
    return t


def _conj_types(c):
    out = [p[0] for alts in c["conj"] for p in alts]
    for part in c.get("parts", []):
        out += _conj_types(part)
    return out


_EXP_PRED_ENDINGS = (
    "ない",
    "なかった",
    "たい",
    "た",
    "て",
    "で",
    "る",
    "う",
    "く",
    "す",
    "つ",
    "ぬ",
    "ぶ",
    "む",
    "ぐ",
)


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
    if any(x.startswith("v") for x in tags) and not (tags & {"n", "pn", "adj-na"}):
        return "pred"
    if tags & _NOUN_TAGS:
        return "noun"
    if any(x.startswith("v") for x in tags) or tags & _PRED_TAGS:
        return "pred"
    if tags & _ADV_TAGS:
        return "adv"
    if "exp" in tags:
        if c["surface"].endswith(_EXP_PRED_ENDINGS):
            return "pred"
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
    (("が", "如く"), False, '"as if … / like …"'),
    (("が", "ごとく"), False, '"as if … / like …"'),
    (("が如く",), False, '"as if … / like …"'),
    (("による",), False, '"due to / by means of …"'),
    (("に", "よる"), False, '"due to / by means of …"'),
    (("もの", "なのか"), False, '"is it because …?"'),
    (("もの", "なの", "か"), False, '"is it because …?"'),
    (("ものなのか",), False, '"is it because …?"'),
    (("の", "なのか"), False, '"is it that …?"'),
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
    "のかい": ('"is it that …?"', "casual question"),
    "かい": ('"…?"', "casual question"),
    "んだい": ('"is it that …?"', "casual question"),
    "だい": ('"is …?"', "casual question"),
    "のか": ('"is it that …?"', "question"),
    "のよ": ('"it\'s that …, you know"', "assertive"),
    "のね": ('"it\'s that …, right?"', "checks agreement"),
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
    "source_agent",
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
    "source_agent",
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
    """One atomic visible piece row in reading order (word, particle sub-row, verb/adj, pattern, handoff, ending)."""

    __slots__ = ("rows", "kind", "slot", "target", "src", "en", "cue", "badge_card")

    def __init__(self, rows, kind="word"):
        self.rows = rows
        self.kind = kind
        self.slot = None
        self.target = None
        self.src = ""
        self.en = ""
        self.cue = ""
        self.badge_card = None


class _Group:
    """One grammatical group of 1..N consecutive pieces, merged on the right with a combined translation."""

    __slots__ = ("pieces", "src", "merged_en", "slot", "target")

    def __init__(self, pieces):
        self.pieces = list(pieces)
        self.src = ""
        self.merged_en = ""
        self.slot = None
        self.target = None

    @property
    def rows(self):
        return [ri for p in self.pieces for ri in p.rows]

    @property
    def is_merged(self):
        return len(self.pieces) >= 2


_PARTICLE_PIECE_ROLES = _SLOT_ROLES | {
    "doer_link",
    "nominalizer",
    "adverb",
    "copula",
}
_POLARITY_ROLE_GLOSS = {
    "anymore": "anymore",
    "already": "already",
    "not_yet": "not yet",
    "still": "still",
    "emph_tail": "cut-off emphasis",
}


def _particle_role_gloss(row):
    """Concise plain-English contextual role for an explicit particle sub-row."""
    role = row.role
    surf = row.surface
    if role == "topic":
        if surf == "では":
            return "at / in (topic)"
        if surf == "からは":
            return "from (topic)"
        return "topic (as for …)"
    if role == "contrast":
        return "contrast (whereas …)"
    if role == "topic_target":
        return "in / to (topic)"
    if role == "doer":
        return "subject"
    if role == "object":
        return "direct object"
    if role == "path":
        return "through / along"
    if role == "source_agent":
        return "from / by"
    if role == "agent":
        return "by (agent)"
    if role == "causee":
        return "make / let (target)"
    if role == "outcome":
        return "into (result)"
    if role == "purpose":
        return "in order to"
    if role == "target":
        return "toward" if surf == "へ" else "to / at / in"
    if role == "place":
        return "at / by means of"
    if role == "source":
        return "from (start)"
    if role == "after_te":
        return "after …ing"
    if role == "until":
        return "until / up to"
    if role == "compare":
        return "than (comparison)"
    if role == "quote":
        return 'quote ("…")'
    if role == "with_and":
        return "and (etc.)" if surf in ("や", "とか") else "with / and"
    if role == "cond":
        return "when / whenever"
    if role == "conditional":
        return "if …"
    if role == "also":
        return "also / too"
    if role == "not_even":
        return "not even"
    if role == "only":
        return "nothing but" if surf == "しか" else "only"
    if role == "doer_link":
        return "subject (of relative clause)"
    if role == "nominalizer":
        return "turns verb into noun"
    if role == "adverb":
        return "adverbial (~ly)"
    if role == "simile_adv":
        return "like / as if"
    if role == "or_choice":
        return "or"
    if role == "embedded_q":
        return "whether"
    if role == "copula":
        return "is / being"
    return ""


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

    if surface and all(ch in "っッー〜～" for ch in surface):
        return "emph_tail"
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
    if surface in ("じゃない", "ではない", "んじゃない"):
        return "neg_copula"
    if surface in (
        "じゃないか",
        "んじゃないか",
        "んじゃないかな",
        "んじゃないかしら",
        "のかい",
        "んだい",
        "だい",
        "のか",
    ):
        return "ending_question"
    if surface == "かい" and (
        next_row is None
        or (
            prev_row is not None
            and (
                prev_row.surface in ("の", "ん")
                or prev_kind in ("pred", "te")
                or prev_row.role in ("copula", "neg_copula", "ending_explain")
            )
        )
    ):
        return "ending_question"
    if surface in ("んですわ", "んだね", "んだよ"):
        return "ending_explain"
    if surface in ("ですね", "だね", "のね"):
        return "ending_agree"
    if surface in ("ですよ", "だよ", "のよ"):
        return "ending_assert"
    if surface in ("だろう", "でしょう"):
        return "conjecture"
    if surface == "だから":
        return "so_therefore"
    if surface == "ですか":
        return "ending_question"
    if surface in _EXPLAIN_ENDINGS:
        return "ending_explain"
    if surface == "で" and ("助動詞" in pos2 or _base(card) == "だ"):
        return "copula"
    if _kind(card) in ("pred", "te") and surface not in _COPULAS:
        # Deverbal stem nouns (e.g. 滑り出し [n] + Continuative stem) before a case particle stay nouns.
        ctypes = _conj_types(card)
        if (
            ctypes
            and all(t.startswith("Continuative") for t in ctypes)
            and (_tags(card) & {"n", "n-adv", "n-t"})
            and next_row is not None
            and next_row.surface in _CASE_AFTER_NOUN
        ):
            return "content"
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
            "じゃない",
            "じゃないか",
            "ではない",
            "かい",
            "か",
            "よ",
            "ね",
            "わ",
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
        if next_head_base.startswith(_RECEPTIVE_VERBS):
            return "source_agent"
        if next_head_base in ("なる", "成る", "する", "為る"):
            return "outcome"
        return "target"
    if surface == "で":
        if "助動詞" in pos2 or _base(card) == "だ":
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
        if (
            prev_kind == "pred" and (prev_row is None or prev_row.role != "content")
        ) or (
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


_DOT_CHARS = frozenset("…⋯‥.・･｡")
_GAP_DOT_RE = re.compile(r"[…⋯‥.・･]+")


def _is_ellipsis_or_dots(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    return all(ch in _DOT_CHARS or ch.isspace() for ch in s)


def _strip_dots_from_gap(text: str) -> str:
    if not text:
        return ""
    return _GAP_DOT_RE.sub("", text).strip()


def _split_rows(clause, cards):
    rows = []
    cursor = 0
    for idx, card in enumerate(cards):
        surface = card.get("surface") or ""
        if not surface or _is_ellipsis_or_dots(surface):
            continue
        found = clause.find(surface, cursor)
        if found < 0:
            continue
        if cursor < found and not _is_ellipsis_or_dots(clause[cursor:found]):
            rows.append(_Row(cursor, found, clause[cursor:found]))
        rows.append(_Row(found, found + len(surface), surface, card=card, card_idx=idx))
        cursor = found + len(surface)
    if cursor < len(clause) and not _is_ellipsis_or_dots(clause[cursor:]):
        rows.append(_Row(cursor, len(clause), clause[cursor:]))
    return rows


_HANDOFF_ROLE_FALLBACK = {
    "but": '"…, but …"',
    "because": '"because …, …"',
    "list_reason": '"…, and besides …"',
    "so_therefore": '"so / therefore, …"',
}
_OPEN_QUOTES = "「『（《【([{〈“‘"
_CLOSE_QUOTES = "」』）》】)]}〉”’"
_LEADING_ATTACH = _OPEN_QUOTES
_TRAILING_ATTACH = _PUNCT_BREAK + "…," + _CLOSE_QUOTES


def _norm_en(text):
    return " ".join((text or "").lower().strip().strip(_NORM_STRIP).split())


def _card_word_class(card):
    if not card or _is_particle(card):
        return ""
    surface = card.get("surface") or ""
    if surface in _COPULAS or surface in _EXPLAIN_ENDINGS:
        return ""
    wcls = _verb_class(card)
    if wcls:
        return wcls
    tags = _tags(card)
    if "adj-i" in tags or "adj-ix" in tags:
        return "i-adj"
    return ""


def _is_badgeable_card(card):
    if not card or _is_particle(card):
        return False
    types = _conj_types(card)
    if types and all(t.startswith("Adjective Stem") for t in types):
        return False
    if _kind(card) in ("noun", "prt", "num"):
        return False
    wcls = _card_word_class(card)
    if not wcls or not jp_conjugator.is_conjugatable(wcls):
        return False
    tags = _tags(card)
    lemma, reading = _conj_lemma_reading(card, wcls)
    if not lemma:
        return False
    # Multi-word verbal idioms (e.g. 息を呑む, 目が離せない) should not carry broken verb badges.
    if ("exp" in tags and wcls != "i-adj") or any(
        p in lemma for p in ("を", "に", "で", "は")
    ):
        return False
    return jp_conjugator.conjugate(lemma, reading, wcls) is not None


_MAX_PATTERN_LEN = max(len(p[0]) for p in _NATIVE_PATTERNS)
_SORTED_PATTERNS = sorted(
    _NATIVE_PATTERNS,
    key=lambda p: (len(p[0]), sum(len(s) for s in p[0])),
    reverse=True,
)


def _match_native_pattern(rows, start_i):
    if start_i >= len(rows) or rows[start_i].card is None:
        return None
    seq_indices = []
    for j in range(start_i, len(rows)):
        row = rows[j]
        if row.card is None:
            if row.surface.strip():
                break
            continue
        seq_indices.append(j)
        if len(seq_indices) >= _MAX_PATTERN_LEN:
            break
    if not seq_indices:
        return None

    prev_row = next(
        (rows[k] for k in range(start_i - 1, -1, -1) if rows[k].card is not None),
        None,
    )
    after_te = prev_row is not None and _kind(prev_row.card) == "te"

    for pat_surfaces, req_te, meaning in _SORTED_PATTERNS:
        plen = len(pat_surfaces)
        if plen > len(seq_indices):
            continue
        if req_te and not after_te:
            continue
        if all(rows[seq_indices[k]].surface == pat_surfaces[k] for k in range(plen)):
            end_i = seq_indices[plen - 1]
            return list(range(start_i, end_i + 1)), meaning
    return None


def _next_non_gap_same_seg(rows, idx):
    for j in range(idx + 1, len(rows)):
        if rows[j].card is None:
            if any(ch in _PUNCT_BREAK for ch in rows[j].surface):
                return None
            continue
        return j
    return None


def _is_ending_stack_start(rows, start_i):
    if start_i >= len(rows) or rows[start_i].card is None:
        return None
    if rows[start_i].role not in _ENDING_ROLES:
        return None
    end_i = start_i
    for j in range(start_i, len(rows)):
        row = rows[j]
        if row.card is None:
            if any(ch in _PUNCT_BREAK for ch in row.surface):
                break
            continue
        if row.role not in _ENDING_ROLES:
            return None
        end_i = j
    return list(range(start_i, end_i + 1))


def _handoff_wrapper(rows, idx):
    row = rows[idx]
    if row.card is None:
        return None
    role = row.role
    surface = row.surface
    if role in _HANDOFF_ROLES:
        return _CLAUSE_HANDOFF_WRAPPERS.get(surface) or _HANDOFF_ROLE_FALLBACK.get(role)
    if surface == "なら" and role == "conditional":
        return _CLAUSE_HANDOFF_WRAPPERS["なら"]
    if surface == "ように" and role == "simile_adv":
        prev_row = next(
            (rows[k] for k in range(idx - 1, -1, -1) if rows[k].card is not None),
            None,
        )
        if prev_row is None or prev_row.surface != "の":
            return _CLAUSE_HANDOFF_WRAPPERS["ように"]
    return None


def _is_quoted_verb_start(rows, idx):
    row = rows[idx]
    if row.card is None or row.role != "quote" or row.surface != "と":
        return None
    nxt = _next_non_gap_same_seg(rows, idx)
    if nxt is None:
        return None
    if rows[nxt].role == "head" and _base(rows[nxt].card).startswith(_QUOTE_VERBS):
        return nxt
    return None


def _unit_src_span(clause, rows, indices):
    non_gap = [ri for ri in indices if rows[ri].card is not None]
    if not non_gap:
        return ""
    return clause[rows[non_gap[0]].start : rows[non_gap[-1]].end].strip().rstrip("、, ")


def _units(clause, rows):
    units = []
    pending_gaps = []
    i = 0
    n = len(rows)

    while i < n:
        row = rows[i]
        if row.card is None:
            stripped = row.surface.strip()
            if units and stripped and all(ch in _TRAILING_ATTACH for ch in stripped):
                units[-1].rows.append(i)
            else:
                pending_gaps.append(i)
            i += 1
            continue

        pat = _match_native_pattern(rows, i)
        if pat is not None:
            consumed, meaning = pat
            u = _Unit(pending_gaps + consumed, kind="pattern")
            pending_gaps = []
            u.en = meaning
            u.badge_card = None
            u.src = _unit_src_span(clause, rows, consumed)
            units.append(u)
            i = consumed[-1] + 1
            continue

        ending_span = _is_ending_stack_start(rows, i)
        if ending_span is not None:
            u = _Unit(pending_gaps + ending_span, kind="ending")
            pending_gaps = []
            u.badge_card = None
            u.src = "".join(
                rows[ri].surface for ri in ending_span if rows[ri].card is not None
            )
            units.append(u)
            i = ending_span[-1] + 1
            continue

        handoff_en = _handoff_wrapper(rows, i)
        if handoff_en is not None:
            span = [i]
            nxt_i = i + 1
            if (
                nxt_i < n
                and rows[nxt_i].card is None
                and rows[nxt_i].surface.strip() in ("、", ",")
            ):
                span.append(nxt_i)
                nxt_i += 1
            u = _Unit(pending_gaps + span, kind="handoff")
            pending_gaps = []
            u.en = handoff_en
            u.badge_card = None
            u.src = row.surface
            units.append(u)
            i = nxt_i
            continue

        if row.role == "head":
            nxt = _next_non_gap_same_seg(rows, i)
            if (
                nxt is not None
                and rows[nxt].surface == "の"
                and rows[nxt].role == "nominalizer"
            ):
                end_i = nxt
                nxt2 = _next_non_gap_same_seg(rows, nxt)
                if (
                    nxt2 is not None
                    and rows[nxt2].surface in ("が", "を", "は", "も")
                    and rows[nxt2].role != "but"
                ):
                    end_i = nxt2
                span = list(range(i, end_i + 1))
                u = _Unit(pending_gaps + span, kind="verb")
                pending_gaps = []
                u.badge_card = row.card if _is_badgeable_card(row.card) else None
                u.src = clause[row.start : rows[end_i].end].strip()
                units.append(u)
                i = end_i + 1
                continue

        quote_verb_i = _is_quoted_verb_start(rows, i)
        if quote_verb_i is not None:
            span = list(range(i, quote_verb_i + 1))
            verb_card = rows[quote_verb_i].card
            u = _Unit(pending_gaps + span, kind="verb")
            pending_gaps = []
            u.badge_card = verb_card if _is_badgeable_card(verb_card) else None
            u.src = clause[row.start : rows[quote_verb_i].end].strip()
            units.append(u)
            i = quote_verb_i + 1
            continue

        badgeable = _is_badgeable_card(row.card)
        if row.role == "head" or badgeable:
            wcls = _card_word_class(row.card) if badgeable else ""
            if wcls == "i-adj" or (
                not badgeable and (_tags(row.card) & {"adj-i", "adj-ix"})
            ):
                kind = "adj"
            else:
                kind = "verb"
            # Merge negative-verb + final か invitation (e.g. していかないか -> "how about doing...?").
            if kind == "verb" and _is_neg(row.card):
                nxt_q = _next_non_gap_same_seg(rows, i)
                if (
                    nxt_q is not None
                    and rows[nxt_q].surface == "か"
                    and rows[nxt_q].role == "ending_question"
                    and _next_non_gap_same_seg(rows, nxt_q) is None
                ):
                    span = list(range(i, nxt_q + 1))
                    u = _Unit(pending_gaps + span, kind="verb")
                    pending_gaps = []
                    u.badge_card = row.card if badgeable else None
                    u.src = clause[row.start : rows[nxt_q].end].strip()
                    units.append(u)
                    i = nxt_q + 1
                    continue
            u = _Unit(pending_gaps + [i], kind=kind)
            pending_gaps = []
            u.badge_card = row.card if badgeable else None
            u.src = row.surface
            units.append(u)
            i += 1
            continue

        phrase_rows = pending_gaps + [i]
        pending_gaps = []
        slot = None
        if row.role == "doer_link":
            i += 1
        elif row.role in _SLOT_ROLES:
            slot = row.role
            i += 1
            while i < n and rows[i].card is not None:
                if (
                    rows[i].role not in _SLOT_ROLES
                    or _match_native_pattern(rows, i) is not None
                    or _is_ending_stack_start(rows, i) is not None
                    or _handoff_wrapper(rows, i) is not None
                    or rows[i].role == "head"
                    or _is_badgeable_card(rows[i].card)
                    or _is_quoted_verb_start(rows, i) is not None
                ):
                    break
                phrase_rows.append(i)
                slot = rows[i].role
                i += 1
        else:
            i += 1
            while i < n:
                cur = rows[i]
                if cur.card is None:
                    if any(ch in _PUNCT_BREAK for ch in cur.surface):
                        break
                    # Defer trailing gap if the next token starts a new unit.
                    nxt = _next_non_gap_same_seg(rows, i)
                    if nxt is None:
                        break
                    if (
                        _match_native_pattern(rows, nxt) is not None
                        or _is_ending_stack_start(rows, nxt) is not None
                        or _handoff_wrapper(rows, nxt) is not None
                        or rows[nxt].role == "head"
                        or _is_badgeable_card(rows[nxt].card)
                        or _is_quoted_verb_start(rows, nxt) is not None
                    ):
                        break
                    phrase_rows.append(i)
                    i += 1
                    continue

                if (
                    _match_native_pattern(rows, i) is not None
                    or _is_ending_stack_start(rows, i) is not None
                    or _handoff_wrapper(rows, i) is not None
                    or cur.role == "head"
                    or _is_badgeable_card(cur.card)
                    or _is_quoted_verb_start(rows, i) is not None
                ):
                    break

                phrase_rows.append(i)
                if cur.role == "doer_link":
                    i += 1
                    break
                if cur.role in _SLOT_ROLES:
                    slot = cur.role
                    i += 1
                    while i < n and rows[i].card is not None:
                        if (
                            rows[i].role not in _SLOT_ROLES
                            or _match_native_pattern(rows, i) is not None
                            or _is_ending_stack_start(rows, i) is not None
                            or _handoff_wrapper(rows, i) is not None
                            or rows[i].role == "head"
                            or _is_badgeable_card(rows[i].card)
                            or _is_quoted_verb_start(rows, i) is not None
                        ):
                            break
                        phrase_rows.append(i)
                        slot = rows[i].role
                        i += 1
                    break
                i += 1

        u = _Unit(phrase_rows, kind="phrase")
        u.slot = slot
        u.src = _unit_src_span(clause, rows, phrase_rows)
        units.append(u)

    if pending_gaps:
        if units:
            units[-1].rows.extend(pending_gaps)
        else:
            u = _Unit(pending_gaps, kind="gap")
            u.src = clause
            units.append(u)

    merged = []
    for u in units:
        if all(rows[ri].card is None for ri in u.rows):
            if merged:
                merged[-1].rows.extend(u.rows)
            else:
                merged.append(u)
        else:
            if merged and all(rows[ri].card is None for ri in merged[-1].rows):
                u.rows = merged[-1].rows + u.rows
                merged[-1] = u
            else:
                merged.append(u)
    return merged


def _pieces(clause, rows):
    """Partition reading-order rows into atomic visible pieces with explicit particle sub-rows."""
    pieces = []
    pending_gaps = []
    i = 0
    n = len(rows)

    while i < n:
        row = rows[i]
        if row.card is None:
            stripped = row.surface.strip()
            # if _is_ellipsis_or_dots(stripped): advance i and skip without attaching to pieces or pending_gaps
            if pieces and stripped and all(ch in _TRAILING_ATTACH for ch in stripped):
                pieces[-1].rows.append(i)
            else:
                pending_gaps.append(i)
            i += 1
            continue

        if row.role == "emph_tail":
            u = _Unit(pending_gaps + [i], kind="interj")
            pending_gaps = []
            u.en = _POLARITY_ROLE_GLOSS["emph_tail"]
            u.src = row.surface
            pieces.append(u)
            i += 1
            continue

        pat = _match_native_pattern(rows, i)
        if pat is not None:
            consumed, meaning = pat
            u = _Unit(pending_gaps + consumed, kind="pattern")
            pending_gaps = []
            u.en = meaning
            u.src = _unit_src_span(clause, rows, consumed)
            pieces.append(u)
            i = consumed[-1] + 1
            continue

        ending_span = _is_ending_stack_start(rows, i)
        if ending_span is not None:
            u = _Unit(pending_gaps + ending_span, kind="ending")
            pending_gaps = []
            u.src = "".join(
                rows[ri].surface for ri in ending_span if rows[ri].card is not None
            )
            pieces.append(u)
            i = ending_span[-1] + 1
            continue

        handoff_en = _handoff_wrapper(rows, i)
        if handoff_en is not None:
            span = [i]
            nxt_i = i + 1
            if (
                nxt_i < n
                and rows[nxt_i].card is None
                and rows[nxt_i].surface.strip() in ("、", ",")
            ):
                span.append(nxt_i)
                nxt_i += 1
            u = _Unit(pending_gaps + span, kind="handoff")
            pending_gaps = []
            u.en = handoff_en
            u.src = row.surface
            pieces.append(u)
            i = nxt_i
            continue

        badgeable = _is_badgeable_card(row.card)
        if row.role == "head" or badgeable:
            wcls = _card_word_class(row.card) if badgeable else ""
            if wcls == "i-adj" or (
                not badgeable and (_tags(row.card) & {"adj-i", "adj-ix"})
            ):
                kind = "adj"
            else:
                kind = "verb"
            if kind == "verb" and _is_neg(row.card):
                nxt_q = _next_non_gap_same_seg(rows, i)
                if (
                    nxt_q is not None
                    and rows[nxt_q].surface == "か"
                    and rows[nxt_q].role == "ending_question"
                    and _next_non_gap_same_seg(rows, nxt_q) is None
                ):
                    span = list(range(i, nxt_q + 1))
                    u = _Unit(pending_gaps + span, kind="verb")
                    pending_gaps = []
                    u.badge_card = row.card if badgeable else None
                    u.src = clause[row.start : rows[nxt_q].end].strip()
                    pieces.append(u)
                    i = nxt_q + 1
                    continue
            u = _Unit(pending_gaps + [i], kind=kind)
            pending_gaps = []
            u.badge_card = row.card if badgeable else None
            u.src = row.surface
            pieces.append(u)
            i += 1
            continue

        if row.role in _PARTICLE_PIECE_ROLES:
            u = _Unit(pending_gaps + [i], kind="particle")
            pending_gaps = []
            u.slot = row.role if row.role in _SLOT_ROLES else None
            u.en = _particle_role_gloss(row)
            u.src = row.surface
            pieces.append(u)
            i += 1
            continue

        if row.role in ("anymore", "already", "not_yet", "still"):
            u = _Unit(pending_gaps + [i], kind="word")
            pending_gaps = []
            u.en = _POLARITY_ROLE_GLOSS[row.role]
            u.src = row.surface
            pieces.append(u)
            i += 1
            continue

        # Accumulate contiguous noun/modifier phrase (e.g. その話し方, 橘シェリー, 中性的な見た目の少女)
        word_rows = pending_gaps + [i]
        pending_gaps = []
        i += 1
        while i < n:
            cur = rows[i]
            if cur.card is None:
                if any(ch in _PUNCT_BREAK for ch in cur.surface):
                    break
                nxt = _next_non_gap_same_seg(rows, i)
                if nxt is None:
                    break
                nxt_r = rows[nxt]
                if (
                    nxt_r.role == "emph_tail"
                    or nxt_r.role in _PARTICLE_PIECE_ROLES
                    or nxt_r.role in ("anymore", "already", "not_yet", "still")
                    or _match_native_pattern(rows, nxt) is not None
                    or _is_ending_stack_start(rows, nxt) is not None
                    or _handoff_wrapper(rows, nxt) is not None
                    or nxt_r.role == "head"
                    or _is_badgeable_card(nxt_r.card)
                ):
                    break
                word_rows.append(i)
                i += 1
                continue
            if (
                cur.role == "emph_tail"
                or cur.role in _PARTICLE_PIECE_ROLES
                or cur.role in ("anymore", "already", "not_yet", "still")
                or _match_native_pattern(rows, i) is not None
                or _is_ending_stack_start(rows, i) is not None
                or _handoff_wrapper(rows, i) is not None
                or cur.role == "head"
                or _is_badgeable_card(cur.card)
            ):
                break
            word_rows.append(i)
            i += 1

        u = _Unit(word_rows, kind="word")
        u.src = _unit_src_span(clause, rows, word_rows)
        pieces.append(u)

    if pending_gaps:
        if pieces:
            pieces[-1].rows.extend(pending_gaps)
        else:
            u = _Unit(pending_gaps, kind="gap")
            u.src = clause
            pieces.append(u)

    merged = []
    for u in pieces:
        if all(rows[ri].card is None for ri in u.rows):
            if merged:
                merged[-1].rows.extend(u.rows)
            else:
                merged.append(u)
        else:
            if merged and all(rows[ri].card is None for ri in merged[-1].rows):
                u.rows = merged[-1].rows + u.rows
                merged[-1] = u
            else:
                merged.append(u)
    return merged


def _piece_has_trailing_break(piece, rows):
    for ri in reversed(piece.rows):
        if rows[ri].card is None:
            if any(ch in _PUNCT_BREAK for ch in rows[ri].surface):
                return True
        else:
            break
    return False


def _groups(clause, rows, pieces):
    """Group consecutive pieces into tight grammatical units that merge cleanly on the right."""
    groups = []
    buf = []

    def _flush():
        nonlocal buf
        if not buf:
            return
        g = _Group(buf)
        all_ris = g.rows
        g.src = _unit_src_span(clause, rows, all_ris)
        # If group closes on a slot particle with no head inside, record its slot for linking/waiting.
        has_head = any(p.kind in ("verb", "adj", "pattern") for p in buf)
        if not has_head:
            for p in reversed(buf):
                if p.kind == "particle" and p.slot is not None:
                    g.slot = p.slot
                    break
        groups.append(g)
        buf = []

    n = len(pieces)
    for pi, piece in enumerate(pieces):
        nxt = pieces[pi + 1] if pi + 1 < n else None

        if piece.kind in ("handoff", "ending", "interj", "gap"):
            _flush()
            g = _Group([piece])
            g.src = piece.src
            groups.append(g)
            continue

        has_head = any(p.kind in ("verb", "adj", "pattern") for p in buf)
        has_slot_prt = any(p.kind == "particle" and p.slot is not None for p in buf)

        # Keep topic/contrast phrases crisp (e.g. その話し方は, 私は) in their own merged group.
        if piece.kind == "particle" and piece.slot in (
            "topic",
            "contrast",
            "topic_target",
        ):
            buf.append(piece)
            _flush()
            continue

        # Close after a comma/punctuation break attached to this piece.
        if _piece_has_trailing_break(piece, rows):
            buf.append(piece)
            _flush()
            continue

        # Close relative-clause noun+particle group (e.g. 空気を読めない 少女 が) when not immediately feeding a verb.
        if (
            has_head
            and piece.kind == "particle"
            and piece.slot is not None
            and (nxt is None or nxt.kind not in ("verb", "adj", "pattern", "particle"))
        ):
            buf.append(piece)
            _flush()
            continue

        # Close adverbial/source phrase (e.g. 滑り出し から) when another noun phrase intervenes before the verb.
        if (
            piece.kind == "particle"
            and piece.slot
            in ("source", "place", "until", "compare", "after_te", "with_and")
            and nxt is not None
            and nxt.kind not in ("verb", "adj", "pattern", "particle")
        ):
            buf.append(piece)
            _flush()
            continue

        buf.append(piece)

        if piece.kind in ("verb", "adj", "pattern"):
            # Keep nominalizer (読む の が, 笑った の は) or post-verb pattern (行った 方が良い) in the same group.
            if nxt is not None and (
                (
                    nxt.kind == "particle"
                    and rows[
                        next(ri for ri in nxt.rows if rows[ri].card is not None)
                    ].role
                    == "nominalizer"
                )
                or nxt.kind == "pattern"
            ):
                continue
            # Keep relative verb + modified noun (空気を読めない 少女 が) together when no argument preceded it.
            if (
                not has_slot_prt
                and nxt is not None
                and nxt.kind == "word"
                and len(buf) <= 2
            ):
                continue
            _flush()
            continue

        if len(buf) >= 5 and piece.kind == "particle":
            _flush()

    _flush()
    return groups


def _attach_groups(groups, rows):
    receivers = [
        gi
        for gi, g in enumerate(groups)
        if any(p.kind in ("verb", "adj", "pattern") for p in g.pieces)
    ]
    for gi, grp in enumerate(groups):
        if grp.slot is None:
            continue
        later = [r for r in receivers if r > gi]
        if not later:
            grp.target = None
        elif grp.slot in ("topic", "contrast", "topic_target"):
            grp.target = later[-1]
        else:
            grp.target = later[0]


def _group_slot_ri(group, rows):
    if group.slot is None:
        return None
    for ri in reversed(group.rows):
        if rows[ri].card is not None:
            return ri
    return None


def _swap_variants_groups(clause, rows, groups):
    out = []
    for grp in groups:
        if grp.target is not None or grp.slot not in _SWAP_ELIGIBLE_ROLES:
            continue
        slot_ri = _group_slot_ri(grp, rows)
        if slot_ri is None:
            continue
        row = rows[slot_ri]
        p = row.surface
        variants = [
            (alt, clause[: row.start] + alt + clause[row.end :])
            for alt in _SWAP_PARTICLES
            if alt != p
        ]
        if variants:
            out.append((slot_ri, variants))
            if len(out) >= 2:
                break
    return out


def _attach_units(units, rows):
    receivers = [
        ui for ui, u in enumerate(units) if u.kind in ("verb", "adj", "pattern")
    ]
    for ui, unit in enumerate(units):
        if unit.slot is None:
            continue
        later = [r for r in receivers if r > ui]
        if not later:
            unit.target = None
        elif unit.slot in ("topic", "contrast", "topic_target"):
            unit.target = later[-1]
        else:
            unit.target = later[0]


_ENDING_ROLE_PRIORITY = (
    "ending_question",
    "prohibit",
    "surprise",
    "hearsay",
    "neg_copula",
    "conjecture",
    "ending_explain",
    "copula",
    "ending_agree",
    "ending_assert",
    "ending_emph",
)
_ENDING_ROLE_WRAPPER = {
    "ending_question": '"…?"',
    "prohibit": '"don\'t …!"',
    "surprise": '"what a …!"',
    "hearsay": '"they say …"',
    "neg_copula": '"is not …"',
    "conjecture": '"… probably"',
    "ending_explain": '"it\'s that …"',
    "copula": '"is …"',
    "ending_agree": '"…, right?"',
    "ending_assert": '"…, you know"',
    "ending_emph": '"…"',
}


def _compose_ending(unit, rows):
    non_gap = [rows[ri] for ri in unit.rows if rows[ri].card is not None]
    joined = "".join(r.surface for r in non_gap)
    if joined in _ENDING_WRAPPERS:
        return _ENDING_WRAPPERS[joined]

    wrapper = '"…"'
    best_pri = len(_ENDING_ROLE_PRIORITY) + 1
    for r in non_gap:
        pri = (
            _ENDING_ROLE_PRIORITY.index(r.role)
            if r.role in _ENDING_ROLE_PRIORITY
            else len(_ENDING_ROLE_PRIORITY)
        )
        if pri < best_pri:
            best_pri = pri
            hit = _ENDING_WRAPPERS.get(r.surface)
            wrapper = hit[0] if hit else _ENDING_ROLE_WRAPPER.get(r.role, '"…"')

    cues = []

    def _add_cue(text):
        for part in (text or "").split(","):
            part = part.strip()
            if part and part not in cues and len(cues) < 2:
                cues.append(part)

    for r in non_gap:
        hit = _ENDING_WRAPPERS.get(r.surface)
        if hit and hit[1]:
            _add_cue(hit[1])
        elif r.surface in ("です", "でした", "でしょう", "ですか", "んです", "のです"):
            _add_cue("polite")
        elif r.surface in ("わ", "かしら"):
            _add_cue("soft emphasis")
        elif r.role == "ending_agree":
            _add_cue("checks agreement")
        elif r.role == "ending_assert":
            _add_cue("assertive")
        elif r.role == "ending_explain":
            _add_cue("explains")

    return wrapper, ", ".join(cues)


_KEEP_CAPS_WORDS = {"I", "I'm", "I'll", "I'd", "I've", "OK", "TV", "AI"}


def _normalize_en_case(text):
    text = (text or "").strip()
    if not text:
        return ""
    if text[0] in ('"', "'", "("):
        return text
    first_word = text.split(" ", 1)[0].rstrip(",.!?;:")
    if first_word in _KEEP_CAPS_WORDS or (len(first_word) > 1 and first_word.isupper()):
        return text
    if text[0].isupper() and (len(text) == 1 or text[1].islower()):
        return text[0].lower() + text[1:]
    return text


def _clean_gloss(raw_gloss, max_items=2, max_len=46):
    if not raw_gloss:
        return ""
    parts = []
    for seg in raw_gloss.split(";"):
        seg = seg.strip()
        if not seg:
            continue
        compact = re.sub(r"\s*\([^)]*\)", "", seg).strip()
        cand = compact or seg
        if cand and cand not in parts:
            parts.append(cand)
        if len(parts) >= max_items:
            break
    if not parts:
        return ""
    out = parts[0]
    if len(parts) > 1 and len(out) <= 18 and len(out) + 3 + len(parts[1]) <= max_len:
        out = out + " / " + parts[1]
    if len(out) > max_len:
        out = out[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;") + "…"
    return _normalize_en_case(out)


def _card_primary_gloss(card, jpdb_lookup=None):
    if not card:
        return ""
    senses = card.get("senses") or []
    if senses and senses[0].get("gloss"):
        return senses[0]["gloss"]
    parts = card.get("parts") or []
    if parts:
        for p in parts:
            ps = p.get("senses") or []
            if ps and ps[0].get("gloss"):
                return ps[0]["gloss"]
    if callable(jpdb_lookup):
        ent = jpdb_lookup(card)
        if ent and ent.get("glosses"):
            return "; ".join(ent["glosses"][:2])
    return ""


def _outer_conj_flags(card):
    """Return (primary_ctype, is_neg, is_formal) from a card's outermost conjugation layer."""
    conjs = card.get("conj") or []
    if not conjs:
        return "", _is_neg(card), False
    alts = conjs[-1]
    ctype, neg, formal = alts[0][:3]
    is_neg = neg or _is_neg(card)
    is_formal = any(p[2] for layer in conjs for p in layer)
    return ctype, is_neg, is_formal


def _strip_leading_to(text):
    return re.sub(r"^to\s+", "", (text or "").strip(), flags=re.I).strip()


_NEG_PREFIXES = (
    "not ",
    "no ",
    "never ",
    "unable ",
    "cannot ",
    "can't ",
    "don't ",
    "doesn't ",
    "didn't ",
    "fail to ",
)


def _already_negative(text):
    low = (text or "").strip().lower()
    return any(low.startswith(p) for p in _NEG_PREFIXES)


def _dict_verb_adj_en(unit, rows, jpdb_lookup=None):
    """Build concise, pronoun-free English for verb/adj units using ichi.moe/jpdb + jp_conjugator."""
    non_gap = [rows[ri] for ri in unit.rows if rows[ri].card is not None]
    if not non_gap:
        return "", ""

    is_quoted = (
        len(non_gap) >= 2 and non_gap[0].surface == "と" and non_gap[0].role == "quote"
    )
    is_invitation = (
        len(non_gap) >= 2
        and non_gap[-1].surface == "か"
        and non_gap[-1].role == "ending_question"
        and _is_neg(non_gap[0].card)
    )
    is_nominalized = (
        len(non_gap) >= 2
        and non_gap[1].surface == "の"
        and non_gap[1].role == "nominalizer"
    )

    head_row = non_gap[1] if is_quoted else non_gap[0]
    card = head_row.card
    raw_gloss = _card_primary_gloss(card, jpdb_lookup=jpdb_lookup)
    if not raw_gloss:
        return "", ""

    is_adj = unit.kind == "adj" or bool(_tags(card) & {"adj-i", "adj-ix"})
    clean_primary = _clean_gloss(raw_gloss, max_items=1, max_len=40)
    clean_pair = _clean_gloss(raw_gloss, max_items=2, max_len=44)
    inf = jp_conjugator._inflect_english(clean_primary, is_adj=is_adj)
    base_no_to = _strip_leading_to(clean_primary)
    gerund = inf.get("te_form", "").split(" / ", 1)[0].strip()

    parts = card.get("parts") or []
    aux_base = _base(parts[-1]) if len(parts) >= 2 else ""
    ctype, neg, formal = _outer_conj_flags(parts[-1] if len(parts) >= 2 else card)
    all_formal = formal or any(
        p[2] for part in parts for layer in (part.get("conj") or []) for p in layer
    )
    cue = "polite" if all_formal else ""

    if is_invitation:
        if gerund and gerund != base_no_to:
            return "how about {}?".format(gerund), cue
        return "won't we {}?".format(base_no_to), cue

    # Compound auxiliary patterns (ないでいい, ていい, ている/ていた, てくる/てきた, てもらう/させてもらう, てしまう)
    if len(parts) >= 2:
        p0_types = _conj_types(parts[0])
        if aux_base in ("いい", "良い", "よい"):
            if any(_is_neg(p) for p in parts[:-1]):
                return "don't have to {}".format(base_no_to), cue
            return "okay to {}".format(base_no_to), cue
        if aux_base in ("もらう", "貰う"):
            if any(t.startswith("Causative") for t in p0_types):
                return "let (me) {}".format(base_no_to), cue
            return "have someone {}".format(base_no_to), cue
        if aux_base in ("いる", "居る", "てる", "てた"):
            if ctype.startswith("Past"):
                form = "wasn't {}".format(gerund) if neg else "was {}".format(gerund)
            elif neg:
                form = "not {}".format(gerund)
            else:
                form = gerund
            if is_nominalized:
                return ("who " + form) if ctype.startswith("Past") else form, cue
            return form, cue
        if aux_base in ("しまう", "ちゃう", "じゃう"):
            if ctype.startswith("Past"):
                return "ended up {}".format(gerund), cue
            return "end up {}".format(gerund), cue
        if aux_base in ("くる", "来る"):
            if ctype.startswith("Past"):
                en_past = inf.get("past") or base_no_to
                if is_nominalized:
                    return "who {}".format(en_past), cue
                return en_past, cue
            if is_nominalized:
                return gerund or base_no_to, cue
            return base_no_to, cue

    surf = card.get("surface") or ""
    if surf.endswith(("ないでいい", "なくていい")):
        return "don't have to {}".format(base_no_to), cue
    if surf.endswith(("てしまった", "でしまった", "ちゃった", "じゃった")):
        return "ended up {}".format(gerund), cue

    # Nominalized verb (読むのが, 笑ったのは)
    if is_nominalized:
        if ctype.startswith("Past"):
            en_past = inf.get("negative_past" if neg else "past") or base_no_to
            return "who {}".format(en_past), cue
        if neg and not _already_negative(base_no_to):
            return "not {}".format(gerund or base_no_to), cue
        return gerund or base_no_to, cue

    # Multi-word [exp] verbal idioms (e.g. 目が離せない) whose gloss already captures polarity
    if "exp" in _tags(card) and not card.get("conj") and not parts:
        return _strip_leading_to(clean_pair), cue

    if is_adj:
        if ctype.startswith("Adverbial"):
            return "{}, …".format(inf.get("non_past") or clean_primary), cue
        if ctype.startswith("Conditional"):
            return inf.get("conditional") or ("if " + clean_primary), cue
        if ctype.startswith("Provisional"):
            return inf.get("provisional") or ("if " + clean_primary), cue
        if ctype.startswith("Past"):
            return inf.get("negative_past" if neg else "past") or clean_primary, cue
        if ctype.startswith("Conjunctive"):
            return "{}, …".format(inf.get("non_past") or clean_primary), cue
        if neg and not _already_negative(clean_primary):
            return inf.get("negative") or ("not " + clean_primary), cue
        return clean_pair, cue

    if ctype.startswith("Causative-Passive"):
        res = inf.get("causative_passive", base_no_to)
    elif ctype.startswith("Causative"):
        res = inf.get("causative", base_no_to)
    elif ctype.startswith("Passive"):
        res = (
            "not " + inf.get("passive", base_no_to)
            if (neg and not _already_negative(base_no_to))
            else inf.get("passive", base_no_to)
        )
    elif ctype.startswith("Potential"):
        if neg:
            res = (
                base_no_to
                if _already_negative(base_no_to)
                else "can't {}".format(base_no_to)
            )
        else:
            res = inf.get("potential", base_no_to)
    elif ctype.startswith("Volitional"):
        res = inf.get("volitional", base_no_to)
    elif ctype.startswith("Imperative"):
        res = (
            "don't {}!".format(base_no_to) if neg else inf.get("imperative", base_no_to)
        )
    elif ctype.startswith("Provisional"):
        res = (
            "if not {}".format(base_no_to)
            if (neg and not _already_negative(base_no_to))
            else inf.get("provisional", base_no_to)
        )
    elif ctype.startswith("Conditional"):
        res = (
            "if not {}".format(base_no_to)
            if (neg and not _already_negative(base_no_to))
            else inf.get("conditional", base_no_to)
        )
    elif ctype.startswith("Conjunctive"):
        res = (
            "without {}".format(gerund)
            if (neg and not _already_negative(base_no_to))
            else "{}, …".format(gerund or base_no_to)
        )
    elif ctype.startswith("Continuative"):
        res = "{}, …".format(base_no_to)
    elif ctype.startswith("Past"):
        res = inf.get(
            "negative_past" if (neg and not _already_negative(base_no_to)) else "past",
            base_no_to,
        )
    elif neg:
        res = (
            base_no_to if _already_negative(base_no_to) else "not {}".format(base_no_to)
        )
    else:
        res = _strip_leading_to(clean_pair)

    return _normalize_en_case(res), cue


def _dict_word_piece_en(piece, rows, jpdb_lookup=None):
    """Resolve a content word or multi-token noun phrase piece locally from ichi.moe/jpdb."""
    non_gap = [rows[ri] for ri in piece.rows if rows[ri].card is not None]
    if not non_gap:
        return ""
    if len(non_gap) == 1:
        r0 = non_gap[0]
        if r0.role in _POLARITY_ROLE_GLOSS:
            return _POLARITY_ROLE_GLOSS[r0.role]
        raw_g = _card_primary_gloss(r0.card, jpdb_lookup=jpdb_lookup)
        return (
            _strip_leading_to(_clean_gloss(raw_g, max_items=2, max_len=44))
            if raw_g
            else ""
        )

    # Multi-token noun phrase inside a group: join concise non-particle glosses cleanly.
    bits = []
    for r in non_gap:
        if r.surface in ("の", "な") and r.role == "noun_link":
            continue
        raw_g = _card_primary_gloss(r.card, jpdb_lookup=jpdb_lookup)
        if raw_g:
            g = _strip_leading_to(_clean_gloss(raw_g, max_items=1, max_len=24))
            if g and g not in bits:
                bits.append(g)
        if len(bits) >= 3:
            break
    return " · ".join(bits)


def _dict_phrase_en(unit, rows, jpdb_lookup=None):
    """Resolve copula, adverbs, and simple 1-word phrases directly from ichi.moe/jpdb without gtx."""
    non_gap = [rows[ri] for ri in unit.rows if rows[ri].card is not None]
    if not non_gap:
        return "", ""

    if len(non_gap) == 1:
        r0 = non_gap[0]
        if r0.role == "copula":
            return '"is … / being …"', ""
        raw_g = _card_primary_gloss(r0.card, jpdb_lookup=jpdb_lookup)
        if raw_g:
            return _strip_leading_to(_clean_gloss(raw_g, max_items=2, max_len=44)), ""
        return "", ""

    # Adverb + と (e.g. すらり と -> slender, well-proportioned)
    if len(non_gap) == 2 and non_gap[1].surface == "と" and non_gap[1].role == "adverb":
        raw_g = _card_primary_gloss(non_gap[0].card, jpdb_lookup=jpdb_lookup)
        if raw_g:
            return _clean_gloss(raw_g, max_items=1, max_len=44), ""

    # Single content word + copula (e.g. 誰 で -> who (being …))
    if len(non_gap) == 2 and non_gap[1].role == "copula":
        raw_g = _card_primary_gloss(non_gap[0].card, jpdb_lookup=jpdb_lookup)
        if raw_g:
            g = _strip_leading_to(_clean_gloss(raw_g, max_items=1, max_len=36))
            return "{} (is …)".format(g), ""

    # Single content word + bare case/topic particle (を/が/は/も) avoids imperative/Title-Case gtx errors.
    if (
        len(non_gap) == 2
        and non_gap[0].role == "content"
        and non_gap[1].surface in ("を", "が", "は", "も")
        and non_gap[1].role in ("object", "doer", "topic", "contrast", "also")
    ):
        raw_g = _card_primary_gloss(non_gap[0].card, jpdb_lookup=jpdb_lookup)
        if raw_g:
            g = _strip_leading_to(_clean_gloss(raw_g, max_items=1, max_len=40))
            if non_gap[1].role == "also":
                return "also " + g, ""
            return g, ""

    return "", ""


def _format_unit_en(unit, rows, raw_en):
    raw_en = _normalize_en_case(raw_en)
    last_row = next(
        (rows[ri] for ri in reversed(unit.rows) if rows[ri].card is not None), None
    )
    if last_row is None:
        return raw_en
    p, role = last_row.surface, last_row.role
    if unit.kind == "phrase" and unit.slot is not None and unit.target is None:
        unit.cue = "no verb answers " + p
    if not raw_en:
        return ""
    if (
        unit.kind == "phrase"
        and role == "topic"
        and not raw_en.lower().startswith("as for ")
    ):
        return "as for " + raw_en.rstrip(" ,.") + ", …"
    if unit.kind == "phrase" and role == "doer_link":
        return raw_en.rstrip(" ,.") + " (who …)"
    return raw_en


def _unit_slot_ri(unit, rows):
    if unit.slot is None:
        return None
    for ri in reversed(unit.rows):
        if rows[ri].card is not None:
            return ri
    return None


def _swap_variants_units(clause, rows, units):
    out = []
    for unit in units:
        if unit.target is not None or unit.slot not in _SWAP_ELIGIBLE_ROLES:
            continue
        slot_ri = _unit_slot_ri(unit, rows)
        if slot_ri is None:
            continue
        row = rows[slot_ri]
        p = row.surface
        variants = [
            (alt, clause[: row.start] + alt + clause[row.end :])
            for alt in _SWAP_PARTICLES
            if alt != p
        ]
        if variants:
            out.append((slot_ri, variants))
            if len(out) >= 2:
                break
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

        def _extract_props(node):
            props = []
            for pr in node.elems("div", "conj-prop"):
                ct = pr.first(cls="conj-type")
                if ct:
                    props.append(
                        (
                            _clean(ct.text()),
                            pr.first(cls="conj-negative") is not None,
                            pr.first(cls="conj-formal") is not None,
                        )
                    )
            return props

        inner_conj = []
        for cj in conjs.elems("div", "conjugation"):
            props = _extract_props(cj)
            if props:
                e["conj"].append(props)

            via_div = cj.first("div", "conj-via", direct=True)
            if via_div:
                via_steps = []
                direct_via_props = _extract_props(via_div)
                if direct_via_props:
                    via_steps.append(direct_via_props)
                for vcj in via_div.elems("div", "conjugation"):
                    vp = _extract_props(vcj)
                    if vp:
                        via_steps.append(vp)

                vdl = via_div.first("dl", direct=True)
                if vdl is None:
                    vgloss = via_div.first("div", "conj-gloss")
                    if vgloss is not None:
                        vdl = vgloss.first("dl", direct=True)
                if vdl:
                    vdt = None
                    for el in vdl.elems():
                        if el.tag == "dt":
                            vdt = el
                        elif el.tag == "dd":
                            vinner = _parse_entry(el)
                            if vinner["conj"]:
                                inner_conj.extend(vinner["conj"])
                            if not e["base"]:
                                if vinner["base"]:
                                    e["base"] = vinner["base"]
                                elif vdt is not None:
                                    e["base"] = _clean(vdt.text())
                            if not e["senses"] and vinner["senses"]:
                                e["senses"] = list(vinner["senses"])
                            if not e["parts"] and vinner["parts"]:
                                e["parts"] = list(vinner["parts"])
                            vdt = None
                            if e["senses"]:
                                break
                inner_conj.extend(via_steps)

            gl = cj.first("div", "conj-gloss", direct=True) or cj.first(
                "div", "conj-gloss"
            )
            if gl:
                dl = gl.first("dl", direct=True)
                if dl:
                    bdt = None
                    for el in dl.elems():
                        if el.tag == "dt":
                            bdt = el
                        elif el.tag == "dd":
                            if bdt is not None and not e["base"]:
                                e["base"] = _clean(bdt.text())
                            inner = _parse_entry(el)
                            if not e["senses"] and inner["senses"]:
                                e["senses"] = list(inner["senses"])
                            if not e["parts"] and inner["parts"]:
                                e["parts"] = list(inner["parts"])
                            if inner["conj"] and not inner_conj:
                                inner_conj = list(inner["conj"])
                                if inner["base"]:
                                    e["base"] = inner["base"]
                            bdt = None
                            if e["senses"]:
                                break
        if inner_conj:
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


_HONORIFIC_GLOSS = {
    "くん": "-kun (familiar honorific suffix)",
    "君": "-kun (familiar honorific suffix)",
    "ちゃん": "-chan (affectionate honorific suffix)",
    "さん": "-san (polite honorific suffix)",
    "さま": "-sama (respectful honorific suffix)",
    "様": "-sama (respectful honorific suffix)",
    "どの": "-dono (formal honorific suffix)",
    "殿": "-dono (formal honorific suffix)",
    "氏": "-shi (Mr./Ms. suffix)",
    "たん": "-tan (affectionate honorific suffix)",
    "ちん": "-chin (affectionate honorific suffix)",
}


def _is_mecab_proper_noun(tok) -> bool:
    return getattr(tok, "wordclass", "") == "名詞" and "固有名詞" in (
        getattr(tok, "info", None) or ()
    )


def _is_mecab_honorific(tok) -> bool:
    return getattr(tok, "word", "") in _HONORIFIC_GLOSS and getattr(
        tok, "wordclass", ""
    ) in ("接尾辞", "名詞")


def _make_mecab_synthetic_card(tok, part_idx: int) -> dict:
    word = getattr(tok, "word", "") or ""
    kana = (getattr(tok, "kana", None) or word).strip()
    proto = getattr(tok, "prototype", None) or word
    info = getattr(tok, "info", None) or ()
    if _is_mecab_honorific(tok):
        senses = [{"pos": "[suf]", "note": "", "gloss": _HONORIFIC_GLOSS[word]}]
    elif _is_mecab_proper_noun(tok):
        if "人名" in info:
            gloss = "person name"
        elif "地名" in info:
            gloss = "place name"
        else:
            gloss = "proper name"
        senses = [{"pos": "[n]", "note": "", "gloss": gloss}]
    else:
        senses = []
    return {
        "surface": word,
        "reading": _to_hira(kana),
        "base": proto,
        "senses": senses,
        "conj": [],
        "suffix": "",
        "parts": [],
        "alts": [],
        "has_alt_readings": False,
        "part": part_idx,
    }


def _repair_proper_noun_and_honorific_splits(clause, cards, tok_spans):
    card_spans = []
    span_by_cidx = {}
    cursor = 0
    for c_idx, card in enumerate(cards):
        surf = card.get("surface") or ""
        if not surf:
            continue
        idx = clause.find(surf, cursor)
        if idx >= 0:
            end = idx + len(surf)
            card_spans.append((c_idx, idx, end))
            span_by_cidx[c_idx] = (idx, end)
            cursor = end

    violated = set()
    for ts, te, tok in tok_spans:
        if not (
            _is_mecab_proper_noun(tok) and len(getattr(tok, "word", "") or "") >= 2
        ):
            continue
        overlapping = [
            (c_idx, cs, ce) for c_idx, cs, ce in card_spans if cs < te and ce > ts
        ]
        if any((ts < cs < te) or (ts < ce < te) for _, cs, ce in overlapping):
            for c_idx, _, _ in overlapping:
                violated.add(c_idx)

    for ts, te, tok in tok_spans:
        if not _is_mecab_honorific(tok):
            continue
        for c_idx, cs, ce in card_spans:
            if cs < ts and ce == te:
                has_conj = bool(cards[c_idx].get("conj"))
                has_proper_prefix = any(
                    _is_mecab_proper_noun(t)
                    for a, b, t in tok_spans
                    if a < ts and b > cs
                )
                if has_conj or has_proper_prefix:
                    violated.add(c_idx)
                break

    if not violated:
        return cards

    clusters = []
    for c_idx in sorted(violated):
        if (
            clusters
            and c_idx == clusters[-1][1] + 1
            and span_by_cidx[c_idx][0] == span_by_cidx[clusters[-1][1]][1]
        ):
            clusters[-1][1] = c_idx
        else:
            clusters.append([c_idx, c_idx])

    cluster_map = {lo_c: hi_c for lo_c, hi_c in clusters}
    repaired = []
    i = 0
    n = len(cards)
    while i < n:
        if i not in cluster_map:
            repaired.append(cards[i])
            i += 1
            continue
        lo_c = i
        hi_c = cluster_map[i]
        cluster_start = span_by_cidx[lo_c][0]
        cluster_end = span_by_cidx[hi_c][1]
        covered = [
            (ts, te, tok)
            for ts, te, tok in tok_spans
            if ts < cluster_end and te > cluster_start
        ]
        if (
            not covered
            or covered[0][0] != cluster_start
            or covered[-1][1] != cluster_end
            or sum(te - ts for ts, te, _ in covered) != cluster_end - cluster_start
        ):
            repaired.extend(cards[lo_c : hi_c + 1])
            i = hi_c + 1
            continue

        orig_by_span = {
            span_by_cidx[ci]: cards[ci]
            for ci in range(lo_c, hi_c + 1)
            if ci in span_by_cidx
        }
        part_idx = cards[lo_c].get("part", 0)
        for ts, te, tok in covered:
            orig = orig_by_span.get((ts, te))
            if (
                orig is not None
                and not _is_mecab_proper_noun(tok)
                and not (_is_mecab_honorific(tok) and orig.get("conj"))
            ):
                repaired.append(orig)
            else:
                repaired.append(_make_mecab_synthetic_card(tok, part_idx=part_idx))
        i = hi_c + 1
    return repaired


def _reconcile_cards_with_mecab(clause, cards, mecab_tokens=None):
    if not clause or not cards:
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

    cards = _repair_proper_noun_and_honorific_splits(clause, cards, tok_spans)
    if not any(
        c.get("has_alt_readings") and len(c.get("alts") or ()) > 1 for c in cards
    ):
        return cards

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
# Keep zero nested <span> tags inside the outer float-right <span> so _STRIP_FONT_CTL_RE in sentencebreakdown.py strips it cleanly
_FONT_CTL = (
    '<span style="float:right;user-select:none;font-size:11px;opacity:.55;">'
    "<style>"
    '.lunabare>span[style*="opacity:.55"]{position:relative;opacity:1 !important;}'
    ".ra-fctl-bar{display:inline-flex;align-items:center;gap:1px;opacity:.55;transition:opacity .12s;}"
    ".ra-fctl-bar:hover,.ra-fctl-open .ra-fctl-bar{opacity:.95;}"
    ".ra-fctl-btn{color:inherit;text-decoration:none;padding:0 4px;cursor:pointer;border-radius:3px;}"
    ".ra-fctl-btn:hover{background:rgba(128,128,128,.18);}"
    ".ra-fctl-pop{display:none;position:absolute;top:100%;right:0;margin-top:4px;z-index:50;"
    "min-width:210px;padding:8px 10px;border-radius:6px;background:#ffffff;color:#1e2329;"
    "border:1px solid #d0d7de;box-shadow:0 6px 18px rgba(0,0,0,.18);font-size:12px;line-height:1.35;text-align:left;}"
    "@media (prefers-color-scheme:dark){.ra-fctl-pop{background:#232730;color:#e6eaf0;"
    "border-color:#3a4150;box-shadow:0 6px 18px rgba(0,0,0,.45);}}"
    ".ra-fctl-open .ra-fctl-pop{display:block;}"
    ".ra-fctl-row{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:2px 0;}"
    ".ra-fctl-lbl{flex:1 1 auto;white-space:nowrap;}"
    ".ra-fctl-ctl{display:inline-flex;align-items:center;gap:4px;flex:0 0 auto;}"
    ".ra-fctl-step{display:inline-block;min-width:20px;text-align:center;padding:1px 4px;border-radius:3px;"
    "border:1px solid rgba(128,128,128,.35);color:inherit;text-decoration:none;font-weight:600;}"
    ".ra-fctl-step:hover{background:rgba(128,128,128,.18);}"
    ".ra-fctl-val{display:inline-block;min-width:34px;text-align:center;font-variant-numeric:tabular-nums;font-weight:600;}"
    ".ra-fctl-foot{display:flex;justify-content:flex-end;margin-top:6px;padding-top:5px;"
    "border-top:1px solid rgba(128,128,128,.22);}"
    ".ra-fctl-reset{padding:2px 8px;border-radius:3px;border:1px solid rgba(128,128,128,.35);"
    "color:inherit;text-decoration:none;font-size:11px;}"
    ".ra-fctl-reset:hover{background:rgba(128,128,128,.18);}"
    "</style>"
    '<div class="ra-fctl-bar">'
    '<a href="javascript:void(0)" class="ra-fctl-btn" onclick="event.stopPropagation();lunabareTogglePop(this)" title="Font size settings">&#9881;</a>'
    '<a href="javascript:void(0)" class="ra-fctl-btn" onclick="event.stopPropagation();lunabareAdj(-1)" title="Smaller font">A-</a>'
    '<a href="javascript:void(0)" class="ra-fctl-btn" onclick="event.stopPropagation();lunabareAdj(1)" title="Larger font">A+</a>'
    "</div>"
    '<div class="ra-fctl-pop" onclick="event.stopPropagation()">'
    '<div class="ra-fctl-row"><div class="ra-fctl-lbl">Base (px)</div><div class="ra-fctl-ctl">'
    '<a href="javascript:void(0)" class="ra-fctl-step" onclick="lunabareStep(\'fs\',-1)">-</a>'
    '<b class="ra-fctl-val" data-ra-val="fs"></b>'
    '<a href="javascript:void(0)" class="ra-fctl-step" onclick="lunabareStep(\'fs\',1)">+</a></div></div>'
    '<div class="ra-fctl-row"><div class="ra-fctl-lbl">Japanese</div><div class="ra-fctl-ctl">'
    '<a href="javascript:void(0)" class="ra-fctl-step" onclick="lunabareStep(\'jp\',-0.05)">-</a>'
    '<b class="ra-fctl-val" data-ra-val="jp"></b>'
    '<a href="javascript:void(0)" class="ra-fctl-step" onclick="lunabareStep(\'jp\',0.05)">+</a></div></div>'
    '<div class="ra-fctl-row"><div class="ra-fctl-lbl">Furigana</div><div class="ra-fctl-ctl">'
    '<a href="javascript:void(0)" class="ra-fctl-step" onclick="lunabareStep(\'ruby\',-0.05)">-</a>'
    '<b class="ra-fctl-val" data-ra-val="ruby"></b>'
    '<a href="javascript:void(0)" class="ra-fctl-step" onclick="lunabareStep(\'ruby\',0.05)">+</a></div></div>'
    '<div class="ra-fctl-row"><div class="ra-fctl-lbl">Gloss</div><div class="ra-fctl-ctl">'
    '<a href="javascript:void(0)" class="ra-fctl-step" onclick="lunabareStep(\'gloss\',-0.05)">-</a>'
    '<b class="ra-fctl-val" data-ra-val="gloss"></b>'
    '<a href="javascript:void(0)" class="ra-fctl-step" onclick="lunabareStep(\'gloss\',0.05)">+</a></div></div>'
    '<div class="ra-fctl-row"><div class="ra-fctl-lbl">Translation</div><div class="ra-fctl-ctl">'
    '<a href="javascript:void(0)" class="ra-fctl-step" onclick="lunabareStep(\'trans\',-0.05)">-</a>'
    '<b class="ra-fctl-val" data-ra-val="trans"></b>'
    '<a href="javascript:void(0)" class="ra-fctl-step" onclick="lunabareStep(\'trans\',0.05)">+</a></div></div>'
    '<div class="ra-fctl-row"><div class="ra-fctl-lbl">Header</div><div class="ra-fctl-ctl">'
    '<a href="javascript:void(0)" class="ra-fctl-step" onclick="lunabareStep(\'header\',-0.05)">-</a>'
    '<b class="ra-fctl-val" data-ra-val="header"></b>'
    '<a href="javascript:void(0)" class="ra-fctl-step" onclick="lunabareStep(\'header\',0.05)">+</a></div></div>'
    '<div class="ra-fctl-foot"><a href="javascript:void(0)" class="ra-fctl-reset" onclick="lunabareResetSizes()">Reset</a></div>'
    "</div>"
    "</span>"
    "<script>"
    "(function(){"
    "var KEY='lunabare_sizes_v1';"
    "var SPEC={fs:[10,28,true,'--ra-fs'],jp:[0.5,2.5,false,'--ra-jp-scale'],"
    "ruby:[0.3,1.5,false,'--ra-ruby-scale'],gloss:[0.5,2.5,false,'--ra-gloss-scale'],"
    "trans:[0.5,2.5,false,'--ra-trans-scale'],header:[0.5,2.5,false,'--ra-header-scale']};"
    "function clamp(k,v){var s=SPEC[k],n=Number(v);if(isNaN(n))n=s[0];"
    "n=Math.max(s[0],Math.min(s[1],n));return s[2]?Math.round(n):Math.round(n*100)/100;}"
    "function readBase(el){return {"
    "fs:clamp('fs',el.getAttribute('data-base-fs')||14),"
    "jp:clamp('jp',el.getAttribute('data-base-jp')||1.05),"
    "ruby:clamp('ruby',el.getAttribute('data-base-ruby')||0.6),"
    "gloss:clamp('gloss',el.getAttribute('data-base-gloss')||1),"
    "trans:clamp('trans',el.getAttribute('data-base-trans')||1),"
    "header:clamp('header',el.getAttribute('data-base-header')||1)};}"
    "function loadState(base){var st=null;"
    "try{st=JSON.parse(localStorage.getItem(KEY)||'null');}catch(e){st=null;}"
    "if(!st||!st.base||!st.cur||JSON.stringify(st.base)!==JSON.stringify(base)){"
    "st={base:base,cur:Object.assign({},base)};"
    "try{localStorage.setItem(KEY,JSON.stringify(st));}catch(e){}}"
    "var cur={};for(var k in SPEC){cur[k]=clamp(k,st.cur[k]!=null?st.cur[k]:base[k]);}"
    "return {base:base,cur:cur};}"
    "function renderAll(cur){"
    "document.querySelectorAll('.lunabare').forEach(function(el){"
    "el.style.fontSize=cur.fs+'px';"
    "for(var k in SPEC){el.style.setProperty(SPEC[k][3],SPEC[k][2]?(cur[k]+'px'):cur[k].toFixed(2));}"
    "el.querySelectorAll('[data-ra-val]').forEach(function(b){"
    "var k=b.getAttribute('data-ra-val');"
    "if(SPEC[k])b.textContent=SPEC[k][2]?(cur[k]+'px'):cur[k].toFixed(2);});});}"
    "function firstEl(){return document.querySelector('.lunabare');}"
    "window.lunabareApply=function(d){var el=firstEl();if(!el)return;"
    "var st=loadState(readBase(el));"
    "if(d){st.cur.fs=clamp('fs',st.cur.fs+d);try{localStorage.setItem(KEY,JSON.stringify(st));}catch(e){}}"
    "renderAll(st.cur);};"
    "window.lunabareAdj=function(d){window.lunabareApply(d);};"
    "window.lunabareStep=function(k,d){var el=firstEl();if(!el||!SPEC[k])return;"
    "var st=loadState(readBase(el));"
    "st.cur[k]=clamp(k,st.cur[k]+d);"
    "try{localStorage.setItem(KEY,JSON.stringify(st));}catch(e){}"
    "renderAll(st.cur);};"
    "window.lunabareResetSizes=function(){var el=firstEl();if(!el)return;"
    "var base=readBase(el),st={base:base,cur:Object.assign({},base)};"
    "try{localStorage.setItem(KEY,JSON.stringify(st));}catch(e){}"
    "renderAll(st.cur);};"
    "window.lunabareClosePop=function(){"
    "document.querySelectorAll('.ra-fctl-open').forEach(function(n){n.classList.remove('ra-fctl-open');});};"
    "window.lunabareTogglePop=function(btn){"
    "var host=btn&&btn.closest?btn.closest('span'):null;if(!host)return;"
    "var wasOpen=host.classList.contains('ra-fctl-open');"
    "window.lunabareClosePop();"
    "if(!wasOpen)host.classList.add('ra-fctl-open');};"
    "if(!window._lunabarePopBound){window._lunabarePopBound=true;"
    "document.addEventListener('click',function(){window.lunabareClosePop();});"
    "document.addEventListener('keydown',function(e){if(e.key==='Escape')window.lunabareClosePop();});}"
    "window.lunabareApply(0);"
    "})();"
    "</script>"
)


_RT_STYLE = "font-size:calc(1em * var(--ra-ruby-scale, 0.6));opacity:.8;"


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
    jp_scale=FONT_JP_SCALE,
    ruby_scale=FONT_RUBY_SCALE,
    gloss_scale=FONT_GLOSS_SCALE,
    trans_scale=FONT_TRANS_SCALE,
    header_scale=FONT_HEADER_SCALE,
):
    ctl = _FONT_CTL if show_font_buttons else ""
    base_css = (
        "<style>"
        ".lunabare .ra-head{font-size:calc(1em * var(--ra-header-scale, 1));}"
        ".lunabare .ra-jp{font-size:calc(1.15em * var(--ra-jp-scale, 1.05));}"
        ".lunabare .ra-gloss{font-size:calc(1em * var(--ra-gloss-scale, 1));}"
        ".lunabare .ra-trans{font-size:calc(1em * var(--ra-trans-scale, 1));}"
        "</style>"
    )
    return (
        '<div class="lunabare" data-base-fs="{fs}" data-base-jp="{jp:.2f}" '
        'data-base-ruby="{rb:.2f}" data-base-gloss="{gl:.2f}" '
        'data-base-trans="{tr:.2f}" data-base-header="{hd:.2f}" '
        'style="position:relative;padding:6px 8px;font-size:{fs}px;line-height:{lh};'
        "--ra-fs:{fs}px;--ra-jp-scale:{jp:.2f};--ra-ruby-scale:{rb:.2f};"
        '--ra-gloss-scale:{gl:.2f};--ra-trans-scale:{tr:.2f};--ra-header-scale:{hd:.2f};">'
        "{css}{ctl}"
    ).format(
        fs=font_size,
        lh=line_height,
        jp=jp_scale,
        rb=ruby_scale,
        gl=gloss_scale,
        tr=trans_scale,
        hd=header_scale,
        css=base_css,
        ctl=ctl,
    )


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
        if key == "font_ruby_scale":
            try:
                return max(0.30, min(1.50, float(raw)))
            except (TypeError, ValueError):
                return default
        if key in (
            "font_jp_scale",
            "font_gloss_scale",
            "font_trans_scale",
            "font_header_scale",
        ):
            try:
                return max(0.50, min(2.50, float(raw)))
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
            jp_scale=self._opt("font_jp_scale", FONT_JP_SCALE),
            ruby_scale=self._opt("font_ruby_scale", FONT_RUBY_SCALE),
            gloss_scale=self._opt("font_gloss_scale", FONT_GLOSS_SCALE),
            trans_scale=self._opt("font_trans_scale", FONT_TRANS_SCALE),
            header_scale=self._opt("font_header_scale", FONT_HEADER_SCALE),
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
            self._opt("font_jp_scale", FONT_JP_SCALE),
            self._opt("font_ruby_scale", FONT_RUBY_SCALE),
            self._opt("font_gloss_scale", FONT_GLOSS_SCALE),
            self._opt("font_trans_scale", FONT_TRANS_SCALE),
            self._opt("font_header_scale", FONT_HEADER_SCALE),
            self._opt("show_font_buttons", SHOW_FONT_BUTTONS),
            self._opt("audio_plays_context", AUDIO_PLAYS_CONTEXT),
            self._opt("bridge_writing", BRIDGE_WRITING),
            bool(getattr(_BATCH, "on", False)),
            self._main_bar_hint(sentence),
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
    def _norm_jp_sentence(text):
        return re.sub(r"[\s。！？!?…]+$", "", (text or "").strip())

    @staticmethod
    def _split_sentences(text):
        if not text:
            return []
        parts = re.split(r"(?:[!！?？。\n]+|(?<!\.)\.(?!\.)(?=\s|$))", text)
        return [p.strip() for p in parts if p and p.strip()]

    @classmethod
    def _main_bar_hint(cls, sentence):
        if not sentence:
            return ""
        return cls._main_bar_translation(sentence, sentence)

    @classmethod
    def _main_bar_translation(cls, clause, sentence=None):
        """Reuse LunaTranslator main-bar translation when clause matches a full active or recent sentence."""
        norm_clause = cls._norm_jp_sentence(clause)
        if not norm_clause:
            return ""
        try:
            import gobject
        except Exception:
            return ""
        base = getattr(gobject, "base", None)
        if base is None:
            return ""

        candidates = []
        cur_raw = getattr(base, "currenttext", "") or ""
        cur_tr = getattr(base, "currenttranslate_1", "") or ""
        if cur_raw and cur_tr:
            candidates.append((cur_raw, cur_tr))

        hist = getattr(base, "history", None)
        record = getattr(hist, "record", None) if hist is not None else None
        if record:
            try:
                entries = list(record.values())
            except Exception:
                entries = []
            for entry in reversed(entries[-12:]):
                raw = getattr(entry, "text", "") or ""
                trans_map = getattr(entry, "trans", None)
                if isinstance(trans_map, dict):
                    tr = next((v for v in reversed(list(trans_map.values())) if v), "")
                elif isinstance(trans_map, str):
                    tr = trans_map
                else:
                    tr = ""
                if raw and tr:
                    candidates.append((raw, tr))

        for raw, tr in candidates:
            if cls._norm_jp_sentence(raw) == norm_clause:
                return tr.strip()
            raw_parts = cls._split_sentences(raw)
            trans_parts = cls._split_sentences(tr)
            if len(raw_parts) == len(trans_parts) and len(raw_parts) > 1:
                for rp, tp in zip(raw_parts, trans_parts):
                    if cls._norm_jp_sentence(rp) == norm_clause:
                        return tp.strip()
        return ""

    @staticmethod
    def _clause_has_question(clause, sentence=None):
        if not clause:
            return False
        if "?" in clause or "？" in clause:
            return True
        if not sentence:
            return False
        idx = sentence.find(clause)
        if idx < 0:
            return False
        tail = sentence[idx + len(clause) : idx + len(clause) + 6]
        m = re.match(r"[」』）】）》\"'\s]*([!?！？]+)", tail)
        return bool(m and ("?" in m.group(1) or "？" in m.group(1)))

    def _make_jpdb_lookup(self):
        try:
            from cishu import jpdb as _jpdb_mod
        except Exception:
            return None
        budget = [2]

        def _lookup(card):
            if not card:
                return None
            surf = (card.get("surface") or "").strip()
            base = _base(card).strip()
            for key in (surf, base):
                if key:
                    hit = _jpdb_mod.get_cached_entry(key)
                    if hit:
                        return hit
            if budget[0] <= 0 or getattr(self, "proxysession", None) is None:
                return None
            query = base or surf
            if not query:
                return None
            budget[0] -= 1
            return _jpdb_mod.lookup_fallback(
                query,
                proxysession=self.proxysession,
                headers=getattr(self, "headers", None),
                timeout=3,
            )

        return _lookup

    def _bridge(self, clause, cards, is_question=False, main_bar_en=""):
        """Build 2-tier grouped data: local piece/particle meanings (ichi.moe/jpdb) + merged-group gtx."""
        cache_key = (clause, bool(is_question))
        with self._cache_lock:
            cached = self._bridge_cache.get(cache_key)
            if cached is not None:
                return cached

        spans = _mecab_spans(clause, self._mecab_tokens(clause))
        rows = _split_rows(clause, cards)
        for i in range(len(rows)):
            rows[i].role = _role(rows, i, spans)
        if is_question:
            last_ng = next((r for r in reversed(rows) if r.card is not None), None)
            if (
                last_ng is not None
                and last_ng.surface in ("の", "ん")
                and last_ng.role == "ending_explain"
            ):
                last_ng.role = "ending_question"

        pieces = _pieces(clause, rows)
        groups = _groups(clause, rows, pieces)
        _attach_groups(groups, rows)
        swap_specs = _swap_variants_groups(clause, rows, groups)
        jpdb_lookup = self._make_jpdb_lookup()

        # 1. Resolve EVERY atomic piece locally (ichi.moe / jpdb / particle roles — zero gtx on pieces).
        for p in pieces:
            if p.kind == "ending":
                p.en, p.cue = _compose_ending(p, rows)
                if is_question and p.en == '"it\'s that …"' and p.src in ("の", "ん"):
                    p.en, p.cue = '"…?"', "question"
            elif p.kind in ("pattern", "handoff", "interj", "particle", "gap"):
                pass
            elif p.kind in ("verb", "adj"):
                d_en, d_cue = _dict_verb_adj_en(p, rows, jpdb_lookup=jpdb_lookup)
                p.en = d_en
                if d_cue:
                    p.cue = d_cue
            else:
                if not p.en:
                    p.en = _dict_word_piece_en(p, rows, jpdb_lookup=jpdb_lookup)

        # 2. Batch-translate ONLY complete merged groups (2+ pieces), standalone multi-card word groups,
        #    clause fallback (only when main-bar translation is absent), and broken-input swaps.
        to_tr = []
        if not main_bar_en or swap_specs:
            to_tr.append(clause)
        group_tr_srcs = []
        for gi, grp in enumerate(groups):
            if grp.is_merged and grp.src:
                # Skip redundant gtx when the merged group is just topic pronoun + は (e.g. 私は -> as for me).
                if (
                    len(grp.pieces) == 2
                    and grp.pieces[0].kind == "word"
                    and grp.pieces[1].kind == "particle"
                    and grp.pieces[1].slot == "topic"
                    and grp.pieces[0].src
                    in (
                        "私",
                        "わたし",
                        "僕",
                        "ぼく",
                        "俺",
                        "おれ",
                        "あなた",
                        "彼",
                        "彼女",
                    )
                ):
                    pron_map = {
                        "私": "as for me",
                        "わたし": "as for me",
                        "僕": "as for me",
                        "ぼく": "as for me",
                        "俺": "as for me",
                        "おれ": "as for me",
                        "あなた": "as for you",
                        "彼": "as for him",
                        "彼女": "as for her",
                    }
                    grp.merged_en = pron_map[grp.pieces[0].src]
                else:
                    to_tr.append(grp.src)
                    group_tr_srcs.append(gi)
            elif len(grp.pieces) == 1:
                p0 = grp.pieces[0]
                ng_count = sum(1 for ri in p0.rows if rows[ri].card is not None)
                if p0.kind == "word" and (ng_count >= 2 or not p0.en) and p0.src:
                    to_tr.append(p0.src)
                    group_tr_srcs.append(gi)
                elif p0.kind in ("verb", "adj") and not p0.en and p0.src:
                    to_tr.append(p0.src)
                    group_tr_srcs.append(gi)

        for _slot_ri, variants in swap_specs:
            for _alt, var_clause in variants:
                to_tr.append(var_clause)

        tr = self._translate_batch(to_tr) if to_tr else {}
        clause_en = (main_bar_en or tr.get(clause) or "").strip()

        for gi in group_tr_srcs:
            grp = groups[gi]
            raw_m = _normalize_en_case(tr.get(grp.src, ""))
            if grp.is_merged:
                if (
                    raw_m
                    and grp.slot == "topic"
                    and not raw_m.lower().startswith("as for ")
                ):
                    raw_m = "as for " + raw_m.rstrip(" ,.")
                grp.merged_en = raw_m
            elif len(grp.pieces) == 1 and raw_m:
                grp.pieces[0].en = raw_m

        # Flag unanswered dangling slot particles (broken input).
        for grp in groups:
            if grp.slot is not None and grp.target is None:
                slot_ri = _group_slot_ri(grp, rows)
                if slot_ri is not None:
                    p_surf = rows[slot_ri].surface
                    for pc in reversed(grp.pieces):
                        if pc.kind == "particle" and pc.slot is not None:
                            pc.cue = "no verb answers " + p_surf
                            break

        base_norm = _norm_en(clause_en)
        swaps = {}
        for slot_ri, variants in swap_specs:
            seen_norms = {base_norm} if base_norm else set()
            kept = []
            for alt, var_clause in variants:
                var_en = (tr.get(var_clause) or "").strip()
                vn = _norm_en(var_en)
                if var_en and vn not in seen_norms:
                    seen_norms.add(vn)
                    kept.append((alt, var_en))
                    if len(kept) >= 2:
                        break
            if kept:
                swaps[slot_ri] = kept

        data = {
            "rows": rows,
            "units": pieces,
            "groups": groups,
            "clause_en": clause_en,
            "swaps": swaps,
        }
        with self._cache_lock:
            if len(self._bridge_cache) > 32:
                self._bridge_cache.clear()
            self._bridge_cache[cache_key] = data
        return data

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
                    # Warm only ichi.moe cards so Sentence Breakdown and Look Up share one cache with zero wasted gtx.
                    self._cards(clause)
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True).start()

    # ---------------- helpers ----------------
    @staticmethod
    def _clause_spans(sentence):
        # Split on sentence-ending delimiters first; keep commas intact up to 120 chars to share one ichi.moe query.
        sent_pieces = []
        start = 0
        for m in re.finditer(r"[。！？!?…\n]+", sentence):
            end = m.end()
            if sentence[start:end].strip():
                sent_pieces.append((start, end))
            start = end
        if start < len(sentence) and sentence[start:].strip():
            sent_pieces.append((start, len(sentence)))

        raw_pieces = []
        for sa, sb in sent_pieces:
            if sb - sa <= 120:
                raw_pieces.append((sa, sb))
                continue
            sub_start = sa
            for m in re.finditer(r"、", sentence[sa:sb]):
                sub_end = sa + m.end()
                if sentence[sub_start:sub_end].strip():
                    raw_pieces.append((sub_start, sub_end))
                sub_start = sub_end
            if sub_start < sb and sentence[sub_start:sb].strip():
                raw_pieces.append((sub_start, sb))

        spans = []
        i = 0
        while i < len(raw_pieces):
            a, b = raw_pieces[i]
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
        return (
            '<div class="ra-head" style="margin-top:4px;opacity:.9;">'
            '{}<span class="ra-jp" style="font-size:calc(1em * var(--ra-jp-scale, 1.05));">{}</span>{}</div>'
        ).format(
            _LABEL.format("context"),
            jp,
            ' → <span class="ra-trans">{}</span>'.format(html.escape(en)) if en else "",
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
            '<div class="ra-head"><b class="ra-jp">{}</b></div>'.format(html.escape(p))
        )
        senses = cards[lo].get("senses") or []
        if senses:
            out.append(
                '<div class="ra-gloss">{}{}</div>'.format(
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
        head = '<b class="ra-jp">{}</b>'.format(head_tok)
        head += _verb_badge_html(_verb_class(c))
        head += _conj_button_html(c)
        if en:
            head += ' → <b class="ra-trans">{}</b>'.format(html.escape(en))
        out.append('<div class="ra-head">{}</div>'.format(head))

        form = self._form_html(c)
        if form:
            out.append(
                '<div class="ra-gloss">{}{}</div>'.format(_LABEL.format("form"), form)
            )
        if c["senses"]:
            label = "base" if (c["conj"] or c["parts"]) else "means"
            out.append(
                '<div class="ra-gloss">{}{}</div>'.format(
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
        head = '<b class="ra-jp">{}</b>'.format(head_html)
        if en:
            head += ' → <b class="ra-trans">{}</b>'.format(html.escape(en))
        out.append('<div class="ra-head">{}</div>'.format(head))

        for c in cards[lo : hi + 1]:
            if _is_particle(c):
                if c.get("senses"):
                    out.append(
                        '<div class="ra-gloss" style="font-size:calc(0.9em * var(--ra-gloss-scale, 1));opacity:.85;"><b>{}</b> — {}</div>'.format(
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
                out.append(
                    '<div class="ra-gloss" style="font-size:calc(0.9em * var(--ra-gloss-scale, 1));">{}</div>'.format(
                        piece
                    )
                )

        out.append(self._context_html(cards, L, R, lo, hi, tr))
        out.append("</div>")
        return "".join(out)

    @staticmethod
    def _rows_jp_html(row_indices, rows, focus_rows):
        parts = []
        for ri in row_indices:
            row = rows[ri]
            under = ri in focus_rows
            if row.card is None:
                surf = _strip_dots_from_gap(row.surface)
                if not surf:
                    continue
                parts.append(_ruby_html(surf, "", underline=under))
            else:
                parts.append(
                    _ruby_html(
                        row.surface,
                        row.card.get("reading", ""),
                        underline=under,
                    )
                )
        return "".join(parts)

    @classmethod
    def _unit_jp_html(cls, unit, rows, focus_rows):
        return cls._rows_jp_html(unit.rows, rows, focus_rows)

    def _render_bridge(self, word, sentence, clause, cards, lo, hi, offset=None):
        """Render top context translation plus 3-column merged-group brackets (Yokogaki) or RTL strip (Tategaki)."""
        writing = self._opt("bridge_writing", BRIDGE_WRITING)
        is_question = self._clause_has_question(clause, sentence)
        main_bar_en = self._main_bar_translation(clause, sentence)
        data = self._bridge(
            clause, cards, is_question=is_question, main_bar_en=main_bar_en
        )
        rows = data["rows"]
        groups = data["groups"]
        swaps = data["swaps"]

        is_full_clause = lo == 0 and hi >= len(cards) - 1
        is_partial = (not is_full_clause) and _strip_punct(word) != _strip_punct(clause)
        sel_text = word
        if is_partial:
            snapped_raw = "".join(c["surface"] for c in cards[lo : hi + 1])
            if _strip_punct(word) != _strip_punct(snapped_raw):
                spans = self._card_spans_in_clause(cards, clause)
                snapped = (
                    clause[spans[lo][0] : spans[hi][1]].strip()
                    if (spans and 0 <= lo <= hi < len(spans))
                    else ""
                )
                sel_text = snapped or snapped_raw
        clause_en = main_bar_en or data["clause_en"]
        sel_en = (
            self._translate([sel_text]).get(sel_text, "").strip() if is_partial else ""
        )
        # Keep raw word as _remember_tts cache key while speaking the clean card-aligned span
        self._remember_tts(
            word, sentence, sel_text if is_partial else clause, offset=offset
        )

        # Suppress wall-of-underlines when inspecting an entire clause; underline only focused sub-tokens.
        if is_full_clause:
            focus_rows = set()
        else:
            focus_rows = {
                ri
                for ri, r in enumerate(rows)
                if r.card_idx is not None and lo <= r.card_idx <= hi
            }
        if is_partial:
            visible_groups = [
                (gi, g)
                for gi, g in enumerate(groups)
                if any(ri in focus_rows for ri in g.rows)
            ]
            if not visible_groups:
                visible_groups = list(enumerate(groups))
        else:
            visible_groups = list(enumerate(groups))

        has_any_en = bool(sel_en if is_partial else clause_en) or any(
            g.merged_en or any(p.en for p in g.pieces) for _, g in visible_groups
        )
        if not has_any_en:
            if lo != hi:
                return self._render_selection(
                    word, sentence, cards, lo, hi, offset=offset
                )
            return self._render_word(word, sentence, cards, lo, offset=offset)

        root_cls = "bc-root bc-tategaki" if writing == "tategaki" else "bc-root"
        toggle_lbl = "Yokogaki" if writing == "tategaki" else "Tategaki"

        out = [self._wrap_open()]
        out.append(
            '<div class="{cls}" data-base-writing="{w}">'
            "<style>"
            ".bc-list{{margin-top:6px;}}"
            ".bc-row{{display:flex;align-items:stretch;gap:10px;padding:5px 4px;border-bottom:1px solid rgba(128,128,128,.12);transition:background .1s;}}"
            ".bc-row:last-child{{border-bottom:none;}}"
            ".bc-row:hover{{background:rgba(128,128,128,.10);border-radius:4px;}}"
            ".bc-tate-head{{display:none;}}"
            ".bc-pieces{{display:table;border-collapse:collapse;flex:0 1 auto;}}"
            ".bc-piece{{display:table-row;}}"
            ".bc-p-jp{{display:table-cell;white-space:nowrap;vertical-align:top;padding:2px 12px 2px 0;font-size:calc(1em * var(--ra-jp-scale, 1.05));}}"
            ".bc-p-en{{display:table-cell;vertical-align:top;padding:2px 0;word-wrap:break-word;font-size:calc(1em * var(--ra-gloss-scale, 1));}}"
            ".bc-piece-prt .bc-p-jp{{padding-left:8px;opacity:.82;font-size:calc(0.94em * var(--ra-jp-scale, 1.05));}}"
            ".bc-piece-prt .bc-p-en{{opacity:.74;font-style:italic;font-size:calc(0.92em * var(--ra-gloss-scale, 1));}}"
            ".bc-merge{{display:flex;align-items:center;gap:6px;margin-left:4px;flex:1 1 130px;min-width:105px;}}"
            ".bc-bracket{{width:7px;align-self:stretch;margin:3px 0;border-right:1.5px solid rgba(128,128,128,.38);border-top:1.5px solid rgba(128,128,128,.3);border-bottom:1.5px solid rgba(128,128,128,.3);border-radius:0 4px 4px 0;flex-shrink:0;}}"
            ".bc-arrow{{opacity:.55;flex-shrink:0;font-size:.92em;}}"
            ".bc-merged-en{{font-weight:600;line-height:1.35;word-wrap:break-word;font-size:calc(1em * var(--ra-trans-scale, 1));}}"
            ".bc-tategaki .bc-row{{display:flex;align-items:stretch;gap:10px;padding:6px 4px;}}"
            ".bc-tategaki .bc-tate-head{{display:flex;align-items:flex-start;justify-content:flex-end;flex:0 0 auto;min-width:3.4em;padding-right:8px;border-right:1px solid rgba(128,128,128,.16);}}"
            # line-height 1.65 prevents ruby overlap across wrapped vertical columns; max-height 7.5em avoids tall narrow poles
            ".bc-tategaki .bc-jp-tok{{writing-mode:vertical-rl;text-orientation:upright;display:inline-block;line-height:1.65;max-height:7.5em;font-size:calc(1em * var(--ra-jp-scale, 1.05));}}"
            ".bc-tategaki .bc-pieces{{display:flex;flex-direction:column;justify-content:center;gap:3px;flex:0 1 auto;}}"
            ".bc-tategaki .bc-p-jp{{display:none;}}"
            ".bc-tategaki .bc-piece{{display:block;}}"
            ".bc-tategaki .bc-p-en{{display:inline;padding:0;}}"
            ".bc-tategaki .bc-piece-prt{{padding-left:8px;}}"
            ".bc-tategaki .bc-piece-prt .bc-p-en{{opacity:.74;font-style:italic;font-size:calc(0.92em * var(--ra-gloss-scale, 1));}}"
            "</style>".format(cls=root_cls, w=html.escape(writing, quote=True))
        )

        toggle_html = (
            '<a href="javascript:void(0)" class="bc-wmode-btn" '
            'onclick="lunabareToggleWriting(this)" '
            'title="Switch between Yokogaki and Tategaki" '
            'style="float:right;margin-right:6px;user-select:none;font-size:11px;'
            "opacity:.62;color:inherit;text-decoration:none;padding:0 4px;"
            'border:1px solid currentColor;border-radius:3px;">{}</a>'.format(
                toggle_lbl
            )
        )

        if is_partial:
            head_jp = _ruby_align_cards(sel_text, cards[lo : hi + 1])
            head_en = (
                ' → <b class="ra-trans">{}</b>'.format(html.escape(sel_en))
                if sel_en
                else ""
            )
            out.append(
                '<div class="ra-head">{}<b class="ra-jp" style="font-size:calc(1.1em * var(--ra-jp-scale, 1.05));">{}</b>{}</div>'.format(
                    toggle_html, head_jp, head_en
                )
            )
            if clause_en:
                out.append(
                    '<div class="ra-head" style="margin-top:2px;font-size:calc(0.88em * var(--ra-header-scale, 1));opacity:.75;">'
                    '{}<span class="ra-jp" style="font-size:calc(1em * var(--ra-jp-scale, 1.05));">{}</span> → <span class="ra-trans">{}</span></div>'.format(
                        _LABEL.format("context"),
                        _ruby_align_cards(clause, cards),
                        html.escape(clause_en),
                    )
                )
        else:
            head_jp = _ruby_align_cards(clause, cards)
            head_en = (
                ' → <b class="ra-trans">{}</b>'.format(html.escape(clause_en))
                if clause_en
                else ""
            )
            out.append(
                '<div class="ra-head">{}{}<span class="ra-jp" style="font-size:calc(1em * var(--ra-jp-scale, 1.05));">{}</span>{}</div>'.format(
                    toggle_html, _LABEL.format("context"), head_jp, head_en
                )
            )

        out.append('<div class="bc-list">')
        for gi, grp in visible_groups:
            target_attr = str(grp.target) if grp.target is not None else ""
            grp_cls = (
                "bc-row bc-grp-merged" if grp.is_merged else "bc-row bc-grp-single"
            )
            tate_jp = self._rows_jp_html(grp.rows, rows, focus_rows)

            piece_htmls = []
            for p in grp.pieces:
                p_cls = "bc-piece bc-piece-prt" if p.kind == "particle" else "bc-piece"
                p_jp = self._unit_jp_html(p, rows, focus_rows)
                en_parts = []
                if p.en:
                    en_parts.append(html.escape(p.en))
                if p.badge_card is not None:
                    en_parts.append(_verb_badge_html(_card_word_class(p.badge_card)))
                    en_parts.append(_conj_button_html(p.badge_card))
                if p.cue:
                    en_parts.append(
                        ' <span style="font-size:.86em;opacity:.68;">({})</span>'.format(
                            html.escape(p.cue)
                        )
                    )
                piece_htmls.append(
                    '<div class="{cls}"><span class="bc-p-jp">{jp}</span>'
                    '<span class="bc-p-en">{en}</span></div>'.format(
                        cls=p_cls, jp=p_jp, en="".join(en_parts)
                    )
                )

            merge_html = ""
            if grp.is_merged and grp.merged_en:
                merge_html = (
                    '<div class="bc-merge">'
                    '<div class="bc-bracket"></div>'
                    '<div class="bc-arrow">→</div>'
                    '<div class="bc-merged-en">{en}</div>'
                    "</div>".format(en=html.escape(grp.merged_en))
                )

            out.append(
                '<div class="{cls}" data-u="{gi}" data-target="{tgt}">'
                '<div class="bc-tate-head"><span class="bc-jp-tok">{tjp}</span></div>'
                '<div class="bc-pieces">{pcs}</div>'
                "{mrg}</div>".format(
                    cls=grp_cls,
                    gi=gi,
                    tgt=target_attr,
                    tjp=tate_jp,
                    pcs="".join(piece_htmls),
                    mrg=merge_html,
                )
            )
        out.append("</div>")

        waiting_groups = [
            g for _, g in visible_groups if g.slot is not None and g.target is None
        ]
        if waiting_groups:
            out.append('<div style="margin-top:6px;font-size:.9em;">')
            for wgrp in waiting_groups:
                slot_ri = _group_slot_ri(wgrp, rows)
                if slot_ri is None:
                    continue
                p = rows[slot_ri].surface
                out.append(
                    "<div>{}{} never reaches a verb</div>".format(
                        _LABEL.format("waiting"), html.escape(p)
                    )
                )
                for alt, var_en in swaps.get(slot_ri, ())[:2]:
                    out.append(
                        '<div style="padding-left:1em;opacity:.85;">with <b>{}</b> → {}</div>'.format(
                            html.escape(alt), html.escape(var_en)
                        )
                    )
            out.append("</div>")

        out.append(
            "<script>"
            "(function(){"
            "var sc=document.currentScript;"
            "var root=(sc&&sc.closest)?sc.closest('.bc-root'):document.querySelector('.bc-root');"
            "if(!root)return;"
            "var base=root.getAttribute('data-base-writing')||'yokogaki';"
            "var prev=localStorage.getItem('lunabare_base_writing');"
            "if(prev!==base){localStorage.setItem('lunabare_base_writing',base);localStorage.removeItem('lunabare_writing');}"
            "function applyW(r,m){"
            "var isT=(m==='tategaki');"
            "r.classList.toggle('bc-tategaki',isT);"
            "var btn=r.querySelector('.bc-wmode-btn');"
            "if(btn)btn.textContent=isT?'Yokogaki':'Tategaki';"
            "}"
            "window.lunabareToggleWriting=function(el){"
            "var r=(el&&el.closest)?el.closest('.bc-root'):root;"
            "var next=r.classList.contains('bc-tategaki')?'yokogaki':'tategaki';"
            "localStorage.setItem('lunabare_writing',next);"
            "applyW(r,next);"
            "};"
            "applyW(root,localStorage.getItem('lunabare_writing')||base);"
            "})();"
            "</script>"
        )
        out.append("</div></div>")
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

        if (
            sentence
            and lo != hi
            and len(cards) > 1
            and not getattr(_BATCH, "on", False)
        ):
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
