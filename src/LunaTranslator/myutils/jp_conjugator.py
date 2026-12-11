from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Dict, List, Optional, Tuple


@dataclass
class ConjugationEntry:
    key: str
    label: str
    plain_jp: str
    plain_reading: str
    polite_jp: str
    polite_reading: str
    english: str


@dataclass
class ConjugationTable:
    lemma: str
    reading: str
    word_class: str
    base_gloss: str
    entries: List[ConjugationEntry] = field(default_factory=list)


# Supported conjugatable classes mapped from ichi.moe / UniDic labels
CONJUGATABLE_CLASSES = ("Godan", "Ichidan", "Suru verb", "Kuru verb", "i-adj")

# Godan ending kana -> (a-row, i-row, e-row, o-row, te-suffix, ta-suffix)
_GODAN_ROWS: Dict[str, Tuple[str, str, str, str, str, str]] = {
    "う": ("わ", "い", "え", "お", "って", "った"),
    "く": ("か", "き", "け", "こ", "いて", "いた"),
    "ぐ": ("が", "ぎ", "げ", "ご", "いで", "いだ"),
    "す": ("さ", "し", "せ", "そ", "して", "した"),
    "つ": ("た", "ち", "て", "と", "って", "った"),
    "ぬ": ("な", "に", "ね", "の", "んで", "んだ"),
    "ぶ": ("ば", "び", "べ", "ぼ", "んで", "んだ"),
    "む": ("ま", "み", "め", "も", "んで", "んだ"),
    "る": ("ら", "り", "れ", "ろ", "って", "った"),
}

