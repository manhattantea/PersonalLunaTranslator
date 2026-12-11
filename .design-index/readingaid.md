Aliases: "Ichimoe Sentence Context", readingaid, bridging cards, particle cards, context translation, localized cards, Tategaki, Yokogaki

Map:
- src/LunaTranslator/cishu/
  - Lookup entry & dispatch -> readingaid.py :: MyCishu.search, _clause_of, _clause_spans, _locate, batch_render
  - Bridging pipeline -> readingaid.py :: _Row, _Unit, _NATIVE_PATTERNS, _ENDING_WRAPPERS, _CLAUSE_HANDOFF_WRAPPERS, _mecab_spans, _role, _split_rows, _units, _attach_units, _compose_ending, _format_unit_en, _swap_variants_units, MyCishu._main_bar_translation, MyCishu._bridge, MyCishu._translate_batch
  - Renderers -> readingaid.py :: _render_bridge, _render_particle, _render_word, _render_selection, _context_html
  - Data sources -> readingaid.py :: _cards (ichi.moe), _reconcile_cards_with_mecab (UniDic), _mecab_tokens, _translate / _gtx (Google gtx)
- src/LunaTranslator/
  - Main-bar active & recent translations -> LunaTranslator.py :: currenttext, currenttranslate_1, history
- src/LunaTranslator/myutils/
  - Classic block batch caller -> sentence_breakdown.py :: _run_cishu_block
- src/LunaTranslator/defaultconfig/
  - Dictionary args & settings UI -> config.json :: cishu.readingaid.args.bridge_writing

Active:
- Flat localized-unit table in exact Japanese reading order (no collapsible `<details>` / orphan `▼ →` wrapper, zero duplicate Japanese or repeated full-sentence English).
- Writing-mode toggle uses **Tategaki** (vertical) and **Yokogaki** (horizontal) labels (`bridge_writing` combo + inline header toggle); Tategaki rotates strictly the leftmost Japanese tokens (`.bc-jp-tok`) while English, badges, and `[Conjugations]` stay horizontal.
- Top `context → translation` reuses the main bar (`gobject.base.currenttext` / `currenttranslate_1` / `history`) only when the looked-up clause matches a full sentence/clause there; partial ranged selections always translate their own selected span via `gtx`.
- Native grammar pattern units (`方が 良い`, `ことになってる`, `かもしれない`, `なければならない`, `てみる`, `てしまう`, etc.) render as one unit with quoted pattern meaning and NO verb/adj badges or `[Conjugations]`; badges + `[Conjugations]` appear only on standalone verbs and standalone i-adjectives (never na-adjectives like `好き`).
- Nominalizer `の` merges with its preceding verb and following particle into one unit (`読む の が` → `reading [Godan] [Conjugations]`) instead of splitting into `"the act of …ing"`.
- Stacked sentence endings (`んじゃない かしら`, `んです わ`, `ね`, `です ね`) merge onto one final row using `"…"` wrappers with zero `gtx` calls and no abstract labels (`mood`, `framing`); raw JMdict glosses are suppressed on grammatical particles/endings.
- Quiet hover pairing highlights linked particle/verb rows; broken input surfaces unfilled slots in a `"waiting"` footer with up to 2 particle swaps (`を`/`に`/`で`/`が`/`は`); `batch_render()` keeps classic Sentence Breakdown compact and cache-isolated.

Ruled Out:
- Per-token cumulative prefix re-translation (`cascade` diffs repeating the full sentence across rows) — floods long sentences with repeated English and noisy `gtx` flips [USER][OBSERVED]; re-open only if opt-in trace mode is requested.
- Verbose inline conjugation-chain text (`_form_html`) inside bridging rows — user clicks `[Conjugations]` when needed [USER]; re-open only if inline morphology is requested.
- Badges or `[Conjugations]` on fused grammar patterns (`方が 良い`, `かもしれない`) or na-adjectives (`好き`) [USER].
- Canned textbook particle paragraphs (`_particle_info`), unrelated examples (`あどけなさの残る顔`, `ぽたりと`), grammar-tag badges (`[Topic]`, `[Case]`, `mood`, `framing`), `#N` pointers, and ASCII arrow art [USER].
- Naming the writing-mode toggle "Vertical / Horizontal" or rotating non-Japanese UI elements — use "Tategaki / Yokogaki" on leftmost Japanese tokens only [USER].
