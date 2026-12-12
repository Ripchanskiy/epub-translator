"""Ingestion context: EPUB -> stream of Blocks for the whole book.

The book is read in reading (spine) order, one XHTML document at a time — so memory stays
low and an interrupted translation resumes cleanly. Structure is already marked up, so nothing
is guessed from geometry: h1..h6 -> headings, p/li/blockquote/... -> paragraphs,
pre -> code, img / svg image -> images (copied out of the archive).

Every translatable block carries a `SourceRef` (character offsets of its text in the document),
which the EPUB writer uses to put the translation back in place.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

from epub_translator.book import Block, BlockKind, SourceRef
from epub_translator.ingestion.errors import IngestionError
from epub_translator.ingestion.images import prepare_image

NS = {
    "c": "urn:oasis:names:tc:opendocument:xmlns:container",
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
}

_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 3, "h5": 3, "h6": 3}
_BLOCK_TAGS = {
    "p", "div", "li", "blockquote", "dt", "dd", "figcaption", "caption", "tr", "section",
    "article", "aside", "header", "footer", "table", "ul", "ol", "dl", "figure",
    "body", "nav", "hr",
} | set(_HEADINGS)  # table cells are not blocks: a row becomes one paragraph "a | b | c"
_SKIP_TAGS = {"script", "style", "head", "title"}
_CODE_TAGS = {"code", "tt", "kbd", "samp"}
_CODE_CLASS = re.compile(r"code|listing", re.IGNORECASE)
_CODE_STYLE = re.compile(r"white-space:\s*pre|monospace|mono\b|courier|consolas", re.IGNORECASE)
_INVISIBLE = re.compile("[​‌‍⁠﻿­]")  # zero-width chars, soft hyphen
_EMPTY_ROW = re.compile(r"[\s|]*")
CELL_SEP = " | "

HEADING_EM = 1.2  # a paragraph class with font-size >= this (in em, "large") is a heading
CHAPTER_EM = 1.7  # ... and >= this is a chapter-level heading


@dataclass
class _Css:
    """The little of the book's CSS we use: which classes are headings."""

    heading_classes: dict[str, int] = field(default_factory=dict)  # class -> heading level

    @classmethod
    def parse(cls, sheets: list[str]) -> _Css:
        css = cls()
        for sheet in sheets:
            sheet = re.sub(r"/\*.*?\*/", "", sheet, flags=re.S)
            for selectors, body in re.findall(r"([^{}@]+)\{([^}]*)\}", sheet):
                decl = dict(
                    (k.strip().lower(), v.strip().lower())
                    for k, _, v in (d.partition(":") for d in body.split(";")) if v
                )
                for sel in (x.strip() for x in selectors.split(",")):
                    m = re.fullmatch(r"(?:(p|div|span|h\d))?\.([\w-]+)", sel)
                    if m and m.group(1) != "span":
                        em = _font_size_em(decl.get("font-size", ""))
                        if em is not None and em >= HEADING_EM:
                            css.heading_classes[m.group(2)] = 1 if em >= CHAPTER_EM else 2
        return css


_KEYWORD_EM = {"x-large": 1.5, "xx-large": 2.0, "xxx-large": 3.0, "large": 1.2, "larger": 1.2}


def _font_size_em(value: str) -> float | None:
    value = value.replace("!important", "").strip()
    if value in _KEYWORD_EM:
        return _KEYWORD_EM[value]
    m = re.fullmatch(r"(-?[\d.]+)\s*(em|rem|%|px|pt)?", value)
    if not m:
        return None
    n = float(m.group(1))
    return {"%": n / 100, "px": n / 16, "pt": n / 12}.get(m.group(2) or "em", n)