# Irregular English verb table: base -> (past, past_participle, third_person, gerund)
_EN_IRREGULAR_VERBS: Dict[str, Tuple[str, str, str, str]] = {
    "arise": ("arose", "arisen", "arises", "arising"),
    "awake": ("awoke", "awoken", "awakes", "awaking"),
    "be": ("was", "been", "is", "being"),
    "bear": ("bore", "borne", "bears", "bearing"),
    "beat": ("beat", "beaten", "beats", "beating"),
    "become": ("became", "become", "becomes", "becoming"),
    "begin": ("began", "begun", "begins", "beginning"),
    "bend": ("bent", "bent", "bends", "bending"),
    "bet": ("bet", "bet", "bets", "betting"),
    "bind": ("bound", "bound", "binds", "binding"),
    "bite": ("bit", "bitten", "bites", "biting"),
    "bleed": ("bled", "bled", "bleeds", "bleeding"),
    "blow": ("blew", "blown", "blows", "blowing"),
    "break": ("broke", "broken", "breaks", "breaking"),
    "bring": ("brought", "brought", "brings", "bringing"),
    "build": ("built", "built", "builds", "building"),
    "burn": ("burned", "burned", "burns", "burning"),
    "burst": ("burst", "burst", "bursts", "bursting"),
    "buy": ("bought", "bought", "buys", "buying"),
    "catch": ("caught", "caught", "catches", "catching"),
    "choose": ("chose", "chosen", "chooses", "choosing"),
    "cling": ("clung", "clung", "clings", "clinging"),
    "come": ("came", "come", "comes", "coming"),
    "cost": ("cost", "cost", "costs", "costing"),
    "creep": ("crept", "crept", "creeps", "creeping"),
    "cut": ("cut", "cut", "cuts", "cutting"),
    "deal": ("dealt", "dealt", "deals", "dealing"),
    "dig": ("dug", "dug", "digs", "digging"),
    "do": ("did", "done", "does", "doing"),
    "draw": ("drew", "drawn", "draws", "drawing"),
    "dream": ("dreamed", "dreamed", "dreams", "dreaming"),
    "drink": ("drank", "drunk", "drinks", "drinking"),
    "drive": ("drove", "driven", "drives", "driving"),
    "eat": ("ate", "eaten", "eats", "eating"),
    "fall": ("fell", "fallen", "falls", "falling"),
    "feed": ("fed", "fed", "feeds", "feeding"),
    "feel": ("felt", "felt", "feels", "feeling"),
    "fight": ("fought", "fought", "fights", "fighting"),
    "find": ("found", "found", "finds", "finding"),
    "flee": ("fled", "fled", "flees", "fleeing"),
    "fling": ("flung", "flung", "flings", "flinging"),
    "fly": ("flew", "flown", "flies", "flying"),
    "forbid": ("forbade", "forbidden", "forbids", "forbidding"),
    "forget": ("forgot", "forgotten", "forgets", "forgetting"),
    "forgive": ("forgave", "forgiven", "forgives", "forgiving"),
    "freeze": ("froze", "frozen", "freezes", "freezing"),
    "get": ("got", "gotten", "gets", "getting"),
    "give": ("gave", "given", "gives", "giving"),
    "go": ("went", "gone", "goes", "going"),
    "grind": ("ground", "ground", "grinds", "grinding"),
    "grow": ("grew", "grown", "grows", "growing"),
    "hang": ("hung", "hung", "hangs", "hanging"),
    "have": ("had", "had", "has", "having"),
    "hear": ("heard", "heard", "hears", "hearing"),
    "hide": ("hid", "hidden", "hides", "hiding"),
    "hit": ("hit", "hit", "hits", "hitting"),
    "hold": ("held", "held", "holds", "holding"),
    "hurt": ("hurt", "hurt", "hurts", "hurting"),
    "keep": ("kept", "kept", "keeps", "keeping"),
    "kneel": ("knelt", "knelt", "kneels", "kneeling"),
    "know": ("knew", "known", "knows", "knowing"),
    "lay": ("laid", "laid", "lays", "laying"),
    "lead": ("led", "led", "leads", "leading"),
    "lean": ("leaned", "leaned", "leans", "leaning"),
    "leap": ("leapt", "leapt", "leaps", "leaping"),
    "learn": ("learned", "learned", "learns", "learning"),
    "leave": ("left", "left", "leaves", "leaving"),
    "lend": ("lent", "lent", "lends", " lending".strip()),
    "let": ("let", "let", "lets", "letting"),
    "lie": ("lay", "lain", "lies", "lying"),
    "light": ("lit", "lit", "lights", "lighting"),
    "lose": ("lost", "lost", "loses", "losing"),
    "make": ("made", "made", "makes", "making"),
    "mean": ("meant", "meant", "means", "meaning"),
    "meet": ("met", "met", "meets", "meeting"),
    "pay": ("paid", "paid", "pays", "paying"),
    "put": ("put", "put", "puts", "putting"),
    "quit": ("quit", "quit", "quits", "quitting"),
    "read": ("read", "read", "reads", "reading"),
    "ride": ("rode", "ridden", "rides", "riding"),
    "ring": ("rang", "rung", "rings", "ringing"),
    "rise": ("rose", "risen", "rises", "rising"),
    "run": ("ran", "run", "runs", "running"),
    "say": ("said", "said", "says", "saying"),
    "see": ("saw", "seen", "sees", "seeing"),
    "seek": ("sought", "sought", "seeks", "seeking"),
    "sell": ("sold", "sold", "sells", "selling"),
    "send": ("sent", "sent", "sends", "sending"),
    "set": ("set", "set", "sets", "setting"),
    "shake": ("shook", "shaken", "shakes", "shaking"),
    "shine": ("shone", "shone", "shines", "shining"),
    "shoot": ("shot", "shot", "shoots", "shooting"),
    "show": ("showed", "shown", "shows", "showing"),
    "shrink": ("shrank", "shrunk", "shrinks", "shrinking"),
    "shut": ("shut", "shut", "shuts", "shutting"),
    "sing": ("sang", "sung", "sings", "singing"),
    "sink": ("sank", "sunk", "sinks", "sinking"),
    "sit": ("sat", "sat", "sits", "sitting"),
    "sleep": ("slept", "slept", "sleeps", "sleeping"),
    "slide": ("slid", "slid", "slides", "sliding"),
    "speak": ("spoke", "spoken", "speaks", "speaking"),
    "spend": ("spent", "spent", "spends", "spending"),
    "spin": ("spun", "spun", "spins", "spinning"),
    "split": ("split", "split", "splits", "splitting"),
    "spread": ("spread", "spread", "spreads", "spreading"),
    "spring": ("sprang", "sprung", "springs", "springing"),
    "stand": ("stood", "stood", "stands", "standing"),
    "steal": ("stole", "stolen", "steals", "stealing"),
    "stick": ("stuck", "stuck", "sticks", "sticking"),
    "sting": ("stung", "stung", "stings", "stinging"),
    "strike": ("struck", "struck", "strikes", "striking"),
    "swear": ("swore", "sworn", "swears", "swearing"),
    "sweep": ("swept", "swept", "sweeps", "sweeping"),
    "swim": ("swam", "swum", "swims", "swimming"),
    "swing": ("swung", "swung", "swings", "swinging"),
    "take": ("took", "taken", "takes", "taking"),
    "teach": ("taught", "taught", "teaches", "teaching"),
    "tear": ("tore", "torn", "tears", "tearing"),
    "tell": ("told", "told", "tells", "telling"),
    "think": ("thought", "thought", "thinks", "thinking"),
    "throw": ("threw", "thrown", "throws", "throwing"),
    "understand": ("understood", "understood", "understands", "understanding"),
    "wake": ("woke", "woken", "wakes", "waking"),
    "wear": ("wore", "worn", "wears", "wearing"),
    "weep": ("wept", "wept", "weeps", "weeping"),
    "win": ("won", "won", "wins", "winning"),
    "wind": ("wound", "wound", "winds", "winding"),
    "withdraw": ("withdrew", "withdrawn", "withdraws", "withdrawing"),
    "write": ("wrote", "written", "writes", "writing"),
}

