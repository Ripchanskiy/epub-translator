"""Publishing context: translated EPUB built from the original one.

Everything is copied from the source book as is (CSS, fonts, images, structure, links);
only the text of translated blocks is replaced inside the XHTML documents, using the
`SourceRef` offsets Ingestion recorded. So the output looks like the original book.

Documents are rewritten one at a time as their translation is finished; on close the rest
is written untouched, so an interrupted run still gives a readable (partly translated) book.
"""

from __future__ import annotations

import html
import re
import zipfile
from pathlib import Path

from epub_translator.book import SourceRef
from epub_translator.publishing.assembler import BlockAssembler, OutputBlock

_TAG = re.compile(r"<(/?)([A-Za-z][\w:.-]*)[^>]*?(/?)>")
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_NODES = re.compile(r"(<!--.*?-->|<[^>]*>)", re.S)


class EpubWriter(BlockAssembler):
    def __init__(
        self,
        source: Path,
        out: Path,
        documents: list[str],
        opf_path: str,
        language: str,
        toc_documents: list[str] = (),  # type: ignore[assignment]
    ):
        super().__init__()
        self.language = language  # BCP 47 code of the translation
        self.documents = documents
        self.opf_path = opf_path
        self.toc_documents = list(toc_documents)
        self.fallbacks = 0  # blocks whose translation could not be split back into its slots
        self._labels: dict[str, str] = {}  # source text -> translation, for tables of contents
        self._page: int | None = None
        self._pending: list[tuple[SourceRef, str]] = []
        self._written: set[str] = set()

        self._src = zipfile.ZipFile(source)
        self._out = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
        # mimetype must be the first entry, stored uncompressed
        self._out.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", zipfile.ZIP_STORED)
        deferred = set(documents) | {opf_path} | set(self.toc_documents)
        for info in self._src.infolist():
            if info.filename != "mimetype" and info.filename not in deferred:
                self._out.writestr(info, self._src.read(info))

    def _emit(self, b: OutputBlock) -> None:
        if b.page != self._page:
            self._finish_document()
            self._page = b.page
        if b.ref is not None and not b.missing and not b.kind.verbatim:
            self._pending.append((b.ref, b.text))

    def _finish_document(self) -> None:
        if self._page is None or not self._pending:
            return
        name = self.documents[self._page - 1]
        raw = self._src.read(name).decode("utf-8", errors="replace")
        text, fallbacks = rewrite_document(raw, self._pending, self._labels)
        self.fallbacks += fallbacks
        self._write(name, set_html_language(text, self.language))
        self._pending = []

    def _finish(self) -> None:
        self._finish_document()
        for name in self.documents:  # untranslated documents (interrupted run, no text) as is
            if name not in self._written:
                self._write(name, self._src.read(name))
        opf = self._src.read(self.opf_path).decode("utf-8", errors="replace")
        self._write(self.opf_path, set_opf_language(opf, self.language))
        for name in self.toc_documents:
            try:
                toc = self._src.read(name).decode("utf-8", errors="replace")
            except KeyError:
                continue
            self._write(name, translate_toc(toc, self._labels, self.language))
        self._out.close()
        self._src.close()

    def _write(self, name: str, data: str | bytes) -> None:
        if name in self._written:
            return
        self._written.add(name)
        self._out.writestr(self._src.getinfo(name), data)


# ---------------------------------------------------------------- pure functions


def rewrite_document(
    raw: str, items: list[tuple[SourceRef, str]], labels: dict[str, str] | None = None
) -> tuple[str, int]:
    """Put translations into their spans. Returns (new document, number of fallbacks)."""
    replacements: list[tuple[tuple[int, int], str]] = []
    fallbacks = 0
    for ref, text in items:
        sources = [_plain(raw[s:e]) for s, e in ref.spans]
        parts: list[str | None] | None = split_slots(text, ref)  # type: ignore[assignment]
        if parts is None:  # e.g. the model dropped " | " between cells or "1." before a title
            fallbacks += 1
            parts = _fallback_parts(text, sources)
        if labels is not None:
            labels[_joined(sources, ref.seps)] = text
            for src, part in zip(sources, parts):
                if src and part:
                    labels.setdefault(src, part)
        replacements += [(span, part) for span, part in zip(ref.spans, parts) if part is not None]

    for (start, end), part in sorted(replacements, key=lambda r: r[0][0], reverse=True):
        raw = raw[:start] + _replace_fragment(raw[start:end], part) + raw[end:]
    return raw, fallbacks


