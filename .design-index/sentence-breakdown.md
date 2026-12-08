Aliases: "Sentence Breakdown", token minicards, readingaid, ichimoe, conjugation window, settings gear, card hover

Map:
- src/LunaTranslator/gui/
  - "Sentence Breakdown" window -> sentencebreakdown.py :: SentenceBreakdownWindow, _do_copy, _js_selection, _on_webview_menu
  - Window settings (gear icon `fa.gear`) -> sentencebreakdown.py :: SentenceBreakdownFontDialog
  - "Conjugations" window & settings -> conjugationwindow.py :: ConjugationWindow, ConjugationFontDialog
  - Dictionary viewer JS bridge -> showword.py :: WordViewer._js_open_conjugations
  - Minimize-to-tray & toolbar window tracking -> translatorUI.py :: _iter_sentence_breakdown_windows, _toggle_sentence_breakdown_windows
- src/LunaTranslator/myutils/
  - Breakdown pipeline -> sentence_breakdown.py :: analyze_hooked_text, build_local_preview, build_local_token_cards, build_ichimoe_token_cards, _sync_sentence_tokens_with_cards
  - Offline conjugator -> jp_conjugator.py :: conjugate, is_conjugatable
- src/LunaTranslator/cishu/
  - "Ichimoe Sentence Context" reading aid -> readingaid.py :: MyCishu, _cards, _select_best_alt, _reconcile_cards_with_mecab, _window, _verb_class, _conj_lemma_reading, _conj_button_html, _ruby_html

Active:
- New vertical token-minicard view is a toggleable testcase mode inside the gear settings dialog (`SentenceBreakdownFontDialog`), keeping classic phrase-block mode intact as fallback.
- Pipeline: MeCab (with local `verb+aux` merging) for instant preview, refined by ichi.moe `_cards()` for unified conjugated words, verb classes, 1–2 concise JMdict glosses, and short form chains (no per-token Google Translate, no particle prose).
- Card grouping & style: keep lexicalized compounds (`では`, `かもしれない`) and merge adjacent stacked particles into one card; uniform blue accent/pills across all token types; external vertical rail bar next to each card instead of an underline bar inside the card.
- Per-card action strip: far-right stacked layout with Copy & Speak icons on top and the non-emoji `"Conjugations"` text button directly below for conjugatable words (including compound suru verbs like `接近している`; no book lookup emoji on vertical token cards).
- Selection & lookup: sentence-header tokens and vertical token cards have independent selections (no mirrored hover/selection highlighting), with only one selection active at a time; single-token header clicks (`lo === hi` → `searchwordW`) pass empty sentence context (`''`, matching classic mode) so `Ichimoe Sentence Context` resolves the exact individual token, while multi-token header drags (`lo < hi` → `_sentence_searchwordW`) keep full sentence context; whole-card click → `searchwordW` with full sentence context; top-to-bottom drag across cards → `_sentence_searchwordW`; copy (`Ctrl+C`, `copy` event, right-click `"Copy"`, or `✂`) routes via queued `_copy_signal` -> `NativeUtils.ClipBoard.setText` after clearing stale DOM selection and focusing WebView2.
- Reading consistency & TTS: ichi.moe homograph alternatives (e.g. `他`: `た` vs `ほか`) are disambiguated against UniDic-MeCab contextual readings (serialized via `mecab._parse_lock`), top-sentence 1-to-1 kanji tokens sync with resolved `TokenCard.surface_reading`, and isolated ambiguous-kanji card TTS speaks `surface_reading` while unambiguous cards keep kanji for pitch accent.
- Local offline pure-Python conjugator covers Godan, Ichidan, Suru, Kuru verbs, and i-adjectives with jpdb.io-style forms and English gloss templates.
- Shared `"Conjugations"` window (`closeashidewindow`) opens via queued Qt signal (`_conjugate_signal`) from both `SentenceBreakdownWindow` and `"Ichimoe Sentence Context"` (`readingaid.py` via `WordViewer`), minimizes/restores with "Minimize To Tray", has a `"Furigana"` toggle (`conjugation_ruby`) for kanji-only ruby readings in the Conjugation column, and has its own `fa.font` Font & Table Settings dialog (font scales + Form/Conjugation/Meaning column widths).
- Main toolbar `"Sentence Breakdown"` button left-click minimizes all active related windows together (`Sentence Breakdown`, `Look Up Word` + extra lookup windows, `Look Up Sentence`, `Conjugations`) and restores that snapshot on the next click (or opens `Sentence Breakdown` if none are minimized); right-click stays `show_and_refresh()`.
- Pinned sentence header (`sentencebreakdown_pin_header`, default `True` in `SentenceBreakdownFontDialog`): `.sb-sentence-head` uses per-section CSS `position: sticky` (with `body { overflow-x: clip }`) so cards scroll beneath it and the next sentence naturally pushes the previous header off-screen; auto-unpins on tight viewports (`vh < 220` or header `> 35%` of viewport) and short sections (`<= headH + 120px` or `<= 55%` of viewport).
- Soft card hover highlight (`sentencebreakdown_card_hover`, default `True` in `SentenceBreakdownFontDialog`, live-toggled via `sbSetCardHover` / `body.sb-card-hover`): applies a background-only surface tint (`--card-hover-bg`) on hovered `.sb-tcard` / `.sb-block` cards without changing card border or lighting `.sb-tcard-rail` when hovering card body so hovering aids navigation without appearing selected; topbar button uses `fa.gear` ("Settings") opening `"Sentence Breakdown Settings"`.

Ruled Out:
- Mirrored hover/selection highlighting between sentence-header tokens and vertical token cards — adds visual noise [USER]; re-open only if user asks for cross-highlight linking.
- Emoji button (`📋`) for opening conjugations or book emoji (`📖`) on vertical token cards — prefer clean text `"Conjugations"` button and whole-card click for lookup [USER]; re-open only if compact icon-only mode is requested.
- Horizontal underline bar inside each token card under the word — cluttered inside the card, replaced by an external bar next to the card [USER]; re-open only if user reverts card styling.
- Per-POS color coding (different accent/pill colors for verb/adj/noun/adv/particle) — does not add enough value right now, keep uniform blue [USER]; re-open only if user decides later to distinguish POS by color.
- Inline `Conj` text button tucked under the word on the left — unclear purpose and breaks action-button layout [USER]; re-open only if far-right action area feels too cramped.
- Inline particle prose paragraphs below blocks — unused in daily reading, can check another tab [USER]; re-open only if user requests in-place grammar notes.
- Naive 1-card-per-MeCab-morpheme split (e.g., splitting `面識はないが` into separate conjugation/particle cards) — bloats vertical view [USER]; re-open only if raw morpheme inspection mode is requested.
- Inline accordion conjugation drawer — drags lower cards too far down [USER]; re-open only if user wants inline comparison alongside adjacent tokens.
- In-webview conjugation modal overlay — user prefers a persistent, resizable native window with its own `X` button and font settings [USER]; prefer the same window to be open/active if different tokens,sentences etc. are opened.
- Passing full sentence context on top-sentence header token clicks in vertical mode — causes `readingaid.py` to match the enclosing ichi.moe compound card (e.g. `階段` -> `階段を上っていく`) instead of the selected token [OBSERVED]; re-open only if `readingaid.py` adds explicit sub-card token isolation.