_PAREN_RE = re.compile(r"\([^)]*\)")
_VOWELS = set("aeiou")
_NO_DOUBLE_CONS = set("wxy")


def is_conjugatable(word_class: str) -> bool:
    return (word_class or "").strip() in CONJUGATABLE_CLASSES


def _extract_primary_gloss(base_gloss: str) -> str:
    if not base_gloss:
        return ""
    first = re.split(r"[;,]", base_gloss, maxsplit=1)[0]
    cleaned = _PAREN_RE.sub("", first)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return ""
    return cleaned[:48].rstrip()


def _is_short_cvc(word: str) -> bool:
    return (
        len(word) >= 3
        and len(word) <= 5
        and word[-1] not in _VOWELS
        and word[-1] not in _NO_DOUBLE_CONS
        and word[-2] in _VOWELS
        and word[-3] not in _VOWELS
    )


def _inflect_regular_verb(verb: str) -> Tuple[str, str, str, str]:
    v = verb.lower()
    if v.endswith("e"):
        past = v + "d"
    elif len(v) >= 2 and v.endswith("y") and v[-2] not in _VOWELS:
        past = v[:-1] + "ied"
    elif _is_short_cvc(v):
        past = v + v[-1] + "ed"
    else:
        past = v + "ed"

    if v.endswith(("s", "sh", "ch", "x", "z", "o")):
        third_s = v + "es"
    elif len(v) >= 2 and v.endswith("y") and v[-2] not in _VOWELS:
        third_s = v[:-1] + "ies"
    else:
        third_s = v + "s"

    if v.endswith("ie"):
        gerund = v[:-2] + "ying"
    elif v.endswith("e") and not v.endswith(("ee", "ye", "oe")):
        gerund = v[:-1] + "ing"
    elif _is_short_cvc(v):
        gerund = v + v[-1] + "ing"
    else:
        gerund = v + "ing"

    return past, past, third_s, gerund


