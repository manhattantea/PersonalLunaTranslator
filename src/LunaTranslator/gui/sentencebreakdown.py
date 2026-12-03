from __future__ import annotations

import functools
import html
import json
import re
import threading
from traceback import print_exc
from typing import List, Optional
import qtawesome
import gobject
from qtsymbols import *
from myutils.config import globalconfig
from myutils.sentence_breakdown import (
    SentenceBreakdown,
    analyze_hooked_text,
    build_local_preview,
    check_unidic_mecab,
    make_ruby_html,
)
from gui.dynalang import LDialog, LFormLayout
from gui.usefulwidget import (
    closeashidewindow,
    auto_select_webview,
    create_centered_rect,
    getIconButton,
    getsimpleswitch,
    getspinbox,
)


# Single source of truth for all configurable font-size elements in SentenceBreakdownWindow
# Each entry: (config_key, label, css_var, is_px, default, min_val, max_val, step)
_FONT_PREFS = (
    (
        "sentencebreakdown_fontsize",
        "Base font size (px)",
        "--sb-fs",
        True,
        14,
        8,
        48,
        1,
    ),
    (
        "sentencebreakdown_sentence_scale",
        "Sentence header scale",
        "--sb-sentence-scale",
        False,
        1.05,
        0.50,
        2.50,
        0.05,
    ),
    (
        "sentencebreakdown_block_scale",
        "Block title scale",
        "--sb-block-scale",
        False,
        1.00,
        0.50,
        2.50,
        0.05,
    ),
    (
        "sentencebreakdown_cishu_scale",
        "Dictionary card scale",
        "--sb-cishu-scale",
        False,
        1.00,
        0.50,
        2.50,
        0.05,
    ),
    (
        "sentencebreakdown_ruby_scale",
        "Furigana (ruby) scale",
        "--sb-ruby-scale",
        False,
        0.62,
        0.30,
        1.50,
        0.05,
    ),
    (
        "sentencebreakdown_meta_scale",
        "Badge & muted text scale",
        "--sb-meta-scale",
        False,
        0.85,
        0.40,
        2.00,
        0.05,
    ),
    (
        "sentencebreakdown_tokbar_height",
        "Token range bar height (px)",
        "--sb-tokbar-h",
        True,
        9,
        4,
        24,
        1,
    ),
)


class SentenceBreakdownFontDialog(LDialog):
    def __init__(self, parent: "SentenceBreakdownWindow") -> None:
        super().__init__(parent, Qt.WindowType.WindowCloseButtonHint)
        self.setWindowTitle("Font Settings")
        self.setMinimumWidth(340)
        form = LFormLayout(self)
        form.setContentsMargins(12, 12, 12, 12)
        form.setSpacing(8)

        widgets = {}
        for cfg_key, label, _css_var, is_px, default, mini, maxi, step in _FONT_PREFS:
            spin = getspinbox(
                mini,
                maxi,
                globalconfig,
                cfg_key,
                double=not is_px,
                step=step,
                callback=lambda _v: parent._apply_font_prefs(),
                default=default,
            )
            widgets[cfg_key] = spin
            form.addRow(label, spin)

        reset_btn = QPushButton("Reset Defaults", self)

        def _reset():
            for (
                cfg_key,
                _label,
                _css_var,
                is_px,
                default,
                _mini,
                _maxi,
                _step,
            ) in _FONT_PREFS:
                globalconfig[cfg_key] = default
                w = widgets[cfg_key]
                w.blockSignals(True)
                w.setValue(int(default) if is_px else float(default))
                w.blockSignals(False)
            parent._apply_font_prefs()

        reset_btn.clicked.connect(_reset)
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_row.addWidget(reset_btn)
        form.addRow("", btn_row)

        self.exec()


# Strip per-card A-/A+ controls emitted by selfbuild_cishu.py so one window control governs all cards
_STRIP_FONT_CTL_RE = re.compile(
    r'<span style="float:right;user-select:none;font-size:11px;opacity:\.55;">.*?</span>\s*<script>.*?</script>',
    re.S,
)


