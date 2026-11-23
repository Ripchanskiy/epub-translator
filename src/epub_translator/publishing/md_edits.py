"""Hand edits of the translated Markdown, found by comparing it with a fresh rendering of the cache.

The rendering knows which lines belong to which block. A line diff maps every block to its
place in the edited file through the unchanged blank lines around it, so the block's new text
can be read back even if the edit added or removed lines inside it. A block whose surroundings
were changed too (e.g. two paragraphs merged) cannot be placed and is reported as unclear.
"""

from __future__ import annotations

import io
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from epub_translator.book import BlockKind
from epub_translator.publishing.assembler import OutputBlock
from epub_translator.publishing.markdown import MarkdownWriter
from epub_translator.translation.domain import MANUAL_ENGINE, Segment, SegmentTranslation, Status

_MARKER = re.compile(r"^<!-- (?:epub document \d+|NOT TRANSLATED) -->$")
_HEADING = re.compile(r"^#{1,6}\s+")


@dataclass(frozen=True)
class BlockEdit:
    block: OutputBlock
    text: str  # the edited translation of the whole block
    line: int  # 1-based line in the edited file


@dataclass
class EditScan:
    blocks: int = 0  # translatable blocks compared
    edits: list[BlockEdit] = field(default_factory=list)
    unclear: list[OutputBlock] = field(default_factory=list)  # changed, but the edit could not be placed


def _block_text(lines: list[str], kind: BlockKind) -> str:
    text = "\n".join(line for line in lines if not _MARKER.match(line.strip())).strip()
    return _HEADING.sub("", text, count=1) if kind is BlockKind.HEADING else text


def scan_edits(
    title: str, items: Iterable[tuple[Segment, SegmentTranslation | None]], edited: str
) -> EditScan:
    """Compare `edited` Markdown with the rendering of `items` (the cached translation)."""
    buf = io.StringIO()
    writer = MarkdownWriter(buf, title, track=True)
    for seg, t in items:
        writer.write(seg, t)
    writer.close()
    base, new = buf.getvalue().split("\n"), edited.split("\n")

    to_new = _line_map(base, new)

    scan = EditScan()
    for block, start, end in writer.blocks:
        if block.kind.verbatim:
            continue
        scan.blocks += 1
        first, last = to_new[start], to_new[end - 1]
        if first >= 0 and last - first == end - 1 - start and all(to_new[i] >= 0 for i in range(start, end)):
            continue  # untouched
        before, after = to_new[start - 1], to_new[end]
        if before < 0 or after < 0 or after <= before + 1:
            scan.unclear.append(block)
            continue
        text = _block_text(new[before + 1 : after], block.kind)
        if not text:
            scan.unclear.append(block)  # deleted: more likely an accident than an intended edit
        elif text != _block_text(base[start:end], block.kind):
            scan.edits.append(BlockEdit(block, text, before + 2))
    return scan


_FINE_DIFF_MAX_LINES = 4000  # bigger changed regions are not diffed line by line (quadratic)


def _line_map(base: list[str], new: list[str]) -> list[int]:
    """For every base line, its line number in `new` if it is unchanged there, else -1.

    The coarse diff treats the (very common) blank lines as junk, so a run of edited
    paragraphs comes out as one changed region; that region is diffed again without junk,
    which recovers the blank lines between the paragraphs.
    """
    to_new = [-1] * (len(base) + 1)
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, base, new).get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                to_new[i1 + k] = j1 + k
        elif tag == "replace" and max(i2 - i1, j2 - j1) <= _FINE_DIFF_MAX_LINES:
            fine = SequenceMatcher(None, base[i1:i2], new[j1:j2], autojunk=False)
            for a, b, size in fine.get_matching_blocks():
                for k in range(size):
                    to_new[i1 + a + k] = j1 + b + k
    return to_new


def manual_translations(edit: BlockEdit) -> list[SegmentTranslation]:
    """The edited block as cache entries: the first segment holds the whole text, the rest are empty."""
    return [
        SegmentTranslation(seg.key, Status.TRANSLATED, edit.text if i == 0 else "", MANUAL_ENGINE, "")
        for i, seg in enumerate(edit.block.segments)
    ]