def _inflect_english(base_gloss: str, is_adj: bool = False) -> Dict[str, str]:
    primary = _extract_primary_gloss(base_gloss)
    if not primary:
        if is_adj:
            return {
                "non_past": "~",
                "past": "was ~",
                "negative": "not ~",
                "negative_past": "wasn't ~",
                "te_form": "~ and...",
                "adverbial": "~ly",
                "provisional": "if ~",
                "conditional": "if / when ~",
            }
        return {
            "non_past": "to ~",
            "past": "~ed",
            "negative": "doesn't ~",
            "negative_past": "didn't ~",
            "te_form": "~ing / ~ and...",
            "potential": "can ~",
            "passive": "be ~ed",
            "causative": "make / let ~",
            "causative_passive": "be made to ~",
            "volitional": "let's ~",
            "imperative": "~!",
            "provisional": "if ~",
            "conditional": "if / when ~",
        }

    if is_adj:
        adj = re.sub(r"^to be\s+", "", primary, flags=re.I).strip() or primary
        adv = (
            adj[:-1] + "ily"
            if len(adj) > 2 and adj.endswith("y") and adj[-2] not in _VOWELS
            else adj + "ly"
        )
        return {
            "non_past": adj,
            "past": "was {}".format(adj),
            "negative": "not {}".format(adj),
            "negative_past": "wasn't {}".format(adj),
            "te_form": "{} and...".format(adj),
            "adverbial": adv,
            "provisional": "if {}".format(adj),
            "conditional": "if / when {}".format(adj),
        }

    phrase = re.sub(r"^to\s+", "", primary, flags=re.I).strip() or primary
    parts = phrase.split(" ", 1)
    head = parts[0]
    rest = (" " + parts[1]) if len(parts) > 1 else ""
    head_l = head.lower()
    if head_l in _EN_IRREGULAR_VERBS:
        past, part, _third_s, gerund = _EN_IRREGULAR_VERBS[head_l]
    else:
        past, part, _third_s, gerund = _inflect_regular_verb(head_l)

    return {
        "non_past": "to {}{}".format(head_l, rest),
        "past": "{}{}".format(past, rest),
        "negative": "doesn't {}{}".format(head_l, rest),
        "negative_past": "didn't {}{}".format(head_l, rest),
        "te_form": "{}{} / {}{} and...".format(gerund, rest, head_l, rest),
        "potential": "can {}{}".format(head_l, rest),
        "passive": "be {}{}".format(part, rest),
        "causative": "make / let {}{}".format(head_l, rest),
        "causative_passive": "be made to {}{}".format(head_l, rest),
        "volitional": "let's {}{}".format(head_l, rest),
        "imperative": "{}{}!".format(head_l, rest),
        "provisional": "if {}{}".format(head_l, rest),
        "conditional": "if / when {}{}".format(head_l, rest),
    }


def _conjugate_godan(
    lemma: str, reading: str, en: Dict[str, str]
) -> List[ConjugationEntry]:
    if not lemma or lemma[-1] not in _GODAN_ROWS:
        return []
    stem = lemma[:-1]
    ending = lemma[-1]
    r_stem = reading[:-1] if reading and reading[-1] == ending else reading
    is_iku = lemma == "いく" or lemma.endswith("行く")
    is_aru = lemma in ("ある", "有る", "在る")

    a_row, i_row, e_row, o_row, te_suf, ta_suf = _GODAN_ROWS[ending]
    if is_iku:
        te_suf, ta_suf = "って", "った"

    neg_plain = "ない" if is_aru else stem + a_row + "ない"
    neg_plain_r = "ない" if is_aru else r_stem + a_row + "ない"
    neg_past = "なかった" if is_aru else stem + a_row + "なかった"
    neg_past_r = "なかった" if is_aru else r_stem + a_row + "なかった"

    rows = [
        (
            "non_past",
            "Non-past",
            lemma,
            reading,
            stem + i_row + "ます",
            r_stem + i_row + "ます",
        ),
        (
            "past",
            "Past",
            stem + ta_suf,
            r_stem + ta_suf,
            stem + i_row + "ました",
            r_stem + i_row + "ました",
        ),
        (
            "negative",
            "Negative",
            neg_plain,
            neg_plain_r,
            stem + i_row + "ません",
            r_stem + i_row + "ません",
        ),
        (
            "negative_past",
            "Negative Past",
            neg_past,
            neg_past_r,
            stem + i_row + "ませんでした",
            r_stem + i_row + "ませんでした",
        ),
        (
            "te_form",
            "Te-form",
            stem + te_suf,
            r_stem + te_suf,
            stem + i_row + "まして",
            r_stem + i_row + "まして",
        ),
        (
            "potential",
            "Potential",
            stem + e_row + "る",
            r_stem + e_row + "る",
            stem + e_row + "ます",
            r_stem + e_row + "ます",
        ),
        (
            "passive",
            "Passive",
            stem + a_row + "れる",
            r_stem + a_row + "れる",
            stem + a_row + "れます",
            r_stem + a_row + "れます",
        ),
        (
            "causative",
            "Causative",
            stem + a_row + "せる",
            r_stem + a_row + "せる",
            stem + a_row + "せます",
            r_stem + a_row + "せます",
        ),
        (
            "causative_passive",
            "Causative-Passive",
            stem + a_row + "せられる",
            r_stem + a_row + "せられる",
            stem + a_row + "せられます",
            r_stem + a_row + "せられます",
        ),
        (
            "volitional",
            "Volitional",
            stem + o_row + "う",
            r_stem + o_row + "う",
            stem + i_row + "ましょう",
            r_stem + i_row + "ましょう",
        ),
        (
            "imperative",
            "Imperative",
            stem + e_row,
            r_stem + e_row,
            stem + te_suf + "ください",
            r_stem + te_suf + "ください",
        ),
        (
            "provisional",
            "Provisional (~eba)",
            stem + e_row + "ば",
            r_stem + e_row + "ば",
            stem + i_row + "ますれば",
            r_stem + i_row + "ますれば",
        ),
        (
            "conditional",
            "Conditional (~tara)",
            stem + ta_suf + "ら",
            r_stem + ta_suf + "ら",
            stem + i_row + "ましたら",
            r_stem + i_row + "ましたら",
        ),
    ]
    return [
        ConjugationEntry(k, lbl, p_jp, p_r, pol_jp, pol_r, en.get(k, ""))
        for k, lbl, p_jp, p_r, pol_jp, pol_r in rows
    ]