class SentenceBreakdownWindow(closeashidewindow):
    getnewsentencesignal = pyqtSignal(str)
    _progress_signal = pyqtSignal(int, object, str)

    def __init__(self, parent):
        super().__init__(
            parent,
            posinit=globalconfig.get(
                "sentencebreakdown_geo", create_centered_rect(720, 540).getRect()
            ),
            possave=functools.partial(
                globalconfig.__setitem__, "sentencebreakdown_geo"
            ),
        )
        self.setWindowTitle("Sentence Breakdown")
        self.setWindowIcon(qtawesome.icon("fa.align-left"))
        self.setMinimumSize(420, 320)

        self._loaded = False
        self._current_text = ""
        self._analyzed_text = ""
        self._breakdowns: List[SentenceBreakdown] = []
        self._status_code = "idle"
        self._gen_id = 0
        self._cancel_event = threading.Event()
        self._render_busy = False
        self._pending_html: Optional[str] = None
        self.status_label: Optional[QLabel] = None
        self.webview: Optional[auto_select_webview] = None
        # rename self._token_searchwordW -> self._sentence_searchwordW: dedicated secondary "Look Up Sentence" window for multi-token ranges, block selections, and full-block/sentence lookups (independent position & dictionary filter from main toolbar searchwordW "Look Up Word")
        self._token_searchwordW = None

        self.getnewsentencesignal.connect(self._on_new_hooked_text)
        self._progress_signal.connect(self._on_worker_progress)

    def _ensure_loaded(self):
        if self._loaded:
            return
        self._loaded = True

        central = QWidget(self)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        topbar = QWidget(central)
        topbar.setFixedHeight(38)
        bar_layout = QHBoxLayout(topbar)
        bar_layout.setContentsMargins(6, 0, 6, 0)
        bar_layout.setSpacing(6)

        self.status_label = QLabel("Idle — waiting for hooked text", topbar)
        self.status_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        bar_layout.addWidget(self.status_label)

        auto_lbl = QLabel("Auto", topbar)
        auto_lbl.setToolTip("Auto-update on new hooked text")
        auto_sw = getsimpleswitch(
            globalconfig, "sentencebreakdown_auto", default=True, parent=topbar
        )
        auto_sw.setToolTip("Auto-update on new hooked text")
        bar_layout.addWidget(auto_lbl)
        bar_layout.addWidget(auto_sw)

        btn_smaller = QPushButton("A-", topbar)
        btn_smaller.setMinimumSize(38, 26)
        btn_smaller.setStyleSheet("padding: 2px 6px; font-weight: 600;")
        btn_smaller.setToolTip("Smaller font")
        btn_smaller.clicked.connect(lambda: self._adjust_font_size(-1))
        bar_layout.addWidget(btn_smaller)

        btn_larger = QPushButton("A+", topbar)
        btn_larger.setMinimumSize(38, 26)
        btn_larger.setStyleSheet("padding: 2px 6px; font-weight: 600;")
        btn_larger.setToolTip("Larger font")
        btn_larger.clicked.connect(lambda: self._adjust_font_size(1))
        bar_layout.addWidget(btn_larger)

        btn_font = getIconButton(
            callback=lambda: SentenceBreakdownFontDialog(self),
            icon="fa.font",
            tips="Font settings",
            parent=topbar,
        )
        bar_layout.addWidget(btn_font)

        btn_refresh = getIconButton(
            callback=self._refresh_current,
            icon="fa.refresh",
            tips="Re-analyze current text",
            parent=topbar,
        )
        bar_layout.addWidget(btn_refresh)

        btn_speak = getIconButton(
            callback=self._speak_full_text,
            icon="fa.music",
            tips="Read full hooked text",
            parent=topbar,
        )
        bar_layout.addWidget(btn_speak)

        self.webview = auto_select_webview(central, dyna=True)
        self.webview.bind("luna_sb_speak", self._js_speak)
        self.webview.bind("luna_sb_lookup", self._js_lookup)
        self.webview.bind("luna_sb_copy", self._js_copy)

        root_layout.addWidget(topbar)
        root_layout.addWidget(self.webview, 1)
        self.setCentralWidget(central)

        self._safe_set_html(self._render_document_html())

    def _js_speak(self, text: str):
        if text and getattr(gobject, "base", None):
            gobject.base.read_text(text)

    def _js_copy(self, text: str):
        if not text:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)

    # rename _get_token_searchword_window -> _get_sentence_searchword_window
    # lazy-create searchwordW with geo_key="sw_geo_sentence", dict_pref_key="sw_disabled_dicts_sentence", and window_title="Look Up Sentence"
    # if "sw_geo_sentence" is not yet in globalconfig
    # offset initial window position by QPoint(40, 40) from gobject.base.searchwordW
    def _get_token_searchword_window(self):
        if self._token_searchwordW is None and getattr(gobject, "base", None):
            base_sw = getattr(gobject.base, "searchwordW", None)
            if base_sw is not None:
                from gui.showword import searchwordW

                win = searchwordW(
                    base_sw.parent(),
                    geo_key="sw_geo_token",
                    dict_pref_key="sw_disabled_dicts_token",
                    title_suffix=" (Word)",
                )
                if "sw_geo_token" not in globalconfig:
                    win.move(base_sw.pos() + QPoint(40, 40))
                self._token_searchwordW = win
        return self._token_searchwordW

    def _js_lookup(
        self,
        word: str,
        sentence: str = "",
        prototype: str = "",
        target: str = "phrase",
    ):
        use_origin = globalconfig.get("usewordoriginfor", {}).get("searchword", False)
        lookup_word = prototype if (prototype and use_origin) else word
        if not lookup_word or not getattr(gobject, "base", None):
            return
        # Option B routing:
        # if target == "token" (single token click)
        # route to main gobject.base.searchwordW ("Look Up Word", shared with main toolbar)
        # else (target == "phrase": multi-token drag, single block click, multi-block drag, or full-block/sentence button)
        # route to self._get_sentence_searchword_window() ("Look Up Sentence")
        win = (
            self._get_token_searchword_window()
            if target == "token"
            else getattr(gobject.base, "searchwordW", None)
        )
        if win is not None:
            win.search_word.emit(
                dict(word=lookup_word, sentence=sentence or None, checklangs=True)
            )

    def showEvent(self, e):
        super().showEvent(e)
        self._ensure_loaded()
        if not self._current_text and getattr(gobject, "base", None):
            self._current_text = (
                getattr(gobject.base, "currenttext", "") or ""
            ).strip()
        if self._current_text and self._current_text != self._analyzed_text:
            self._start_analysis(self._current_text)

    def hideEvent(self, e):
        # Stop background network traffic while hidden; allow resume on reopen if incomplete
        if self._status_code in ("loading", "progress"):
            self._cancel_event.set()
            self._analyzed_text = ""
        super().hideEvent(e)

    def _on_new_hooked_text(self, text: str):
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self._current_text = cleaned
        if not self.isVisible() or not globalconfig.get("sentencebreakdown_auto", True):
            return
        self._start_analysis(self._current_text)

    def _refresh_current(self):
        self._ensure_loaded()
        live_text = ""
        if getattr(gobject, "base", None):
            live_text = (getattr(gobject.base, "currenttext", "") or "").strip()
        text = live_text or self._current_text
        if not text:
            self._breakdowns = []
            self._status_code = "idle"
            if self.status_label is not None:
                self.status_label.setText("No hooked text yet")
            self._safe_set_html(self._render_document_html())
            return
        self._current_text = text
        self._start_analysis(text)

    def show_and_refresh(self):
        self.realshowhidefunction(True)
        self._refresh_current()

    def _speak_full_text(self):
        if self._current_text and getattr(gobject, "base", None):
            gobject.base.read_text(self._current_text)

    def _font_css_vars(self) -> dict:
        vars_map = {}
        for cfg_key, _label, css_var, is_px, default, mini, maxi, _step in _FONT_PREFS:
            val = globalconfig.get(cfg_key, default)
            if is_px:
                clamped = max(int(mini), min(int(maxi), int(val)))
                vars_map[css_var] = "{}px".format(clamped)
            else:
                clamped = max(float(mini), min(float(maxi), float(val)))
                vars_map[css_var] = "{:.2f}".format(clamped)
        return vars_map

    def _adjust_font_size(self, delta: int):
        cur = int(globalconfig.get("sentencebreakdown_fontsize", 14))
        new_size = max(8, min(48, cur + delta))
        globalconfig["sentencebreakdown_fontsize"] = new_size
        self._apply_font_prefs()

    def _apply_font_prefs(self):
        if self.webview is None:
            return
        self.webview.eval(
            "if(window.sbApplyFontPrefs)sbApplyFontPrefs({});".format(
                json.dumps(self._font_css_vars())
            )
        )

    def _start_analysis(self, text: str):
        self._ensure_loaded()
        self._cancel_event.set()
        self._gen_id += 1
        gen_id = self._gen_id
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        self._analyzed_text = text
        self._status_code = "loading"

        # Tokenize synchronously on the main thread because NativeUtils.mecab is not thread-safe
        precomputed = build_local_preview(text)
        self._breakdowns = precomputed[0]
        if self.status_label is not None:
            total = sum(len(sb.blocks) for sb in self._breakdowns)
            self.status_label.setText(
                "Analyzing... (0 / {} blocks)".format(total)
                if total
                else "Analyzing..."
            )
        self._safe_set_html(self._render_document_html())

        def _worker():
            try:
                analyze_hooked_text(
                    text,
                    cancel_event,
                    on_progress=lambda bds, stage: self._progress_signal.emit(
                        gen_id, bds, stage
                    ),
                    precomputed=precomputed,
                )
            except Exception:
                print_exc()
                if not cancel_event.is_set():
                    self._progress_signal.emit(gen_id, [], "error")

        threading.Thread(target=_worker, daemon=True).start()

    def _on_worker_progress(
        self, gen_id: int, breakdowns: List[SentenceBreakdown], stage: str
    ):
        if gen_id != self._gen_id:
            return
        self._breakdowns = breakdowns
        self._status_code = stage

        total_sents = len(breakdowns)
        total_blocks = sum(len(sb.blocks) for sb in breakdowns)
        done_blocks = sum(1 for sb in breakdowns for b in sb.blocks if not b.loading)

        if self.status_label is not None:
            if stage in ("loading", "progress"):
                self.status_label.setText(
                    "Analyzing... ({} / {} blocks)".format(done_blocks, total_blocks)
                )
            elif stage == "done":
                self.status_label.setText(
                    "Ready — {} sentences, {} blocks".format(total_sents, total_blocks)
                )
            elif stage == "missing_selfbuild":
                self.status_label.setText(
                    "selfbuild_cishu.py not found (showing UniDic-MeCab blocks only)"
                )
            elif stage == "error":
                self.status_label.setText("Analysis failed — click Refresh to retry")

        self._safe_set_html(self._render_document_html())

    def _safe_set_html(self, doc_html: str):
        if self.webview is None:
            return
        # WebView2 setHtml pumps the native message loop (WaitForLoad); coalesce nested calls
        if self._render_busy:
            self._pending_html = doc_html
            return
        self._render_busy = True
        try:
            self.webview.setHtml(doc_html)
        finally:
            self._render_busy = False
        if self._pending_html is not None:
            pending = self._pending_html
            self._pending_html = None
            QTimer.singleShot(0, lambda: self._safe_set_html(pending))

    def _clean_cishu_html(self, raw_html: str) -> str:
        return _STRIP_FONT_CTL_RE.sub("", raw_html or "")

    @staticmethod
    def _token_verb_class(tok) -> str:
        if getattr(tok, "wordclass", "") != "動詞":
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

    def _render_tokens_html(
        self, tokens, sentence: str, fallback_html: str, scope_id: str = ""
    ) -> str:
        if not tokens:
            return fallback_html

        scope_attr = html.escape(scope_id, quote=True)
        out: List[str] = []
        for t_idx, tok in enumerate(tokens):
            disp = make_ruby_html([tok]) or html.escape(tok.word)
            word_attr = html.escape(tok.word, quote=True)
            if tok.isdeli or tok.isshit or not (tok.word or "").strip():
                if scope_attr:
                    out.append(
                        '<span class="sb-tok-delim" data-scope="{sc}" data-tidx="{ti}" data-word="{w}">{disp}</span>'.format(
                            sc=scope_attr, ti=t_idx, w=word_attr, disp=disp
                        )
                    )
                else:
                    out.append(disp)
                continue

            proto = getattr(tok, "prototype", "") or ""
            proto_attr = html.escape(proto, quote=True)
            tip_text = (
                "Look up {} ({})".format(tok.word, proto)
                if proto and proto != tok.word
                else "Look up {}".format(tok.word)
            )
            vcls = self._token_verb_class(tok)
            if vcls:
                tip_text += " · " + vcls
            tip_attr = html.escape(tip_text, quote=True)
            if scope_attr:
                tok_span = (
                    '<span class="sb-tok" role="button" tabindex="0" '
                    'data-word="{w}" data-proto="{p}" '
                    "onmousedown=\"sbTokRangeDown(event,'{sc}',{ti})\" "
                    "ondblclick=\"sbTokDblClick(event,'{sc}',{ti})\" "
                    'onclick="event.stopPropagation()" '
                    'title="{tip}">{disp}</span>'.format(
                        sc=scope_attr,
                        ti=t_idx,
                        w=word_attr,
                        p=proto_attr,
                        tip=tip_attr,
                        disp=disp,
                    )
                )
                out.append(
                    '<span class="sb-tok-wrap" data-scope="{sc}" data-tidx="{ti}" data-word="{w}" data-proto="{p}" '
                    "onmouseenter=\"sbTokRangeEnter('{sc}',{ti})\">"
                    "{tok}"
                    '<span class="sb-tok-bar" role="button" tabindex="-1" '
                    "onmousedown=\"sbTokRangeDown(event,'{sc}',{ti})\" "
                    "ondblclick=\"sbTokDblClick(event,'{sc}',{ti})\" "
                    'onclick="event.stopPropagation()" '
                    'title="Click for single word, drag for range, or drag endpoints to adjust"></span>'
                    "</span>".format(
                        sc=scope_attr, ti=t_idx, w=word_attr, p=proto_attr, tok=tok_span
                    )
                )
            else:
                out.append(
                    '<span class="sb-tok" role="button" tabindex="0" '
                    'data-word="{w}" data-proto="{p}" '
                    "onclick=\"event.stopPropagation();sbLookup(this.dataset.word,'',this.dataset.proto,'token')\" "
                    'title="{tip}">{disp}</span>'.format(
                        w=word_attr,
                        p=proto_attr,
                        tip=tip_attr,
                        disp=disp,
                    )
                )
        return "".join(out)

    def _render_document_html(self) -> str:
        vars_css = ";".join(
            "{}:{}".format(k, v) for k, v in self._font_css_vars().items()
        )
        parts: List[str] = []

        mecab_warn = check_unidic_mecab()
        if mecab_warn:
            parts.append(
                '<div class="sb-banner">{}</div>'.format(html.escape(mecab_warn))
            )

        if self._status_code == "missing_selfbuild":
            parts.append(
                '<div class="sb-banner">'
                "Custom dictionary <b>selfbuild_cishu.py</b> is not loaded. "
                "Place it in <code>userconfig/selfbuild_cishu.py</code> (or enable the Custom dictionary in Settings) "
                "and click Refresh."
                "</div>"
            )

        if not self._breakdowns:
            parts.append(
                '<div class="sb-empty">'
                "No hooked Japanese text yet. Hook text or click Refresh."
                "</div>"
            )
        else:
            for s_idx, sb in enumerate(self._breakdowns):
                sent_scope = "s-{}".format(s_idx)
                sent_disp = self._render_tokens_html(
                    sb.tokens,
                    sb.sentence,
                    sb.ruby_html or html.escape(sb.sentence),
                    scope_id=sent_scope,
                )
                sent_attr = html.escape(sb.sentence, quote=True)
                block_cards: List[str] = []
                for b_idx, block in enumerate(sb.blocks):
                    blk_scope = "b-{}-{}".format(s_idx, b_idx)
                    blk_disp = self._render_tokens_html(
                        block.tokens,
                        block.sentence,
                        block.ruby_html or html.escape(block.text),
                        scope_id=blk_scope,
                    )
                    blk_attr = html.escape(block.text, quote=True)
                    blk_sent_attr = html.escape(block.sentence, quote=True)

                    if block.cishu_html:
                        body = self._clean_cishu_html(block.cishu_html)
                    elif block.loading:
                        body = '<div class="sb-muted">Translating...</div>'
                    else:
                        tok_summary = " · ".join(
                            "{}{}".format(
                                html.escape(t.word),
                                " ({})".format(html.escape(t.kana))
                                if t.kana and t.kana != t.word
                                else "",
                            )
                            for t in block.tokens
                        )
                        body = '<div class="sb-muted">{}</div>'.format(
                            tok_summary or html.escape(block.text)
                        )

                    block_cards.append(
                        '<div class="sb-block" data-sidx="{sidx}" data-bidx="{bidx}" data-text="{w}" '
                        'onmousedown="sbBlockRangeDown(event,{sidx},{bidx})" '
                        'onmouseenter="sbBlockRangeEnter({sidx},{bidx})" '
                        'ondblclick="sbBlockDblClick(event,{sidx},{bidx})">'
                        '<div class="sb-block-head">'
                        '<span class="sb-block-title" onmouseleave="sbTokRangeLeave(\'{bscope}\')">{disp}</span>'
                        '<div class="sb-actions">'
                        '<button class="sb-btn" type="button" data-text="{w}" '
                        "onclick=\"event.stopPropagation();sbCopyScope('{bscope}',this.dataset.text)\" "
                        'title="Copy selected range (or full block)">&#9986;</button>'
                        '<button class="sb-btn" type="button" data-text="{w}" '
                        'onclick="event.stopPropagation();sbSpeak(this.dataset.text)" title="Speak block">&#128266;</button>'
                        '<button class="sb-btn" type="button" data-word="{w}" data-sentence="{s}" '
                        "onclick=\"event.stopPropagation();sbLookup(this.dataset.word,this.dataset.sentence,'','phrase')\" "
                        'title="Look up full block">&#128214;</button>'
                        "</div>"
                        "</div>"
                        '<div class="sb-block-body">{body}</div>'
                        "</div>".format(
                            sidx=s_idx,
                            bidx=b_idx,
                            bscope=blk_scope,
                            w=blk_attr,
                            s=blk_sent_attr,
                            disp=blk_disp,
                            body=body,
                        )
                    )

                parts.append(
                    '<section class="sb-sentence">'
                    '<header class="sb-sentence-head">'
                    '<span class="sb-badge">#{idx}</span>'
                    '<span class="sb-sentence-text" onmouseleave="sbTokRangeLeave(\'{sscope}\')">{disp}</span>'
                    '<div class="sb-actions">'
                    '<button class="sb-btn" type="button" data-text="{s}" '
                    "onclick=\"event.stopPropagation();sbCopyScope('{sscope}',this.dataset.text)\" "
                    'title="Copy selected range (or full sentence)">&#9986;</button>'
                    '<button class="sb-btn" type="button" data-text="{s}" '
                    'onclick="sbSpeak(this.dataset.text)" title="Speak sentence">&#128266;</button>'
                    '<button class="sb-btn" type="button" data-word="{s}" data-sentence="{s}" '
                    "onclick=\"sbLookup(this.dataset.word,this.dataset.sentence,'','phrase')\" "
                    'title="Look up full sentence">&#128214;</button>'
                    "</div>"
                    "</header>"
                    '<div class="sb-blocks">{blocks}</div>'
                    "</section>".format(
                        sscope=sent_scope,
                        idx=s_idx + 1,
                        disp=sent_disp,
                        s=sent_attr,
                        blocks="".join(block_cards),
                    )
                )

        return (
            '<!DOCTYPE html><html><head><meta charset="utf-8"><style>'
            ":root{" + vars_css + ";--bg:#f7f8fa;--card:#ffffff;--block:#fafbfc;"
            "--fg:#1e2329;--muted:#667085;--border:#e2e6ec;--accent:#3b82f6;--warn-bg:#fff7e6;--warn-bd:#f5c26b;"
            "--tokbar-idle:#C5E1F7;}"
            "@media (prefers-color-scheme: dark){"
            ":root{--bg:#16181d;--card:#1f232b;--block:#262b35;--fg:#e6eaf0;--muted:#9aa4b2;"
            "--border:#323846;--accent:#60a5fa;--warn-bg:#332814;--warn-bd:#926a1c;"
            "--tokbar-idle:rgba(197,225,247,0.45);}}"
            "*{box-sizing:border-box;}"
            "body{margin:0;padding:12px;background:var(--bg);color:var(--fg);"
            "font-family:system-ui,-apple-system,'Segoe UI','Yu Gothic UI','Meiryo',sans-serif;"
            "font-size:var(--sb-fs);line-height:1.5;overflow-x:hidden;word-wrap:break-word;}"
            ".sb-root{display:flex;flex-direction:column;gap:12px;}"
            ".sb-empty{text-align:center;color:var(--muted);padding:32px 16px;"
            "background:var(--card);border:1px solid var(--border);border-radius:8px;}"
            ".sb-banner{padding:8px 12px;border-radius:6px;background:var(--warn-bg);"
            "border:1px solid var(--warn-bd);font-size:calc(1em * var(--sb-meta-scale));}"
            ".sb-sentence{background:var(--card);border:1px solid var(--border);"
            "border-radius:8px;padding:10px 12px;}"
            ".sb-sentence-head{display:flex;align-items:flex-start;gap:8px;padding-bottom:8px;"
            "border-bottom:1px solid var(--border);margin-bottom:8px;}"
            ".sb-badge{font-size:calc(1em * var(--sb-meta-scale));font-weight:600;color:var(--accent);flex:0 0 auto;}"
            ".sb-sentence-text{font-weight:600;font-size:calc(1em * var(--sb-sentence-scale));flex:1 1 auto;}"
            ".sb-blocks{display:flex;flex-direction:column;gap:8px;}"
            ".sb-block{background:var(--block);border:1px solid var(--border);"
            "border-left:3px solid var(--accent);border-radius:6px;padding:6px 10px;"
            "cursor:pointer;transition:background 0.12s,border-color 0.12s;}"
            ".sb-block:hover{background:rgba(59,130,246,0.05);border-color:rgba(59,130,246,0.45);}"
            ".sb-block-head{display:flex;align-items:flex-start;gap:8px;margin-bottom:2px;}"
            ".sb-block-title{color:var(--fg);text-decoration:none;font-weight:600;"
            "font-size:calc(1em * var(--sb-block-scale));flex:1 1 auto;}"
            ".sb-actions{display:flex;flex-direction:column;align-items:center;gap:2px;flex:0 0 auto;}"
            ".sb-tok{cursor:pointer;border-radius:3px;padding:0 1px;transition:background 0.1s,color 0.1s;}"
            ".sb-tok:hover{color:var(--accent);background:rgba(59,130,246,0.14);text-decoration:underline;}"
            ".sb-btn{border:none;background:transparent;color:var(--muted);cursor:pointer;"
            "padding:2px 4px;border-radius:4px;font-size:calc(1em * var(--sb-meta-scale));flex:0 0 auto;}"
            ".sb-btn:hover{background:var(--border);color:var(--fg);}"
            ".sb-block.sb-range-selected{"
            "border-color:var(--accent);background:rgba(59,130,246,0.11);}"
            ".sb-block.sb-range-edge{cursor:ns-resize;}"
            ".sb-block-body .lunabare{padding:2px 0 !important;"
            "font-size:calc(var(--sb-fs) * var(--sb-cishu-scale)) !important;}"
            ".sb-muted{color:var(--muted);font-size:calc(1em * var(--sb-meta-scale));padding:2px 0;}"
            "ruby rt,rt{font-size:calc(1em * var(--sb-ruby-scale));opacity:0.75;"
            "user-select:none;-webkit-user-select:none;}"
            ".sb-badge,.sb-actions,.sb-tok-bar{user-select:none;-webkit-user-select:none;}"
            ".sb-tok-wrap{display:inline-block;position:relative;vertical-align:bottom;"
            "padding-bottom:var(--sb-tokbar-h,9px);margin-bottom:4px;border-radius:3px;}"
            ".sb-tok-bar{position:absolute;left:1px;right:1px;bottom:0;"
            "height:var(--sb-tokbar-h,9px);cursor:pointer;border-radius:2px;}"
            ".sb-tok-bar::after{content:'';position:absolute;left:0;right:0;top:50%;"
            "transform:translateY(-50%);height:max(2px,calc(var(--sb-tokbar-h,9px) * 0.35));"
            "border-radius:2px;background:var(--tokbar-idle);transition:background 0.1s,height 0.1s;}"
            "body.sb-dragging{user-select:none;-webkit-user-select:none;}"
            ".sb-tok-bar:hover::after{background:var(--accent);height:max(3px,calc(var(--sb-tokbar-h,9px) * 0.6));}"
            ".sb-tok-wrap.sb-tok-anchor .sb-tok,.sb-tok-wrap.sb-tok-selected .sb-tok{"
            "background:rgba(59,130,246,0.16);}"
            ".sb-tok-wrap.sb-tok-anchor .sb-tok-bar::after,.sb-tok-wrap.sb-tok-selected .sb-tok-bar::after{"
            "background:var(--accent);height:max(3px,calc(var(--sb-tokbar-h,9px) * 0.6));}"
            ".sb-tok-wrap.sb-tok-edge .sb-tok,.sb-tok-wrap.sb-tok-edge .sb-tok-bar{cursor:ew-resize;}"
            ".sb-tok-wrap.sb-tok-preview .sb-tok{background:rgba(59,130,246,0.08);}"
            ".sb-tok-wrap.sb-tok-preview .sb-tok-bar::after{"
            "background:rgba(59,130,246,0.55);height:max(3px,calc(var(--sb-tokbar-h,9px) * 0.5));}"
            "</style></head><body>"
            '<div class="sb-root">' + "".join(parts) + "</div>"
            "<script>"
            "function sbSpeak(t){if(!t)return;"
            "if(window.LUNAJSObject&&window.LUNAJSObject.luna_sb_speak)window.LUNAJSObject.luna_sb_speak(t);"
            "else if(window.luna_sb_speak)window.luna_sb_speak(t);}"
            "function sbLookup(w,s,p,tgt){if(!w)return;"
            "if(window.LUNAJSObject&&window.LUNAJSObject.luna_sb_lookup)window.LUNAJSObject.luna_sb_lookup(w,s||'',p||'',tgt||'phrase');"
            "else if(window.luna_sb_lookup)window.luna_sb_lookup(w,s||'',p||'',tgt||'phrase');}"
            "function sbApplyFontPrefs(varsMap){"
            "var root=document.documentElement;"
            "for(var k in varsMap){root.style.setProperty(k,varsMap[k]);}"
            "document.querySelectorAll('.lunabare').forEach(function(el){"
            "el.style.fontSize='calc(var(--sb-fs) * var(--sb-cishu-scale))';});}"
            "var _sbBlockSel=null,_sbBlockDrag=null,_sbTokSel=null,_sbTokDrag=null,_sbCombined='';"
            # auto-scroll state for vertical block-drag selection
            # track last pointer coordinates (clientX, clientY), active RAF handle, and previous frame timestamp
            # define 56px top/bottom viewport edge hot zones, 4px/frame minimum speed, and 22px/frame maximum speed (at 60fps)
            # _sbStopAutoScroll()
            # if an auto-scroll animation frame is scheduled
            # cancel it via cancelAnimationFrame and clear the RAF handle
            # reset previous frame timestamp to 0
            # _sbSyncBlockDragAtPointer()
            # if _sbBlockDrag is inactive or pointer coordinates are unset
            # return early
            # clamp pointer (clientX, clientY) into visible viewport bounds [0..innerWidth-1] and [0..innerHeight-1]
            # hit-test document.elementFromPoint(clampedX, clampedY) and look for closest .sb-block
            # if hit block belongs to _sbBlockDrag.sIdx
            # call sbBlockRangeEnter with its sIdx and bIdx and return
            # fallback for 8px vertical gaps between cards or horizontal margin outside cards
            # scan _sbBlocks(_sbBlockDrag.sIdx) bounding rects against pointer clientY
            # if a block's top..bottom contains clientY
            # call sbBlockRangeEnter for that block and return
            # if clientY is above the first block of the sentence
            # call sbBlockRangeEnter for the first block and return
            # if clientY is below the last block of the sentence
            # call sbBlockRangeEnter for the last block and return
            # otherwise pick the block whose vertical midpoint is closest to clientY and call sbBlockRangeEnter
            # _sbComputeAutoScrollDelta(clientY, dtMs)
            # compute top-zone depth as (56 - clientY) and bottom-zone depth as (clientY - (innerHeight - 56))
            # if neither depth is positive
            # return 0
            # normalize depth ratio to [0..1] over 56px (clamping at 1 when pointer moves past viewport edge)
            # linearly interpolate speed from 4px/frame to 22px/frame and scale by (min(dtMs, 50) / 16.67) for frame-rate independence
            # return negative delta for top zone (scroll up) or positive delta for bottom zone (scroll down)
            # _sbAutoScrollStep(now)
            # clear stored RAF handle
            # if _sbBlockDrag is inactive
            # stop auto-scroll and return
            # compute elapsed dtMs since previous frame timestamp (defaulting to 16.67ms on first frame) and store now
            # compute signed vertical delta via _sbComputeAutoScrollDelta(clientY, dtMs)
            # if delta is 0
            # stop auto-scroll and return
            # record scrollY before scrolling and call window.scrollBy(0, delta)
            # if window.scrollY changed
            # call _sbSyncBlockDragAtPointer so newly scrolled-in blocks join the selection without requiring mouse movement
            # schedule next _sbAutoScrollStep via requestAnimationFrame
            # _sbUpdateAutoScroll()
            # if _sbBlockDrag is inactive
            # call _sbStopAutoScroll and return
            # if pointer clientY is within 56px of top or bottom viewport edge
            # if no RAF handle is active
            # reset previous frame timestamp and schedule _sbAutoScrollStep via requestAnimationFrame
            # else
            # call _sbStopAutoScroll so middle-of-viewport drags consume zero idle animation frames
            "function _sbBlocks(sIdx){return document.querySelectorAll('.sb-block[data-sidx=\"'+sIdx+'\"]');}"
            "function _sbTokItems(sc){return document.querySelectorAll('[data-scope=\"'+sc+'\"]');}"
            "function _sbClearClasses(){document.querySelectorAll('.sb-block').forEach(function(el){"
            "el.classList.remove('sb-range-selected','sb-range-edge');});"
            "document.querySelectorAll('.sb-tok-wrap').forEach(function(el){"
            "el.classList.remove('sb-tok-anchor','sb-tok-preview','sb-tok-selected','sb-tok-edge');});}"
            "function sbRangeClear(){_sbBlockSel=null;_sbBlockDrag=null;_sbTokSel=null;_sbTokDrag=null;_sbCombined='';document.body.classList.remove('sb-dragging');_sbClearClasses();}"
            # also call _sbStopAutoScroll and clear stored pointer coordinates inside sbRangeClear
            "function sbCopyText(t){if(!t)return;"
            "if(window.LUNAJSObject&&window.LUNAJSObject.luna_sb_copy){window.LUNAJSObject.luna_sb_copy(t);return;}"
            "if(window.luna_sb_copy){window.luna_sb_copy(t);return;}"
            "if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(t).catch(function(){});return;}"
            "var ta=document.createElement('textarea');ta.value=t;ta.style.position='fixed';ta.style.opacity='0';"
            "document.body.appendChild(ta);ta.select();try{document.execCommand('copy');}catch(e){}document.body.removeChild(ta);}"
            "function sbCopyScope(sc,fullText){"
            "if(_sbTokSel&&_sbTokSel.sc===sc&&_sbCombined){sbCopyText(_sbCombined);return;}"
            "if(_sbBlockSel&&_sbCombined&&sc.indexOf('b-')===0){"
            "var p=sc.split('-'),si=parseInt(p[1],10),bi=parseInt(p[2],10);"
            "if(si===_sbBlockSel.sIdx&&bi>=_sbBlockSel.lo&&bi<=_sbBlockSel.hi){sbCopyText(_sbCombined);return;}}"
            "sbRangeClear();sbCopyText(fullText);}"
            "function _sbPaintTokRange(sc,lo,hi){"
            "_sbClearClasses();"
            "_sbTokItems(sc).forEach(function(el){var i=parseInt(el.dataset.tidx,10);"
            "if(i>=lo&&i<=hi&&el.classList.contains('sb-tok-wrap')){"
            "el.classList.add('sb-tok-selected');"
            "if(lo<hi&&(i===lo||i===hi))el.classList.add('sb-tok-edge');}});}"
            "function _sbCommitTokSelection(sc,lo,hi){"
            "_sbBlockDrag=null;_sbBlockSel=null;_sbTokSel={sc:sc,lo:lo,hi:hi};"
            "_sbPaintTokRange(sc,lo,hi);"
            "var parts=[],singleProto='';"
            "_sbTokItems(sc).forEach(function(el){var i=parseInt(el.dataset.tidx,10);"
            "if(i>=lo&&i<=hi){parts.push(el.dataset.word||'');"
            "if(lo===hi)singleProto=el.dataset.proto||'';}});"
            "_sbCombined=parts.join('');"
            # route single token (lo === hi) to 'token' ("Look Up Word") and multi-token drag (lo < hi, 2+ tokens in Sentence Header or Block Title) to 'phrase' ("Look Up Sentence")
            "sbLookup(_sbCombined,'',lo===hi?singleProto:'','token');}"
            "function sbTokRangeLeave(sc){}"
            "function sbTokRangeEnter(sc,tIdx){if(!_sbTokDrag||_sbTokDrag.sc!==sc)return;"
            "if(tIdx!==_sbTokDrag.end){_sbTokDrag.moved=true;_sbTokDrag.end=tIdx;"
            "var lo=Math.min(_sbTokDrag.anchor,tIdx),hi=Math.max(_sbTokDrag.anchor,tIdx);"
            "_sbPaintTokRange(sc,lo,hi);}}"
            "function sbTokRangeDown(ev,sc,tIdx){"
            "if(ev.button!==0)return;"
            "ev.preventDefault();ev.stopPropagation();"
            "if(_sbTokSel&&_sbTokSel.sc===sc&&_sbTokSel.lo<_sbTokSel.hi&&(tIdx===_sbTokSel.lo||tIdx===_sbTokSel.hi)){"
            "var opp=(tIdx===_sbTokSel.lo)?_sbTokSel.hi:_sbTokSel.lo;"
            "_sbTokDrag={sc:sc,anchor:opp,end:tIdx,moved:false,isResize:true};return;}"
            "_sbBlockDrag=null;_sbBlockSel=null;_sbTokSel=null;"
            "_sbTokDrag={sc:sc,anchor:tIdx,end:tIdx,moved:false,isResize:false};"
            "_sbPaintTokRange(sc,tIdx,tIdx);}"
            "function sbTokDblClick(ev,sc,tIdx){"
            "ev.preventDefault();ev.stopPropagation();_sbTokDrag=null;"
            "_sbCommitTokSelection(sc,tIdx,tIdx);}"
            "function _sbPaintBlockRange(sIdx,lo,hi){"
            "_sbClearClasses();"
            "_sbBlocks(sIdx).forEach(function(el){var i=parseInt(el.dataset.bidx,10);"
            "if(i>=lo&&i<=hi){el.classList.add('sb-range-selected');"
            "if(lo<hi&&(i===lo||i===hi))el.classList.add('sb-range-edge');}});}"
            "function _sbCommitBlockSelection(sIdx,lo,hi){"
            "_sbTokDrag=null;_sbTokSel=null;_sbBlockSel={sIdx:sIdx,lo:lo,hi:hi};"
            "_sbPaintBlockRange(sIdx,lo,hi);"
            "var parts=[];"
            "_sbBlocks(sIdx).forEach(function(el){var i=parseInt(el.dataset.bidx,10);"
            "if(i>=lo&&i<=hi)parts.push(el.dataset.text||'');});"
            "_sbCombined=parts.join('');"
            "sbLookup(_sbCombined,'','','phrase');}"
            "function sbBlockRangeEnter(sIdx,bIdx){if(!_sbBlockDrag||_sbBlockDrag.sIdx!==sIdx)return;"
            "if(bIdx!==_sbBlockDrag.end){_sbBlockDrag.moved=true;_sbBlockDrag.end=bIdx;"
            "var lo=Math.min(_sbBlockDrag.anchor,bIdx),hi=Math.max(_sbBlockDrag.anchor,bIdx);"
            "_sbPaintBlockRange(sIdx,lo,hi);}}"
            "function sbBlockRangeDown(ev,sIdx,bIdx){"
            "if(ev.button!==0)return;"
            "if(ev.target&&ev.target.closest('.sb-tok-wrap,.sb-tok,.sb-tok-bar,.sb-tok-delim,button,a'))return;"
            "ev.preventDefault();ev.stopPropagation();"
            "document.body.classList.add('sb-dragging');"
            # record initial pointer (ev.clientX, ev.clientY) for block-drag auto-scroll and scroll-sync
            "if(_sbBlockSel&&_sbBlockSel.sIdx===sIdx&&_sbBlockSel.lo<_sbBlockSel.hi&&(bIdx===_sbBlockSel.lo||bIdx===_sbBlockSel.hi)){"
            "var opp=(bIdx===_sbBlockSel.lo)?_sbBlockSel.hi:_sbBlockSel.lo;"
            "_sbBlockDrag={sIdx:sIdx,anchor:opp,end:bIdx,moved:false,isResize:true};return;}"
            "_sbTokDrag=null;_sbTokSel=null;_sbBlockSel=null;"
            "_sbBlockDrag={sIdx:sIdx,anchor:bIdx,end:bIdx,moved:false,isResize:false};"
            "_sbPaintBlockRange(sIdx,bIdx,bIdx);}"
            "function sbBlockDblClick(ev,sIdx,bIdx){"
            "if(ev.target&&ev.target.closest('.sb-tok-wrap,.sb-tok,.sb-tok-bar,.sb-tok-delim,button,a'))return;"
            "ev.preventDefault();ev.stopPropagation();_sbBlockDrag=null;"
            # call _sbStopAutoScroll and clear pointer coordinates on double-click cancel
            "document.body.classList.remove('sb-dragging');"
            "_sbCommitBlockSelection(sIdx,bIdx,bIdx);}"
            "function _sbFinishDrag(){"
            # call _sbStopAutoScroll and clear pointer coordinates before committing drag selection
            "document.body.classList.remove('sb-dragging');"
            "if(_sbTokDrag){var d=_sbTokDrag;_sbTokDrag=null;"
            "if(d.isResize&&!d.moved)return;"
            "var lo=Math.min(d.anchor,d.end),hi=Math.max(d.anchor,d.end);"
            "_sbCommitTokSelection(d.sc,lo,hi);return;}"
            "if(_sbBlockDrag){var b=_sbBlockDrag;_sbBlockDrag=null;"
            "if(b.isResize&&!b.moved){_sbCommitBlockSelection(b.sIdx,b.end,b.end);return;}"
            "var blo=Math.min(b.anchor,b.end),bhi=Math.max(b.anchor,b.end);"
            "_sbCommitBlockSelection(b.sIdx,blo,bhi);}}"
            # attach mousemove on window (instead of document) so pointer coordinates keep updating when dragged past viewport edge
            # inside mousemove while _sbBlockDrag is active:
            # store (ev.clientX, ev.clientY)
            # call _sbSyncBlockDragAtPointer to update selection across blocks and 8px gaps
            # call _sbUpdateAutoScroll to start/stop edge scrolling
            "document.addEventListener('mousemove',function(ev){"
            "if(!_sbBlockDrag&&!_sbTokDrag)return;"
            "if((ev.buttons&1)===0){_sbFinishDrag();return;}"
            "if(_sbBlockDrag&&ev.target&&ev.target.closest){"
            "var blk=ev.target.closest('.sb-block');"
            "if(blk){var si=parseInt(blk.dataset.sidx,10),bi=parseInt(blk.dataset.bidx,10);"
            "if(si===_sbBlockDrag.sIdx)sbBlockRangeEnter(si,bi);}}});"
            # listen to window 'scroll' (passive) so mouse-wheel scrolling during an active block drag also syncs selection via _sbSyncBlockDragAtPointer
            "document.addEventListener('dragstart',function(ev){"
            "if(_sbBlockDrag||_sbTokDrag)ev.preventDefault();});"
            "window.addEventListener('mouseup',_sbFinishDrag);"
            "window.addEventListener('blur',_sbFinishDrag);"
            "document.addEventListener('keydown',function(e){"
            "if(e.key==='Escape'){sbRangeClear();}"
            "else if((e.ctrlKey||e.metaKey)&&(e.key==='c'||e.key==='C')){"
            "var sel=window.getSelection?window.getSelection().toString().trim():'';"
            "if(!sel&&_sbCombined){e.preventDefault();sbCopyText(_sbCombined);}}});"
            "</script></body></html>"
        )