class EpubBook:
    def __init__(self, path: Path, image_dir: Path | None = None, image_prefix: str = "images"):
        self.path = path
        self.image_dir = image_dir
        self.image_prefix = image_prefix
        try:
            self._zip = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError) as e:
            raise IngestionError(f"Could not open EPUB: {e}") from e
        try:
            self.title, self.documents = self._read_package(path)
        except IngestionError:
            self._zip.close()
            raise
        # "pages" of an EPUB are its spine documents (usually one per chapter)
        self.first_page, self.last_page = 1, len(self.documents)

    def __enter__(self) -> EpubBook:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._zip.close()

    def _read_package(self, path: Path) -> tuple[str, list[str]]:
        names = set(self._zip.namelist())
        if "META-INF/encryption.xml" in names and _has_drm(self._zip.read("META-INF/encryption.xml")):
            raise IngestionError("EPUB is DRM-protected; such files are not supported.")
        try:
            container = ET.fromstring(self._zip.read("META-INF/container.xml"))
            opf_path = container.find(".//c:rootfile", NS).get("full-path")  # type: ignore[union-attr]
            opf = ET.fromstring(self._zip.read(opf_path))
        except (KeyError, ET.ParseError, AttributeError) as e:
            raise IngestionError(f"Corrupted EPUB: {e}") from e

        self.opf_path = opf_path
        base = posixpath.dirname(opf_path)
        manifest = {
            item.get("id"): (posixpath.normpath(posixpath.join(base, unquote(item.get("href", "")))),
                             item.get("media-type", ""), item.get("properties", ""))
            for item in opf.iterfind("opf:manifest/opf:item", NS)
        }
        spine = [
            manifest[ref.get("idref")][0]
            for ref in opf.iterfind("opf:spine/opf:itemref", NS)
            if ref.get("idref") in manifest
            and ref.get("linear", "yes") != "no"
            and "html" in manifest[ref.get("idref")][1]
        ]
        if not spine:
            raise IngestionError("EPUB has no readable documents (empty spine).")
        # tables of contents outside the spine: their labels get the translated headings
        self.toc_documents = [
            href for href, media, props in manifest.values()
            if href not in spine and (media == "application/x-dtbncx+xml" or "nav" in props.split())
        ]
        sheets = []
        for href, media, _ in manifest.values():
            if media == "text/css":
                try:
                    sheets.append(self._zip.read(href).decode("utf-8", errors="replace"))
                except KeyError:
                    pass
        self._css = _Css.parse(sheets)
        title_el = opf.find("opf:metadata/dc:title", NS)
        title = (title_el.text or "").strip() if title_el is not None else ""
        return title or path.stem, spine

    def blocks(self) -> Iterator[Block]:
        for page in range(self.first_page, self.last_page + 1):
            doc = self.documents[page - 1]
            raw = self._zip.read(doc).decode("utf-8", errors="replace")
            for kind, text, level, ref in parse_document(raw, self._css.heading_classes):
                if kind is BlockKind.IMAGE:
                    image = self._image_block(posixpath.dirname(doc), text, page)
                    if image is not None:
                        yield image
                else:
                    yield Block(kind, text, page, level, ref)

    def _image_block(self, doc_dir: str, src: str, page: int) -> Block | None:
        path = posixpath.normpath(posixpath.join(doc_dir, unquote(src.split("#")[0])))
        try:
            data = self._zip.read(path)
        except KeyError:
            return None  # broken reference: skip rather than fail the book
        ext = posixpath.splitext(path)[1].lstrip(".").lower() or "png"
        if ext == "svg":
            return None  # vector images are not supported in Markdown yet
        prepared = prepare_image(data, ext)
        if prepared is None:
            return None
        data, ext = prepared
        name = f"{hashlib.sha256(data).hexdigest()[:16]}.{ext}"
        if self.image_dir is not None:
            target = self.image_dir / name
            if not target.exists():
                self.image_dir.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        return Block(BlockKind.IMAGE, f"{self.image_prefix}/{name}", page)


_NUMBER = re.compile(r"(?:\d+|[ivxlcdm]+|chapter\s+\w+|part\s+\w+)", re.IGNORECASE)

RawBlock = tuple[BlockKind, str, int, "SourceRef | None"]


def parse_document(raw: str, heading_classes: dict[str, int] | None = None) -> list[RawBlock]:
    """One XHTML document -> (kind, text, level, ref) in reading order, headings/code merged."""
    parser = _XhtmlParser(raw, heading_classes)
    parser.feed(raw)
    parser.close()
    return _merge_headings(parser.blocks)