def _conjugate_ichidan(
    lemma: str, reading: str, en: Dict[str, str]
) -> List[ConjugationEntry]:
    if not lemma or not lemma.endswith("る"):
        return []
    stem = lemma[:-1]
    r_stem = reading[:-1] if reading.endswith("る") else reading

    rows = [
        ("non_past", "Non-past", lemma, reading, stem + "ます", r_stem + "ます"),
        (
            "past",
            "Past",
            stem + "た",
            r_stem + "た",
            stem + "ました",
            r_stem + "ました",
        ),
        (
            "negative",
            "Negative",
            stem + "ない",
            r_stem + "ない",
            stem + "ません",
            r_stem + "ません",
        ),
        (
            "negative_past",
            "Negative Past",
            stem + "なかった",
            r_stem + "なかった",
            stem + "ませんでした",
            r_stem + "ませんでした",
        ),
        (
            "te_form",
            "Te-form",
            stem + "て",
            r_stem + "て",
            stem + "まして",
            r_stem + "まして",
        ),
        (
            "potential",
            "Potential",
            stem + "られる",
            r_stem + "られる",
            stem + "られます",
            r_stem + "られます",
        ),
        (
            "passive",
            "Passive",
            stem + "られる",
            r_stem + "られる",
            stem + "られます",
            r_stem + "られます",
        ),
        (
            "causative",
            "Causative",
            stem + "させる",
            r_stem + "させる",
            stem + "させます",
            r_stem + "させます",
        ),
        (
            "causative_passive",
            "Causative-Passive",
            stem + "させられる",
            r_stem + "させられる",
            stem + "させられます",
            r_stem + "させられます",
        ),
        (
            "volitional",
            "Volitional",
            stem + "よう",
            r_stem + "よう",
            stem + "ましょう",
            r_stem + "ましょう",
        ),
        (
            "imperative",
            "Imperative",
            stem + "ろ",
            r_stem + "ろ",
            stem + "てください",
            r_stem + "てください",
        ),
        (
            "provisional",
            "Provisional (~eba)",
            stem + "れば",
            r_stem + "れば",
            stem + "ますれば",
            r_stem + "ますれば",
        ),
        (
            "conditional",
            "Conditional (~tara)",
            stem + "たら",
            r_stem + "たら",
            stem + "ましたら",
            r_stem + "ましたら",
        ),
    ]
    return [
        ConjugationEntry(k, lbl, p_jp, p_r, pol_jp, pol_r, en.get(k, ""))
        for k, lbl, p_jp, p_r, pol_jp, pol_r in rows
    ]


def _conjugate_suru(
    lemma: str, reading: str, en: Dict[str, str]
) -> List[ConjugationEntry]:
    prefix = lemma[:-2] if lemma.endswith("する") else lemma
    r_prefix = reading[:-2] if reading.endswith("する") else reading

    rows = [
        ("non_past", "Non-past", "する", "します"),
        ("past", "Past", "した", "しました"),
        ("negative", "Negative", "しない", "しません"),
        ("negative_past", "Negative Past", "しなかった", "しませんでした"),
        ("te_form", "Te-form", "して", "しまして"),
        ("potential", "Potential", "できる", "できます"),
        ("passive", "Passive", "される", "されます"),
        ("causative", "Causative", "させる", "させます"),
        ("causative_passive", "Causative-Passive", "させられる", "させられます"),
        ("volitional", "Volitional", "しよう", "しましょう"),
        ("imperative", "Imperative", "しろ", "してください"),
        ("provisional", "Provisional (~eba)", "すれば", "しますれば"),
        ("conditional", "Conditional (~tara)", "したら", "しましたら"),
    ]
    return [
        ConjugationEntry(
            k,
            lbl,
            prefix + plain,
            r_prefix + plain,
            prefix + polite,
            r_prefix + polite,
            en.get(k, ""),
        )
        for k, lbl, plain, polite in rows
    ]


