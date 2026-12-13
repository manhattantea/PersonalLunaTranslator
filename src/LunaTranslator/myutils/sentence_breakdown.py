from __future__ import annotations

import contextlib
from dataclasses import dataclass, field, replace
import inspect
import os
import re
import threading
from traceback import print_exc
from typing import Callable, List, Optional, Tuple
import unicodedata
import gobject
from cishu import jpdb as jpdb_cishu
from cishu.selfbuild import Cishu as SelfbuildCishu
from myutils.config import globalconfig
from myutils import jp_conjugator
from myutils.mecab import _base as MecabBase, castkata2hira
from sometypes import WordSegResult


_CISHU_LOCK = threading.Lock()

# Match one sentence segment plus optional trailing delimiters and closing quotes
_SENTENCE_SEG_RE = re.compile(r"[^。！？!?…\n]+(?:[。！？!?…\n]+[」』）】）》\"']*)?")
_SUBCLAUSE_SPLIT_RE = re.compile(r"(?<=、)")
_TRAILING_DELIM_RE = re.compile(r"[、。！？!?…\s]+$")
_LEADING_DELIM_RE = re.compile(r"^[、。！？!?…\s]+")
_CLOSING_QUOTES = ("」", "』", "）", "】", "》", ")", '"', "'")
_OPENING_QUOTES = ("「", "『", "（", "【", "《", "(", '"', "'")
_FINAL_PARTICLES = {
    "ね",
    "よ",
    "か",
    "かな",
    "な",
    "ぞ",
    "ぜ",
    "わ",
    "さ",
    "よね",
    "の",
}
_FALLBACK_PARTICLES = {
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
    "すら",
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
}
_AUX_VERBS = {
    "いる",
    "い",
    "くる",
    "こ",
    "しまう",
    "しまっ",
    "おく",
    "おい",
    "ある",
    "あっ",
}


@dataclass
class PhraseBlock:
    text: str
    sentence: str
    tokens: List[WordSegResult] = field(default_factory=list)
    ruby_html: str = ""
    cishu_html: str = ""
    loading: bool = True
    is_fallback: bool = False


@dataclass
class TokenCard:
    surface: str
    reading: str = ""
    surface_reading: str = ""
    ambiguous_reading: bool = False
    ruby_html: str = ""
    prototype: str = ""
    pos_kind: str = "other"  # verb | noun | adj | adv | particle | other
    pos_label: str = ""
    verb_class: str = ""
    gloss: str = ""
    form_chain: str = ""
    conj_keys: str = ""
    conjugatable: bool = False
    loading: bool = True


@dataclass
class SentenceBreakdown:
    sentence: str
    ruby_html: str = ""
    tokens: List[WordSegResult] = field(default_factory=list)
    blocks: List[PhraseBlock] = field(default_factory=list)
    token_cards: List[TokenCard] = field(default_factory=list)


def _strip_outer_quotes(s: str) -> str:
    s = s.strip()
    while len(s) >= 2 and s[0] in _OPENING_QUOTES and s[-1] in _CLOSING_QUOTES:
        idx = _OPENING_QUOTES.index(s[0])
        if s[-1] != _CLOSING_QUOTES[idx]:
            break
        s = s[1:-1].strip()
    return s


def split_sentences(text: str) -> List[str]:
    if not text or not text.strip():
        return []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()

    sentences: List[str] = []
    for line in normalized.split("\n"):
        line = _strip_outer_quotes(line.strip())
        if not line:
            continue
        for m in _SENTENCE_SEG_RE.finditer(line):
            raw = m.group(0).strip()
            cleaned = _TRAILING_DELIM_RE.sub("", _LEADING_DELIM_RE.sub("", raw)).strip()
            cleaned = _strip_outer_quotes(cleaned)
            cleaned = _TRAILING_DELIM_RE.sub(
                "", _LEADING_DELIM_RE.sub("", cleaned)
            ).strip()
            if not cleaned or all(
                ch in _OPENING_QUOTES or ch in _CLOSING_QUOTES for ch in cleaned
            ):
                continue
            if (
                sentences
                and len(re.sub(r"[、。！？!?…「」『』（）()\s]", "", cleaned)) < 5
                and raw[0] in _CLOSING_QUOTES
            ):
                sentences[-1] = sentences[-1] + cleaned
                continue
            sentences.append(cleaned)

    if not sentences and normalized:
        sentences.append(_TRAILING_DELIM_RE.sub("", normalized).strip() or normalized)
    return sentences


def _split_subclauses(sentence: str) -> List[str]:
    """Keep sentences up to 120 chars intact so Sentence Breakdown and readingaid share one ichi.moe query."""
    cleaned_full = _TRAILING_DELIM_RE.sub("", (sentence or "").strip())
    if not cleaned_full:
        return []
    if len(cleaned_full) <= 120:
        return [cleaned_full]
    pieces = [p for p in _SUBCLAUSE_SPLIT_RE.split(cleaned_full) if p.strip()]
    if len(pieces) <= 1:
        return [cleaned_full]
    merged: List[str] = []
    i = 0
    while i < len(pieces):
        cur = pieces[i]
        if len(re.sub(r"[、。！？!?…\s]", "", cur)) < 5 and i + 1 < len(pieces):
            cur += pieces[i + 1]
            i += 2
        else:
            i += 1
        cleaned = _TRAILING_DELIM_RE.sub("", cur.strip())
        if cleaned:
            merged.append(cleaned)
    return merged or [cleaned_full]


def _token_is_delim(tok: WordSegResult) -> bool:
    return bool(tok.isdeli) or tok.wordclass in ("補助記号", "記号", "空白")


