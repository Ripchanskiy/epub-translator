"""Append-only JSONL store: one line per translated segment, last write wins.

Appending after every segment makes a job resumable after Ctrl+C or a crash.
Every record has a position (its line number), so a job can tell the records it wrote
itself from older ones (used by `translate --retranslate` to resume).
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from epub_translator.translation.domain import SegmentTranslation, Status


class JsonlTranslationStore:
    def __init__(self, path: Path):
        self.path = path
        self._positions: dict[str, int] = {}  # key -> line of its latest record
        self._lines: int | None = None  # lines in the file; None until loaded
        self._open_line = False  # the file ends without a newline (a write was cut off)

    def load(self) -> dict[str, SegmentTranslation]:
        result: dict[str, SegmentTranslation] = {}
        self._positions, self._lines, self._open_line = {}, 0, False
        if not self.path.exists():
            return result
        text = self.path.read_text(encoding="utf-8")
        self._open_line = bool(text) and not text.endswith("\n")
        lines = text.split("\n")
        if not self._open_line:
            lines = lines[:-1]  # the empty string after the final newline
        self._lines = len(lines)
        for i, line in enumerate(lines):
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue  # a half-written last line after a hard kill
            d["status"] = Status(d["status"])
            d["violations"] = tuple(d.get("violations", ()))
            t = SegmentTranslation(**d)
            result[t.key] = t
            self._positions[t.key] = i
        return result

    def line_count(self) -> int:
        if self._lines is None:
            self.load()
        return self._lines  # type: ignore[return-value]

    def position(self, key: str) -> int:
        """Line of the key's latest record; -1 if there is none."""
        return self._positions.get(key, -1)

    def save(self, translation: SegmentTranslation) -> None:
        if self._lines is None:
            self.load()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        d = asdict(translation)
        d["status"] = translation.status.value
        with self.path.open("a", encoding="utf-8") as f:
            if self._open_line:  # finish the cut-off line (already counted), or this record would be glued to it
                f.write("\n")
                self._open_line = False
            f.write(json.dumps(d, ensure_ascii=False) + "\n")
        self._positions[translation.key] = self._lines  # type: ignore[assignment]
        self._lines += 1  # type: ignore[operator]
