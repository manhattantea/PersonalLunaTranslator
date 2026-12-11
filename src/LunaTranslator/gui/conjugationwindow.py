from __future__ import annotations

import functools
import html
import json
from typing import Optional
import qtawesome
import gobject
from qtsymbols import *
from myutils.config import globalconfig
from myutils.jp_conjugator import ConjugationTable, conjugate, match_active_forms
from cishu.readingaid import _ruby_html
from gui.dynalang import LDialog, LFormLayout
from gui.usefulwidget import (
    closeashidewindow,
    auto_select_webview,
    create_centered_rect,
    getIconButton,
    getsimpleswitch,
    getspinbox,
)


# Single source of truth for configurable font sizes and table column widths in ConjugationWindow
# Each entry: (config_key, label, css_var, unit, default, min_val, max_val, step)
_CONJ_FONT_PREFS = (
    ("conjugation_fontsize", "Base font size (px)", "--conj-fs", "px", 14, 8, 36, 1),
    (
        "conjugation_head_scale",
        "Header scale",
        "--conj-head-scale",
        "",
        1.25,
        0.50,
        2.50,
        0.05,
    ),
    (
        "conjugation_form_scale",
        "Form column scale",
        "--conj-form-scale",
        "",
        0.88,
        0.50,
        2.50,
        0.05,
    ),
    (
        "conjugation_jp_scale",
        "Conjugation column scale",
        "--conj-jp-scale",
        "",
        1.00,
        0.50,
        2.50,
        0.05,
    ),
    (
        "conjugation_en_scale",
        "Meaning column scale",
        "--conj-en-scale",
        "",
        0.92,
        0.50,
        2.50,
        0.05,
    ),
    (
        "conjugation_col_form_pct",
        "Form column width (%)",
        "--conj-col-form",
        "%",
        28,
        15,
        50,
        1,
    ),
    (
        "conjugation_col_jp_pct",
        "Conjugation column width (%)",
        "--conj-col-jp",
        "%",
        38,
        20,
        60,
        1,
    ),
)


class ConjugationFontDialog(LDialog):
    def __init__(self, parent: "ConjugationWindow") -> None:
        super().__init__(parent, Qt.WindowType.WindowCloseButtonHint)
        self.setWindowTitle("Font & Table Settings")
        self.setMinimumWidth(340)
        form = LFormLayout(self)
        form.setContentsMargins(12, 12, 12, 12)
        form.setSpacing(8)

        widgets = {}
        for (
            cfg_key,
            label,
            _css_var,
            unit,
            default,
            mini,
            maxi,
            step,
        ) in _CONJ_FONT_PREFS:
            is_int = bool(unit)
            spin = getspinbox(
                mini,
                maxi,
                globalconfig,
                cfg_key,
                double=not is_int,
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
                unit,
                default,
                _mini,
                _maxi,
                _step,
            ) in _CONJ_FONT_PREFS:
                globalconfig[cfg_key] = default
                w = widgets[cfg_key]
                w.blockSignals(True)
                w.setValue(int(default) if unit else float(default))
                w.blockSignals(False)
            parent._apply_font_prefs()

        reset_btn.clicked.connect(_reset)
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_row.addWidget(reset_btn)
        form.addRow("", btn_row)

        self.exec()


