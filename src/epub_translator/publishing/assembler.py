"""Turns the (Segment, translation) stream back into whole blocks for the output writers."""

from __future__ import annotations

from dataclasses import dataclass

from epub_translator.book import BlockKind, SourceRef
from epub_translator.translation.domain import Segment, SegmentTranslation


@dataclass(frozen=True)
class OutputBlock:
    kind: BlockKind
    text: str
    page: int
    chapter: int
    level: int = 0
    missing: bool = False  # (part of) the translation failed, source text used instead
    ref: SourceRef | None = None
    segments: tuple[Segment, ...] = ()  # the segments the block was assembled from


class BlockAssembler:
    """Buffers only the segments of the current block; emits each finished block.

    Failed (or missing) translations fall back to the source and are marked as missing.
    """

    def __init__(self) -> None:
        self._group: list[tuple[Segment, SegmentTranslation | None]] = []

    def write(self, segment: Segment, translation: SegmentTranslation | None) -> None:
        if self._group and self._group[-1][0].block_key != segment.block_key:
            self._flush()
        self._group.append((segment, translation))

    def close(self) -> None:
        self._flush()
        self._finish()

    def _flush(self) -> None:
        if not self._group:
            return
        first = self._group[0][0]
        texts, missing = [], False
        for seg, t in self._group:
            if t is not None and t.ok:
                texts.append(t.text)
            else:
                texts.append(seg.source)
                missing = True
        sep = "\n" if first.kind is BlockKind.CODE else " "
        if first.kind is not BlockKind.CODE:
            texts = [t for t in texts if t]  # a manual edit keeps a long block's text in its first segment
        segments = tuple(seg for seg, _ in self._group)
        self._group = []
        self._emit(
            OutputBlock(
                first.kind, sep.join(texts), first.page, first.chapter, first.level, missing, first.ref, segments
            )
        )

    def _emit(self, block: OutputBlock) -> None:
        raise NotImplementedError

    def _finish(self) -> None:
        pass