def split_slots(text: str, ref: SourceRef) -> list[str] | None:
    """Split a translation back into the slots of a table row / merged heading."""
    if len(ref.spans) == 1:
        return [text]
    parts, rest = [], text
    for sep in ref.seps:
        token = sep.strip()
        i = rest.find(token)
        if i < 0:
            return None
        parts.append(rest[:i].strip())
        rest = rest[i + len(token):].strip()
    parts.append(rest)
    return parts if all(parts) else None


_SLOT_NUMBER = re.compile(r"[\dIVXLCDMivxlcdm]+[.:]?")


def _fallback_parts(text: str, sources: list[str]) -> list[str | None]:
    """Slots that are just numbers stay as they are (None = untouched); the whole translation
    goes into the first other slot, the rest are emptied."""
    parts: list[str | None] = []
    placed = False
    for src in sources:
        if _SLOT_NUMBER.fullmatch(src):
            parts.append(None)
        else:
            parts.append("" if placed else text)
            placed = True
    if not placed:
        parts[0] = text
    return parts


def _replace_fragment(fragment: str, text: str) -> str:
    """Replace the text of a block, keeping the document well-formed.

    A balanced fragment (`Hello <em>you</em>`) is replaced as a whole — inline markup is lost,
    but nothing breaks. An unbalanced one (the block starts inside an element and ends in
    another) keeps all tags: the translation goes into its first text node, the others are emptied.
    """
    escaped = html.escape(text, quote=False).replace("\n", "<br/>")  # the lines of a poem
    if _balanced(fragment):
        return escaped
    nodes = _NODES.split(fragment)
    placed = False
    for i in range(0, len(nodes), 2):  # even items are text between tags
        if nodes[i].strip():
            nodes[i], placed = ("" if placed else escaped), True
    return "".join(nodes) if placed else fragment + escaped


def _balanced(fragment: str) -> bool:
    stack: list[str] = []
    for m in _TAG.finditer(_COMMENT.sub("", fragment)):
        closing, name, self_closing = m.group(1), m.group(2).lower(), m.group(3)
        if self_closing or name in ("br", "img", "hr", "wbr"):
            continue
        if not closing:
            stack.append(name)
        elif not stack or stack.pop() != name:
            return False
    return not stack


def _plain(fragment: str) -> str:
    text = _NODES.sub(" ", fragment)
    return re.sub(r"\s+", " ", html.unescape(text)).replace("­", "").strip()


def _joined(parts: list[str], seps: tuple[str, ...]) -> str:
    out = parts[0]
    for sep, part in zip(seps, parts[1:]):
        out += sep + part
    return out


def set_html_language(doc: str, language: str) -> str:
    def fix(m: re.Match[str]) -> str:
        return re.sub(r'((?:xml:)?lang\s*=\s*)(["\'])[^"\']*\2', rf"\g<1>\g<2>{language}\g<2>", m.group(0))

    return re.sub(r"<html\b[^>]*>", fix, doc, count=1)


def set_opf_language(opf: str, language: str) -> str:
    return re.sub(r"(<dc:language\b[^>]*>)[^<]*(</dc:language>)", rf"\g<1>{language}\g<2>", opf)


def translate_toc(doc: str, labels: dict[str, str], language: str) -> str:
    """Replace labels in toc.ncx (<text>) and nav documents (<a>) that match translated text."""

    def fix(m: re.Match[str]) -> str:
        inner = m.group(2)
        if "<" in inner:
            return m.group(0)
        translated = _toc_label(_plain(inner), labels)
        if not translated:
            return m.group(0)
        return m.group(1) + html.escape(translated, quote=False) + m.group(3)

    doc = re.sub(r"(<text\b[^>]*>)(.*?)(</text>)", fix, doc, flags=re.S)
    doc = re.sub(r"(<a\b[^>]*>)(.*?)(</a>)", fix, doc, flags=re.S)
    return set_html_language(doc, language)


_LABEL_PARTS = re.compile(r"(.+?)(\s*[:.]\s+)(.+)")


def _toc_label(label: str, labels: dict[str, str]) -> str | None:
    """'1: John the Burglar' -> '1: Джон-зломщик' when only the parts were translated."""
    if label in labels:
        return labels[label]
    m = _LABEL_PARTS.fullmatch(label)
    if not m:
        return None
    head, sep, tail = m.groups()
    new_head, new_tail = labels.get(head), labels.get(tail)
    if new_head is None and new_tail is None:
        return None
    return (new_head or head) + sep + (new_tail or tail)

