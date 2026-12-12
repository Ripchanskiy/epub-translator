"""Translation (core) context: segments, glossary, profile, translation context."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from enum import Enum

from epub_translator.book import Block, BlockKind, SourceRef

# ---------------------------------------------------------------- Segment


@dataclass(frozen=True)
class Segment:
    """Unit of translation. A long block is split into several segments sharing `block_key`."""

    block_key: str  # "<chapter>.<block>" — segments of one block are re-joined on publish
    chapter: int
    page: int
    kind: BlockKind
    level: int
    source: str
    ref: SourceRef | None = None  # where the block's text sits in the source (for in-place output)

    @property
    def key(self) -> str:
        """Content address: the same text gets the same translation regardless of position.

        So a re-run (or another output format) reuses translations regardless of position.
        """
        # without line breaks: the reader keeps <br/> as "\n" since 2026-12, and the translations (and hand
        # edits) made before, when it was a space, must still be found
        source = self.source.replace("\n", " ")
        return hashlib.sha256(f"{self.kind.value}\0{source}".encode()).hexdigest()[:16]

    @property
    def verbatim(self) -> bool:
        """Kept as is: code and images, and text with no letters to translate (a footnote's "↩︎", "* * *", "1.")."""
        return self.kind.verbatim or not any(c.isalpha() for c in self.source)


_SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])[^\S\n]+(?=[\"“'(\[A-Z0-9])")  # not at a line break: segments join with " "


def segment_blocks(blocks: Iterable[Block], max_chars: int = 1500) -> Iterator[Segment]:
    """Streaming segmentation; a new chapter starts at every level-1 heading."""
    chapter = 0
    for bi, block in enumerate(blocks):
        if block.starts_chapter and bi > 0:
            chapter += 1
        parts = (
            [block.text]
            if block.kind.verbatim or len(block.text) <= max_chars
            else _pack_sentences(block.text, max_chars)
        )
        for part in parts:
            yield Segment(f"{chapter}.{bi}", chapter, block.page, block.kind, block.level, part, block.ref)


def _pack_sentences(text: str, max_chars: int) -> list[str]:
    parts: list[str] = []
    current = ""
    for sentence in _SENTENCE_SPLIT.split(text):
        if current and len(current) + 1 + len(sentence) > max_chars:
            parts.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        parts.append(current)
    return parts


# ---------------------------------------------------------------- Glossary


class DuplicateTermError(ValueError):
    pass


@dataclass(frozen=True)
class GlossaryTerm:
    """A fixed translation (`target`), or only a hint for the model (`note` without `target`)."""

    source: str
    target: str | None
    note: str | None = None

    def __post_init__(self) -> None:
        if not self.target and not self.note:
            raise ValueError(f"Glossary term '{self.source}' needs a translation or a note")

    @property
    def is_hint(self) -> bool:
        """Only explains the term; the model picks the words itself (idioms)."""
        return not self.target

    def pattern(self, language: str = "en") -> re.Pattern[str]:
        """Where the term occurs in a text in `language` (the book's): whole words, case-insensitive,
        tolerating English plural ("hobbit" ~ "hobbits") or Ukrainian case endings ("Катерина" ~ "Катерину")."""
        if language == "uk":
            words = [_uk_forms(w) for w in self.source.split()]
            return re.compile(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)", re.IGNORECASE)
        if language != "en":
            return re.compile(rf"(?<!\w){re.escape(self.source)}(?!\w)", re.IGNORECASE)
        return re.compile(rf"(?<!\w){re.escape(self.source)}(?:s|es)?(?!\w)", re.IGNORECASE)

    def is_rendered_in(self, translation: str) -> bool:
        """Crude Ukrainian-inflection-tolerant check: every target word's stem is present."""
        if self.target is None:
            return True  # a hint fixes no words, there is nothing to check
        text = translation.lower()
        return all(_stem(w) in text for w in self.target.lower().split())


def _stem(word: str) -> str:
    return word if len(word) <= 4 else word[:-2]


# Ukrainian case endings, longest first; crude on purpose: enough to find a glossary term in the text
_UK_ENDINGS = (
    "ього", "ьому", "ами", "ями", "ові", "еві", "єві", "ого", "ому",
    "ом", "ем", "єм", "ам", "ям", "ах", "ях", "ів", "їв", "ей", "ій", "ий", "ім", "им", "ої", "ою", "ею", "єю",
    "а", "я", "у", "ю", "і", "ї", "и", "е", "є", "о", "ь", "й",
)
_UK_ENDING = "(?:" + "|".join(_UK_ENDINGS) + ")?"


def _uk_forms(word: str) -> str:
    """A word in any case: its stem (a final vowel, й or ь dropped) plus any ending."""
    stem = word[:-1] if len(word) > 3 and word[-1].lower() in "аяоеєиіїуюйь" else word
    return re.escape(stem) + _UK_ENDING


class Glossary:
    """Approved book terminology. In the MVP the user writes it by hand, so it is approved by definition."""

    def __init__(self, terms: list[GlossaryTerm], language: str = "en"):
        seen: set[str] = set()
        for t in terms:
            k = t.source.lower()
            if k in seen:
                raise DuplicateTermError(f"Term '{t.source}' appears twice in the glossary")
            seen.add(k)
        # longest first, so "Mount Doom" wins over "Doom"
        self._terms = sorted(terms, key=lambda t: -len(t.source))
        self.language = language  # of the book: how its terms are found in the text
        self._patterns = [(t, t.pattern(language)) for t in self._terms]

    @classmethod
    def empty(cls) -> Glossary:
        return cls([])

    def __len__(self) -> int:
        return len(self._terms)

    @property
    def version(self) -> str:
        # the note of a fixed translation is not part of the version; the note of a hint is its content
        payload = "\n".join(
            f"{t.source}\t{t.target}" if t.target else f"{t.source}\t?{t.note}"
            for t in sorted(self._terms, key=lambda t: t.source)
        )
        return hashlib.sha256(payload.encode()).hexdigest()[:12]

    def terms_in(self, text: str) -> list[GlossaryTerm]:
        return [t for t, p in self._patterns if p.search(text)]

    def violations(self, source: str, translation: str) -> list[GlossaryTerm]:
        return [t for t in self.terms_in(source) if not t.is_rendered_in(translation)]


# ---------------------------------------------------------------- Context


@dataclass(frozen=True)
class TranslationContext:
    """Everything the engine gets together with a segment."""

    terms: tuple[GlossaryTerm, ...] = ()
    previous: tuple[tuple[str, str], ...] = ()  # (source, translation) of preceding segments
    rules: tuple[str, ...] = ()


@dataclass(frozen=True)
class TranslationRequest:
    text: str
    kind: BlockKind
    context: TranslationContext = field(default_factory=TranslationContext)


# ---------------------------------------------------------------- SegmentTranslation


MANUAL_ENGINE = "manual"  # SegmentTranslation.engine of a translation edited by hand; never re-translated


class Status(str, Enum):
    TRANSLATED = "translated"
    FAILED = "failed"


@dataclass(frozen=True)
class SegmentTranslation:
    key: str  # Segment.key
    status: Status
    text: str
    engine: str
    glossary_version: str
    violations: tuple[str, ...] = ()
    error: str | None = None
    lines: bool = False  # translated from a source with its line breaks (a poem): see BookTranslator._reusable

    @property
    def ok(self) -> bool:
        return self.status is Status.TRANSLATED
