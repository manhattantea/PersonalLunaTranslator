Aliases: "Ichimoe Sentence Context", readingaid, bridging cards, particle cards, context translation, localized cards, Tategaki, Yokogaki

Map:
- src/LunaTranslator/cishu/
  - Lookup entry & dispatch -> readingaid.py :: MyCishu.search, _clause_of, _clause_spans, _locate, batch_render
  - Bridging pipeline -> readingaid.py :: _Row, _Unit, _Group, _NATIVE_PATTERNS, _ENDING_WRAPPERS, _CLAUSE_HANDOFF_WRAPPERS, _mecab_spans, _role, _split_rows, _pieces, _groups, _attach_groups, _particle_role_gloss, _compose_ending, _dict_verb_adj_en, _dict_word_piece_en, _swap_variants_groups, MyCishu._main_bar_translation, MyCishu._bridge, MyCishu._translate_batch
  - Renderers -> readingaid.py :: _render_bridge, _render_particle, _render_word, _render_selection, _context_html
  - Data sources -> readingaid.py :: _cards (ichi.moe), _reconcile_cards_with_mecab, _repair_proper_noun_and_honorific_splits (UniDic), _mecab_tokens, _translate / _gtx (Google gtx); jpdb.py :: Cishu.search, parse_jpdb_entries, get_cached_entry, lookup_fallback
- src/LunaTranslator/
  - Main-bar active & recent translations -> LunaTranslator.py :: currenttext, currenttranslate_1, history
- src/LunaTranslator/myutils/
  - Breakdown & ichi.moe caller -> sentence_breakdown.py :: _split_subclauses, build_ichimoe_token_cards, _run_cishu_block
- src/LunaTranslator/defaultconfig/
  - Dictionary args & settings UI -> config.json :: cishu.readingaid.args (bridge_writing, font_jp_scale, font_ruby_scale, font_gloss_scale, font_trans_scale, font_header_scale)

Active:
- 3-column merged-group layout in Yokogaki: left shows atomic pieces (`ichi.moe`/`jpdb` senses — zero `gtx` on pieces) with particles (`は`, `が`, `を`, `に`, `で`, `から`, `って`, `の`) on their own subtle indented sub-row displaying context-aware plain-English roles; right draws a hairline CSS bracket `]` + `→` merging 2+ linked pieces into one natural combined phrase translation (`gtx` batched on complete phrases only); standalone endings/handoffs/interjections render cleanly without a redundant bracket.
- Tategaki keeps the horizontal 3-column row layout (glosses in middle, hairline `]` bracket + `→` combined translation on right) and switches only the leftmost Japanese column (`.bc-tate-head` / `.bc-jp-tok`) to compact `vertical-rl` wrapping (`max-height: 7.5em`), hiding duplicate `.bc-p-jp` text.
- Pure dot/ellipsis sequences (`……`, `......`, `・・・`, `‥`) are stripped from parsed breakdown rows and Japanese columns (`_is_ellipsis_or_dots` / `_strip_dots_from_gap`) so they never pollute readings or Tategaki columns.
- Individual font-size controls: `--ra-fs`, `--ra-jp-scale`, `--ra-ruby-scale`, `--ra-gloss-scale`, `--ra-trans-scale`, `--ra-header-scale` backed by `config.json` args (`cishu.readingaid.args`) and an inline `"Aa"` popover in `_FONT_CTL` (zero nested `<span>` tags so `_STRIP_FONT_CTL_RE` strips cleanly in classic Sentence Breakdown) alongside `A-`/`A+`.
- Bridge-row hover highlights only the hovered `.bc-row` via direct CSS `:hover`; proper-noun splits and honorific mis-conjugations (e.g. `志貴くん` -> `志` + `貴くん`) are repaired in `_reconcile_cards_with_mecab` using UniDic-MeCab `固有名詞` and honorific `接尾辞` boundaries.
- Single full-sentence `ichi.moe` cache (`<= 120` chars kept intact without comma splits) shared across `Sentence Breakdown`, `Look Up Sentence`, and lean `prefetch`; `jpdb.py` passively caches search results with bounded empty-gloss fallback.
- Top `context → translation` reuses main bar (`gobject.base.currenttext` / `currenttranslate_1` / `history`) for full sentence/clause matches; partial ranged selections translate their own span; full-sentence lookups suppress `<u>` underline spam.
- Single-token lookups (`lo == hi` in `MyCishu.search`, e.g., clicking a vertical token card in `Sentence Breakdown` into `Look Up Word`) bypass `_render_bridge` and route to `_render_particle` / `_render_word` with tight local `_window` context; only multi-token/full-clause spans (`lo != hi`) render bridging cards, and half-cut multi-card partial selections snap to the card-aligned span from `clause` for header ruby, selection `gtx`, and TTS.
- Parser & badge boundaries: standalone verbs and i-adjectives only (never patterns, multi-word `[exp]` idioms, or na-adjectives like `好き`); handles `のかい`/`かい` endings, trailing `っ` emphasis, `もう`/`まだ` negative polarity, `～ないでいい`/`～ていい`/`～てしまった` compounds, double-negative guard, deverbal nouns (`滑り出し` + `から`), receptive verbs (`教わる` + `に` = `"from / by"`), copula te-form `で`, and `って` + quote verbs; `batch_render()` stays compact and cache-isolated.

Ruled Out:
- Per-token cumulative prefix re-translation (`cascade` diffs repeating the full sentence) — floods long sentences [USER][OBSERVED]; re-open only if opt-in trace mode is requested.
- Verbose inline conjugation essays (`_form_html`), badges on patterns/idioms/na-adjectives, canned textbook paragraphs, abstract grammar-tag badges (`mood`, `framing`), `#N` pointers, and ASCII arrow art [USER].
- RTL horizontal card strip with translation at the bottom in Tategaki mode — feels janky and breaks scannability [USER]; re-open only if full-page vertical reading mode is requested.
- Vertical `.bc-jp-tok` stacked per-piece inside a 2-column horizontal table without height cap — tall narrow poles with huge whitespace [USER][OBSERVED]; mitigated by capping group-level `.bc-jp-tok` height in the leftmost column.
- Splitting sentences <= 120 chars on `、` before querying `ichi.moe` or eager background `gtx` in `prefetch` [USER][OBSERVED].
- Isolated rule-based re-conjugation or bare-fragment `gtx` without governing head context (produces `"not unable"`, `"thrust into"`, `"what is Tachibana Sherry?"`, `"to your parents"`, `"in the mood"`) [OBSERVED].
- Naming the writing-mode toggle "Vertical / Horizontal" — use "Tategaki / Yokogaki" [USER].
- Cross-row `data-target` hover highlighting (`.bc-link-hi`) in `_render_bridge` — highlights a different card than the one hovered and feels janky/mismatched [USER][OBSERVED]; re-open only if opt-in dependency tracing is requested.
