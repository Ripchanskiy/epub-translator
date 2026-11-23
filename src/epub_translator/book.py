"""Published language between Ingestion, Translation and Publishing.

A book is a *stream* of blocks in reading order. Each translatable block remembers where its
text sits in the source document (`SourceRef`), so Publishing can put the translation back in
place and keep the original markup, CSS and images.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
from typing import Protocol


class BlockKind(str, Enum):
    HEADING = "heading"
    PARAGRAPH = "paragraph"
    CODE = "code"
    IMAGE = "image"  # text = image path relative to the output document

    @property
    def verbatim(self) -> bool:
        """Verbatim blocks are carried over to the output without translation."""
        return self in (BlockKind.CODE, BlockKind.IMAGE)


@dataclass(frozen=True)
class SourceRef:
    """Where a block's text lives in its source document.

    `spans` are character offsets (start, end) in the decoded document, one per text slot.
    A block usually has one slot; a table row has one per cell and merged headings one per
    heading. `seps` are the separators the slot texts were joined with (len(spans) - 1).
    """

    spans: tuple[tuple[int, int], ...]
    seps: tuple[str, ...] = ()


@dataclass(frozen=True)
class Block:
    kind: BlockKind
    text: str
    page: int  # 1-based spine document number
    level: int = 0  # heading level (1 = chapter title); 0 for non-headings
    ref: SourceRef | None = None  # None: nothing to replace (code, images)

    @property
    def starts_chapter(self) -> bool:
        return self.kind is BlockKind.HEADING and self.level == 1


class BookSource(Protocol):
    title: str
    first_page: int
    last_page: int

    def blocks(self) -> Iterator[Block]:
        """Yield blocks in reading order, holding at most one document in memory."""
        ...
