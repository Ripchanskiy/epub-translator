import zipfile

from epub_translator.cli import main
from epub_translator.publishing.md_edits import scan_edits
from epub_translator.translation.domain import SegmentTranslation, Status

from conftest import LOREM, make_epub, segments_of


def _fake(segments):
    return [(s, SegmentTranslation(s.key, Status.TRANSLATED, "UA " + s.source, "e", "")) for s in segments]


def _render(items):
    from epub_translator.publishing.markdown import render_markdown

    return render_markdown("Book", items)


def test_scan_finds_edited_paragraph_and_heading(book_epub):
    items = _fake(segments_of(book_epub))
    md = _render(items)
    assert scan_edits("Book", items, md).edits == []

    edited = md.replace("# UA Chapter Two", "# Розділ другий").replace(
        "UA Another paragraph about Frodo.", "Ще один абзац\nпро Фродо."
    )
    scan = scan_edits("Book", items, edited)
    assert sorted(e.text for e in scan.edits) == ["Розділ другий", "Ще один абзац\nпро Фродо."]
    assert not scan.unclear


def test_scan_reports_merged_or_deleted_paragraphs_as_unclear(book_epub):
    items = _fake(segments_of(book_epub))
    md = _render(items)
    merged = md.replace(f"UA {LOREM}\n\nUA Another", f"UA {LOREM} злито UA Another", 1)
    scan = scan_edits("Book", items, merged)
    assert scan.unclear and not scan.edits
    deleted = md.replace("UA Another paragraph about Frodo.\n\n", "\n\n")
    assert scan_edits("Book", items, deleted).unclear


def test_long_block_edit_keeps_text_in_first_segment(tmp_path):
    long = " ".join(f"Sentence number {i} is here." for i in range(12))
    epub = make_epub(tmp_path / "l.epub", [f"<p>{long}</p>"], image=False)
    segs = segments_of(epub, max_chars=100)
    assert len(segs) > 1
    items = _fake(segs)
    md = _render(items)
    joined = " ".join("UA " + s.source for s in segs)
    scan = scan_edits("Book", items, md.replace(joined, "Один абзац."))
    assert [e.text for e in scan.edits] == ["Один абзац."]


def _epub_text(path):
    with zipfile.ZipFile(path) as z:
        return "".join(z.read(n).decode() for n in z.namelist() if n.endswith(".xhtml"))


def test_rebuild_applies_md_edits_and_translate_keeps_them(tmp_path, book_epub):
    assert main(["translate", str(book_epub), "--engine", "fake"]) == 0
    md_path, epub_path = book_epub.with_name("book.uk.md"), book_epub.with_name("book.uk.epub")
    md = md_path.read_text()
    md_path.write_text(md.replace("[UK] Another paragraph about Frodo.", "Ще один абзац про Фродо."))

    # translate would overwrite the edits: it refuses
    assert main(["translate", str(book_epub), "--engine", "fake"]) == 2

    assert main(["rebuild", str(book_epub), "--dry-run"]) == 0
    assert "Ще один абзац" not in _epub_text(epub_path)

    assert main(["rebuild", str(book_epub)]) == 0
    assert "Ще один абзац про Фродо." in _epub_text(epub_path)
    assert "Ще один абзац про Фродо." in md_path.read_text()

    # nothing left to apply; a new translate run keeps the hand edit
    assert main(["translate", str(book_epub), "--engine", "fake"]) == 0
    assert "Ще один абзац про Фродо." in _epub_text(epub_path)
    assert "Ще один абзац про Фродо." in md_path.read_text()


def test_rebuild_refuses_markdown_of_another_translation(tmp_path, book_epub, monkeypatch):
    import epub_translator.cli as cli

    assert main(["rebuild", str(book_epub)]) == 2  # no cache yet
    assert main(["translate", str(book_epub), "--engine", "fake"]) == 0
    md_path = book_epub.with_name("book.uk.md")
    md_path.write_text(md_path.read_text().replace("[UK]", "[XX]"))
    monkeypatch.setattr(cli, "SUSPICIOUS_EDITS", 0)  # the test book is tiny
    assert main(["rebuild", str(book_epub)]) == 1
    assert main(["rebuild", str(book_epub), "--force"]) == 0
    assert "[XX] Frodo walked" in _epub_text(book_epub.with_name("book.uk.epub"))
