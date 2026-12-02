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

_RANGE_MODES = (
    ("underbar", "Under-token bar"),
    ("toggle", "Topbar Range toggle"),
    ("both", "Both (bar + toggle)"),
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

        mode_combo = QComboBox(self)
        cur_mode = globalconfig.get("sentencebreakdown_range_mode", "underbar")
        cur_idx = 0
        for idx, (mode_val, mode_label) in enumerate(_RANGE_MODES):
            mode_combo.addItem(mode_label, mode_val)
            if mode_val == cur_mode:
                cur_idx = idx
        mode_combo.setCurrentIndex(cur_idx)

        def _on_mode_change(idx: int):
            if 0 <= idx < len(_RANGE_MODES):
                globalconfig["sentencebreakdown_range_mode"] = _RANGE_MODES[idx][0]
                parent._apply_range_mode_setting()

        mode_combo.currentIndexChanged.connect(_on_mode_change)
        form.addRow("Token range mode", mode_combo)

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
            globalconfig["sentencebreakdown_range_mode"] = "underbar"
            mode_combo.blockSignals(True)
            mode_combo.setCurrentIndex(0)
            mode_combo.blockSignals(False)
            parent._apply_font_prefs()
            parent._apply_range_mode_setting()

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
        self._range_mode = False
        self.btn_range: Optional[QPushButton] = None
        self.status_label: Optional[QLabel] = None
        self.webview: Optional[auto_select_webview] = None
        # dedicated second Look Up Word window for single tokenized words/kanji (independent position & dictionary filter from main searchwordW)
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

        self.btn_range = QPushButton("Range", topbar)
        self.btn_range.setCheckable(True)
        self.btn_range.setMinimumSize(54, 26)
        self.btn_range.setStyleSheet(
            "QPushButton{padding: 2px 8px; font-weight: 600;}"
            "QPushButton:checked{background: #3b82f6; color: white; border-radius: 4px;}"
        )
        self.btn_range.setToolTip("2-click token range lookup")
        self.btn_range.toggled.connect(self._on_range_toggled)
        self.btn_range.setVisible(
            globalconfig.get("sentencebreakdown_range_mode", "underbar")
            in ("toggle", "both")
        )
        bar_layout.addWidget(self.btn_range)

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

        root_layout.addWidget(topbar)
        root_layout.addWidget(self.webview, 1)
        self.setCentralWidget(central)

        self._safe_set_html(self._render_document_html())

    def _js_speak(self, text: str):
        if text and getattr(gobject, "base", None):
            gobject.base.read_text(text)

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

    def _on_range_toggled(self, checked: bool):
        self._range_mode = bool(checked)
        if self.webview is not None:
            self.webview.eval(
                "if(window.sbSetRangeMode)sbSetRangeMode({});".format(
                    "true" if self._range_mode else "false"
                )
            )

    def _apply_range_mode_setting(self):
        mode = globalconfig.get("sentencebreakdown_range_mode", "underbar")
        show_toggle = mode in ("toggle", "both")
        if self.btn_range is not None:
            self.btn_range.setVisible(show_toggle)
            if not show_toggle and self.btn_range.isChecked():
                self.btn_range.setChecked(False)
        if not show_toggle:
            self._range_mode = False
        if self.webview is not None:
            self.webview.eval(
                "if(window.sbSetRangeUiMode)sbSetRangeUiMode({});".format(
                    json.dumps(mode)
                )
            )
            if not show_toggle:
                self.webview.eval("if(window.sbSetRangeMode)sbSetRangeMode(false);")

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
            tip_attr = html.escape(tip_text, quote=True)
            if scope_attr:
                tok_span = (
                    '<span class="sb-tok" role="button" tabindex="0" '
                    'data-word="{w}" data-proto="{p}" '
                    "onclick=\"sbTokClick(event,'{sc}',{ti},this)\" "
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
                    '<span class="sb-tok-wrap" data-scope="{sc}" data-tidx="{ti}" data-word="{w}" '
                    "onmouseenter=\"sbTokRangeHover('{sc}',{ti})\">"
                    "{tok}"
                    '<span class="sb-tok-bar" role="button" tabindex="-1" '
                    "onclick=\"event.stopPropagation();sbTokRangeClick('{sc}',{ti})\" "
                    'title="Click two bars to look up a token range"></span>'
                    "</span>".format(sc=scope_attr, ti=t_idx, w=word_attr, tok=tok_span)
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
                        'onclick="sbBlockClick(event,{sidx},{bidx})" '
                        'onmouseenter="sbRangeHover({sidx},{bidx})">'
                        '<div class="sb-block-head">'
                        '<span class="sb-block-title" onmouseleave="sbTokRangeLeave(\'{bscope}\')">{disp}</span>'
                        '<div class="sb-actions">'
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
                    'onclick="sbSpeak(this.dataset.text)" title="Speak sentence">&#128266;</button>'
                    '<button class="sb-btn" type="button" data-word="{s}" data-sentence="{s}" '
                    "onclick=\"sbLookup(this.dataset.word,this.dataset.sentence,'','phrase')\" "
                    'title="Look up full sentence">&#128214;</button>'
                    "</div>"
                    "</header>"
                    '<div class="sb-blocks" onmouseleave="sbRangeLeave({sidx})">{blocks}</div>'
                    "</section>".format(
                        sidx=s_idx,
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
            "--fg:#1e2329;--muted:#667085;--border:#e2e6ec;--accent:#3b82f6;--warn-bg:#fff7e6;--warn-bd:#f5c26b;}"
            "@media (prefers-color-scheme: dark){"
            ":root{--bg:#16181d;--card:#1f232b;--block:#262b35;--fg:#e6eaf0;--muted:#9aa4b2;"
            "--border:#323846;--accent:#60a5fa;--warn-bg:#332814;--warn-bd:#926a1c;}}"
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
            ".sb-block.sb-range-anchor,.sb-block.sb-range-selected{"
            "border-color:var(--accent);background:rgba(59,130,246,0.11);}"
            ".sb-block.sb-range-preview{"
            "border-color:var(--accent);border-style:dashed;border-left-style:solid;"
            "background:rgba(59,130,246,0.06);}"
            "#sb-range-bar{display:none;position:fixed;left:12px;right:12px;bottom:10px;z-index:20;"
            "background:var(--card);border:1px solid var(--accent);border-radius:8px;"
            "padding:6px 10px;box-shadow:0 4px 16px rgba(0,0,0,0.18);"
            "align-items:center;gap:8px;font-size:calc(1em * var(--sb-meta-scale));}"
            "#sb-range-bar.sb-show{display:flex;}"
            ".sb-range-label{font-weight:600;color:var(--accent);flex:0 0 auto;}"
            ".sb-range-text{flex:1 1 auto;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}"
            ".sb-range-btns{display:flex;align-items:center;gap:4px;flex:0 0 auto;}"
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
            "border-radius:2px;background:var(--border);transition:background 0.1s,height 0.1s;}"
            ".sb-tok-bar:hover::after{background:var(--accent);height:max(3px,calc(var(--sb-tokbar-h,9px) * 0.6));}"
            "body.sb-mode-toggle .sb-tok-wrap{padding-bottom:0;margin-bottom:0;}"
            "body.sb-mode-toggle .sb-tok-bar{display:none;}"
            "body.sb-range-mode .sb-tok:hover{text-decoration:underline dotted;}"
            ".sb-tok-wrap.sb-tok-anchor .sb-tok,.sb-tok-wrap.sb-tok-selected .sb-tok{"
            "background:rgba(59,130,246,0.16);}"
            ".sb-tok-wrap.sb-tok-anchor .sb-tok-bar::after,.sb-tok-wrap.sb-tok-selected .sb-tok-bar::after{"
            "background:var(--accent);height:max(3px,calc(var(--sb-tokbar-h,9px) * 0.6));}"
            ".sb-tok-wrap.sb-tok-preview .sb-tok{background:rgba(59,130,246,0.08);}"
            ".sb-tok-wrap.sb-tok-preview .sb-tok-bar::after{"
            "background:rgba(59,130,246,0.55);height:max(3px,calc(var(--sb-tokbar-h,9px) * 0.5));}"
            '</style></head><body class="'
            + (
                " ".join(
                    c
                    for c in (
                        "sb-mode-toggle"
                        if globalconfig.get("sentencebreakdown_range_mode", "underbar")
                        == "toggle"
                        else "",
                        "sb-range-mode" if self._range_mode else "",
                    )
                    if c
                )
            )
            + '">'
            '<div class="sb-root">' + "".join(parts) + "</div>"
            '<div id="sb-range-bar">'
            '<span class="sb-range-label" id="sb-range-lbl"></span>'
            '<span class="sb-range-text" id="sb-range-txt"></span>'
            '<div class="sb-range-btns">'
            '<button class="sb-btn" id="sb-range-spk" type="button" title="Speak combined">&#128266;</button>'
            '<button class="sb-btn" id="sb-range-lkp" type="button" title="Look up combined">&#128214;</button>'
            '<button class="sb-btn" type="button" onclick="sbRangeClear()" title="Clear selection">&#10005;</button>'
            "</div></div>"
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
            "var _sbAnchor=null,_sbTokAnchor=null,_sbCombined='';"
            "function _sbBlocks(sIdx){return document.querySelectorAll('.sb-block[data-sidx=\"'+sIdx+'\"]');}"
            "function _sbTokItems(sc){return document.querySelectorAll('[data-scope=\"'+sc+'\"]');}"
            "function _sbClearClasses(){document.querySelectorAll('.sb-block').forEach(function(el){"
            "el.classList.remove('sb-range-anchor','sb-range-preview','sb-range-selected');});"
            "document.querySelectorAll('.sb-tok-wrap').forEach(function(el){"
            "el.classList.remove('sb-tok-anchor','sb-tok-preview','sb-tok-selected');});}"
            "function sbRangeClear(){_sbAnchor=null;_sbTokAnchor=null;_sbCombined='';_sbClearClasses();"
            "var bar=document.getElementById('sb-range-bar');if(bar)bar.classList.remove('sb-show');}"
            "function sbRangeLeave(sIdx){if(!_sbAnchor||_sbAnchor.sIdx!==sIdx)return;"
            "_sbBlocks(sIdx).forEach(function(el){el.classList.remove('sb-range-preview');});}"
            "function sbRangeHover(sIdx,bIdx){if(!_sbAnchor||_sbAnchor.sIdx!==sIdx)return;"
            "var lo=Math.min(_sbAnchor.bIdx,bIdx),hi=Math.max(_sbAnchor.bIdx,bIdx);"
            "_sbBlocks(sIdx).forEach(function(el){var i=parseInt(el.dataset.bidx,10);"
            "el.classList.toggle('sb-range-preview',i>=lo&&i<=hi&&i!==_sbAnchor.bIdx);});}"
            "function sbBlockClick(ev,sIdx,bIdx){"
            "if(ev.target&&ev.target.closest('.sb-tok,.sb-tok-bar,button,a'))return;"
            "var sel=window.getSelection?window.getSelection().toString().trim():'';"
            "if(sel)return;"
            "sbRangeClick(sIdx,bIdx);}"
            "var _sbRangeMode=" + ("true" if self._range_mode else "false") + ";"
            "function sbSetRangeMode(on){_sbRangeMode=!!on;"
            "document.body.classList.toggle('sb-range-mode',_sbRangeMode);"
            "if(!_sbRangeMode&&_sbTokAnchor)sbRangeClear();}"
            "function sbSetRangeUiMode(mode){"
            "document.body.classList.toggle('sb-mode-toggle',mode==='toggle');}"
            "function sbTokClick(ev,sc,tIdx,el){"
            "ev.stopPropagation();"
            "var sel=window.getSelection?window.getSelection().toString().trim():'';"
            "if(sel)return;"
            "if(_sbRangeMode){sbTokRangeClick(sc,tIdx);return;}"
            "sbLookup(el.dataset.word,'',el.dataset.proto,'token');}"
            "function sbTokRangeLeave(sc){if(!_sbTokAnchor||_sbTokAnchor.sc!==sc)return;"
            "_sbTokItems(sc).forEach(function(el){el.classList.remove('sb-tok-preview');});}"
            "function sbTokRangeHover(sc,tIdx){if(!_sbTokAnchor||_sbTokAnchor.sc!==sc)return;"
            "var lo=Math.min(_sbTokAnchor.tIdx,tIdx),hi=Math.max(_sbTokAnchor.tIdx,tIdx);"
            "_sbTokItems(sc).forEach(function(el){var i=parseInt(el.dataset.tidx,10);"
            "el.classList.toggle('sb-tok-preview',i>=lo&&i<=hi&&i!==_sbTokAnchor.tIdx);});}"
            "function sbTokRangeClick(sc,tIdx){"
            "var bar=document.getElementById('sb-range-bar'),lbl=document.getElementById('sb-range-lbl'),"
            "txt=document.getElementById('sb-range-txt'),spk=document.getElementById('sb-range-spk'),"
            "lkp=document.getElementById('sb-range-lkp');"
            "if(!_sbTokAnchor||_sbTokAnchor.sc!==sc){"
            "_sbAnchor=null;_sbClearClasses();_sbTokAnchor={sc:sc,tIdx:tIdx};_sbCombined='';"
            "var el=document.querySelector('.sb-tok-wrap[data-scope=\"'+sc+'\"][data-tidx=\"'+tIdx+'\"]');"
            "if(el)el.classList.add('sb-tok-anchor');"
            "lbl.textContent='Token';txt.textContent='Click another token bar to look up range';"
            "txt.title='';spk.style.display='none';lkp.style.display='none';bar.classList.add('sb-show');return;}"
            "if(_sbTokAnchor.tIdx===tIdx){sbRangeClear();return;}"
            "var lo=Math.min(_sbTokAnchor.tIdx,tIdx),hi=Math.max(_sbTokAnchor.tIdx,tIdx);"
            "_sbClearClasses();var parts=[];"
            "_sbTokItems(sc).forEach(function(el){var i=parseInt(el.dataset.tidx,10);"
            "if(i>=lo&&i<=hi){if(el.classList.contains('sb-tok-wrap'))el.classList.add('sb-tok-selected');"
            "parts.push(el.dataset.word||'');}});"
            "_sbTokAnchor=null;_sbCombined=parts.join('');"
            "lbl.textContent='Tokens';txt.textContent=_sbCombined;txt.title=_sbCombined;"
            "spk.style.display='';lkp.style.display='';"
            "spk.onclick=function(){sbSpeak(_sbCombined);};"
            "lkp.onclick=function(){sbLookup(_sbCombined,'','','token');};"
            "bar.classList.add('sb-show');sbLookup(_sbCombined,'','','token');}"
            "function sbRangeClick(sIdx,bIdx){"
            "var bar=document.getElementById('sb-range-bar'),lbl=document.getElementById('sb-range-lbl'),"
            "txt=document.getElementById('sb-range-txt'),spk=document.getElementById('sb-range-spk'),"
            "lkp=document.getElementById('sb-range-lkp');"
            "if(!_sbAnchor||_sbAnchor.sIdx!==sIdx){"
            "_sbTokAnchor=null;_sbClearClasses();_sbAnchor={sIdx:sIdx,bIdx:bIdx};_sbCombined='';"
            "var el=document.querySelector('.sb-block[data-sidx=\"'+sIdx+'\"][data-bidx=\"'+bIdx+'\"]');"
            "if(el)el.classList.add('sb-range-anchor');"
            "lbl.textContent='#'+(bIdx+1);txt.textContent='Click another block to combine & look up';"
            "txt.title='';spk.style.display='none';lkp.style.display='none';bar.classList.add('sb-show');return;}"
            "if(_sbAnchor.bIdx===bIdx){sbRangeClear();return;}"
            "var lo=Math.min(_sbAnchor.bIdx,bIdx),hi=Math.max(_sbAnchor.bIdx,bIdx);"
            "_sbClearClasses();var parts=[];"
            "_sbBlocks(sIdx).forEach(function(el){var i=parseInt(el.dataset.bidx,10);"
            "if(i>=lo&&i<=hi){el.classList.add('sb-range-selected');parts.push(el.dataset.text||'');}});"
            "_sbAnchor=null;_sbCombined=parts.join('');"
            "lbl.textContent='#'+(lo+1)+'\\u2013'+(hi+1);txt.textContent=_sbCombined;txt.title=_sbCombined;"
            "spk.style.display='';lkp.style.display='';"
            "spk.onclick=function(){sbSpeak(_sbCombined);};"
            "lkp.onclick=function(){sbLookup(_sbCombined,'','','phrase');};"
            "bar.classList.add('sb-show');sbLookup(_sbCombined,'','','phrase');}"
            "document.addEventListener('keydown',function(e){if(e.key==='Escape')sbRangeClear();});"
            "</script></body></html>"
        )
