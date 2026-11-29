# epub-translator

Translates an English EPUB into Ukrainian (or a Ukrainian EPUB into English: `-l en -s uk`) with MamayLM:
a local model in Ollama (default) or a hosted OpenAI-compatible API (see [Hosted API](#hosted-api-instead-of-ollama)).
You get a translated **EPUB** that looks like the original, and a **Markdown** copy you can edit by hand.

## Setup (once)

With a hosted API, only `uv sync` is needed; see [Hosted API](#hosted-api-instead-of-ollama).
For a local model:

```bash
uv sync                      # Python 3.10+ and uv
brew install ollama
brew services start ollama   # runs Ollama in the background
ollama pull hf.co/INSAIT-Institute/MamayLM-Gemma-3-12B-IT-v1.0-GGUF:Q4_K_M   # ~7 GB
export EPUB_TRANSLATOR_MODEL=hf.co/INSAIT-Institute/MamayLM-Gemma-3-12B-IT-v1.0-GGUF:Q4_K_M
```

## Translate

```bash
uv run epub-translator translate book.epub   # model from EPUB_TRANSLATOR_MODEL
```

Or pass the model explicitly with `-m` (overrides `EPUB_TRANSLATOR_MODEL`):

```bash
uv run epub-translator translate book.epub \
  -m hf.co/INSAIT-Institute/MamayLM-Gemma-3-12B-IT-v1.0-GGUF:Q4_K_M
```

Output next to the book: `book.uk.epub` and `book.uk.md`.

- Press Ctrl+C any time; run the same command again to continue where it stopped.
- Already translated paragraphs are cached in `tmp/book.cache/uk/`, so a re-run is fast.
- Paragraphs that failed stay in English and are marked `<!-- NOT TRANSLATED -->` in the `.md`.

## Fix the translation by hand

1. Edit the text in `book.uk.md`.
2. Rebuild the EPUB (no model needed, takes a second):

```bash
uv run epub-translator rebuild book.epub --dry-run   # show what changed
uv run epub-translator rebuild book.epub             # apply
```

Hand edits are kept forever: a new model or a glossary change will not overwrite them.

Rules: change only the text; keep the blank line between paragraphs; don't merge, split or delete whole
paragraphs; leave the `<!-- … -->` lines alone. If `rebuild` can't match an edit, it says where and changes nothing.

Tip: to fix a name everywhere, find and replace it in the `.md` (`Шеррон` → `Шарон`), then `rebuild`.

## Glossary

A glossary fixes how names and terms are translated. Create it by hand: a plain YAML file with any
name, anywhere (e.g. `book.glossary.yaml` next to the book). One line per term, `English: translation`;
add a `note` when the model needs a hint:

```yaml
Sharon: Шарон
Thelma: Телма
Geezer:
  target: Ґізер
  note: nickname of Terence Butler
like the clappers:
  note: idiom, means "very fast"; do not translate word for word
```

An entry with only a `note` (no `target`) is a **hint**: the model gets the explanation but chooses the
words itself, so the same idiom can be translated differently to fit each sentence.

Pass it with `-g` (together with the same `--workdir` / `-o` as before):

```bash
uv run epub-translator translate book.epub -g book.glossary.yaml
```

- Terms match whole words, any case, plurals too (`hobbit` also finds `Hobbits`). Phrases work too,
  but must match the book exactly, including the apostrophe: books usually use `’`, not `'`.
- Write the translation in the nominative case; the model declines it itself.
- After a glossary change, only paragraphs containing the terms are translated again, but that can
  still be hundreds of paragraphs (hours with 12B). Hand edits are kept.
- For a book that is already translated it is quicker to find and replace in the `.md` and run `rebuild`.
  The glossary pays off most before translating a new book.

**What goes where:**

| Case | Use |
|---|---|
| Names, titles, terms that must always be the same | Glossary with a translation |
| An idiom the model gets wrong in many places | Glossary hint (`note` only) |
| A single bad sentence or idiom | Fix it in the `.md`, then `rebuild` |
| Most idioms | Nothing: 12B usually handles them; fix the rest by hand |

## Models

| Model | Size | Notes |
|---|---|---|
| MamayLM 12B | ~7 GB | Better quality, use for the final book. Ozzy took ~8 hours on a MacBook Pro M1 Pro, 16 GB RAM. |
| MamayLM 4B | ~2.5 GB | 2-3x faster, more mistakes. Fine for testing. |

### Hosted API instead of Ollama

Any OpenAI-compatible server works, e.g. the MamayLM API (27B model; the key is given on request at
[models.mamay.ai/docs](https://models.mamay.ai/docs/)):

```bash
cp .env.example .env                       # then put the key into .env (it is not committed)
uv run epub-translator translate book.epub
```

`.env` in the current folder sets the key, server, model and `--rpm`; a variable set in the shell or an
option wins over it. The key goes only in `.env` or the environment, never as an option.

- `--rpm` keeps under the server's requests-per-minute limit (MamayLM: 20). At 20 rpm a paragraph
  takes 3 s, so a book like Bambi (~1,350 segments) takes about 70 minutes.

To compare with a translation you already have, write the new one to separate files with its own cache,
so the existing `.uk.epub`, `.uk.md` and their cache stay as they are:

```bash
uv run epub-translator translate felix-salten_bambi_whittaker-chambers.epub \
  -o felix-salten_bambi_whittaker-chambers.uk27b \
  --workdir tmp/felix-salten_bambi_whittaker-chambers.cache/uk27b
```

Result: `felix-salten_bambi_whittaker-chambers.uk27b.epub` and `.uk27b.md`. To edit it by hand later,
pass the same `-o` and `--workdir` to `rebuild`.

- The book's text is sent to that server: check its terms first.
- Another model means another cache entry: the whole book is translated again (hand edits are kept).
- On a rate limit (HTTP 429) it waits and retries; paragraphs that still fail stay `NOT TRANSLATED`
  and are translated on the next run. A wrong key (HTTP 401/403) stops the run at once.

## Languages

Two directions for now:

| Book | Translation | Options | Output |
|---|---|---|---|
| English | Ukrainian | (default) or `-l uk` | `book.uk.epub` |
| Ukrainian | English | `-l en -s uk` (`-s` can be left out: English has one source) | `book.en.epub` |

```bash
uv run epub-translator translate shevchenko-kobzar.epub -l en -s uk
```

`-s`/`--source` (or `EPUB_TRANSLATOR_SOURCE`) is the book's language; a target lists the languages it can be
translated from under `sources:` in the YAML, and another pair is refused. A glossary for a Ukrainian book
has Ukrainian terms (`Катерина: Kateryna`); they are found in any grammatical case.

Languages and profiles are described in
[`src/epub_translator/translation/languages.yaml`](src/epub_translator/translation/languages.yaml):
the instructions for the model, the general rules and the extra rules of each profile.

- **Change the instructions:** edit the texts in the YAML; the next `translate` uses them.
- **Add a language:** copy the `uk:` block, rename it to the language code (e.g. `pl:`) and translate
  its texts. Then `-l pl` writes `book.pl.epub` with its own cache. Pick a model that knows the language well.
- **Add a source language:** add it under `sources:` of the target, with its name as the target's `intro`
  needs it in place of `{source}` (`de: німецької` → «з німецької на українську»). Then `-s de`.
- **Add a profile:** add it under `profiles:` of every language (e.g. `poetry:` with its rules);
  then `--profile poetry` works. Default profile: `fiction`; also available: `technical`.

Already translated paragraphs are not re-translated after a YAML change (neither `translate` nor `rebuild`
uses the new rules for them). To apply the new rules to the whole book:

```bash
uv run epub-translator translate book.epub --retranslate
```

It translates every paragraph again (hours with 12B) but keeps your hand edits. If it is interrupted,
run `translate` again: it continues where it stopped instead of starting over.

## Useful options

| Option | Meaning |
|---|---|
| `-m` | Model (or `EPUB_TRANSLATOR_MODEL`) |
| `--base-url` | Model server (default Ollama; or `EPUB_TRANSLATOR_BASE_URL`); key in `EPUB_TRANSLATOR_API_KEY` |
| `--rpm` | Max requests per minute for a hosted API (or `EPUB_TRANSLATOR_RPM`) |
| `-o` | Output name without extension (default `book.uk`) |
| `-f epub` / `-f md` | Write only one format |
| `-g` | Glossary file |
| `--workdir` | Cache folder |
| `--retranslate` | Translate the whole book again, keeping hand edits |
| `--engine fake` | Test run without a model (adds a `[UK]` prefix) |

All options: `uv run epub-translator translate --help` (and `rebuild --help`).

## Limitations

- DRM-protected EPUBs are not supported.
- Bold, italic and links inside a translated paragraph are lost (the paragraph style is kept).
- Text inside images is not translated.
