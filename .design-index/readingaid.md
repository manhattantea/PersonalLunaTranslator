Aliases: "Ichimoe Sentence Context", readingaid, bridging cards, particle cards, context translation, localized cards, cascading cards, Tategaki, Yokogaki

Map:
- src/LunaTranslator/cishu/
  - Lookup entry & dispatch -> readingaid.py :: MyCishu.search, _clause_of, _clause_spans, _locate, batch_render
  - Bridging pipeline -> readingaid.py :: _Row, _Block, _mecab_spans, _role, _split_rows, _blocks, _attach, _row_sources, _word_diff, _note, _swap_variants, MyCishu._bridge, MyCishu._translate_batch
  - Renderers -> readingaid.py :: _render_bridge, _render_particle, _render_word, _render_selection, _context_html
  - Data sources -> readingaid.py :: _cards (ichi.moe), _reconcile_cards_with_mecab (UniDic), _mecab_tokens, _translate / _gtx (Google gtx)
- src/LunaTranslator/myutils/
  - Classic block batch caller -> sentence_breakdown.py :: _run_cishu_block
- src/LunaTranslator/defaultconfig/
  - Dictionary args & settings UI -> config.json :: cishu.readingaid.args.bridge_mode / bridge_writing

Active:
- Left column reads the clause exactly once in order; joined left cells equal the clause with zero duplicate Japanese text across rows or open `<details>` summaries.
- Writing-mode toggle uses **Tategaki** (vertical) and **Yokogaki** (horizontal) labels (`bridge_writing` combo + inline header toggle); Tategaki applies strictly to the leftmost column's Japanese kanji/hiragana tokens (`.bc-jp-tok`) while English diffs, badges, `[Conjugations]`, notes, and card rows stay horizontal.
- Full clause `context → translation` sits pinned at the top; `<details>` cards below decompose the clause into blocks (focused blocks open; others collapsed to one line).
- Bridging rows grow English toward the card meaning: bold = inserted words, strikethrough = reinterpreted words, dim = carried-in words, `…` = open slot waiting for a later receiver.
- Subdefinition split (Ranks #1–#100): `_role()` handles structural grammar roles (grouping, slot attachment, verb frames like passive/causative/`なる`/`する`/`てから`/`より`, clause handoffs, endings), while live translation diffs carry lexical prepositions and polysemous verb senses; generic notes stay structurally neutral.
- Any input works including broken grammar: unfilled slots surface in a `"waiting"` footer with up to 2 particle-swap lines (`を`/`に`/`で`/`が`/`は`).
- Two bridging modes toggled via `bridge_mode` (`cascade` default, `local` alternative); `batch_render()` keeps classic Sentence Breakdown block mode compact and isolated in `result_cache_key`.

Ruled Out:
- Canned textbook particle paragraphs (`_particle_info`) and unrelated examples (`あどけなさの残る顔`, `ぽたりと`) — examples must come from the active sentence [USER]; re-open only if user asks for a static grammar reference.
- Grammar-tag badges (`[Topic]`, `[Case]`), `#N` row pointers, ASCII rail/arrow art — "arrow soup" that does not literally connect Japanese or English text [USER]; re-open only if user requests compact symbolic mode.
- English translations far right of chunk tables, and five variants of one chunk-table concept [USER]; translations stay immediately next to the Japanese.
- Duplicate Japanese text in the left column (e.g. pair rows repeating words from earlier rows) [USER]; re-open only if user requests an explicit pair-review mode.
- Naming the writing-mode toggle "Vertical / Horizontal" or rotating non-Japanese UI elements — use "Tategaki / Yokogaki" and rotate only the leftmost Japanese token column [USER].
