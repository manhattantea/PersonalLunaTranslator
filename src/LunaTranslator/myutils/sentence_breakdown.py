from __future__ import annotations

from dataclasses import dataclass, field, replace
import inspect
import os
import re
import threading
from traceback import print_exc
from typing import Callable, List, Optional, Tuple
import gobject
from cishu.selfbuild import Cishu as SelfbuildCishu
from myutils.config import globalconfig
from myutils.mecab import _base as MecabBase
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
class SentenceBreakdown:
    sentence: str
    ruby_html: str = ""
    tokens: List[WordSegResult] = field(default_factory=list)
    blocks: List[PhraseBlock] = field(default_factory=list)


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
    """Split a sentence on `、` with short-piece merging matching selfbuild_cishu._clause_of."""
    pieces = [p for p in _SUBCLAUSE_SPLIT_RE.split(sentence) if p.strip()]
    if len(pieces) <= 1:
        return [sentence] if sentence else []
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
    return merged or [sentence]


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


def make_ruby_html(tokens: List[WordSegResult]) -> str:
    if not tokens:
        return ""
    kana_only_mode = globalconfig.get("hira_vis_type", 0) in (0, 1)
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


def chunk_with_cishu_windows(
    sentence: str, cishu_internal, mecab_tokens: List[WordSegResult]
) -> List[Tuple[str, List[WordSegResult]]]:
    if not hasattr(cishu_internal, "_cards") or not hasattr(cishu_internal, "_window"):
        return chunk_with_mecab(sentence, mecab_tokens)

    try:
        with _CISHU_LOCK:
            cards = cishu_internal._cards(sentence)
    except Exception:
        print_exc()
        cards = []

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


def _snapshot(breakdowns: List[SentenceBreakdown]) -> List[SentenceBreakdown]:
    return [
        SentenceBreakdown(
            sentence=sb.sentence,
            ruby_html=sb.ruby_html,
            tokens=list(sb.tokens),
            blocks=[replace(b) for b in sb.blocks],
        )
        for sb in breakdowns
    ]


def build_local_preview(
    text: str,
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
) -> List[SentenceBreakdown]:
    if precomputed is not None:
        breakdowns, sentence_tokens = precomputed
        sentences = [sb.sentence for sb in breakdowns]
    else:
        breakdowns, sentence_tokens = build_local_preview(text)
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
        if on_progress is not None and not cancel_event.is_set():
            on_progress(_snapshot(breakdowns), "missing_selfbuild")
        return breakdowns

    for s_idx, sentence in enumerate(sentences):
        if cancel_event.is_set():
            return breakdowns

        subclauses = _split_subclauses(sentence)
        refined_blocks: List[PhraseBlock] = []
        sub_aligned_tokens = _align_tokens_to_spans(
            sentence, subclauses, sentence_tokens[s_idx]
        )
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