def _conjugate_kuru(
    lemma: str, reading: str, en: Dict[str, str]
) -> List[ConjugationEntry]:
    if lemma.endswith("来る"):
        prefix = lemma[:-2]
        use_kanji = True
    elif lemma.endswith("くる"):
        prefix = lemma[:-2]
        use_kanji = False
    else:
        return []

    r_prefix = reading[:-2] if reading.endswith("くる") else prefix

    rows = [
        ("non_past", "Non-past", "来る", "くる", "来ます", "きます"),
        ("past", "Past", "来た", "きた", "来ました", "きました"),
        ("negative", "Negative", "来ない", "こない", "来ません", "きません"),
        (
            "negative_past",
            "Negative Past",
            "来なかった",
            "こなかった",
            "来ませんでした",
            "きませんでした",
        ),
        ("te_form", "Te-form", "来て", "きて", "来まして", "きまして"),
        ("potential", "Potential", "来られる", "こられる", "来られます", "こられます"),
        ("passive", "Passive", "来られる", "こられる", "来られます", "こられます"),
        ("causative", "Causative", "来させる", "こさせる", "来させます", "こさせます"),
        (
            "causative_passive",
            "Causative-Passive",
            "来させられる",
            "こさせられる",
            "来させられます",
            "こさせられます",
        ),
        ("volitional", "Volitional", "来よう", "こよう", "来ましょう", "きましょう"),
        ("imperative", "Imperative", "来い", "こい", "来てください", "きてください"),
        (
            "provisional",
            "Provisional (~eba)",
            "来れば",
            "くれば",
            "来ますれば",
            "きますれば",
        ),
        (
            "conditional",
            "Conditional (~tara)",
            "来たら",
            "きたら",
            "来ましたら",
            "きましたら",
        ),
    ]
    return [
        ConjugationEntry(
            k,
            lbl,
            prefix + (p_kanji if use_kanji else p_kana),
            r_prefix + p_kana,
            prefix + (pol_kanji if use_kanji else pol_kana),
            r_prefix + pol_kana,
            en.get(k, ""),
        )
        for k, lbl, p_kanji, p_kana, pol_kanji, pol_kana in rows
    ]


def _conjugate_i_adj(
    lemma: str, reading: str, en: Dict[str, str]
) -> List[ConjugationEntry]:
    if not lemma or not lemma.endswith("い"):
        return []
    if lemma in ("いい", "良い", "よい"):
        stem = "よ"
        r_stem = "よ"
    else:
        stem = lemma[:-1]
        r_stem = reading[:-1] if reading.endswith("い") else reading

    rows = [
        ("non_past", "Non-past", lemma, reading, lemma + "です", reading + "です"),
        (
            "past",
            "Past",
            stem + "かった",
            r_stem + "かった",
            stem + "かったです",
            r_stem + "かったです",
        ),
        (
            "negative",
            "Negative",
            stem + "くない",
            r_stem + "くない",
            stem + "くないです",
            r_stem + "くないです",
        ),
        (
            "negative_past",
            "Negative Past",
            stem + "くなかった",
            r_stem + "くなかった",
            stem + "くなかったです",
            r_stem + "くなかったです",
        ),
        (
            "te_form",
            "Te-form",
            stem + "くて",
            r_stem + "くて",
            stem + "くて",
            r_stem + "くて",
        ),
        (
            "adverbial",
            "Adverbial",
            stem + "く",
            r_stem + "く",
            stem + "く",
            r_stem + "く",
        ),
        (
            "provisional",
            "Provisional (~kereba)",
            stem + "ければ",
            r_stem + "ければ",
            stem + "ければ",
            r_stem + "ければ",
        ),
        (
            "conditional",
            "Conditional (~kattara)",
            stem + "かったら",
            r_stem + "かったら",
            stem + "かったら",
            r_stem + "かったら",
        ),
    ]
    return [
        ConjugationEntry(k, lbl, p_jp, p_r, pol_jp, pol_r, en.get(k, ""))
        for k, lbl, p_jp, p_r, pol_jp, pol_r in rows
    ]


