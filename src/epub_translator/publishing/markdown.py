"""Publishing context: stream of (Segment, translation) -> Markdown, written block by block."""

from __future__ import annotations

import io
from collections.abc import Iterable
from typing import TextIO

from epub_translator.book import BlockKind
from epub_translator.publishing.assembler import BlockAssembler, OutputBlock
from epub_translator.translation.domain import Segment, SegmentTranslation


class MarkdownWriter(BlockAssembler):
    def __init__(self, out: TextIO, title: str, page_markers: bool = True, track: bool = False):
        super().__init__()
        self.out = out
        self.page_markers = page_markers
        self.track = track
        # with `track`: (block, first line, end line), 0-based line numbers of each block in the output
        self.blocks: list[tuple[OutputBlock, int, int]] = []
        self._line = 2
        self._page: int | None = None
        out.write(f"<!-- {title} -->\n\n")

    def _emit(self, b: OutputBlock) -> None:
        lines: list[str] = []
        if self.page_markers and b.page != self._page:
            self._page = b.page
            lines += [f"<!-- epub document {b.page} -->", ""]
        if b.missing:
            lines.append("<!-- NOT TRANSLATED -->")
        if b.kind is BlockKind.HEADING:
            lines.append("#" * min(b.level, 6) + " " + b.text)
        elif b.kind is BlockKind.IMAGE:
            lines.append(f"![]({b.text})")
        elif b.kind is BlockKind.CODE:
            lines += ["```", b.text, "```"]
        else:
            lines.append(b.text)
        body = "\n".join(lines)
        n = body.count("\n") + 1
        if self.track:
            self.blocks.append((b, self._line, self._line + n))
        self._line += n + 1  # the block and a blank line after it
        self.out.write(body + "\n\n")
        self.out.flush()

    def _finish(self) -> None:
        self.out.flush()


def render_markdown(
    title: str, items: Iterable[tuple[Segment, SegmentTranslation | None]]
) -> str:
    buf = io.StringIO()
    w = MarkdownWriter(buf, title)
    for seg, t in items:
        w.write(seg, t)
    w.close()
    return buf.getvalue()
