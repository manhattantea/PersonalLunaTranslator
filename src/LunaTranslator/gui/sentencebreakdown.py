from __future__ import annotations

import functools
import html
import json
import re
import threading
from traceback import print_exc
from typing import List, Optional
import qtawesome
import NativeUtils
from NativeUtils import MenuItem
import gobject
from qtsymbols import *
from myutils.config import globalconfig
from myutils.sentence_breakdown import (
    SentenceBreakdown,
    _contains_kanji,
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
        self.setWindowTitle("Sentence Breakdown Settings")
        self.setMinimumWidth(340)
        form = LFormLayout(self)
        form.setContentsMargins(12, 12, 12, 12)
        form.setSpacing(8)

        token_mode_sw = getsimpleswitch(
            globalconfig,
            "sentencebreakdown_token_mode",
            default=False,
            callback=parent._on_token_mode_changed,
            parent=self,
        )
        form.addRow("Vertical token cards (beta)", token_mode_sw)

        pin_header_sw = getsimpleswitch(
            globalconfig,
            "sentencebreakdown_pin_header",
            default=True,
            callback=parent._apply_pin_pref,
            parent=self,
        )
        form.addRow("Pin sentence header", pin_header_sw)

        card_hover_sw = getsimpleswitch(
            globalconfig,
            "sentencebreakdown_card_hover",
            default=True,
            callback=parent._apply_card_hover_pref,
            parent=self,
        )
        form.addRow("Card & token hover highlight", card_hover_sw)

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
    _conjugate_signal = pyqtSignal(str, str, str, str, str, str)
    _copy_signal = pyqtSignal(str)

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
        self._selected_range_text = ""
        self.status_label: Optional[QLabel] = None
        self.webview: Optional[auto_select_webview] = None
        # Dedicated secondary "Look Up Sentence" window (independent geometry & dictionary filter from main toolbar searchwordW)
        self._sentence_searchwordW = None
        # Dedicated standalone "Conjugations" window (closeashidewindow with saved geometry, font controls, Plain/Polite toggle)
        self._conjugationW = None

        self.getnewsentencesignal.connect(self._on_new_hooked_text)
        self._progress_signal.connect(self._on_worker_progress)
        self._conjugate_signal.connect(
            self._open_conjugation_window, Qt.ConnectionType.QueuedConnection
        )
        # Keep clipboard writes off WebView2's COM callback stack
        self._copy_signal.connect(self._do_copy, Qt.ConnectionType.QueuedConnection)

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

        btn_settings = getIconButton(
            callback=lambda: SentenceBreakdownFontDialog(self),
            icon="fa.gear",
            tips="Settings",
            parent=topbar,
        )
        bar_layout.addWidget(btn_settings)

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
        self.webview.bind("luna_sb_conjugate", self._js_conjugate)
        self.webview.bind("luna_sb_selection", self._js_selection)
        self.webview.on_menu = self._on_webview_menu

        root_layout.addWidget(topbar)
        root_layout.addWidget(self.webview, 1)
        self.setCentralWidget(central)

        self._safe_set_html(self._render_document_html())

    def _js_speak(self, text: str):
        if text and getattr(gobject, "base", None):
            gobject.base.read_text(text)

    def _js_copy(self, text: str):
        if text:
            self._copy_signal.emit(text)

    def _do_copy(self, text: str):
        if not text:
            return
        try:
            NativeUtils.ClipBoard.setText(text)
        except Exception:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(text)

    def _js_selection(self, text: str):
        self._selected_range_text = text or ""

    def _on_webview_menu(self, selectedtext: str):
        if not selectedtext and self._selected_range_text:
            return [
                MenuItem(
                    text="Copy",
                    clicked=functools.partial(self._do_copy, self._selected_range_text),
                )
            ]
        return []

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Copy) and self._selected_range_text:
            self._do_copy(self._selected_range_text)
            event.accept()
            return
        super().keyPressEvent(event)

    def _get_sentence_searchword_window(self):
        if self._sentence_searchwordW is None and getattr(gobject, "base", None):
            base_sw = getattr(gobject.base, "searchwordW", None)
            if base_sw is not None:
                from gui.showword import searchwordW

                win = searchwordW(
                    base_sw.parent(),
                    geo_key="sw_geo_sentence",
                    dict_pref_key="sw_disabled_dicts_sentence",
                    window_title="Look Up Sentence",
                )
                if "sw_geo_sentence" not in globalconfig:
                    win.move(base_sw.pos() + QPoint(40, 40))
                self._sentence_searchwordW = win
        return self._sentence_searchwordW

    def _get_conjugation_window(self):
        if self._conjugationW is None:
            from gui.conjugationwindow import ConjugationWindow

            win = ConjugationWindow(self.parent())
            if "conjugation_geo" not in globalconfig:
                win.move(self.pos() + QPoint(40, 40))
            self._conjugationW = win
        return self._conjugationW

    def _js_conjugate(
        self,
        lemma: str,
        reading: str = "",
        word_class: str = "",
        gloss: str = "",
        surface: str = "",
        conj_keys: str = "",
    ):
        if not lemma:
            return
        # Route via QueuedConnection so ConjugationWindow creation and WebView2 setHtml
        # never run synchronously inside SentenceBreakdownWindow's JS callback stack
        self._conjugate_signal.emit(
            lemma,
            reading or "",
            word_class or "",
            gloss or "",
            surface or "",
            conj_keys or "",
        )

    def _open_conjugation_window(
        self,
        lemma: str,
        reading: str = "",
        word_class: str = "",
        gloss: str = "",
        surface: str = "",
        conj_keys: str = "",
    ):
        if not lemma:
            return
        win = self._get_conjugation_window()
        if win is not None:
            win.show_conjugations(lemma, reading, word_class, gloss, surface, conj_keys)

    def _on_token_mode_changed(self, *_args):
        if self._current_text:
            self._start_analysis(self._current_text)
        elif self._loaded:
            self._safe_set_html(self._render_document_html())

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
            getattr(gobject.base, "searchwordW", None)
            if target == "token"
            else self._get_sentence_searchword_window()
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

    def _apply_pin_pref(self, *_args):
        if self.webview is None:
            return
        enabled = bool(globalconfig.get("sentencebreakdown_pin_header", True))
        self.webview.eval(
            "if(window.sbSetPinHeader)sbSetPinHeader({});".format(
                "true" if enabled else "false"
            )
        )

    def _apply_card_hover_pref(self, *_args):
        if self.webview is None:
            return
        enabled = bool(globalconfig.get("sentencebreakdown_card_hover", True))
        self.webview.eval(
            "if(window.sbSetCardHover)sbSetCardHover({});".format(
                "true" if enabled else "false"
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
        token_mode = bool(globalconfig.get("sentencebreakdown_token_mode", False))
        precomputed = build_local_preview(text, token_mode=token_mode)
        self._breakdowns = precomputed[0]
        if self.status_label is not None:
            if token_mode:
                total_sents = len(self._breakdowns)
                self.status_label.setText(
                    "Analyzing... (0 / {} sentences)".format(total_sents)
                    if total_sents
                    else "Analyzing..."
                )
            else:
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
                    token_mode=token_mode,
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

        token_mode = bool(globalconfig.get("sentencebreakdown_token_mode", False))
        total_sents = len(breakdowns)
        total_blocks = sum(len(sb.blocks) for sb in breakdowns)
        done_blocks = sum(1 for sb in breakdowns for b in sb.blocks if not b.loading)

        if self.status_label is not None:
            if stage in ("loading", "progress"):
                if token_mode:
                    done_sents = sum(
                        1
                        for sb in breakdowns
                        if sb.token_cards
                        and all(not tc.loading for tc in sb.token_cards)
                    )
                    self.status_label.setText(
                        "Analyzing... ({} / {} sentences)".format(
                            done_sents, total_sents
                        )
                    )
                else:
                    self.status_label.setText(
                        "Analyzing... ({} / {} blocks)".format(
                            done_blocks, total_blocks
                        )
                    )
            elif stage == "done":
                if token_mode:
                    total_tokens = sum(len(sb.token_cards) for sb in breakdowns)
                    self.status_label.setText(
                        "Ready — {} sentences, {} tokens".format(
                            total_sents, total_tokens
                        )
                    )
                else:
                    self.status_label.setText(
                        "Ready — {} sentences, {} blocks".format(
                            total_sents, total_blocks
                        )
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
        self._selected_range_text = ""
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
        self,
        tokens,
        sentence: str,
        fallback_html: str,
        scope_id: str = "",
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
                    "onmouseenter=\"sbTokRangeEnter('{sc}',{ti});sbTokHoverIn('{sc}',{ti})\" "
                    'onmouseleave="sbTokHoverOut(\'{sc}\')">'
                    "{tok}"
                    '<span class="sb-tok-bar" role="button" tabindex="-1" '
                    "onmousedown=\"sbTokRangeDown(event,'{sc}',{ti})\" "
                    'onclick="event.stopPropagation()" '
                    'title="Click for single word, drag for range, or drag endpoints to adjust"></span>'
                    "</span>".format(
                        sc=scope_attr,
                        ti=t_idx,
                        w=word_attr,
                        p=proto_attr,
                        tok=tok_span,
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

    @staticmethod
    # <~>
    # Maps both vertical token cards and classic phrase blocks onto their char-span-aligned
    # sentence-header token indices so bidirectional hover mirroring works identically in both modes.
    # Replaces the vertical-only _map_token_cards_to_header_tidxs helper.
    # <~>
    def _map_surfaces_to_header_tidxs(
        sentence: str,
        tokens,
        surfaces: List[str],
        item_tokens_list: Optional[List] = None,
    ) -> List[List[int]]:
        # return list of empty lists if sentence, tokens, or surfaces is empty

        # build tok_spans list of (t_idx, start, end) for all non-delimiter, non-empty tokens in forward order

        # forward-only scan over surfaces (with optional parallel item_tokens_list for classic phrase blocks)
        # initialize cpos = 0 and empty result list
        for idx, surf in enumerate(surfaces):
            # if surf is empty, append [] and continue
            # find surf in sentence starting at cpos
            # if found at pos:
                # set end = pos + len(surf), advance cpos = end
                # append all ti in tok_spans overlapping [pos, end)
            # else if item_tokens_list has non-empty tokens for idx:
                # find first and last non-delimiter item token words forward from cpos in sentence
                # if matched span [lo_pos, hi_end) found:
                    # advance cpos = hi_end and append all overlapping ti from tok_spans
                # else: append []
            # else:
                # append [] without advancing cpos so later items still align
        # return result
        return [[] for _ in (surfaces or ())]

    @classmethod
    def _map_token_cards_to_header_tidxs(
        cls,
        sentence: str,
        tokens,
        token_cards,
    ) -> List[List[int]]:
        return cls._map_surfaces_to_header_tidxs(
            sentence, tokens, [tc.surface or "" for tc in (token_cards or ())]
        )

    def _render_token_cards_html(
        self,
        s_idx: int,
        sb: SentenceBreakdown,
    ) -> str:
        sent_attr = html.escape(sb.sentence, quote=True)
        if not sb.token_cards:
            return (
                '<div class="sb-tcards" data-sidx="{sidx}" data-sentence="{s}">'
                '<div class="sb-muted">No tokens</div>'
                "</div>"
            ).format(sidx=s_idx, s=sent_attr)

        card_tidxs = self._map_token_cards_to_header_tidxs(
            sb.sentence, sb.tokens, sb.token_cards
        )
        rows: List[str] = []
        for c_idx, tc in enumerate(sb.token_cards):
            surf_attr = html.escape(tc.surface, quote=True)
            proto_attr = html.escape(tc.prototype or "", quote=True)
            surf_disp = tc.ruby_html or html.escape(tc.surface)
            # Speak contextual reading for isolated homograph kanji cards; keep kanji otherwise for natural pitch accent
            speak_text = (
                tc.surface_reading
                if (
                    tc.ambiguous_reading
                    and tc.surface_reading
                    and _contains_kanji(tc.surface)
                )
                else tc.surface
            )
            speak_attr = html.escape(speak_text, quote=True)

            pos_html = (
                '<span class="sb-pos-pill">{}</span>'.format(html.escape(tc.pos_label))
                if tc.pos_label
                else ""
            )

            if tc.gloss:
                gloss_html = '<div class="sb-tcard-gloss">{}</div>'.format(
                    html.escape(tc.gloss)
                )
            elif tc.loading:
                gloss_html = '<div class="sb-muted">Loading...</div>'
            else:
                gloss_html = ""

            form_html = (
                '<div class="sb-tcard-form">{}</div>'.format(html.escape(tc.form_chain))
                if tc.form_chain
                else ""
            )

            conj_html = ""
            if tc.conjugatable:
                lemma_attr = html.escape(tc.prototype or tc.surface, quote=True)
                rd_attr = html.escape(tc.reading or "", quote=True)
                wc_attr = html.escape(tc.verb_class or "", quote=True)
                gl_attr = html.escape(tc.gloss or "", quote=True)
                ck_attr = html.escape(tc.conj_keys or "", quote=True)
                tip_text = (
                    "Show conjugations ({})".format(tc.verb_class)
                    if tc.verb_class
                    else "Show conjugations"
                )
                conj_html = (
                    '<button class="sb-conj-btn" type="button" '
                    'data-lemma="{lemma}" data-reading="{rd}" data-wcls="{wc}" data-gloss="{gl}" '
                    'data-surface="{surf}" data-conj="{ck}" '
                    'onclick="event.stopPropagation();sbConjugate(this.dataset.lemma,this.dataset.reading,this.dataset.wcls,this.dataset.gloss,this.dataset.surface,this.dataset.conj)" '
                    'title="{tip}">Conjugations</button>'.format(
                        lemma=lemma_attr,
                        rd=rd_attr,
                        wc=wc_attr,
                        gl=gl_attr,
                        surf=surf_attr,
                        ck=ck_attr,
                        tip=html.escape(tip_text, quote=True),
                    )
                )

            tidxs_attr = ",".join(str(i) for i in card_tidxs[c_idx])
            # <~>
            # Tags vertical token card rows with shared .sb-item-row attributes (data-kind="card",
            # data-iidx, data-tidxs, data-word, data-proto) and routes hover/drag into the unified
            # sbItemHoverIn/Out and sbItemRangeDown/Enter handlers shared with classic phrase blocks.
            # <~>
            # emit .sb-tcard-row.sb-item-row with data-kind="card", data-sidx, data-iidx=c_idx,
            # data-tidxs=tidxs_attr, data-word=surf_attr, data-proto=proto_attr,
            # onmouseenter="sbItemHoverIn(s_idx, c_idx)", onmouseleave="sbItemHoverOut()"
            # wire .sb-tcard-rail and .sb-tcard.sb-item-body onmousedown/onmouseenter to sbItemRangeDown/Enter
            # keep existing left/right/actions layout, independent copy/speak buttons, and Conjugations button intact
            rows.append(
                '<div class="sb-tcard-row" data-sidx="{sidx}" data-cidx="{cidx}" '
                'data-tidxs="{tidxs}" '
                'onmouseenter="sbCardHoverIn({sidx},{cidx})" '
                'onmouseleave="sbCardHoverOut()">'
                '<span class="sb-tcard-rail" role="button" tabindex="-1" '
                'onmousedown="sbCardRangeDown(event,{sidx},{cidx})" '
                'onmouseenter="sbCardRangeEnter({sidx},{cidx})" '
                'title="Click for single word, drag for range, or drag endpoints to adjust"></span>'
                '<div class="sb-tcard" data-sidx="{sidx}" data-cidx="{cidx}" '
                'data-word="{w}" data-proto="{p}" '
                'onmousedown="sbCardRangeDown(event,{sidx},{cidx})" '
                'onmouseenter="sbCardRangeEnter({sidx},{cidx})">'
                '<div class="sb-tcard-left">'
                '<div class="sb-tcard-surf">{surf}</div>'
                "{pos}"
                "</div>"
                '<div class="sb-tcard-right">'
                "{gloss}"
                "{form}"
                "</div>"
                '<div class="sb-tcard-actions">'
                '<div class="sb-tcard-icons">'
                '<button class="sb-btn" type="button" data-text="{w}" '
                'onclick="event.stopPropagation();sbCopyText(this.dataset.text)" '
                'title="Copy token">&#9986;</button>'
                '<button class="sb-btn" type="button" data-text="{speak_w}" '
                'onclick="event.stopPropagation();sbSpeak(this.dataset.text)" '
                'title="Speak token">&#128266;</button>'
                "</div>"
                "{conj}"
                "</div>"
                "</div>"
                "</div>".format(
                    sidx=s_idx,
                    cidx=c_idx,
                    tidxs=tidxs_attr,
                    w=surf_attr,
                    speak_w=speak_attr,
                    p=proto_attr,
                    surf=surf_disp,
                    pos=pos_html,
                    gloss=gloss_html,
                    form=form_html,
                    conj=conj_html,
                )
            )

        return (
            '<div class="sb-tcards" data-sidx="{sidx}" data-sentence="{s}">{rows}</div>'
        ).format(sidx=s_idx, s=sent_attr, rows="".join(rows))

    # <~>
    # Renders classic phrase blocks using the same .sb-item-row contract, header-token span
    # mapping, bidirectional hover mirroring, unified range drag, and independent copy button
    # as vertical token cards so both modes share identical QoL behavior.
    # <~>
    def _render_phrase_blocks_html(
        self,
        s_idx: int,
        sb: SentenceBreakdown,
    ) -> str:
        # map each block in sb.blocks to header token indices via _map_surfaces_to_header_tidxs(sb.sentence, sb.tokens, [b.text ...], [b.tokens ...])
        # build block_cards list:
        for b_idx, block in enumerate(sb.blocks):
            # render interactive block-title tokens via _render_tokens_html(block.tokens, block.sentence, block.ruby_html or escaped block.text, scope_id="b-{s_idx}-{b_idx}")
            # select body HTML: _clean_cishu_html(block.cishu_html), or "Translating..." while block.loading, or muted token summary fallback
            # emit .sb-block.sb-item-row.sb-item-body with data-kind="block", data-sidx=s_idx, data-iidx=b_idx,
            # data-tidxs=comma-joined header indices, data-word=escaped block.text, data-proto="",
            # onmouseenter="sbItemHoverIn(s_idx, b_idx);sbItemRangeEnter(s_idx, b_idx)", onmouseleave="sbItemHoverOut()",
            # onmousedown="sbItemRangeDown(event, s_idx, b_idx)" (drop legacy sbBlockDblClick)
            # inside .sb-block-head: keep .sb-block-title and .sb-actions with independent sbCopyText (title "Copy block"), sbSpeak, and sbLookup(word, sentence, '', 'phrase')
            # inside .sb-block-body: render body HTML
            pass
        # wrap block_cards in <div class="sb-blocks" data-sidx="{s_idx}" data-sentence="{sent_attr}">
        return ""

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
            # <~>
            # Emits one shared sentence section and header bar for both Vertical Token Cards and
            # Classic Phrase Blocks so data-sidx, data-sentence, sticky header, token selection,
            # and independent sentence copy/speak/lookup buttons never diverge between modes.
            # <~>
            token_mode = bool(globalconfig.get("sentencebreakdown_token_mode", False))
            for s_idx, sb in enumerate(self._breakdowns):
                # render sentence header tokens via _render_tokens_html(sb.tokens, sb.sentence, sb.ruby_html or escaped sentence, scope_id="s-{s_idx}")
                # render body_html via _render_token_cards_html(s_idx, sb) when token_mode is True, else _render_phrase_blocks_html(s_idx, sb)
                # emit shared <section class="sb-sentence" data-sidx="{s_idx}" data-sentence="{sent_attr}">
                # containing <header class="sb-sentence-head"> with #idx badge, .sb-sentence-text,
                # and independent actions: Copy sentence (sbCopyText), Speak sentence (sbSpeak), Look up full sentence (sbLookup(..., 'phrase'))
                # followed directly by body_html
                pass

        body_classes = []
        if globalconfig.get("sentencebreakdown_pin_header", True):
            body_classes.append("sb-pin-enabled")
        if globalconfig.get("sentencebreakdown_card_hover", True):
            body_classes.append("sb-card-hover")
        body_class_attr = " ".join(body_classes)

        return (
            '<!DOCTYPE html><html><head><meta charset="utf-8"><style>'
            ":root{" + vars_css + ";--bg:#f7f8fa;--card:#ffffff;--block:#fafbfc;"
            "--fg:#1e2329;--muted:#667085;--border:#e2e6ec;--accent:#3b82f6;--warn-bg:#fff7e6;--warn-bd:#f5c26b;"
            "--card-hover-bg:#eef3fb;"
            "--tokbar-idle:#C5E1F7;}"
            "@media (prefers-color-scheme: dark){"
            ":root{--bg:#16181d;--card:#1f232b;--block:#262b35;--fg:#e6eaf0;--muted:#9aa4b2;"
            "--border:#323846;--accent:#60a5fa;--warn-bg:#332814;--warn-bd:#926a1c;"
            "--card-hover-bg:#2f3644;"
            "--tokbar-idle:rgba(197,225,247,0.45);}}"
            "*{box-sizing:border-box;}"
            # overflow-x: clip (not hidden) preserves CSS position: sticky in Chromium/WebView2
            "body{margin:0;padding:12px;background:var(--bg);color:var(--fg);outline:none;"
            "font-family:system-ui,-apple-system,'Segoe UI','Yu Gothic UI','Meiryo',sans-serif;"
            "font-size:var(--sb-fs);line-height:1.5;overflow-x:clip;word-wrap:break-word;}"
            ".sb-root{display:flex;flex-direction:column;gap:12px;}"
            ".sb-empty{text-align:center;color:var(--muted);padding:32px 16px;"
            "background:var(--card);border:1px solid var(--border);border-radius:8px;}"
            ".sb-banner{padding:8px 12px;border-radius:6px;background:var(--warn-bg);"
            "border:1px solid var(--warn-bd);font-size:calc(1em * var(--sb-meta-scale));}"
            ".sb-sentence{background:var(--card);border:1px solid var(--border);"
            "border-radius:8px;padding:10px 12px;}"
            ".sb-sentence-head{display:flex;align-items:flex-start;gap:8px;"
            "margin:-10px -12px 8px -12px;padding:10px 12px 8px 12px;"
            "background:var(--card);border-bottom:1px solid var(--border);border-radius:8px 8px 0 0;}"
            "body.sb-pin-enabled .sb-sentence-head:not(.sb-unpinned){position:sticky;top:0;z-index:20;}"
            ".sb-sentence-head.sb-stuck{border-radius:0;box-shadow:0 3px 10px rgba(0,0,0,0.10);}"
            "@media (prefers-color-scheme: dark){.sb-sentence-head.sb-stuck{box-shadow:0 3px 10px rgba(0,0,0,0.35);}}"
            "@media (max-height: 460px),(max-width: 480px){.sb-sentence-head.sb-stuck{padding:6px 10px;}}"
            ".sb-badge{font-size:calc(1em * var(--sb-meta-scale));font-weight:600;color:var(--accent);flex:0 0 auto;}"
            ".sb-sentence-text{font-weight:600;font-size:calc(1em * var(--sb-sentence-scale));flex:1 1 auto;}"
            ".sb-blocks{display:flex;flex-direction:column;gap:8px;}"
            ".sb-block{background:var(--block);border:1px solid var(--border);"
            "border-left:3px solid var(--accent);border-radius:6px;padding:6px 10px;"
            "cursor:pointer;transition:background 0.12s,border-color 0.12s;}"
            # apply identical soft hover surface tint on direct hover and header-token mirror hover for classic .sb-block rows
            "body.sb-card-hover .sb-block:not(.sb-range-selected):hover,"
            "body.sb-card-hover .sb-block.sb-mirror-hover:not(.sb-range-selected){background:var(--card-hover-bg);}"
            ".sb-block-head{display:flex;align-items:flex-start;gap:8px;margin-bottom:2px;}"
            ".sb-block-title{color:var(--fg);text-decoration:none;font-weight:600;"
            "font-size:calc(1em * var(--sb-block-scale));flex:1 1 auto;}"
            ".sb-actions{display:flex;flex-direction:column;align-items:center;gap:2px;flex:0 0 auto;}"
            ".sb-tok{cursor:pointer;border-radius:3px;padding:0 1px;transition:background 0.1s,color 0.1s;}"
            ".sb-tok:hover,body.sb-card-hover .sb-tok-wrap.sb-mirror-hover .sb-tok{"
            "color:var(--accent);background:rgba(59,130,246,0.14);text-decoration:underline;}"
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
            ".sb-tcards{display:flex;flex-direction:column;gap:6px;}"
            ".sb-tcard-row{display:flex;align-items:stretch;gap:6px;}"
            ".sb-tcard-rail{width:4px;flex:0 0 4px;border-radius:2px;background:var(--tokbar-idle);"
            "cursor:pointer;transition:background 0.12s;user-select:none;-webkit-user-select:none;}"
            # Keep rail highlight limited to direct rail hover or selected rows so hovering card body never mimics selection
            ".sb-tcard-rail:hover,.sb-tcard-row.sb-range-selected .sb-tcard-rail{background:var(--accent);}"
            ".sb-tcard{flex:1 1 auto;min-width:0;display:flex;align-items:flex-start;gap:10px;"
            "background:var(--block);border:1px solid var(--border);border-radius:6px;padding:7px 10px;"
            "cursor:pointer;transition:background 0.12s,border-color 0.12s;}"
            "body.sb-card-hover .sb-tcard-row:not(.sb-range-selected):hover .sb-tcard,"
            "body.sb-card-hover .sb-tcard-row.sb-mirror-hover:not(.sb-range-selected) .sb-tcard{background:var(--card-hover-bg);}"
            ".sb-tcard.sb-range-selected{border-color:var(--accent);background:rgba(59,130,246,0.11);}"
            ".sb-tcard.sb-range-edge,.sb-tcard-row.sb-range-edge .sb-tcard-rail{cursor:ns-resize;}"
            ".sb-tcard-left{min-width:115px;max-width:38%;flex:0 0 auto;display:flex;"
            "flex-direction:column;align-items:flex-start;gap:4px;}"
            ".sb-tcard-surf{font-weight:700;font-size:calc(1em * var(--sb-block-scale));line-height:1.35;}"
            ".sb-pos-pill{display:inline-block;padding:1px 6px;border-radius:4px;"
            "font-size:calc(0.76em * var(--sb-meta-scale));font-weight:600;color:#ffffff;"
            "background:#2563eb;user-select:none;-webkit-user-select:none;}"
            "@media (prefers-color-scheme: dark){.sb-pos-pill{background:#3b82f6;}}"
            ".sb-tcard-right{flex:1 1 auto;min-width:0;display:flex;flex-direction:column;gap:2px;padding-top:1px;}"
            ".sb-tcard-gloss{font-size:calc(1em * var(--sb-cishu-scale));color:var(--fg);}"
            ".sb-tcard-form{font-size:calc(1em * var(--sb-meta-scale));color:var(--muted);}"
            ".sb-tcard-actions{display:flex;flex-direction:column;align-items:flex-end;gap:4px;flex:0 0 auto;"
            "user-select:none;-webkit-user-select:none;}"
            ".sb-tcard-icons{display:flex;align-items:center;gap:2px;}"
            ".sb-conj-btn{border:1px solid var(--border);background:transparent;color:var(--muted);"
            "cursor:pointer;padding:2px 7px;border-radius:4px;font-size:calc(0.85em * var(--sb-meta-scale));"
            "font-weight:600;white-space:nowrap;transition:border-color 0.12s,color 0.12s,background 0.12s;}"
            ".sb-conj-btn:hover{border-color:var(--accent);color:var(--accent);background:rgba(59,130,246,0.08);}"
            '</style></head><body tabindex="-1" class="' + body_class_attr + '">'
            '<div class="sb-root">' + "".join(parts) + "</div>"
            "<script>"
            "function _sbSyncSelectionToHost(t){"
            "if(window.LUNAJSObject&&window.LUNAJSObject.luna_sb_selection)window.LUNAJSObject.luna_sb_selection(t||'');"
            "else if(window.luna_sb_selection)window.luna_sb_selection(t||'');}"
            "function _sbClearNativeSelAndFocus(){"
            "try{var s=window.getSelection&&window.getSelection();if(s&&s.rangeCount)s.removeAllRanges();}catch(e){}"
            "try{window.focus();}catch(e){}"
            "try{if(document.body&&document.body.focus)document.body.focus({preventScroll:true});}catch(e){}}"
            "function sbSpeak(t){if(!t)return;"
            "if(window.LUNAJSObject&&window.LUNAJSObject.luna_sb_speak)window.LUNAJSObject.luna_sb_speak(t);"
            "else if(window.luna_sb_speak)window.luna_sb_speak(t);}"
            "function sbLookup(w,s,p,tgt){if(!w)return;"
            "if(window.LUNAJSObject&&window.LUNAJSObject.luna_sb_lookup)window.LUNAJSObject.luna_sb_lookup(w,s||'',p||'',tgt||'phrase');"
            "else if(window.luna_sb_lookup)window.luna_sb_lookup(w,s||'',p||'',tgt||'phrase');}"
            "function sbConjugate(lemma,rd,wc,gl,surf,ck){if(!lemma)return;"
            "if(window.LUNAJSObject&&window.LUNAJSObject.luna_sb_conjugate)window.LUNAJSObject.luna_sb_conjugate(lemma,rd||'',wc||'',gl||'',surf||'',ck||'');"
            "else if(window.luna_sb_conjugate)window.luna_sb_conjugate(lemma,rd||'',wc||'',gl||'',surf||'',ck||'');}"
            "function sbApplyFontPrefs(varsMap){"
            "var root=document.documentElement;"
            "for(var k in varsMap){root.style.setProperty(k,varsMap[k]);}"
            "document.querySelectorAll('.lunabare').forEach(function(el){"
            "el.style.fontSize='calc(var(--sb-fs) * var(--sb-cishu-scale))';});"
            "_sbScheduleStickyUpdate();}"
            # <~>
            # Unifies item selection, click-and-drag range selection, edge resizing, edge auto-scroll,
            # and bidirectional card/block <-> sentence-header hover mirroring under one shared
            # .sb-item-row controller so vertical token cards and classic phrase blocks stay in sync.
            # <~>
            # state variables: _sbItemSel, _sbItemDrag, _sbTokSel, _sbTokDrag, _sbCombined, _sbDragPt, _sbAutoScrollRaf, _sbAutoScrollLastTs
            # constants: _SB_SCROLL_EDGE=56, _SB_SCROLL_MIN=4, _SB_SCROLL_MAX=22
            # helper _sbItems(sIdx): returns document.querySelectorAll('.sb-item-row[data-sidx="'+sIdx+'"]')
            # helper _sbTokItems(sc): returns document.querySelectorAll('[data-scope="'+sc+'"]')
            # helper _sbClearClasses(): removes sb-range-selected, sb-range-edge from .sb-item-row/.sb-item-body and sb-tok-* from .sb-tok-wrap
            # helper sbRangeClear(): stops auto-scroll, clears _sbItemSel/_sbItemDrag/_sbTokSel/_sbTokDrag/_sbCombined, removes body.sb-dragging, clears classes, syncs empty selection to host
            # helper sbCopyText(t): unchanged clipboard bridge with navigator.clipboard + textarea fallback (remove legacy sbCopyScope)
            #
            # <~> Bidirectional hover mirroring between .sb-item-row (cards OR blocks) and s-* header tokens. <~>
            # _sbHoverKey tracks active hover target ('i:sIdx:iIdx' or 't:sc:tIdx')
            # _sbClearMirrorHover(): clears _sbHoverKey and removes .sb-mirror-hover from .sb-tok-wrap and .sb-item-row
            # sbItemHoverIn(sIdx, iIdx):
            #   if body lacks .sb-card-hover -> clear mirror hover and return
            #   dedup on _sbHoverKey === 'i:'+sIdx+':'+iIdx
            #   clear prior mirror hover, set _sbHoverKey
            #   find .sb-item-row[data-sidx][data-iidx], split dataset.tidxs, add .sb-mirror-hover to each matching s-{sIdx} .sb-tok-wrap
            # sbItemHoverOut(): call _sbClearMirrorHover()
            # sbTokHoverIn(sc, tIdx):
            #   if sc does not start with 's-' (i.e. block-title b-* tokens) -> return without clearing parent block's mirror hover
            #   if body lacks .sb-card-hover -> clear mirror hover and return
            #   dedup on _sbHoverKey === 't:'+sc+':'+tIdx
            #   clear prior mirror hover, set _sbHoverKey
            #   for each .sb-item-row[data-sidx=sc.slice(2)] whose dataset.tidxs contains String(tIdx), add .sb-mirror-hover
            # sbTokHoverOut(sc): if sc starts with 's-', call _sbClearMirrorHover()
            # _sbSyncHoverAtPoint(x, y):
            #   if body lacks .sb-card-hover -> clear mirror hover and return
            #   hit-test elementFromPoint(clamped x, clamped y)
            #   if inside .sb-item-row -> call sbItemHoverIn(sIdx, iIdx)
            #   else if inside .sb-tok-wrap with scope starting with 's-' -> call sbTokHoverIn(scope, tIdx)
            #   else -> call _sbClearMirrorHover()
            #
            # <~> Unified drag-sync, edge auto-scroll, range paint, and lookup dispatch for cards and blocks. <~>
            # _sbSyncItemDragAtPointer():
            #   clamp _sbDragPt into viewport, hit-test elementFromPoint, call _sbSyncHoverAtPoint(cx, cy)
            #   if hit is inside .sb-item-row with matching sIdx -> call sbItemRangeEnter(sIdx, iIdx) and return
            #   otherwise pick nearest .sb-item-row in sIdx vertically by clientY (clamping above first / below last) and call sbItemRangeEnter
            # _sbComputeAutoScrollDelta / _sbAutoScrollStep / _sbUpdateAutoScroll / _sbStopAutoScroll:
            #   same edge-scroll ramp (56px edge, 4..22px per frame) driving _sbSyncItemDragAtPointer() when _sbItemDrag is active
            # _sbPaintItemRange(sIdx, lo, hi):
            #   clear classes, then mark .sb-item-row and its child .sb-item-body (if distinct) with .sb-range-selected and edge .sb-range-edge when lo < hi
            # _sbCommitItemSelection(sIdx, lo, hi):
            #   clear token drag/sel, record _sbItemSel={sIdx, lo, hi}, paint range
            #   collect dataset.word across rows [lo..hi] into _sbCombined, capture singleProto and itemKind ('card'|'block') from lo
            #   clear native text selection + focus body + sync _sbCombined to host
            #   read full sentence from parent .sb-sentence[data-sidx] dataset.sentence
            #   if itemKind === 'card' and lo === hi: call sbLookup(_sbCombined, sent, singleProto, 'token')
            #   else: call sbLookup(_sbCombined, sent, '', 'phrase')
            # sbItemRangeEnter(sIdx, iIdx): update _sbItemDrag.end/moved and repaint range
            # sbItemRangeDown(ev, sIdx, iIdx):
            #   ignore non-left clicks and interactive children (.sb-tok-wrap,.sb-tok,.sb-tok-bar,.sb-tok-delim,.sb-conj-btn,button,a)
            #   preventDefault + stopPropagation, call sbItemHoverIn(sIdx, iIdx), clear native selection, add body.sb-dragging, set _sbDragPt
            #   support edge-resize drag when clicking lo or hi of an existing multi-item _sbItemSel, else start fresh _sbItemDrag and paint single item
            #
            # <~> Token-bar selection (sentence header s-* and classic block-title b-* scopes). <~>
            # keep _sbPaintTokRange, _sbCommitTokSelection (reading parent .sb-sentence[data-sidx] for multi-token s-* drags, empty sentence for single-token clicks),
            # sbTokRangeLeave, sbTokRangeEnter, sbTokRangeDown (clearing _sbItemDrag/_sbItemSel instead of separate block/card vars)
            #
            # <~> Global drag completion, pointer/scroll/blur listeners, empty-space deselect, and Ctrl+C/copy hooks. <~>
            # _sbFinishDrag():
            #   capture lastPt=_sbDragPt, stop auto-scroll, clear _sbDragPt, remove body.sb-dragging
            #   if _sbTokDrag -> commit token range (or single startEnd on unmoved resize)
            #   if _sbItemDrag -> commit item range (or single end on unmoved resize), then if lastPt call _sbSyncHoverAtPoint(lastPt.x, lastPt.y)
            # window mousemove: finish drag if buttons&1===0; if _sbItemDrag -> update _sbDragPt, _sbSyncItemDragAtPointer(), _sbUpdateAutoScroll()
            # window scroll (passive): if _sbItemDrag -> _sbSyncItemDragAtPointer()
            # document dragstart: preventDefault while _sbItemDrag or _sbTokDrag
            # window mouseup: _sbFinishDrag
            # window blur: _sbFinishDrag(); _sbClearMirrorHover()
            # document mouseleave: _sbClearMirrorHover
            # document mousedown: left-click outside scrollbars and outside .sb-item-row,.sb-tcard-rail,.sb-tok,.sb-tok-bar,button,a clears selection via sbRangeClear()
            # document keydown (Escape / Ctrl+C) & copy event: unchanged behavior using _sbCombined
            "var _sbStickyRaf=0;"
            "function sbSetPinHeader(enabled){"
            "document.body.classList.toggle('sb-pin-enabled',!!enabled);"
            "_sbUpdateStickyHeaders();}"
            "function sbSetCardHover(enabled){"
            "document.body.classList.toggle('sb-card-hover',!!enabled);"
            "if(!enabled)_sbClearMirrorHover();}"
            "function _sbUpdateStickyHeaders(){"
            "_sbStickyRaf=0;"
            "var pinOn=document.body.classList.contains('sb-pin-enabled');"
            "var vh=window.innerHeight||0;"
            "var secs=document.querySelectorAll('.sb-sentence');"
            "for(var i=0;i<secs.length;i++){"
            "var sec=secs[i];"
            "var head=sec.querySelector(':scope > .sb-sentence-head');"
            "if(!head)continue;"
            "if(!pinOn||vh<220){"
            "head.classList.add('sb-unpinned');head.classList.remove('sb-stuck');continue;}"
            "var headH=head.offsetHeight,secH=sec.offsetHeight;"
            "if(headH>vh*0.35||secH<=headH+120||secH<=vh*0.55){"
            "head.classList.add('sb-unpinned');head.classList.remove('sb-stuck');continue;}"
            "head.classList.remove('sb-unpinned');"
            "var secRect=sec.getBoundingClientRect(),headRect=head.getBoundingClientRect();"
            "if(secRect.top<-1&&headRect.top<=1&&secRect.bottom>headRect.bottom+2){"
            "head.classList.add('sb-stuck');}"
            "else{head.classList.remove('sb-stuck');}}}"
            "function _sbScheduleStickyUpdate(){"
            "if(!_sbStickyRaf)_sbStickyRaf=requestAnimationFrame(_sbUpdateStickyHeaders);}"
            "window.addEventListener('scroll',_sbScheduleStickyUpdate,{passive:true});"
            "window.addEventListener('resize',_sbScheduleStickyUpdate,{passive:true});"
            "_sbUpdateStickyHeaders();"
            "</script></body></html>"
        )