def conjugate(
    lemma: str, reading: str, word_class: str, base_gloss: str = ""
) -> Optional[ConjugationTable]:
    lemma = (lemma or "").strip()
    reading = (reading or "").strip() or lemma
    word_class = (word_class or "").strip()
    if not lemma or not is_conjugatable(word_class):
        return None

    en = _inflect_english(base_gloss, is_adj=(word_class == "i-adj"))
    if word_class == "Godan":
        entries = _conjugate_godan(lemma, reading, en)
    elif word_class == "Ichidan":
        entries = _conjugate_ichidan(lemma, reading, en)
    elif word_class == "Suru verb":
        entries = _conjugate_suru(lemma, reading, en)
    elif word_class == "Kuru verb":
        entries = _conjugate_kuru(lemma, reading, en)
    elif word_class == "i-adj":
        entries = _conjugate_i_adj(lemma, reading, en)
    else:
        return None

    if not entries:
        return None
    return ConjugationTable(
        lemma=lemma,
        reading=reading,
        word_class=word_class,
        base_gloss=(base_gloss or "").strip(),
        entries=entries,
    )


_CONJ_PREFIX_KEYS: Tuple[Tuple[str, str], ...] = (
    ("Causative-Passive", "causative_passive"),
    ("Causative", "causative"),
    ("Passive", "passive"),
    ("Potential", "potential"),
    ("Volitional", "volitional"),
    ("Imperative", "imperative"),
    ("Provisional", "provisional"),
    ("Conditional", "conditional"),
    ("Conjunctive", "te_form"),
    ("Adverbial", "adverbial"),
)


def conj_keys_from_card(card: Optional[dict]) -> str:
    if not card or not isinstance(card, dict):
        return ""

    keys: List[str] = []
    has_other_neg = False

    def _collect(node: dict) -> None:
        nonlocal has_other_neg
        for alts in node.get("conj") or ():
            for item in alts:
                if not item:
                    continue
                ctype = item[0] or ""
                neg = bool(item[1]) if len(item) > 1 else False
                if ctype.startswith("Past"):
                    keys.append("negative_past" if neg else "past")
                elif ctype.startswith("Non-past"):
                    keys.append("negative" if neg else "non_past")
                else:
                    matched = False
                    for prefix, key in _CONJ_PREFIX_KEYS:
                        if ctype.startswith(prefix):
                            keys.append(key)
                            matched = True
                            break
                    if neg and (matched or ctype):
                        has_other_neg = True
        for part in node.get("parts") or ():
            if isinstance(part, dict):
                _collect(part)

    _collect(card)

    if has_other_neg and "negative" not in keys and "negative_past" not in keys:
        keys.append("negative")

    ordered = list(dict.fromkeys(keys))
    if any(k != "non_past" for k in ordered):
        ordered = [k for k in ordered if k != "non_past"]
    return ",".join(ordered)


def match_active_forms(
    table: Optional[ConjugationTable], surface: str = "", conj_keys: str = ""
) -> set[str]:
    if table is None or not table.entries:
        return set()

    norm_surface = (surface or "").strip()
    table_keys = {entry.key for entry in table.entries}
    valid_keys = {
        k.strip() for k in (conj_keys or "").split(",") if k.strip() in table_keys
    }

    if norm_surface:
        exact_matches: set[str] = set()
        for entry in table.entries:
            if norm_surface in (
                entry.plain_jp,
                entry.polite_jp,
                entry.plain_reading,
                entry.polite_reading,
            ):
                exact_matches.add(entry.key)
        if exact_matches:
            return exact_matches

    if valid_keys:
        return valid_keys

    if norm_surface:
        best_len = 0
        best_keys: set[str] = set()
        for entry in table.entries:
            for cand in (entry.plain_jp, entry.polite_jp):
                if (
                    cand
                    and len(cand) >= 2
                    and len(cand) < len(norm_surface)
                    and norm_surface.startswith(cand)
                ):
                    if len(cand) > best_len:
                        best_len = len(cand)
                        best_keys = {entry.key}
                    elif len(cand) == best_len:
                        best_keys.add(entry.key)
        if best_keys:
            return best_keys

    return set()