def _token_info_set(tok: WordSegResult) -> set:
    info = tok.info
    if isinstance(info, (list, tuple, set)):
        return set(info)
    return set()


def _token_pos_kind(tok: WordSegResult) -> str:
    if _token_is_delim(tok):
        return "delim"
    wc = tok.wordclass or ""
    info = _token_info_set(tok)
    if wc in ("名詞", "代名詞", "接頭辞", "接尾辞"):
        return "noun"
    if wc in ("動詞", "形容詞", "形状詞"):
        if "非自立可能" in info or (wc == "動詞" and tok.word in _AUX_VERBS):
            return "aux"
        return "pred"
    if wc == "助動詞":
        return "aux"
    if wc == "助詞":
        if "接続助詞" in info and tok.word in ("て", "で"):
            return "aux"
        return "prt"
    if wc in ("副詞", "連体詞", "接続詞", "感動詞"):
        return "adv"
    return "noun"


def tokenize_with_mecab(sentence: str) -> List[WordSegResult]:
    """Must be called from the main thread: NativeUtils.mecab shares an unsynchronized C tagger."""
    if not sentence:
        return []
    base = getattr(gobject, "base", None)
    mecab_inst = getattr(base, "mecab_", None) if base is not None else None
    if mecab_inst is None:
        return []
    try:
        return mecab_inst.safeparse(sentence) or []
    except Exception:
        print_exc()
        return []