class ConjugationWindow(closeashidewindow):
    def __init__(self, parent):
        super().__init__(
            parent,
            posinit=globalconfig.get(
                "conjugation_geo", create_centered_rect(520, 560).getRect()
            ),
            possave=functools.partial(globalconfig.__setitem__, "conjugation_geo"),
        )
        self.setWindowTitle("Conjugations")
        self.setWindowIcon(qtawesome.icon("fa.list-alt"))
        self.setMinimumSize(380, 320)

        self._loaded = False
        self._table: Optional[ConjugationTable] = None
        # store active_keys: set[str] for lightly highlighted conjugation rows (persists across Polite/Furigana rerenders)
        self._active_keys: set[str] = set()
        self._render_busy = False
        self._pending_html: Optional[str] = None
        self.header_label: Optional[QLabel] = None
        self.webview: Optional[auto_select_webview] = None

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

        self.header_label = QLabel("Conjugations", topbar)
        self.header_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        bar_layout.addWidget(self.header_label)

        polite_lbl = QLabel("Polite", topbar)
        polite_sw = getsimpleswitch(
            globalconfig,
            "conjugation_polite",
            default=False,
            callback=self._rerender,
            parent=topbar,
        )
        bar_layout.addWidget(polite_lbl)
        bar_layout.addWidget(polite_sw)

        ruby_lbl = QLabel("Furigana", topbar)
        ruby_lbl.setToolTip("Show kanji-only ruby furigana in the Conjugation column")
        ruby_sw = getsimpleswitch(
            globalconfig,
            "conjugation_ruby",
            default=True,
            callback=self._rerender,
            parent=topbar,
        )
        ruby_sw.setToolTip("Show kanji-only ruby furigana in the Conjugation column")
        bar_layout.addWidget(ruby_lbl)
        bar_layout.addWidget(ruby_sw)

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
            callback=lambda: ConjugationFontDialog(self),
            icon="fa.font",
            tips="Font & table settings",
            parent=topbar,
        )
        bar_layout.addWidget(btn_font)

        btn_speak = getIconButton(
            callback=self._speak_lemma,
            icon="fa.music",
            tips="Speak dictionary form",
            parent=topbar,
        )
        bar_layout.addWidget(btn_speak)

        self.webview = auto_select_webview(central, dyna=True)
        self.webview.bind("luna_conj_speak", self._js_speak)
        self.webview.bind("luna_conj_copy", self._js_copy)

        root_layout.addWidget(topbar)
        root_layout.addWidget(self.webview, 1)
        self.setCentralWidget(central)

        self._safe_set_html(self._render_html())

    # <~>
    # Accepts the clicked word's surface form and canonical ichi.moe conjugation keys,
    # resolves the active row key set via match_active_forms, and stores it on the
    # window without changing the user's saved Polite switch.
    # <~>
    # extend signature with surface: str = "" and conj_keys: str = ""
    # compute self._active_keys = match_active_forms(table, surface, conj_keys) after conjugate(...)
    # leave globalconfig["conjugation_polite"] untouched so the user's Polite toggle stays stable
    def show_conjugations(
        self, lemma: str, reading: str, word_class: str, base_gloss: str = ""
    ):
        self._ensure_loaded()
        table = conjugate(lemma, reading, word_class, base_gloss)
        self._table = table
        if self.header_label is not None:
            if table is None:
                self.header_label.setText("No conjugations available")
            elif table.reading and table.reading != table.lemma:
                self.header_label.setText(
                    "{} ({}) · {}".format(table.lemma, table.reading, table.word_class)
                )
            else:
                self.header_label.setText(
                    "{} · {}".format(table.lemma, table.word_class)
                )
        self._safe_set_html(self._render_html())
        self.realshowhidefunction(True)
        self.raise_()
        self.activateWindow()

    def _rerender(self, *_args):
        if self._loaded:
            self._safe_set_html(self._render_html())

    def _font_css_vars(self) -> dict:
        vars_map = {}
        col_pcts = {}
        for (
            cfg_key,
            _label,
            css_var,
            unit,
            default,
            mini,
            maxi,
            _step,
        ) in _CONJ_FONT_PREFS:
            val = globalconfig.get(cfg_key, default)
            if unit:
                clamped = max(int(mini), min(int(maxi), int(val)))
                if unit == "%":
                    col_pcts[css_var] = clamped
                else:
                    vars_map[css_var] = "{}{}".format(clamped, unit)
            else:
                clamped = max(float(mini), min(float(maxi), float(val)))
                vars_map[css_var] = "{:.2f}".format(clamped)

        # Keep Form + Conjugation <= 85% so Meaning always retains at least 15% width
        form_pct = col_pcts.get("--conj-col-form", 28)
        jp_pct = col_pcts.get("--conj-col-jp", 38)
        if form_pct + jp_pct > 85:
            jp_pct = max(20, 85 - form_pct)
            if form_pct + jp_pct > 85:
                form_pct = max(15, 85 - jp_pct)
        vars_map["--conj-col-form"] = "{}%".format(form_pct)
        vars_map["--conj-col-jp"] = "{}%".format(jp_pct)
        return vars_map

    def _apply_font_prefs(self):
        if self.webview is None:
            return
        self.webview.eval(
            "if(window.conjApplyPrefs)conjApplyPrefs({});".format(
                json.dumps(self._font_css_vars())
            )
        )

    def _adjust_font_size(self, delta: int):
        cur = int(globalconfig.get("conjugation_fontsize", 14))
        new_size = max(8, min(36, cur + delta))
        globalconfig["conjugation_fontsize"] = new_size
        self._apply_font_prefs()

    def _speak_lemma(self):
        if self._table is not None and getattr(gobject, "base", None):
            gobject.base.read_text(self._table.lemma)

    def _js_speak(self, text: str):
        if text and getattr(gobject, "base", None):
            gobject.base.read_text(text)

    def _js_copy(self, text: str):
        if not text:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)

    def _safe_set_html(self, doc_html: str):
        if self.webview is None:
            return
        # WebView2 setHtml pumps the native message loop; coalesce nested calls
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

    def _render_html(self) -> str:
        vars_css = ";".join(
            "{}:{}".format(k, v) for k, v in self._font_css_vars().items()
        )
        polite_mode = bool(globalconfig.get("conjugation_polite", False))
        ruby_mode = bool(globalconfig.get("conjugation_ruby", True))

        # <~>
        # Adds a light blue active-row tint and thin left accent bar for rows matching
        # the clicked sentence word, matching the existing hover palette in light and dark themes.
        # <~>
        # add CSS custom properties on :root:
        #   light mode: --row-active:rgba(59,130,246,0.11); --row-active-hover:rgba(59,130,246,0.16);
        #   dark mode:  --row-active:rgba(96,165,250,0.15); --row-active-hover:rgba(96,165,250,0.22);
        # add rules for table.cj-tbl tbody tr.cj-row-active:
        #   background:var(--row-active)
        #   hover background:var(--row-active-hover)
        #   first-child td gets inset 3px left bar in var(--accent) via box-shadow:inset 3px 0 0 var(--accent)
        #   .cj-col-form inside .cj-row-active gets color:var(--accent) and font-weight:600
        css = (
            ":root{" + vars_css + ";--bg:#f7f8fa;--card:#ffffff;"
            "--fg:#1e2329;--muted:#667085;--border:#e2e6ec;--accent:#3b82f6;"
            "--pill-bg:#2563eb;--row-hover:rgba(59,130,246,0.06);}"
            "@media (prefers-color-scheme: dark){"
            ":root{--bg:#16181d;--card:#1f232b;--fg:#e6eaf0;--muted:#9aa4b2;"
            "--border:#323846;--accent:#60a5fa;--pill-bg:#3b82f6;"
            "--row-hover:rgba(96,165,250,0.10);}}"
            "*{box-sizing:border-box;}"
            "body{margin:0;padding:12px;background:var(--bg);color:var(--fg);"
            "font-family:system-ui,-apple-system,'Segoe UI','Yu Gothic UI','Meiryo',sans-serif;"
            "font-size:var(--conj-fs);line-height:1.45;overflow-x:hidden;}"
            ".cj-empty{text-align:center;color:var(--muted);padding:32px 16px;"
            "background:var(--card);border:1px solid var(--border);border-radius:8px;}"
            ".cj-head{background:var(--card);border:1px solid var(--border);border-radius:8px;"
            "padding:10px 12px;margin-bottom:10px;}"
            ".cj-head-top{display:flex;align-items:center;gap:8px;flex-wrap:wrap;}"
            ".cj-lemma{font-weight:700;font-size:calc(1em * var(--conj-head-scale));}"
            ".cj-reading{color:var(--muted);font-size:0.95em;}"
            ".cj-pill{display:inline-block;padding:1px 7px;border-radius:4px;font-size:0.78em;"
            "font-weight:600;color:#ffffff;background:var(--pill-bg);}"
            ".cj-gloss{color:var(--muted);font-size:0.92em;margin-top:4px;}"
            ".cj-table-wrap{background:var(--card);border:1px solid var(--border);"
            "border-radius:8px;overflow:hidden;}"
            "table.cj-tbl{width:100%;border-collapse:collapse;}"
            "table.cj-tbl th{text-align:left;font-size:0.8em;font-weight:600;color:var(--muted);"
            "padding:7px 10px;border-bottom:1px solid var(--border);}"
            "table.cj-tbl td{padding:7px 10px;border-bottom:1px solid var(--border);vertical-align:middle;}"
            "table.cj-tbl tr:last-child td{border-bottom:none;}"
            "table.cj-tbl tbody tr:hover{background:var(--row-hover);}"
            ".cj-col-form{width:var(--conj-col-form);color:var(--muted);font-size:calc(1em * var(--conj-form-scale));white-space:nowrap;}"
            ".cj-col-jp{width:var(--conj-col-jp);font-size:calc(1em * var(--conj-jp-scale));}"
            ".cj-col-en{width:auto;color:var(--fg);font-size:calc(1em * var(--conj-en-scale));}"
            ".cj-jp-row{display:flex;align-items:center;gap:6px;}"
            ".cj-jp-btn{cursor:pointer;font-weight:700;color:var(--fg);border-radius:4px;padding:1px 3px;}"
            ".cj-jp-btn:hover{color:var(--accent);background:rgba(59,130,246,0.12);}"
            ".cj-jp-read{font-size:0.8em;color:var(--muted);}"
            "ruby rt,rt{font-size:0.62em;opacity:0.75;user-select:none;-webkit-user-select:none;}"
            ".cj-spk{border:none;background:transparent;color:var(--muted);cursor:pointer;"
            "padding:2px 4px;border-radius:4px;font-size:0.85em;}"
            ".cj-spk:hover{background:var(--border);color:var(--fg);}"
        )

        script = (
            "<script>"
            "function conjSpeak(t){if(!t)return;"
            "if(window.LUNAJSObject&&window.LUNAJSObject.luna_conj_speak)window.LUNAJSObject.luna_conj_speak(t);"
            "else if(window.luna_conj_speak)window.luna_conj_speak(t);}"
            "function conjCopy(t){if(!t)return;"
            "if(window.LUNAJSObject&&window.LUNAJSObject.luna_conj_copy)window.LUNAJSObject.luna_conj_copy(t);"
            "else if(window.luna_conj_copy)window.luna_conj_copy(t);}"
            "function conjApplyPrefs(varsMap){var root=document.documentElement;"
            "for(var k in varsMap){root.style.setProperty(k,varsMap[k]);}}"
            "function conjSetFontSize(px){document.documentElement.style.setProperty('--conj-fs',px+'px');}"
            # on initial render, if a tr.cj-row-active exists, call scrollIntoView({block:'nearest'}) inside requestAnimationFrame so off-screen matches stay visible
            "</script>"
        )

        if self._table is None:
            body = (
                '<div class="cj-empty">'
                "Click Conjugations on any verb or i-adjective to inspect its conjugations."
                "</div>"
            )
            return (
                '<!DOCTYPE html><html><head><meta charset="utf-8"><style>'
                + css
                + "</style></head><body>"
                + body
                + script
                + "</body></html>"
            )

        tbl = self._table
        pill_cls = "cj-pill"
        reading_html = (
            '<span class="cj-reading">({})</span>'.format(html.escape(tbl.reading))
            if tbl.reading and tbl.reading != tbl.lemma
            else ""
        )
        gloss_html = (
            '<div class="cj-gloss">{}</div>'.format(html.escape(tbl.base_gloss))
            if tbl.base_gloss
            else ""
        )
        head_html = (
            '<div class="cj-head">'
            '<div class="cj-head-top">'
            '<span class="cj-lemma">{lemma}</span>'
            "{reading}"
            '<span class="{pill_cls}">{wcls}</span>'
            "</div>"
            "{gloss}"
            "</div>"
        ).format(
            lemma=html.escape(tbl.lemma),
            reading=reading_html,
            pill_cls=pill_cls,
            wcls=html.escape(tbl.word_class),
            gloss=gloss_html,
        )

        rows_html = []
        for entry in tbl.entries:
            jp = entry.polite_jp if polite_mode else entry.plain_jp
            rd = entry.polite_reading if polite_mode else entry.plain_reading
            jp_js = html.escape(json.dumps(jp), quote=True)
            if ruby_mode:
                jp_disp = _ruby_html(jp, rd)
                sub_rd = ""
            else:
                jp_disp = html.escape(jp)
                sub_rd = (
                    '<div class="cj-jp-read">{}</div>'.format(html.escape(rd))
                    if rd and rd != jp
                    else ""
                )
            # if entry.key is in self._active_keys, render <tr class="cj-row-active"> instead of <tr>
            rows_html.append(
                "<tr>"
                '<td class="cj-col-form">{label}</td>'
                '<td class="cj-col-jp">'
                '<div class="cj-jp-row">'
                '<span class="cj-jp-btn" onclick="conjCopy({jp_js})" title="Click to copy">{jp}</span>'
                '<button class="cj-spk" type="button" onclick="conjSpeak({jp_js})" title="Speak">&#128266;</button>'
                "</div>"
                "{sub_rd}"
                "</td>"
                '<td class="cj-col-en">{en}</td>'
                "</tr>".format(
                    label=html.escape(entry.label),
                    jp_js=jp_js,
                    jp=jp_disp,
                    sub_rd=sub_rd,
                    en=html.escape(entry.english),
                )
            )

        table_html = (
            '<div class="cj-table-wrap">'
            '<table class="cj-tbl">'
            "<thead><tr><th>Form</th><th>Conjugation</th><th>Meaning</th></tr></thead>"
            "<tbody>" + "".join(rows_html) + "</tbody>"
            "</table>"
            "</div>"
        )

        return (
            '<!DOCTYPE html><html><head><meta charset="utf-8"><style>'
            + css
            + "</style></head><body>"
            + head_html
            + table_html
            + script
            + "</body></html>"
        )
