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
import difflib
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
BRIDGE_MODE = "cascade"  # Default bridging-card mode ("cascade" | "local")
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
_ROLE_NOTES = {
    "noun_link": "links {left} to the next noun",
    "doer_link": "a verb came next, so の marks who does it",
    "nominalizer": 'turns "{left}" into "{right}"',
    "polite_prefix": "",
    "topic": "as for {left}, …",
    "contrast": "contrasts {left} with the rest",
    "topic_target": "as for {left}, to / for …",
    "object": "{left} is what gets …",
    "path": "{left} is the path crossed",
    "target": "links {left} to the verb",
    "outcome": "turns into / becomes {left}",
    "purpose": "in order to {left}",
    "agent": "by {left} (passive)",
    "causee": "makes / lets {left}",
    "place": "{left} is where or how it happens",
    "doer": "{left} is who does it",
    "with_and": "{left} and / with …",
    "or_choice": "{left} or …",
    "embedded_q": "whether {left} …",
    "quote": "{left} is what is said or thought",
    "cond": "when / if {left}, …",
    "conditional": "if / as for {left}, …",
    "source": "starts from {left}",
    "after_te": "after {left}, …",
    "compare": "compared with {left}",
    "until": "up to {left}",
    "also": "{left} also",
    "not_even": "not even {left}",
    "only": "only {left}",
    "but": "contrast; the next part follows",
    "because": "{left} is the reason",
    "list_reason": "and besides / one reason",
    "so_therefore": "so / therefore",
    "copula": "closes {left} as a statement",
    "neg_copula": "is not / isn't it?",
    "conjecture": "probably / right?",
    "adverb": "turns {left} into how it happens",
    "simile_link": "like {left} …",
    "simile_adv": "like / so that {left}",
    "already": "already",
    "anymore": "not anymore",
    "still": "still",
    "not_yet": "not yet",
    "head": "fills: {filled}",
    "ending_agree": "asks for agreement",
    "ending_assert": "asserts it to the listener",
    "ending_question": "turns it into a question",
    "ending_explain": "explains or gives the reason",
    "ending_emph": "adds emphasis",
    "hearsay": "they say / I heard",
    "surprise": "to think that {left}!",
    "prohibit": "don't …",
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
    """One left-column cell: an ichi.moe card or an uncovered gap, in clause reading order."""

    __slots__ = (
        "start",
        "end",
        "surface",
        "card",
        "card_idx",
        "role",
        "src",
        "en",
        "words",
        "note",
    )

    def __init__(self, start, end, surface, card=None, card_idx=None):
        self.start = start
        self.end = end
        self.surface = surface
        self.card = card
        self.card_idx = card_idx
        self.role = "gap"
        self.src = ""
        self.en = ""
        self.words = []  # (word, state) with state in "same" | "ins" | "del" | "carried"
        self.note = ""


class _Block:
    """One bridging card: consecutive rows ending at a slot hand-off or a clause ending."""

    __slots__ = ("rows", "slot", "target", "carried", "handoff")

    def __init__(self, rows):
        self.rows = rows
        self.slot = None
        self.target = None
        self.carried = []
        self.handoff = False


def _mecab_spans(clause, tokens):
    # align MeCab tokens to clause char offsets with a moving cursor (same span rule as _reconcile_cards_with_mecab)
    spans = []
    for tok in tokens or ():
        # skip token when tok.word is empty
        # search clause from cursor for tok.word; skip token when not found
        # append (idx, idx + len(word), tok.wordclass or "", list(tok.info or ())) and advance cursor
        pass
    return spans


def _row_pos(row, spans):
    # gather MeCab spans overlapping row.start..row.end
    # collect pos1 values from span[2] and UniDic category tokens from span[3]
    # track these UniDic categories in pos2:
    #   格助詞, 係助詞, 副助詞, 接続助詞, 終助詞, 準体助詞, 並立助詞, 助動詞, 形状詞, 連体詞
    # return (pos1_set, pos2_set); return two empty sets when no span overlaps
    pass


def _role(rows, i, spans):
    # assign one structural role to rows[i] from UniDic category, clause position, and neighbors
    # lexical subdefinitions (fine prepositions and polysemous verb senses) come from live translation diffs
    # read row, prev non-gap row, next non-gap row, next head row (card + base), and whether any later row is _is_neg
    # read (pos1, pos2) from _row_pos(row, spans)

    # gap, prefixes, and content anchors
    # if row.card is None -> return "gap"
    # if surface is お and (接頭辞 in pos1 or next non-gap row is noun) -> return "polite_prefix"
    # if surface is もう -> return "anymore" when a later row is negative (_is_neg), else "already"
    # if surface is まだ -> return "not_yet" when a later row is negative (_is_neg), else "still"
    # if surface is という -> return "noun_link" when next non-gap row is noun, else "quote"
    # if surface in (こと, もの, もん) and prev non-gap row is pred
    #   if next non-gap row is None or copula (だ/です/だった/でしょう) -> return "ending_explain"
    #   return "nominalizer"
    # if surface is ような or (surface is みたい and next non-gap surface is な) -> return "simile_link"
    # if surface is ように or (surface is みたい and next non-gap row is pred) -> return "simile_adv"
    # if surface is みたい -> return "conjecture"
    # if surface in (じゃない, ではない) -> return "neg_copula"
    # if surface in (だろう, でしょう) -> return "conjecture"
    # if surface is だから -> return "so_therefore"
    # if surface is ですか -> return "ending_question"
    # if _kind(card) in ("pred", "te") and surface is not in copula forms (だ/です/だった/でした/である) -> return "head"
    # if 連体詞 in pos2 or surface in (この, その, あの, こんな, そんな, あんな) -> return "noun_link"
    # if not _is_particle(card) and not (pos1 & {助詞, 助動詞}) -> return "content"

    # の and casual ん
    # if surface in (の, ん) and next non-gap surface in (だ, です, だった, でしょう) -> return "ending_explain"
    # if surface is ん and _is_neg(card) -> return "head"
    # if surface in (の, ん) and (準体助詞 in pos2 or next non-gap surface in (が, を, は, も)) -> return "nominalizer"
    # if surface in (の, ん) and (終助詞 in pos2 or next non-gap row is None)
    #   if trailing gap after row contains "?" or "？" -> return "ending_question"
    #   return "ending_explain"
    # if surface is の and next non-gap row is pred before a later noun -> return "doer_link"
    # if surface in (の, ん) -> return "noun_link"

    # topic, focus, and stacked markers
    # if surface is には -> return "topic_target"
    # if surface is では and prev non-gap row is None -> return "so_therefore"
    # if surface in (とは, なんて) and next non-gap row is None -> return "surprise"
    # if surface in (は, では, とは, からは, なんて)
    #   if an earlier row in the clause already has role "topic" -> return "contrast"
    #   return "topic"
    # if surface is だって
    #   if prev non-gap row is None -> return "because"
    #   if next non-gap row is None -> return "hearsay"
    #   return "also"
    # if surface is って
    #   if next non-gap row is None -> return "hearsay"
    #   if next head base starts with _QUOTE_VERBS -> return "quote"
    #   if next non-gap row is pred -> return "topic"
    #   return "quote"
    # if surface is も -> return "not_even" when a later row is _is_neg, else "also"
    # if surface in (だけ, しか, ばかり) -> return "only"

    # case particles (structural verb-frame subdefinitions)
    # if surface is を
    #   if next head card has _has_conj("Causative") -> return "causee"
    #   if next head base is in _THROUGH_VERBS -> return "path"
    #   return "object"
    # if surface in (に, へ)
    #   if 助動詞 in pos2 or prev row has 形状詞 in pos2 -> return "adverb"
    #   if next head card has _has_conj("Passive") -> return "agent"
    #   if next head card has _has_conj("Causative") -> return "causee"
    #   if prev non-gap row is pred and next head base starts with _MOVE_VERBS -> return "purpose"
    #   if next head base in (なる, 成る, する, 為る) -> return "outcome"
    #   return "target"
    # if surface is で and 助動詞 in pos2 -> return "copula"
    # if surface is で and prev non-gap row is None -> return "so_therefore"
    # if surface is で -> return "place"
    # if surface is が and (接続助詞 in pos2 or prev non-gap row is pred) -> return "but"
    # if surface is が -> return "doer"
    # if surface is と and next head base starts with _QUOTE_VERBS -> return "quote"
    # if surface is と and prev non-gap row has _kind == "adv" -> return "adverb"
    # if surface is と and prev non-gap row is pred -> return "cond"
    # if surface in (と, や, とか) -> return "with_and"
    # if surface is から and prev non-gap row has _kind == "te" -> return "after_te"
    # if surface is から and prev non-gap row is pred or copula -> return "because"
    # if surface is から -> return "source"
    # if surface is より -> return "compare"
    # if surface is まで -> return "until"

    # conjunctions, conditionals, choice, and copulas
    # if surface is し and prev non-gap row is pred or copula -> return "list_reason"
    # if surface is なら -> return "conditional"
    # if surface in (けど, けれど, けれども, のに) -> return "but"
    # if surface is ので -> return "because"
    # if surface is でも -> return "but" when prev non-gap row is None, else "also"
    # if surface in (だ, です, だった, でした, である) -> return "copula"
    # if surface is な and next non-gap row is noun (or 助動詞 in pos2) -> return "noun_link"
    # if surface is か and next non-gap row is not None
    #   if prev non-gap row is pred -> return "embedded_q"
    #   return "or_choice"

    # clause and sentence endings
    # if surface in (ね, よね) -> return "ending_agree"
    # if surface in (よ, ぞ, ぜ) -> return "ending_assert"
    # if surface in (か, かな, かしら) -> return "ending_question"
    # if surface is な and prev non-gap row is dictionary-form pred -> return "prohibit"
    # if surface in (な, わ, さ) -> return "ending_emph"
    # if surface in (んだ, のだ, んです, のです) -> return "ending_explain"

    # fallback for unknown or malformed particles so the row still translates cleanly
    # return "content"
    pass


def _split_rows(clause, cards):
    # walk cards with a moving cursor so joined row surfaces always equal clause exactly
    rows = []
    for idx, card in enumerate(cards):
        # skip card when surface is empty or not found at or after cursor
        # if cursor < found index -> append gap _Row(cursor, found, clause[cursor:found])
        # append card _Row(found, found + len(surface), surface, card=card, card_idx=idx)
        # advance cursor to found + len(surface)
        pass
    # if cursor < len(clause) -> append trailing gap _Row(cursor, len(clause), clause[cursor:])
    return rows


def _blocks(rows):
    # group reading-order rows into bridging cards without duplicating any Japanese
    blocks = []
    for i, row in enumerate(rows):
        # open a new _Block when none is open and append row index i
        # keep modifiers (noun_link, doer_link, nominalizer, simile_link, polite_prefix, content, already, anymore, still, not_yet, adverb) open
        # keep stacked particles inside one block when next non-gap row is also a slot or handoff role
        # if row.role in _SLOT_ROLES and next non-gap row does not extend the particle stack
        #   set block.slot = row.role and close block
        # if row.role in _HANDOFF_ROLES
        #   set block.handoff = True and close block
        # if row.role == "gap" and row.surface contains any of "、。！？!?"
        #   close block
        # keep trailing copula, neg_copula, conjecture, hearsay, surprise, and ending rows attached to the head block before them
        pass
    # flush any open trailing block
    # merge gap-only blocks into the preceding block; drop empty blocks
    return blocks


def _attach(blocks, rows):
    # locate head blocks: every block index containing at least one row with role == "head"
    for bi, block in enumerate(blocks):
        # skip block when block.slot is None
        # if block.slot in ("topic", "contrast", "topic_target")
        # pick the last head block index > bi in this clause (main predicate)
        # else
        # pick the first head block index > bi in this clause
        # if no head block exists after bi -> leave block.target = None (still waiting)
        # else -> set block.target = target_idx and append bi to blocks[target_idx].carried
        pass


def _row_sources(clause, rows, blocks, mode):
    # compute row.src (the Japanese substring each row translates) for "local" or "cascade" mode
    for bi, block in enumerate(blocks):
        # in "local" mode -> span_start = rows[block.rows[0]].start
        # in "cascade" mode -> walk block.carried transitively to the earliest carried block's first row start
        for ri in block.rows:
            # if rows[ri].role == "gap" -> copy previous row's src in this block (or "")
            # else -> set rows[ri].src = clause[span_start : rows[ri].end] stripped of trailing 、 and spaces
            pass


def _word_diff(prev_en, en):
    # tokenize prev_en and en on whitespace; compare lowercase tokens stripped of edge punctuation
    # run difflib.SequenceMatcher(a=prev_norm, b=en_norm, autojunk=False)
    # if prev_en is empty -> return every word in en as (word, "ins")
    # equal opcodes -> emit words from en as "same"
    # insert opcodes -> emit words from en as "ins"
    # delete opcodes -> emit words from prev_en as "del"
    # replace opcodes -> emit deleted words from prev_en as "del", then inserted words from en as "ins"
    # return list of (word, state)
    pass


def _note(rows, ri, blocks, bi, mode):
    # build the concise live-word note shown beneath row ri's English
    # look up template in _ROLE_NOTES by rows[ri].role; return "" when absent
    # compute {left}: English of nearest earlier non-gap row in the same block with trailing " …" stripped
    # compute {right}: rows[ri].en with trailing " …" stripped
    # compute {filled}: final English of each block in blocks[bi].carried joined with " · "
    # format template safely; skip empty {filled} on head rows with no carried slots
    # if rows[ri].role == "head" and _is_neg(rows[ri].card) -> append "; ない flips it to negative"
    # if ri is the closing slot row of blocks[bi]
    # if mode == "local" and blocks[bi].target is not None
    # look up {recv}: English of the first head row in blocks[target]
    # append " — waits for: {recv}"
    # if blocks[bi].target is None -> append " — nothing receives it yet"
    # return final note string
    pass


def _swap_variants(clause, rows, blocks):
    # generate particle-swap clauses for slots still waiting at clause end (max 2 waiting slots)
    out = []
    for bi, block in enumerate(blocks):
        # skip when block.target is not None or block.slot not in _SWAP_ELIGIBLE_ROLES
        # take slot row index = last non-gap row in block.rows and its surface p
        # for alt in _SWAP_PARTICLES skipping p: splice alt into clause at row.start..row.end
        # append (slot_ri, list of (alt, swapped_clause))
        # stop after 2 waiting slots so the translation batch stays bounded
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
        # initialize self._mecab_cache = {} and self._bridge_cache = {} for bridging-card reuse

    def _opt(self, key, default):
        cfg = self.rawconfig if isinstance(self.rawconfig, dict) else {}
        raw = cfg.get(key, default)
        if raw is None:
            raw = default
        # if key == "bridge_mode" -> return "local" when raw == "local", else "cascade"
        # if key == "bridge_writing" -> return "tategaki" when raw == "tategaki", else "yokogaki"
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
            # include self._opt("bridge_mode", BRIDGE_MODE), self._opt("bridge_writing", BRIDGE_WRITING),
            # and bool(getattr(_BATCH, "on", False)) so interactive modes and batch-rendered blocks never collide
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
        # mark current thread as a Sentence Breakdown batch caller so search() emits compact block HTML
        # save previous getattr(_BATCH, "on", False), set _BATCH.on = True, yield, restore in finally
        yield

    def _mecab_tokens(self, clause):
        # return cached tokens from self._mecab_cache under self._cache_lock when present
        # look up gobject.base.mecab_ the same way _reconcile_cards_with_mecab does
        # call mecab_inst.safeparse(clause); return [] when MeCab is unavailable or raises
        # clear _mecab_cache when len > 32, store clause -> tokens, and return tokens
        pass

    def _translate_batch(self, texts):
        """Translate many short strings in as few gtx requests as possible, with cache."""
        # dedupe non-empty texts in order; serve hits from self._tr_cache under self._cache_lock
        # pack misses into newline-joined groups capped at 1500 URL-encoded chars each (gtx GET URL limit)
        # run one _gtx call per group on parallel daemon threads and join each with a 5 second timeout
        # split each group result on "\n"; if line count matches group length, map line k to text k
        # if line count mismatches or result is empty -> fall back to self._translate(group) for that group
        # store non-empty results in self._tr_cache (clear when len > 256) and return dict text -> English
        pass

    def _bridge(self, clause, cards, mode):
        """Build bridging-card data for one clause: rows, blocks, live English, diffs, and swaps."""
        # return cached dict from self._bridge_cache keyed (clause, mode) under self._cache_lock when present

        # build clause structure
        # rows = _split_rows(clause, cards)
        # spans = _mecab_spans(clause, self._mecab_tokens(clause))
        # set row.role = _role(rows, i, spans) for every row index i
        # blocks = _blocks(rows); _attach(blocks, rows); _row_sources(clause, rows, blocks, mode)
        # swap_specs = _swap_variants(clause, rows, blocks)

        # fetch translations in one _translate_batch call: clause + all row.src + all swap clauses
        # clause_en = tr.get(clause, "")

        # fill per-row English and diffs
        for bi, block in enumerate([]):
            # prev_en starts empty for each block
            # if mode == "cascade" and block.carried
            # seed prev_en with carried blocks' final English joined by a single space
            # mark carried tokens matched as "same" in the first head row as state "carried"
            for ri in block.rows:
                # gap rows copy prev_en and leave words empty
                # card rows set row.en = tr.get(row.src, "") and row.words = _word_diff(prev_en, row.en)
                # advance prev_en = row.en when row.en is non-empty
                pass
        # set row.note = _note(rows, ri, blocks, bi, mode) for every row in every block
        # filter swap_specs to variants whose translated English differs from clause_en (max 2 per waiting slot)
        # store result dict {rows, blocks, clause_en, swaps} in _bridge_cache (clear when len > 32) and return it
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
                    # if cards and self._prefetch_gen == my_gen -> warm self._bridge(clause, cards, self._opt("bridge_mode", BRIDGE_MODE))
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
        # fallback renderer for isolated particle lookups (no multi-card clause or batch_render active)
        # remove all _particle_info() calls and canned textbook prose
        # build context_text from self._window(cards, lo, hi, particle=p) and translate [context_text]
        # call self._remember_tts(word, sentence, context_text or p, offset=offset)
        # render headword p (bold 1.15em) + _senses_html(cards[lo]["senses"], limit=2) + _context_html
        pass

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
        # fallback renderer for multi-card selections when batch_render is active or bridging is unavailable
        # keep head_html = _ruby_align_cards(word, cards[lo : hi + 1]) + " → " + bold en
        # iterate cards[lo..hi]: render _form_html + _verb_badge_html + _conj_button_html for verbs/inflected cards
        # drop canned _particle_info() rows; for particles show _senses_html(c["senses"], limit=1) only if present
        # append _context_html(cards, L, R, lo, hi, tr) and close wrapper
        pass

    def _render_bridge(self, word, sentence, clause, cards, lo, hi, offset=None):
        """Render clause-top context translation plus reading-order bridging cards without duplicate left text."""
        # mode = self._opt("bridge_mode", BRIDGE_MODE)
        # writing = self._opt("bridge_writing", BRIDGE_WRITING)
        # data = self._bridge(clause, cards, mode)
        # call self._remember_tts(word, sentence, clause, offset=offset)
        # if clause_en and all row.en are empty -> fall back to _render_word or _render_selection

        # compute focus_rows = {ri | rows[ri].card_idx in lo..hi}
        # compute focus_blocks = blocks containing a focus row; in "cascade" mode also add each focus block's target

        out = [self._wrap_open()]
        # wrap bridging output in <div class="bc-root [bc-tategaki]" data-base-writing="{writing}">
        # embed scoped <style>:
        #   details[open]>summary .bc-jp{display:none} so open cards never duplicate Japanese
        #   .bc-tategaki .bc-jp-tok{writing-mode:vertical-rl;text-orientation:upright;line-height:1.35;display:inline-block}
        #     so Tategaki rotates ONLY the leftmost column's Japanese kanji/hiragana tokens while keeping English,
        #     verb badges, [Conjugations], notes, and card rows horizontal
        # render top context header pinned first:
        #   _LABEL.format("context") + _ruby_align_cards(clause, cards) + (" → <b>clause_en</b>" if clause_en)
        #   plus an inline toggle link labeled "Tategaki" / "Yokogaki" (next to top controls) that toggles
        #   .bc-tategaki on .bc-root and persists via localStorage key "lunabare_writing" (reset on data-base-writing change)

        for bi, block in enumerate([]):
            # render each block as <details> (open attribute set when bi in focus_blocks, collapsed otherwise)
            # style block with 6px top margin, 2px solid left accent rail, 6px left padding
            # summary line (clickable cursor): <span class="bc-jp">joined _ruby_html of block rows</span>
            #   followed by " → " + block's final English (plain weight)
            # in "cascade" mode when block.carried is non-empty
            #   render dim carry-in line (opacity .55, font-size .85em): "carries in: " + carried final English joined by " · "
            # render 2-column table (width 100%, border-collapse) that reflows English to popup width without horizontal scroll
            for ri in block.rows:
                # left cell (white-space nowrap, vertical-align top, right padding 10px):
                #   <span class="bc-jp-tok">_ruby_html(row.surface, card reading, underline=(ri in focus_rows))</span>
                # right cell (width 100%, word-wrap break-word):
                #   gap rows -> leave empty
                #   card rows -> render row.words: "ins" as <b>, "del" as <s style="opacity:.6">,
                #     "carried" as <span style="opacity:.55">, "same" plain (all html-escaped)
                #   for head/verb rows append _verb_badge_html(_verb_class(card)) and _conj_button_html(card)
                #     inline after the English so badges and buttons stay horizontal in Tategaki mode
                #   if ri is the block's slot row and block.slot is open -> append " …"
                #   if row.note is non-empty -> second line inside right cell (.85em, opacity .72)
                #   if ri in focus_rows and card has _form_html or senses -> subtle subline (.82em, opacity .68)
                #     with form chain and concise gloss (_senses_html(card["senses"], limit=1))
                pass

        # footer "waiting" section (rendered only when at least one block has block.slot and block.target is None)
        # for each waiting block: render _LABEL.format("waiting") + block's final English + " — nothing receives it"
        # underneath each waiting block with swaps: render up to 2 lines "with {alt} → {variant_en}" (.88em, opacity .85)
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

        # route interactive lookups with sentence context and >1 card to bridging cards
        # if sentence and len(cards) > 1 and not getattr(_BATCH, "on", False)
        # return self._render_bridge(word, sentence, clause, cards, lo, hi, offset=offset)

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
