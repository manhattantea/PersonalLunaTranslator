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

        root_layout.addWidget(topbar)
        root_layout.addWidget(self.webview, 1)
        self.setCentralWidget(central)

        self._safe_set_html(self._render_document_html())

    def _js_speak(self, text: str):
        if text and getattr(gobject, "base", None):
            gobject.base.read_text(text)

    def _js_lookup(self, word: str, sentence: str = "", prototype: str = ""):
        use_origin = globalconfig.get("usewordoriginfor", {}).get("searchword", False)
        lookup_word = prototype if (prototype and use_origin) else word
        if (
            lookup_word
            and getattr(gobject, "base", None)
            and getattr(gobject.base, "searchwordW", None)
        ):
            gobject.base.searchwordW.search_word.emit(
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

    def _render_tokens_html(self, tokens, sentence: str, fallback_html: str) -> str:
        if not tokens:
            return fallback_html

        out: List[str] = []
        for tok in tokens:
            disp = make_ruby_html([tok]) or html.escape(tok.word)
            if tok.isdeli or tok.isshit or not (tok.word or "").strip():
                out.append(disp)
                continue

            proto = getattr(tok, "prototype", "") or ""
            word_attr = html.escape(tok.word, quote=True)
            proto_attr = html.escape(proto, quote=True)
            tip_text = (
                "Look up {} ({})".format(tok.word, proto)
                if proto and proto != tok.word
                else "Look up {}".format(tok.word)
            )
            tip_attr = html.escape(tip_text, quote=True)
            # Omit sentence so Look Up Word queries the token alone instead of expanding into sentence compounds
            out.append(
                '<span class="sb-tok" role="button" tabindex="0" '
                'data-word="{w}" data-proto="{p}" '
                "onclick=\"sbLookup(this.dataset.word,'',this.dataset.proto)\" "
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
                sent_disp = self._render_tokens_html(
                    sb.tokens, sb.sentence, sb.ruby_html or html.escape(sb.sentence)
                )
                sent_attr = html.escape(sb.sentence, quote=True)
                block_cards: List[str] = []
                for b_idx, block in enumerate(sb.blocks):
                    blk_disp = self._render_tokens_html(
                        block.tokens,
                        block.sentence,
                        block.ruby_html or html.escape(block.text),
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

                    # attach data-sidx, data-bidx, and data-text on .sb-block for contiguous range combining
                    # place a clickable 24x24px block-number pill (.sb-bnum) on the far left of .sb-block-head showing 1-based index (b_idx + 1)
                    # pill fires sbRangeClick(s_idx, b_idx) on click and sbRangeHover(s_idx, b_idx) on mouseenter
                    # keep tokenized .sb-block-title in middle and vertical .sb-actions (🔊 / 📖) on far right unchanged
                    block_cards.append(
                        '<div class="sb-block">'
                        '<div class="sb-block-head">'
                        '<span class="sb-block-title">{disp}</span>'
                        '<div class="sb-actions">'
                        '<button class="sb-btn" type="button" data-text="{w}" '
                        'onclick="sbSpeak(this.dataset.text)" title="Speak block">&#128266;</button>'
                        '<button class="sb-btn" type="button" data-word="{w}" data-sentence="{s}" '
                        "onclick=\"sbLookup(this.dataset.word,this.dataset.sentence,'')\" "
                        'title="Look up full block">&#128214;</button>'
                        "</div>"
                        "</div>"
                        '<div class="sb-block-body">{body}</div>'
                        "</div>".format(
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
                    '<span class="sb-sentence-text">{disp}</span>'
                    '<div class="sb-actions">'
                    '<button class="sb-btn" type="button" data-text="{s}" '
                    'onclick="sbSpeak(this.dataset.text)" title="Speak sentence">&#128266;</button>'
                    '<button class="sb-btn" type="button" data-word="{s}" data-sentence="{s}" '
                    "onclick=\"sbLookup(this.dataset.word,this.dataset.sentence,'')\" "
                    'title="Look up full sentence">&#128214;</button>'
                    "</div>"
                    "</header>"
                    '<div class="sb-blocks">{blocks}</div>'
                    "</section>".format(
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
            "border-left:3px solid var(--accent);border-radius:6px;padding:6px 10px;}"
            ".sb-block-head{display:flex;align-items:flex-start;gap:8px;margin-bottom:2px;}"
            ".sb-block-title{color:var(--fg);text-decoration:none;font-weight:600;"
            "font-size:calc(1em * var(--sb-block-scale));flex:1 1 auto;}"
            ".sb-actions{display:flex;flex-direction:column;align-items:center;gap:2px;flex:0 0 auto;}"
            ".sb-tok{cursor:pointer;border-radius:3px;padding:0 1px;transition:background 0.1s,color 0.1s;}"
            ".sb-tok:hover{color:var(--accent);background:rgba(59,130,246,0.14);text-decoration:underline;}"
            ".sb-btn{border:none;background:transparent;color:var(--muted);cursor:pointer;"
            "padding:2px 4px;border-radius:4px;font-size:calc(1em * var(--sb-meta-scale));flex:0 0 auto;}"
            ".sb-btn:hover{background:var(--border);color:var(--fg);}"
            # CSS for block-number pills, contiguous range states, and floating bottom range bar:
            # .sb-bnum: 24x24px rounded pill on far left of .sb-block-head, subtle border, cursor:pointer, flex:0 0 auto
            # .sb-bnum:hover and active pill: accent background with white text
            # .sb-block.sb-range-anchor / .sb-block.sb-range-selected: accent border + soft accent background tint (rgba(59,130,246,0.10))
            # .sb-block.sb-range-preview: dashed accent border + lighter tint (rgba(59,130,246,0.06)) during hover between click 1 and click 2
            # #sb-range-bar: fixed bar pinned to bottom of viewport (left:12px, right:12px, bottom:10px, z-index:20), hidden until active
            # #sb-range-bar overlays cards without shifting layout; single-line truncated preview + 🔊 Speak + 📖 Look Up + ✕ Clear buttons
            ".sb-block-body .lunabare{padding:2px 0 !important;"
            "font-size:calc(var(--sb-fs) * var(--sb-cishu-scale)) !important;}"
            ".sb-muted{color:var(--muted);font-size:calc(1em * var(--sb-meta-scale));padding:2px 0;}"
            "ruby rt{font-size:calc(1em * var(--sb-ruby-scale));opacity:0.75;}"
            "</style></head><body>"
            '<div class="sb-root">' + "".join(parts) + "</div>"
            # render hidden #sb-range-bar container fixed at bottom of body for range feedback and quick actions
            "<script>"
            "function sbSpeak(t){if(!t)return;"
            "if(window.LUNAJSObject&&window.LUNAJSObject.luna_sb_speak)window.LUNAJSObject.luna_sb_speak(t);"
            "else if(window.luna_sb_speak)window.luna_sb_speak(t);}"
            "function sbLookup(w,s,p){if(!w)return;"
            "if(window.LUNAJSObject&&window.LUNAJSObject.luna_sb_lookup)window.LUNAJSObject.luna_sb_lookup(w,s||'',p||'');"
            "else if(window.luna_sb_lookup)window.luna_sb_lookup(w,s||'',p||'');}"
            "function sbApplyFontPrefs(varsMap){"
            "var root=document.documentElement;"
            "for(var k in varsMap){root.style.setProperty(k,varsMap[k]);}"
            "document.querySelectorAll('.lunabare').forEach(function(el){"
            "el.style.fontSize='calc(var(--sb-fs) * var(--sb-cishu-scale))';});}"
            # JS 2-click contiguous block range state machine (no modifiers or dragging required):
            # state: idle (anchor=null) | anchoring (anchor={sIdx, bIdx}) | selected (lo..=hi highlighted, next click starts fresh anchor)
            # sbRangeClear(): remove .sb-range-anchor, .sb-range-preview, .sb-range-selected from all blocks, reset anchor=null, hide #sb-range-bar
            # sbRangeHover(sIdx, bIdx):
            #   if anchor is null or anchor.sIdx != sIdx -> return
            #   compute lo = min(anchor.bIdx, bIdx), hi = max(anchor.bIdx, bIdx)
            #   toggle .sb-range-preview on blocks in sentence sIdx with index in lo..=hi
            # sbRangeClick(sIdx, bIdx):
            #   if anchor is null or anchor.sIdx != sIdx -> enter anchoring state at (sIdx, bIdx)
            #     clear previous highlights, mark block (sIdx, bIdx) with .sb-range-anchor
            #     show #sb-range-bar with "#<bIdx+1> — click another block to combine" and ✕ cancel button
            #   else if anchor.bIdx == bIdx -> cancel selection via sbRangeClear()
            #   else -> combine contiguous blocks lo..=hi in sentence sIdx
            #     concatenate data-text of blocks lo..=hi with no separator
            #     immediately call sbLookup(combined, '', '') to open Look Up Word in 2 clicks total
            #     clear anchor (so next pill click starts a new range), mark lo..=hi with .sb-range-selected
            #     update #sb-range-bar to show "#<lo+1>–<hi+1>", combined text preview, 🔊 Speak, 📖 Look Up, and ✕ Clear
            # bind Escape keydown on document to call sbRangeClear()
            "</script></body></html>"
        )