def _contains_kanji(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if (
            0x4E00 <= code <= 0x9FFF
            or 0x3400 <= code <= 0x4DBF
            or 0xF900 <= code <= 0xFAFF
            or code == 0x3005
        ):
            return True
    return False


# <~>
# Formats kanji-run-only furigana HTML for a single token so okurigana never sits under
# ruby tags (e.g. 持っ -> <ruby>持<rt>も</rt></ruby>っ instead of <ruby>持っ<rt>もっ</rt></ruby>),
# matching readingaid._ruby_html across the sentence header and token cards.
# <~>
def _token_kanji_ruby_html(word: str, reading: str) -> str:
    # strip reading; if empty, equals word, or word has no kanji, return html-escaped word
    # split word into alternating [run_text, is_kanji] runs using _contains_kanji
    # count kanji runs; if <= 8:
    # build regex pattern where kanji runs match "(.+?)" and non-kanji runs match literal hiragana-normalized run_text
    # run fullmatch against hiragana-normalized reading
    # if matched:
    # emit <ruby>escaped_kanji<rt>escaped_reading_slice</rt></ruby> for kanji runs and escaped_text for kana runs
    # return joined HTML
    # fallback: return <ruby>escaped_word<rt>escaped_reading</rt></ruby>
    pass


def make_ruby_html(tokens: List[WordSegResult]) -> str:
    if not tokens:
        return ""
    kana_only_mode = globalconfig.get("hira_vis_type", 0) in (0, 1)
    # <~>
    # Uses kanji-run-only ruby alignment in hiragana/katakana modes so sentence-header
    # furigana matches token-card and Ichimoe Sentence Context furigana without okurigana drift.
    # Falls back to MecabBase.makerubyhtml for romaji mode (hira_vis_type == 2).
    # <~>
    # if kana_only_mode:
    # convert each token's kana via castkata2hira (mode 0) or casthira2kata (mode 1)
    # for tokens with kanji and non-empty visible kana, render via _token_kanji_ruby_html(word, target_kana)
    # for kana-only / hidden-kana tokens, emit html-escaped token word
    # return joined HTML (or "" if no token produced ruby)
    # Clone because MecabBase.parseastarget mutates .kana and .hidekana in place
    cloned = [
        WordSegResult(
            t.word,
            kana="" if (kana_only_mode and not _contains_kanji(t.word)) else t.kana,
            isdeli=t.isdeli,
            wordclass=t.wordclass,
            prototype=t._prototype,
            donthighlight=t.donthighlight,
            hidekana=t.hidekana or (kana_only_mode and not _contains_kanji(t.word)),
            info=t.info,
            isshit=t.isshit,
            specialinfo=t.specialinfo,
        )
        for t in tokens
    ]
    try:
        return MecabBase.makerubyhtml(cloned)
    except Exception:
        return ""


def _group_ends_with_non_final_particle(toks: List[WordSegResult]) -> bool:
    if not toks:
        return False
    last = toks[-1]
    if _token_pos_kind(last) != "prt":
        return False
    info = _token_info_set(last)
    if "終助詞" in info or last.word in _FINAL_PARTICLES:
        return False
    return True


def _is_adverbial_na_adj(toks: List[WordSegResult]) -> bool:
    """Detect UniDic 形状詞 + に/な (e.g. 完全に, 静かな) which modifies the following head."""
    if len(toks) < 2:
        return False
    return (
        toks[0].wordclass == "形状詞"
        and toks[-1].word in ("に", "な")
        and toks[-1].wordclass in ("助動詞", "助詞")
    )


def chunk_with_mecab(
    sentence: str, tokens: List[WordSegResult]
) -> List[Tuple[str, List[WordSegResult]]]:
    if not tokens:
        return [(sentence, [])] if sentence else []

    # Phase 1: assemble atomic bunsetsu groups separated by hard comma breaks
    groups: List[Optional[Tuple[str, List[WordSegResult]]]] = []
    cur_kind: Optional[str] = None
    cur_toks: List[WordSegResult] = []

    def _flush():
        nonlocal cur_kind, cur_toks
        if cur_toks and cur_kind:
            kind = "adv_phrase" if _is_adverbial_na_adj(cur_toks) else cur_kind
            groups.append((kind, cur_toks))
        cur_kind = None
        cur_toks = []

    for tok in tokens:
        if _token_is_delim(tok):
            _flush()
            if tok.word in (",", "、"):
                groups.append(None)
            continue

        kind = _token_pos_kind(tok)
        if not cur_toks:
            if kind == "noun":
                cur_kind = "noun_phrase"
            elif kind in ("pred", "aux"):
                cur_kind = "pred_phrase"
            elif kind == "adv":
                cur_kind = "adv_phrase"
            else:
                cur_kind = "noun_phrase"
            cur_toks = [tok]
            continue

        prev_tok = cur_toks[-1]
        prev_kind = _token_pos_kind(prev_tok)

        if kind == "aux" and cur_kind in ("pred_phrase", "noun_phrase"):
            cur_toks.append(tok)
            if not _is_adverbial_na_adj(cur_toks):
                cur_kind = "pred_phrase"
        elif (
            kind == "noun"
            and cur_kind == "noun_phrase"
            and (prev_kind == "noun" or prev_tok.word == "の")
        ):
            cur_toks.append(tok)
        elif kind == "prt":
            cur_toks.append(tok)
        else:
            _flush()
            if kind == "noun":
                cur_kind = "noun_phrase"
            elif kind in ("pred", "aux"):
                cur_kind = "pred_phrase"
            elif kind == "adv":
                cur_kind = "adv_phrase"
            else:
                cur_kind = "noun_phrase"
            cur_toks = [tok]

    _flush()

    # Phase 2: merge modifier groups leftward into their governing head (mirrors selfbuild_cishu._window)
    merged: List[List[WordSegResult]] = []
    pending_mods: List[Tuple[str, List[WordSegResult]]] = []

    def _flush_pending():
        nonlocal pending_mods
        if pending_mods:
            combined: List[WordSegResult] = []
            for _, toks in pending_mods:
                combined.extend(toks)
            merged.append(combined)
            pending_mods = []

    for group in groups:
        if group is None:
            _flush_pending()
            continue

        g_kind, g_toks = group
        if g_kind == "noun_phrase" and _group_ends_with_non_final_particle(g_toks):
            if len(pending_mods) >= 3:
                _flush_pending()
            pending_mods.append((g_kind, g_toks))
        elif g_kind == "adv_phrase":
            if len(pending_mods) >= 3:
                _flush_pending()
            pending_mods.append((g_kind, g_toks))
        elif g_kind == "pred_phrase":
            combined: List[WordSegResult] = []
            for _, toks in pending_mods:
                combined.extend(toks)
            combined.extend(g_toks)
            merged.append(combined)
            pending_mods = []
        else:
            if pending_mods and pending_mods[-1][0] == "adv_phrase":
                combined = []
                for _, toks in pending_mods:
                    combined.extend(toks)
                combined.extend(g_toks)
                merged.append(combined)
                pending_mods = []
            else:
                _flush_pending()
                merged.append(list(g_toks))

    _flush_pending()

    out: List[Tuple[str, List[WordSegResult]]] = []
    for toks in merged:
        text = "".join(t.word for t in toks)
        if text:
            out.append((text, toks))
    return out


def _align_tokens_to_spans(
    sentence: str, block_texts: List[str], mecab_tokens: List[WordSegResult]
) -> List[Tuple[str, List[WordSegResult]]]:
    token_spans: List[Tuple[int, int, WordSegResult]] = []
    pos = 0
    for tok in mecab_tokens:
        idx = sentence.find(tok.word, pos) if tok.word else -1
        if idx >= 0:
            end = idx + len(tok.word)
            token_spans.append((idx, end, tok))
            pos = end
        else:
            token_spans.append((pos, pos + len(tok.word), tok))
            pos += len(tok.word)

    aligned: List[Tuple[str, List[WordSegResult]]] = []
    cursor = 0
    for block_text in block_texts:
        match_start = sentence.find(block_text, cursor) if block_text else -1
        if match_start < 0 and block_text:
            match_start = sentence.find(block_text)
        if match_start >= 0:
            match_end = match_start + len(block_text)
            matched = [
                tok for a, b, tok in token_spans if a < match_end and b > match_start
            ]
            cursor = max(cursor, match_end)
            aligned.append((block_text, matched))
        else:
            aligned.append((block_text, []))
    return aligned


# <~>
# Fetches ichi.moe cards for a subclause under _CISHU_LOCK and reconciles them against
# UniDic-MeCab tokens (homograph readings + proper-noun/honorific split repair). Shared
# by both vertical token cards and classic phrase blocks so both modes see identical cards.
# <~>
def _fetch_reconciled_cards(
    sub_text: str,
    cishu_internal,
    sub_toks: List[WordSegResult],
) -> list:
    # guard: if cishu_internal lacks _cards, return []
    # fetch cards = cishu_internal._cards(sub_text) inside _CISHU_LOCK (catch Exception -> print_exc, return [])
    # if cards is empty, return []
    # resolve _reconcile_cards_with_mecab from cishu_internal's module
    # if callable and sub_toks is non-empty:
    # call reconcile_fn(sub_text, cards, mecab_tokens=sub_toks) inside try/except (log on error, keep raw cards)
    # return cards
    return []


def chunk_with_cishu_windows(
    sentence: str,
    cishu_internal,
    mecab_tokens: List[WordSegResult],
    reconciled_cards: Optional[list] = None,
) -> List[Tuple[str, List[WordSegResult]]]:
    if not hasattr(cishu_internal, "_cards") or not hasattr(cishu_internal, "_window"):
        return chunk_with_mecab(sentence, mecab_tokens)

    # <~>
    # Reuses pre-fetched reconciled cards when supplied by analyze_hooked_text (or fetches via
    # _fetch_reconciled_cards) so classic phrase blocks benefit from MeCab homograph and
    # character-name reconciliation instead of using raw un-reconciled ichi.moe cards.
    # <~>
    # if reconciled_cards is not None: use reconciled_cards directly
    # else: fetch cards via _fetch_reconciled_cards(sentence, cishu_internal, mecab_tokens)
    cards = reconciled_cards if reconciled_cards is not None else []

    if not cards:
        return chunk_with_mecab(sentence, mecab_tokens)

    mod = inspect.getmodule(type(cishu_internal))
    is_particle_fn = getattr(mod, "_is_particle", None)
    n = len(cards)

    candidates: List[Tuple[int, int]] = []
    for idx, card in enumerate(cards):
        is_prt = (
            bool(is_particle_fn(card))
            if callable(is_particle_fn)
            else (card.get("surface", "") in _FALLBACK_PARTICLES)
        )
        try:
            lo, hi = cishu_internal._window(
                cards, idx, idx, particle=card["surface"] if is_prt else None
            )
        except Exception:
            lo, hi = idx, idx
        lo = max(0, min(n - 1, lo))
        hi = max(lo, min(n - 1, hi))
        candidates.append((lo, hi))

    # Greedy maximal non-overlapping interval cover: widest span first, leftmost tie-break
    unique_sorted = sorted(
        set(candidates), key=lambda span: (-(span[1] - span[0]), span[0])
    )
    chosen_spans: List[Tuple[int, int]] = []
    for lo, hi in unique_sorted:
        if any(not (hi < a or lo > b) for a, b in chosen_spans):
            continue
        chosen_spans.append((lo, hi))

    covered = [False] * n
    for lo, hi in chosen_spans:
        for i in range(lo, hi + 1):
            covered[i] = True

    i = 0
    while i < n:
        if covered[i]:
            i += 1
            continue
        start = i
        while i < n and not covered[i]:
            i += 1
        chosen_spans.append((start, i - 1))

    chosen_spans.sort(key=lambda span: span[0])
    block_texts = [
        "".join(c.get("surface", "") for c in cards[lo : hi + 1])
        for lo, hi in chosen_spans
    ]
    block_texts = [t for t in block_texts if t]
    if not block_texts:
        return chunk_with_mecab(sentence, mecab_tokens)
    return _align_tokens_to_spans(sentence, block_texts, mecab_tokens)


def check_unidic_mecab() -> Optional[str]:
    base = getattr(gobject, "base", None)
    mecab_inst = getattr(base, "mecab_", None) if base is not None else None
    if mecab_inst is None:
        return (
            "unidic-mecab-2.1.2_bin is not loaded. "
            "Install unidic-mecab-2.1.2_bin and configure its path in MeCab settings for accurate tokenization and furigana."
        )
    mecab_path = (
        globalconfig.get("hirasetting", {})
        .get("mecab", {})
        .get("args", {})
        .get("path", "")
    )
    if mecab_path and "unidic" not in mecab_path.lower():
        return (
            "MeCab path does not look like unidic-mecab-2.1.2_bin ({}). "
            "Install and select unidic-mecab-2.1.2_bin in MeCab settings for best results."
        ).format(mecab_path)
    return None


def resolve_selfbuild_cishu() -> Tuple[Optional[object], Optional[object]]:
    base = getattr(gobject, "base", None)
    cishus = getattr(base, "cishus", None) if base is not None else None
    wrapper = None

    if isinstance(cishus, dict):
        cand = cishus.get("selfbuild")
        if cand is not None:
            wrapper = cand
        else:
            for item in cishus.values():
                if isinstance(item, SelfbuildCishu):
                    wrapper = item
                    break
        if wrapper is None:
            wrapper = cishus.get("readingaid")

    if wrapper is None:
        try:
            fpath = gobject.getconfig("selfbuild_cishu.py")
            if os.path.isfile(fpath):
                wrapper = SelfbuildCishu("selfbuild")
        except Exception:
            print_exc()

    if wrapper is None:
        try:
            from cishu.readingaid import MyCishu as ReadingAidCishu

            wrapper = ReadingAidCishu("readingaid")
        except Exception:
            print_exc()
            return None, None

    try:
        with _CISHU_LOCK:
            if hasattr(wrapper, "mayreinit"):
                wrapper.mayreinit()
            internal = getattr(wrapper, "internal", wrapper)
    except Exception:
        print_exc()
        return None, None

    return (wrapper, internal) if internal is not None else (None, None)


def _run_cishu_block(wrapper, internal, block_text: str, sentence: str) -> str:
    with _CISHU_LOCK:
        had_own = "_set_audio_target" in getattr(internal, "__dict__", {})
        prev_attr = internal.__dict__.get("_set_audio_target") if had_own else None
        suppressed = False
        # Suppress hover/searchwordW audio-target and searchbox mutations during batch breakdown
        if hasattr(internal, "_set_audio_target"):
            try:
                setattr(internal, "_set_audio_target", lambda *_a, **_kw: None)
                suppressed = True
            except Exception:
                suppressed = False
        try:
            ctx = (
                internal.batch_render()
                if hasattr(internal, "batch_render")
                else contextlib.nullcontext()
            )
            with ctx:
                res = wrapper.search(block_text, sentence=sentence)
            return res if isinstance(res, str) else ""
        except Exception:
            print_exc()
            return ""
        finally:
            if suppressed:
                try:
                    if had_own:
                        setattr(internal, "_set_audio_target", prev_attr)
                    else:
                        delattr(internal, "_set_audio_target")
                except Exception:
                    pass


def _mecab_verb_class(tok: WordSegResult) -> str:
    wc = tok.wordclass or ""
    if wc == "形容詞":
        return "i-adj"
    if wc != "動詞":
        return ""
    for item in getattr(tok, "info", None) or ():
        if not isinstance(item, str):
            continue
        if item.startswith("五段"):
            return "Godan"
        if item.startswith("上一段") or item.startswith("下一段"):
            return "Ichidan"
        if item.startswith("サ行変格"):
            return "Suru verb"
        if item.startswith("カ行変格"):
            return "Kuru verb"
    return ""


def _mecab_pos_meta(tok: WordSegResult) -> Tuple[str, str, str]:
    wc = tok.wordclass or ""
    if wc == "動詞":
        vcls = _mecab_verb_class(tok)
        return "verb", vcls or "Verb", vcls
    if wc == "形容詞":
        return "adj", "i-adj", "i-adj"
    if wc == "形状詞":
        return "adj", "na-adj", ""
    if wc == "助詞":
        return "particle", "Particle", ""
    if wc in ("副詞", "連体詞", "接続詞", "感動詞"):
        return "adv", "Adv", ""
    if wc in ("名詞", "代名詞", "接頭辞", "接尾辞"):
        return "noun", "Noun", ""
    return "other", "", ""


def build_local_token_cards(tokens: List[WordSegResult]) -> List[TokenCard]:
    if not tokens:
        return []

    groups: List[Tuple[str, List[WordSegResult]]] = []
    for tok in tokens:
        if _token_is_delim(tok) or not (tok.word or "").strip():
            continue
        kind = _token_pos_kind(tok)
        if kind == "aux" and groups and groups[-1][0] == "pred":
            groups[-1][1].append(tok)
        elif kind == "prt" and groups and groups[-1][0] == "prt":
            groups[-1][1].append(tok)
        else:
            groups.append((kind, [tok]))

    cards: List[TokenCard] = []
    for g_kind, g_toks in groups:
        head = g_toks[0]
        surface = "".join(t.word for t in g_toks)
        reading = "".join(t.kana or t.word for t in g_toks)
        if g_kind == "prt":
            pos_kind, pos_label, verb_class = "particle", "Particle", ""
            prototype = surface
        else:
            pos_kind, pos_label, verb_class = _mecab_pos_meta(head)
            prototype = getattr(head, "prototype", "") or head.word
            if len(g_toks) > 1 and prototype != surface:
                reading = head.kana or prototype

        cards.append(
            TokenCard(
                surface=surface,
                reading=reading,
                surface_reading="".join(t.kana or t.word for t in g_toks),
                ruby_html=make_ruby_html(g_toks),
                prototype=prototype,
                pos_kind=pos_kind,
                pos_label=pos_label,
                verb_class=verb_class,
                gloss="",
                form_chain="",
                conjugatable=jp_conjugator.is_conjugatable(verb_class),
                loading=True,
            )
        )
    return cards


def _merge_stacked_ichimoe_cards(cards: list, is_particle_fn) -> list:
    if not cards:
        return []

    def _is_standalone_prt(c: dict) -> bool:
        if not c or c.get("parts"):
            return False
        if callable(is_particle_fn):
            return bool(is_particle_fn(c))
        return (c.get("surface") or "") in _FALLBACK_PARTICLES

    def _short_gloss(c: dict) -> str:
        senses = c.get("senses") or []
        return senses[0].get("gloss", "").strip() if senses else ""

    merged: list = []
    for raw in cards:
        c = dict(raw)
        if (
            merged
            and _is_standalone_prt(merged[-1])
            and _is_standalone_prt(c)
            and merged[-1].get("part") == c.get("part")
        ):
            prev = merged[-1]
            prev_s = prev.get("surface") or ""
            cur_s = c.get("surface") or ""
            prev_r = prev.get("reading") or prev_s
            cur_r = c.get("reading") or cur_s
            prev["surface"] = prev_s + cur_s
            prev["reading"] = prev_r + cur_r
            prev["base"] = prev["surface"]

            g1 = _short_gloss(prev)
            g2 = _short_gloss(c)
            combined_g = " + ".join(g for g in (g1, g2) if g)
            prev["senses"] = (
                [{"pos": "[prt]", "gloss": combined_g}] if combined_g else []
            )
        else:
            merged.append(c)
    return merged


def _format_form_chain(c: dict, proto: str, conj_text_fn, base_fn) -> str:
    parts = c.get("parts") or []
    if parts:
        segs: List[str] = []
        for idx, part in enumerate(parts):
            ct = conj_text_fn(part) if callable(conj_text_fn) else ""
            if idx == 0:
                if ct:
                    segs.append(ct)
            else:
                p_surf = (
                    base_fn(part) if callable(base_fn) else (part.get("surface") or "")
                )
                piece = (
                    "{} ({})".format(p_surf, ct) if (p_surf and ct) else (ct or p_surf)
                )
                if piece:
                    segs.append(piece)
        chain = " + ".join(segs)
        if chain:
            return "{} → {}".format(proto, chain) if proto else chain
        return ""

    ct = conj_text_fn(c) if callable(conj_text_fn) else ""
    if ct:
        return "{} → {}".format(proto, ct) if proto else ct
    return ""


def _sync_sentence_tokens_with_cards(
    sentence: str,
    tokens: List[WordSegResult],
    token_cards,
) -> List[WordSegResult]:
    if not sentence or not tokens or not token_cards:
        return tokens

    # <~>
    # Accepts both TokenCard objects (vertical mode) and reconciled ichi.moe card dicts
    # (classic mode) by reading surface + reading uniformly so both modes share one
    # contextual reading synchronization pass across sentence headers and phrase blocks.
    # <~>
    # helper: for each item in token_cards:
    # if isinstance(item, dict): surf = item.get("surface") or "", sr = (item.get("reading") or "").strip()
    # else: surf = item.surface or "", sr = (item.surface_reading or "").strip()

    tok_spans: List[Optional[Tuple[int, int]]] = []
    pos = 0
    for tok in tokens:
        w = tok.word or ""
        if not w:
            tok_spans.append(None)
            continue
        idx = sentence.find(w, pos)
        if idx >= 0:
            end = idx + len(w)
            tok_spans.append((idx, end))
            pos = end
        else:
            tok_spans.append(None)

    card_readings: dict[Tuple[int, int], str] = {}
    cpos = 0
    for tc in token_cards:
        surf = tc.surface or ""
        if not surf:
            continue
        idx = sentence.find(surf, cpos)
        if idx >= 0:
            end = idx + len(surf)
            cpos = end
            sr = (tc.surface_reading or "").strip()
            if sr:
                card_readings[(idx, end)] = sr

    if not card_readings:
        return tokens

    # <~>
    # Extends reading synchronization beyond exact 1-to-1 spans to also align conjugated
    # or compound ichi.moe TokenCards that cover multiple MeCab tokens (e.g. 持っ + て + い + ます).
    # When a card span covers exactly one kanji-bearing MeCab token plus surrounding pure-kana tokens,
    # strips the known kana prefix and suffix from the card's surface_reading to derive the kanji token's reading.
    # <~>
    # build card_spans list of (c_start, c_end, surface_reading) in forward order
    # for each (c_start, c_end, card_rd) in card_spans:
    # skip if (c_start, c_end) already matches a single token span directly
    # collect all (t_idx, tok, span) overlapping (c_start, c_end)
    # verify exact coverage: first span starts at c_start, last span ends at c_end, contiguous total length == c_end - c_start
    # find kanji-bearing tokens in this group; proceed only when exactly 1 token contains kanji
    # concatenate hiragana-normalized prefix from tokens before it and suffix from tokens after it
    # verify hiragana-normalized card_rd starts with prefix and ends with suffix with non-empty middle slice
    # slice card_rd[len(prefix) : len(card_rd) - len(suffix)] and store it in card_readings[kanji_tok_span]

    updated: List[WordSegResult] = []
    for tok, span in zip(tokens, tok_spans):
        if span is not None and _contains_kanji(tok.word) and span in card_readings:
            card_rd = card_readings[span]
            tok_hira = (tok.kana or "").strip().translate(castkata2hira)
            card_hira = card_rd.translate(castkata2hira)
            if card_hira and tok_hira != card_hira:
                updated.append(
                    WordSegResult(
                        tok.word,
                        kana=card_rd,
                        isdeli=tok.isdeli,
                        wordclass=tok.wordclass,
                        prototype=tok._prototype,
                        donthighlight=tok.donthighlight,
                        hidekana=tok.hidekana,
                        info=tok.info,
                        isshit=tok.isshit,
                        specialinfo=tok.specialinfo,
                        offset=tok.offset,
                    )
                )
                continue
        updated.append(tok)
    return updated


def _is_symbol_or_punct_only(text: str) -> bool:
    return bool(text) and all(
        unicodedata.category(ch)[0] in ("P", "S", "Z", "C") for ch in text
    )


def build_ichimoe_token_cards(
    subclauses: List[str],
    cishu_internal,
    mecab_tokens: List[WordSegResult],
    sentence: str = "",
) -> List[TokenCard]:
    if not hasattr(cishu_internal, "_cards"):
        fallback = build_local_token_cards(mecab_tokens)
        for tc in fallback:
            tc.loading = False
        return fallback

    mod = inspect.getmodule(type(cishu_internal))
    is_particle_fn = getattr(mod, "_is_particle", None)
    kind_fn = getattr(mod, "_kind", None)
    verb_class_fn = getattr(mod, "_verb_class", None)
    base_fn = getattr(mod, "_base", None)
    conj_text_fn = getattr(mod, "_conj_text", None)
    tags_fn = getattr(mod, "_tags", None)
    ruby_html_fn = getattr(mod, "_ruby_html", None)
    split_head_fn = getattr(mod, "_split_head", None)
    conj_lemma_reading_fn = getattr(mod, "_conj_lemma_reading", None)
    reconcile_fn = getattr(mod, "_reconcile_cards_with_mecab", None)
    sub_aligned = _align_tokens_to_spans(
        sentence or "".join(subclauses), subclauses, mecab_tokens
    )

    token_cards: List[TokenCard] = []
    for sub_text, sub_toks in sub_aligned:
        # fetch and reconcile ichi.moe cards via shared _fetch_reconciled_cards(sub_text, cishu_internal, sub_toks)
        cards = _fetch_reconciled_cards(sub_text, cishu_internal, sub_toks)
        if not cards:
            continue

        merged_cards = _merge_stacked_ichimoe_cards(cards, is_particle_fn)
        for c in merged_cards:
            # <~>
            # Isolates per-card construction errors so one malformed ichi.moe card
            # never aborts the entire sentence or blanks out the Sentence Breakdown window.
            # <~>
            # wrap single-card extraction and TokenCard append in try/except Exception: print_exc() and continue
            surface = (c.get("surface") or "").strip()
            if not surface or _is_symbol_or_punct_only(surface):
                continue

            is_prt = (
                bool(is_particle_fn(c))
                if callable(is_particle_fn)
                else (surface in _FALLBACK_PARTICLES)
            )
            tags = tags_fn(c) if callable(tags_fn) else set()
            vcls = verb_class_fn(c) if callable(verb_class_fn) else ""
            ckind = kind_fn(c) if callable(kind_fn) else None

            verb_class = ""
            if not is_prt:
                if vcls:
                    verb_class = vcls
                elif tags & {"adj-i", "adj-ix"}:
                    verb_class = "i-adj"

            surf_reading = (c.get("reading") or "").strip()
            if verb_class and callable(conj_lemma_reading_fn):
                proto, lemma_reading = conj_lemma_reading_fn(c, verb_class)
                proto = proto or surface
                lemma_reading = (lemma_reading or "").strip() or surf_reading
            else:
                proto = (base_fn(c) if callable(base_fn) else "") or surface
                lemma_reading = surf_reading
                if c.get("base") and callable(split_head_fn):
                    base_rd = (split_head_fn(c["base"]).get("reading") or "").strip()
                    if base_rd:
                        lemma_reading = base_rd

            senses = list(c.get("senses") or ())
            if not senses:
                for part in c.get("parts") or ():
                    p_senses = part.get("senses") or ()
                    if p_senses:
                        senses = list(p_senses)
                        break
            if not senses:
                alts = c.get("alts") or ()
                target_rd = surf_reading.translate(castkata2hira)
                if target_rd:
                    for alt in alts:
                        a_senses = alt.get("senses") or ()
                        if (
                            a_senses
                            and (alt.get("reading") or "")
                            .strip()
                            .translate(castkata2hira)
                            == target_rd
                        ):
                            senses = list(a_senses)
                            break
                if not senses:
                    for alt in alts:
                        a_senses = alt.get("senses") or ()
                        if a_senses:
                            senses = list(a_senses)
                            break

            gloss_parts = [
                (s.get("gloss") or "").strip()
                for s in senses
                if (s.get("gloss") or "").strip()
            ][:2]
            gloss = "; ".join(gloss_parts)
            if not gloss:
                # Passive cache lookup only (zero network I/O)
                cached = jpdb_cishu.get_cached_entry(proto)
                if cached is None and surface != proto:
                    cached = jpdb_cishu.get_cached_entry(surface)
                if cached:
                    cached_glosses = [
                        (g or "").strip()
                        for g in (cached.get("glosses") or ())
                        if (g or "").strip()
                    ][:2]
                    gloss = "; ".join(cached_glosses)
            if len(gloss) > 110:
                gloss = gloss[:107].rstrip() + "..."

            if is_prt:
                pos_kind, pos_label = "particle", "Particle"
            elif vcls:
                pos_kind, pos_label = "verb", vcls
            elif tags & {"adj-i", "adj-ix"}:
                pos_kind, pos_label = "adj", "i-adj"
            elif "adj-na" in tags:
                pos_kind, pos_label = "adj", "na-adj"
            elif ckind == "adv":
                pos_kind, pos_label = "adv", "Adv"
            elif ckind in ("noun", "num") and (
                senses or gloss or c.get("conj") or c.get("parts")
            ):
                pos_kind, pos_label = "noun", "Noun"
            else:
                pos_kind, pos_label = "other", ""

            ruby = (
                ruby_html_fn(surface, surf_reading)
                if callable(ruby_html_fn)
                else surface
            )
            form_chain = _format_form_chain(c, proto, conj_text_fn, base_fn)

            conjugatable = jp_conjugator.is_conjugatable(verb_class)
            conj_keys = jp_conjugator.conj_keys_from_card(c) if conjugatable else ""

            token_cards.append(
                TokenCard(
                    surface=surface,
                    reading=lemma_reading or surf_reading,
                    surface_reading=surf_reading,
                    ambiguous_reading=bool(c.get("has_alt_readings", False)),
                    ruby_html=ruby,
                    prototype=proto,
                    pos_kind=pos_kind,
                    pos_label=pos_label,
                    verb_class=verb_class,
                    gloss=gloss,
                    form_chain=form_chain,
                    conj_keys=conj_keys,
                    conjugatable=conjugatable,
                    loading=False,
                )
            )

    if not token_cards:
        fallback = build_local_token_cards(mecab_tokens)
        for tc in fallback:
            tc.loading = False
        return fallback
    return token_cards


def _snapshot(breakdowns: List[SentenceBreakdown]) -> List[SentenceBreakdown]:
    return [
        SentenceBreakdown(
            sentence=sb.sentence,
            ruby_html=sb.ruby_html,
            tokens=list(sb.tokens),
            blocks=[replace(b) for b in sb.blocks],
            token_cards=[replace(tc) for tc in sb.token_cards],
        )
        for sb in breakdowns
    ]


def build_local_preview(
    text: str,
    token_mode: bool = False,
) -> Tuple[List[SentenceBreakdown], List[List[WordSegResult]]]:
    """Run UniDic-MeCab synchronously on the main thread to produce an instant local breakdown."""
    sentences = split_sentences(text)
    if not sentences:
        return [], []

    breakdowns: List[SentenceBreakdown] = []
    sentence_tokens: List[List[WordSegResult]] = []
    for sentence in sentences:
        tokens = tokenize_with_mecab(sentence)
        chunks = chunk_with_mecab(sentence, tokens)
        blocks = [
            PhraseBlock(
                text=b_text,
                sentence=sentence,
                tokens=b_toks,
                ruby_html=make_ruby_html(b_toks),
                loading=True,
            )
            for b_text, b_toks in chunks
        ]
        breakdowns.append(
            SentenceBreakdown(
                sentence=sentence,
                ruby_html=make_ruby_html(tokens),
                tokens=tokens,
                blocks=blocks,
                token_cards=build_local_token_cards(tokens) if token_mode else [],
            )
        )
        sentence_tokens.append(tokens)
    return breakdowns, sentence_tokens


def analyze_hooked_text(
    text: str,
    cancel_event: threading.Event,
    on_progress: Optional[Callable[[List[SentenceBreakdown], str], None]] = None,
    precomputed: Optional[
        Tuple[List[SentenceBreakdown], List[List[WordSegResult]]]
    ] = None,
    token_mode: bool = False,
) -> List[SentenceBreakdown]:
    if precomputed is not None:
        breakdowns, sentence_tokens = precomputed
        sentences = [sb.sentence for sb in breakdowns]
    else:
        breakdowns, sentence_tokens = build_local_preview(text, token_mode=token_mode)
        sentences = [sb.sentence for sb in breakdowns]

    if not sentences or cancel_event.is_set():
        return breakdowns

    if on_progress is not None:
        on_progress(_snapshot(breakdowns), "loading")

    wrapper, internal = resolve_selfbuild_cishu()
    if wrapper is None or internal is None:
        for sb in breakdowns:
            for block in sb.blocks:
                block.loading = False
                block.is_fallback = True
            if token_mode:
                for tc in sb.token_cards:
                    tc.loading = False
        if on_progress is not None and not cancel_event.is_set():
            on_progress(_snapshot(breakdowns), "missing_selfbuild")
        return breakdowns

    for s_idx, sentence in enumerate(sentences):
        if cancel_event.is_set():
            return breakdowns

        subclauses = _split_subclauses(sentence)

        if token_mode:
            # <~>
            # Guards each sentence's ichi.moe refinement so an unexpected parser error in one
            # sentence falls back to its local MeCab cards with loading=False instead of failing all sentences.
            # <~>
            # wrap build_ichimoe_token_cards + _sync_sentence_tokens_with_cards + make_ruby_html in try/except:
            # on exception: print_exc(), keep existing local token_cards for breakdowns[s_idx], mark each tc.loading = False
            breakdowns[s_idx].token_cards = build_ichimoe_token_cards(
                subclauses, internal, sentence_tokens[s_idx], sentence=sentence
            )
            synced_tokens = _sync_sentence_tokens_with_cards(
                sentence, sentence_tokens[s_idx], breakdowns[s_idx].token_cards
            )
            breakdowns[s_idx].tokens = synced_tokens
            breakdowns[s_idx].ruby_html = make_ruby_html(synced_tokens)
            if on_progress is not None and not cancel_event.is_set():
                on_progress(_snapshot(breakdowns), "progress")
            continue

        # <~>
        # Runs the same reconciled-card fetch and sentence/block token reading sync in classic
        # phrase-block mode as in vertical token-card mode so header furigana, block-title furigana,
        # and character-name boundaries stay identical regardless of the beta toggle.
        # <~>
        refined_blocks: List[PhraseBlock] = []
        sub_aligned_tokens = _align_tokens_to_spans(
            sentence, subclauses, sentence_tokens[s_idx]
        )
        # collect all_reconciled_cards across subclauses for sentence-header reading sync
        # for each (sub_text, sub_toks) in sub_aligned_tokens:
        # check cancel_event
        # cards = _fetch_reconciled_cards(sub_text, internal, sub_toks)
        # extend all_reconciled_cards with cards
        # synced_sub_toks = _sync_sentence_tokens_with_cards(sub_text, sub_toks, cards)
        # chunks = chunk_with_cishu_windows(sub_text, internal, synced_sub_toks, reconciled_cards=cards)
        # append PhraseBlock(text=b_text, sentence=sub_text, tokens=b_toks, ruby_html=make_ruby_html(b_toks), loading=True)
        # if all_reconciled_cards is non-empty:
        # synced_sent_toks = _sync_sentence_tokens_with_cards(sentence, sentence_tokens[s_idx], all_reconciled_cards)
        # update breakdowns[s_idx].tokens = synced_sent_toks and breakdowns[s_idx].ruby_html = make_ruby_html(synced_sent_toks)
        for sub_text, sub_toks in sub_aligned_tokens:
            if cancel_event.is_set():
                return breakdowns
            chunks = chunk_with_cishu_windows(sub_text, internal, sub_toks)
            for b_text, b_toks in chunks:
                refined_blocks.append(
                    PhraseBlock(
                        text=b_text,
                        sentence=sub_text,
                        tokens=b_toks,
                        ruby_html=make_ruby_html(b_toks),
                        loading=True,
                    )
                )

        if refined_blocks:
            breakdowns[s_idx].blocks = refined_blocks
            if on_progress is not None and not cancel_event.is_set():
                on_progress(_snapshot(breakdowns), "progress")

        if hasattr(internal, "_translate"):
            try:
                with _CISHU_LOCK:
                    internal._translate([b.text for b in breakdowns[s_idx].blocks])
            except Exception:
                print_exc()

        for block in breakdowns[s_idx].blocks:
            if cancel_event.is_set():
                return breakdowns
            rendered = _run_cishu_block(wrapper, internal, block.text, block.sentence)
            block.cishu_html = rendered
            block.loading = False
            if not rendered:
                block.is_fallback = True

        if on_progress is not None and not cancel_event.is_set():
            on_progress(_snapshot(breakdowns), "progress")

    if on_progress is not None and not cancel_event.is_set():
        on_progress(_snapshot(breakdowns), "done")
    return breakdowns