def _merge_headings(blocks: list[RawBlock]) -> list[RawBlock]:
    """'1' + 'John the Burglar' (two headings in a row) -> one heading '1. John the Burglar'."""
    out: list[RawBlock] = []
    for kind, text, level, ref in blocks:
        if out and kind is BlockKind.HEADING and out[-1][0] is BlockKind.HEADING:
            prev_text, prev_level, prev_ref = out[-1][1], out[-1][2], out[-1][3]
            sep = ". " if _NUMBER.fullmatch(prev_text) else ": "
            merged = (
                SourceRef(prev_ref.spans + ref.spans, prev_ref.seps + (sep,) + ref.seps)
                if prev_ref and ref else None
            )
            out[-1] = (BlockKind.HEADING, prev_text + sep + text, min(prev_level, level), merged)
        elif out and kind is BlockKind.CODE and out[-1][0] is BlockKind.CODE:
            out[-1] = (BlockKind.CODE, out[-1][1] + "\n" + text, 0, None)  # code laid out line by line
        else:
            out.append((kind, text, level, ref))
    return out


def _has_drm(encryption_xml: bytes) -> bool:
    """Font obfuscation is fine; anything else in encryption.xml means DRM."""
    text = encryption_xml.decode("utf-8", errors="replace")
    algorithms = re.findall(r'Algorithm="([^"]+)"', text)
    font_obfuscation = ("http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC")
    return any(a not in font_obfuscation for a in algorithms)


LINE_BREAK = "\u2028"  # a <br/> while a block is read: whitespace from the markup is not a line break


def _normalize(text: str) -> str:
    """Collapse the markup's whitespace; a <br/> stays as "\n" (lines of a poem, an address)."""
    lines = (re.sub(r"\s+", " ", line).strip() for line in text.split(LINE_BREAK))
    return "\n".join(line for line in lines if line)


