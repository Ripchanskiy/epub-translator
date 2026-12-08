"""CLI: the application layer wiring contexts together. Always processes the whole book."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from epub_translator.ingestion import EpubBook, IngestionError
from epub_translator.publishing.assembler import BlockAssembler
from epub_translator.publishing.markdown import MarkdownWriter
from epub_translator.publishing.md_edits import EditScan, manual_translations, scan_edits
from epub_translator.publishing.epub import EpubWriter
from epub_translator.runtime.openai_compat import FakeEngine, OpenAICompatibleEngine
from epub_translator.translation.domain import Glossary, Segment, SegmentTranslation, Status, segment_blocks
from epub_translator.translation.languages import DEFAULT_LANGUAGE, DEFAULT_PROFILE, LANGUAGES, PROFILE_NAMES, Language
from epub_translator.translation.glossary_file import GlossaryFileError, load_glossary
from epub_translator.translation.ports import EngineUnavailableError
from epub_translator.translation.service import BookTranslator
from epub_translator.translation.store import JsonlTranslationStore

DEFAULT_BASE_URL = "http://localhost:11434/v1"  # Ollama
# more edited blocks than this looks like the Markdown of another translation
SUSPICIOUS_EDITS, SUSPICIOUS_EDIT_SHARE = 20, 0.1


def _check_epub(path: Path) -> None:
    if path.suffix.lower() != ".epub":
        raise IngestionError(f"Expected an .epub file, got '{path.name}'")


def _out_base(args: argparse.Namespace) -> Path:
    """Output path without extension: <book>.<lang> or --out without its suffix."""
    if args.out:
        return args.out.with_suffix("") if args.out.suffix in (".md", ".epub") else args.out
    return args.book.with_name(f"{args.book.stem}.{args.lang}")


def _open_book(args: argparse.Namespace) -> EpubBook:
    _check_epub(args.book)
    # images are needed only by Markdown (the EPUB keeps its own): images/<book>/ next to the .md,
    # one folder per book; content-addressed, shared by runs and languages
    prefix = f"images/{args.book.stem}"
    images = _out_base(args).parent / prefix if args.format in ("md", "both") else None
    return EpubBook(args.book, image_dir=images, image_prefix=prefix)


def _language(args: argparse.Namespace) -> Language:
    if args.lang not in LANGUAGES:  # EPUB_TRANSLATOR_LANG bypasses argparse choices
        raise ValueError(f"Unknown language '{args.lang}'; available: {', '.join(sorted(LANGUAGES))}")
    language = LANGUAGES[args.lang]
    source = getattr(args, "source", None)  # the book's language; `rebuild` needs only the target
    return language.with_source(source) if source else language


def _workdir(args: argparse.Namespace, language: Language) -> Path:
    # one cache per target language: tmp/<book>.cache/<lang>/ next to the book
    return args.workdir or args.book.parent / "tmp" / (args.book.stem + ".cache") / language.code


def _outputs(args: argparse.Namespace) -> tuple[Path, Path]:
    base = _out_base(args)
    base.parent.mkdir(parents=True, exist_ok=True)
    md_path, epub_path = base.with_name(base.name + ".md"), base.with_name(base.name + ".epub")
    if epub_path.resolve() == args.book.resolve():
        raise ValueError(f"Output file is the same as the input: {epub_path}")
    return md_path, epub_path


def _cached(segments: list[Segment], done: dict[str, SegmentTranslation]):
    """The book as it is in the cache, whatever model translated it; gaps stay untranslated."""
    for seg in segments:
        t = done.get(seg.key)
        if seg.verbatim and (t is None or not t.ok):  # also an earlier failure (the model got nothing to translate)
            t = SegmentTranslation(seg.key, Status.TRANSLATED, seg.source, "verbatim", "")
        yield seg, t


def _scan(md_path: Path, title: str, segments: list[Segment], store: JsonlTranslationStore) -> EditScan | None:
    if not md_path.exists():
        return None
    return scan_edits(title, _cached(segments, store.load()), md_path.read_text(encoding="utf-8"))


RETRANSLATE_MARK = "retranslate.json"  # in the cache folder while `--retranslate` is not finished


def _retranslate_from(args: argparse.Namespace, workdir: Path, store: JsonlTranslationStore) -> int | None:
    """Where the re-translation starts in the cache, or None for a normal run.

    The mark stays until the whole book is done, so an interrupted re-translation is resumed
    by the next `translate` (with or without --retranslate) instead of starting over.
    """
    mark = workdir / RETRANSLATE_MARK
    if mark.exists():
        start = int(json.loads(mark.read_text(encoding="utf-8"))["from_line"])
        print(f"Resuming the re-translation started earlier ({mark})", file=sys.stderr)
        return start
    if not args.retranslate:
        return None
    start = store.line_count()
    workdir.mkdir(parents=True, exist_ok=True)
    mark.write_text(json.dumps({"from_line": start}) + "\n", encoding="utf-8")
    return start


def _rebuild_hint(args: argparse.Namespace) -> str:
    cmd = f"epub-translator rebuild {args.book}"
    if args.out:
        cmd += f" -o {args.out}"
    if args.workdir:
        cmd += f" --workdir {args.workdir}"
    return cmd


def _open_sinks(
    stack: ExitStack, args: argparse.Namespace, book: EpubBook, language: Language, md_path: Path, epub_path: Path
) -> tuple[list[BlockAssembler], EpubWriter | None, list[Path]]:
    sinks: list[BlockAssembler] = []
    outputs: list[Path] = []
    if args.format in ("md", "both"):
        f = stack.enter_context(md_path.open("w", encoding="utf-8"))
        sinks.append(MarkdownWriter(f, book.title))
        outputs.append(md_path)
    epub: EpubWriter | None = None
    if args.format in ("epub", "both"):
        epub = EpubWriter(args.book, epub_path, book.documents, book.opf_path, language.code, book.toc_documents)
        sinks.append(epub)
        outputs.append(epub_path)
    if getattr(args, "stdout", False):
        sinks.append(MarkdownWriter(sys.stdout, book.title))
    # close writers even on Ctrl+C / engine failure: partial output stays readable
    stack.callback(lambda: [w.close() for w in sinks])
    return sinks, epub, outputs


def cmd_translate(args: argparse.Namespace) -> int:
    with _open_book(args) as book:
        return _translate(args, book)


def _translate(args: argparse.Namespace, book: EpubBook) -> int:
    language = _language(args)
    glossary = load_glossary(args.glossary, language.source) if args.glossary else Glossary.empty()

    if args.engine == "fake":
        engine = FakeEngine(language)
    else:
        if not args.model:
            print("Specify a model: --model <name> or the EPUB_TRANSLATOR_MODEL variable", file=sys.stderr)
            return 2
        engine = OpenAICompatibleEngine(
            args.base_url,
            args.model,
            language,
            temperature=args.temperature,
            api_key=os.environ.get("EPUB_TRANSLATOR_API_KEY"),  # only from the environment: not in shell history
            rpm=args.rpm,
        )

    workdir = _workdir(args, language)
    md_path, epub_path = _outputs(args)
    store = JsonlTranslationStore(workdir / "translations.jsonl")
    segments = list(segment_blocks(book.blocks(), args.max_chars))

    # the Markdown is about to be overwritten: refuse while it holds hand edits not in the cache yet
    scan = _scan(md_path, book.title, segments, store) if args.format in ("md", "both") else None
    if scan is not None and scan.edits:
        print(
            f"{md_path} has {len(scan.edits)} edited block(s) that are not in the cache {workdir}.\n"
            f"Apply them first:  {_rebuild_hint(args)}\n"
            "or, if this Markdown belongs to another translation, move it away or pass another -o.",
            file=sys.stderr,
        )
        return 2

    retranslate_from = _retranslate_from(args, workdir, store)
    translator = BookTranslator(
        engine, store, glossary, language.profile(args.profile), args.context, retranslate_from
    )
    print(
        f"{book.title}: {book.last_page} documents, languages: {language.pair}, profile: {args.profile}, "
        f"glossary: {len(glossary)} terms, engine: {engine.name}",
        file=sys.stderr,
    )
    started = time.monotonic()
    with ExitStack() as stack:
        try:
            sinks, epub, outputs = _open_sinks(stack, args, book, language, md_path, epub_path)
            for seg, t in translator.run(segments):
                for w in sinks:
                    w.write(seg, t)
                mark = "!" if t.violations else ("✓" if t.ok else "✗")
                if not t.ok and t.error:
                    print(f"\n  ✗ document {seg.page}: {t.error}", file=sys.stderr)
                print(
                    f"\rdocument {seg.page}/{book.last_page}  seg. {translator.report.total} {mark}  "
                    f"{time.monotonic() - started:6.0f}s",
                    end="",
                    file=sys.stderr,
                    flush=True,
                )
        except KeyboardInterrupt:
            print(f"\nInterrupted. Progress saved in {workdir}; run again to resume.", file=sys.stderr)
            return 130
        except EngineUnavailableError as e:
            print(f"\nEngine unavailable: {e}\nProgress saved; run again to resume.", file=sys.stderr)
            return 3
    print(file=sys.stderr)
    report = translator.report
    if retranslate_from is not None:
        (workdir / RETRANSLATE_MARK).unlink(missing_ok=True)  # the whole book went through

    print(
        f"Done in {time.monotonic() - started:.0f}s → {', '.join(str(o) for o in outputs)}\n"
        f"  translated: {report.translated}, from cache: {report.reused}, "
        f"kept as is (code, images): {report.verbatim}, failed: {report.failed}",
        file=sys.stderr,
    )
    if epub is not None and epub.fallbacks:
        print(
            f"  ! blocks whose translation could not be split into cells/headings: {epub.fallbacks} "
            "(whole translation put into the first cell)",
            file=sys.stderr,
        )
    for page, terms in report.violations:
        print(f"  ! document {page}: glossary not followed for {', '.join(terms)}", file=sys.stderr)
    return 1 if report.failed else 0


def cmd_rebuild(args: argparse.Namespace) -> int:
    """Apply hand edits of the Markdown to the cache, then rebuild EPUB and Markdown from it. No model needed."""
    language = _language(args)
    workdir = _workdir(args, language)
    store = JsonlTranslationStore(workdir / "translations.jsonl")
    if not store.path.exists():
        print(f"No translation cache at {store.path}; pass the --workdir the book was translated with.", file=sys.stderr)
        return 2
    md_path, epub_path = _outputs(args)
    with _open_book(args) as book:
        segments = list(segment_blocks(book.blocks(), args.max_chars))
        scan = _scan(md_path, book.title, segments, store)
        if scan is None:
            print(f"{md_path} not found: nothing to apply, rebuilding from the cache.", file=sys.stderr)
        else:
            if scan.unclear:
                print(f"{md_path}: could not place the edits of {len(scan.unclear)} block(s):", file=sys.stderr)
                for b in scan.unclear[:20]:
                    src = (b.segments[0].source if b.segments else b.text)[:70]
                    print(f"  document {b.page}: «{src}…»", file=sys.stderr)
                print(
                    "Keep a blank line between paragraphs and do not delete a paragraph completely, "
                    "then run again. Nothing was changed.",
                    file=sys.stderr,
                )
                return 1
            if len(scan.edits) > max(SUSPICIOUS_EDITS, SUSPICIOUS_EDIT_SHARE * scan.blocks) and not args.force:
                print(
                    f"{md_path} differs from the cache in {len(scan.edits)} of {scan.blocks} blocks; it looks like "
                    f"the Markdown of another translation (check -o and --workdir). Pass --force if the edits are real.",
                    file=sys.stderr,
                )
                return 1
            for e in scan.edits:
                print(f"  line {e.line} (document {e.block.page}): {e.text[:80]}", file=sys.stderr)
            print(f"{len(scan.edits)} edited block(s) in {md_path}", file=sys.stderr)
            if args.dry_run:
                return 0
            for e in scan.edits:
                for t in manual_translations(e):
                    store.save(t)
        if args.dry_run:
            return 0

        items = list(_cached(segments, store.load()))
        with ExitStack() as stack:
            sinks, epub, outputs = _open_sinks(stack, args, book, language, md_path, epub_path)
            for seg, t in items:
                for w in sinks:
                    w.write(seg, t)
    missing = sum(1 for seg, t in items if not seg.verbatim and (t is None or not t.ok))
    print(f"Rebuilt → {', '.join(str(o) for o in outputs)}", file=sys.stderr)
    if missing:
        print(f"  ! {missing} segment(s) are not in the cache and stay untranslated", file=sys.stderr)
    if epub is not None and epub.fallbacks:
        print(f"  ! blocks whose translation could not be split into cells/headings: {epub.fallbacks}", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="epub-translator",
        description="Translate EPUB books with an LLM (English into Ukrainian by default; see languages.yaml)",
    )
    sub = p.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("book", type=Path, metavar="BOOK.epub")
    common.add_argument("--max-chars", type=int, default=1500, help="max segment size (characters)")


    tr = sub.add_parser("translate", parents=[common], help="translate the whole book")
    tr.add_argument("-o", "--out", type=Path, help="output file without extension (default <book>.<lang>)")
    tr.add_argument("-f", "--format", choices=["both", "epub", "md"], default="both", help="what to produce (default: epub and md)")
    tr.add_argument("-g", "--glossary", type=Path, help="glossary.yaml")
    tr.add_argument(
        "-l", "--lang", choices=sorted(LANGUAGES),
        default=os.environ.get("EPUB_TRANSLATOR_LANG", DEFAULT_LANGUAGE),
        help=f"target language (default {DEFAULT_LANGUAGE} or EPUB_TRANSLATOR_LANG)",
    )
    tr.add_argument(
        "-s", "--source", default=os.environ.get("EPUB_TRANSLATOR_SOURCE"),
        help="the book's language, e.g. uk for -l en (default: en, or the target's only source; "
        "EPUB_TRANSLATOR_SOURCE)",
    )
    tr.add_argument("--profile", choices=PROFILE_NAMES, default=DEFAULT_PROFILE)
    tr.add_argument("--engine", choices=["openai", "fake"], default="openai")
    tr.add_argument("-m", "--model", default=os.environ.get("EPUB_TRANSLATOR_MODEL"))
    tr.add_argument(
        "--base-url",
        default=os.environ.get("EPUB_TRANSLATOR_BASE_URL", DEFAULT_BASE_URL),
        help="OpenAI-compatible server (default Ollama); its key goes in EPUB_TRANSLATOR_API_KEY",
    )
    tr.add_argument(
        "--rpm", type=float, default=float(os.environ.get("EPUB_TRANSLATOR_RPM", 0)),
        help="max requests per minute for a hosted API (default no limit, or EPUB_TRANSLATOR_RPM)",
    )
    tr.add_argument("--temperature", type=float, default=0.2)
    tr.add_argument("--context", type=int, default=2, help="how many previous segments to give as context")
    tr.add_argument("--workdir", type=Path, help="translation cache directory (default tmp/<book>.cache/<lang>/)")
    tr.add_argument("--stdout", action="store_true", help="also print the result to the console")
    tr.add_argument(
        "--retranslate", action="store_true",
        help="translate the whole book again (e.g. after changing languages.yaml); hand edits are kept",
    )
    tr.set_defaults(func=cmd_translate)

    rb = sub.add_parser(
        "rebuild", parents=[common],
        help="apply hand edits of the .md to the cache and rebuild EPUB and .md from it (no model needed)",
    )
    rb.add_argument("-o", "--out", type=Path, help="the translation to rebuild, without extension (default <book>.<lang>)")
    rb.add_argument("-f", "--format", choices=["both", "epub", "md"], default="both", help="what to produce (default: epub and md)")
    rb.add_argument(
        "-l", "--lang", choices=sorted(LANGUAGES),
        default=os.environ.get("EPUB_TRANSLATOR_LANG", DEFAULT_LANGUAGE),
    )
    rb.add_argument("--workdir", type=Path, help="translation cache directory (default tmp/<book>.cache/<lang>/)")
    rb.add_argument("--dry-run", action="store_true", help="only list the edits found in the .md")
    rb.add_argument("--force", action="store_true", help="apply even when most of the .md differs from the cache")
    rb.set_defaults(func=cmd_rebuild)
    return p


def load_env_file(path: Path) -> None:
    """KEY=value lines of a .env file into os.environ; variables already set in the shell win.

    An empty shell variable (e.g. left by a failed `export X=$(...)`) counts as unset.
    """
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        key = key.strip()
        if not os.environ.get(key):
            os.environ[key] = value.strip().strip("'\"")


def main(argv: list[str] | None = None) -> int:
    if argv is None:  # a real run from the shell (tests pass argv and must not pick up the key)
        load_env_file(Path(".env"))
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (IngestionError, GlossaryFileError, ValueError, FileNotFoundError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