class _XhtmlParser(HTMLParser):
    """Flattens one XHTML document into (kind, text, level, ref) blocks in reading order.

    A block's text is everything between two block boundaries (block tags, images, pre), so its
    `ref` span is the raw document between those two tags.
    """

    def __init__(self, raw: str, heading_classes: dict[str, int] | None = None) -> None:
        super().__init__(convert_charrefs=True)
        self.raw = raw
        self._line_starts = [0] + [m.end() for m in re.finditer("\n", raw)]
        self.heading_classes = heading_classes or {}
        self.blocks: list[RawBlock] = []
        self._buf: list[str] = []
        self._start = 0  # raw offset where the current block's content starts
        self._heading: int = 0
        self._heading_tag: str | None = None
        self._pre = 0
        self._skip = 0
        self._code_stack: list[str] = []  # open elements that make their content code
        self._chars = 0  # visible chars in the current block
        self._code_chars = 0  # ... of which inside code tags
        self._cell: tuple[int, int] | None = None  # open table cell: (raw offset, buffer index)
        self._cells: list[tuple[tuple[int, int], str]] = []  # finished cells of the current row

    # ------------------------------------------------------------ positions

    def _pos(self) -> int:
        line, col = self.getpos()
        return self._line_starts[line - 1] + col

    def _starttag_span(self) -> tuple[int, int]:
        start = self._pos()
        return start, start + len(self.get_starttag_text() or "")

    def _endtag_span(self) -> tuple[int, int]:
        start = self._pos()
        end = self.raw.find(">", start)
        return start, (end + 1 if end >= 0 else start)

    # ------------------------------------------------------------ blocks

    def _flush(self, at: int, resume: int) -> None:
        """End the current block at raw offset `at`; the next one starts at `resume`."""
        if self._pre:
            return
        raw = "".join(self._buf)
        span, cells = (self._start, at), self._cells
        is_code = self._chars > 0 and self._code_chars == self._chars
        self._start = resume
        self._buf, self._chars, self._code_chars, self._cell, self._cells = [], 0, 0, None, []
        if is_code:  # a paragraph / table row that is entirely code: keep its indentation
            code = raw.replace(" ", " ").strip("\n").rstrip()
            if code.strip():
                self.blocks.append((BlockKind.CODE, code, 0, None))
            return
        text = _normalize(raw)
        if self._heading or cells:
            text = text.replace("\n", " ")  # a heading or a table row is one line
        if not text or _EMPTY_ROW.fullmatch(text):
            return
        if cells and CELL_SEP.join(t for _, t in cells) == text:
            ref = SourceRef(tuple(s for s, _ in cells), (CELL_SEP,) * (len(cells) - 1))
        else:
            ref = SourceRef((span,))
        kind = BlockKind.HEADING if self._heading else BlockKind.PARAGRAPH
        self.blocks.append((kind, text, self._heading, ref))

    # ------------------------------------------------------------ events

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start_tag(tag, attrs, *self._starttag_span())

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        start, end = self._starttag_span()
        self._start_tag(tag, attrs, start, end)
        if tag not in ("img", "image", "br"):
            self._end_tag(tag, end, end)

    def handle_endtag(self, tag: str) -> None:
        self._end_tag(tag, *self._endtag_span())

    def _start_tag(self, tag: str, attrs: list[tuple[str, str | None]], start: int, end: int) -> None:
        if tag in _SKIP_TAGS:
            self._skip += 1
            return
        if self._skip:
            return
        if tag == "pre":
            self._flush(start, end)
            self._pre += 1
            return
        if self._pre:
            if tag == "br":
                self._buf.append("\n")
            return
        a = dict(attrs)
        is_code = (
            tag in _CODE_TAGS
            or bool(_CODE_CLASS.search(a.get("class") or ""))
            or bool(_CODE_STYLE.search(a.get("style") or ""))
        )
        if tag in _CODE_TAGS:
            self._code_stack.append(tag)
            return
        if tag in ("img", "image"):
            src = a.get("src") or a.get("xlink:href") or a.get("href")
            if src:
                self._flush(start, end)
                self.blocks.append((BlockKind.IMAGE, src, 0, None))
            return
        if tag == "br":
            self._buf.append("\n" if self._code_stack else LINE_BREAK)
            return
        if tag in _BLOCK_TAGS:
            self._flush(start, end)
            if tag in _HEADINGS:
                self._heading, self._heading_tag = _HEADINGS[tag], tag
            elif tag in ("p", "div") and self._heading_tag is None:
                classes = (a.get("class") or "").split()
                level = min((self.heading_classes[c] for c in classes if c in self.heading_classes), default=0)
                if level:
                    self._heading, self._heading_tag = level, tag
        elif tag in ("td", "th"):
            self._cell = (end, len(self._buf))  # separator is added at </td> if the cell has text
        if is_code:
            self._code_stack.append(tag)

    def _end_tag(self, tag: str, start: int, end: int) -> None:
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if tag == "pre" and self._pre:
            self._pre -= 1
            if not self._pre:
                code = "".join(self._buf).strip("\n")
                self._buf, self._chars, self._code_chars = [], 0, 0
                self._start = end
                if code.strip():
                    self.blocks.append((BlockKind.CODE, code, 0, None))
            return
        if self._pre:
            return
        if self._code_stack and self._code_stack[-1] == tag and tag in _CODE_TAGS:
            self._code_stack.pop()
            return
        if tag in ("td", "th") and self._cell is not None:
            cell_start, index = self._cell
            text = _normalize("".join(self._buf[index:])).replace("\n", " ")
            if text:
                self._cells.append(((cell_start, start), text))
                if "".join(self._buf[:index]).strip():
                    self._buf.insert(index, CELL_SEP)
            self._cell = None
        if tag in _BLOCK_TAGS:
            self._flush(start, end)
        if self._code_stack and self._code_stack[-1] == tag:
            self._code_stack.pop()
        if tag in _BLOCK_TAGS and tag == self._heading_tag:
            self._heading, self._heading_tag = 0, None

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        data = _INVISIBLE.sub("", data)
        self._buf.append(data)
        if not self._pre:
            n = len(data.strip())
            self._chars += n
            if self._code_stack:
                self._code_chars += n

    def close(self) -> None:
        super().close()
        self._flush(len(self.raw), len(self.raw))
