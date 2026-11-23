import zipfile

from epub_translator.cli import RETRANSLATE_MARK, main
from epub_translator.runtime.openai_compat import FakeEngine
from epub_translator.translation.domain import SegmentTranslation, Status
from epub_translator.translation.ports import EngineUnavailableError
from epub_translator.translation.store import JsonlTranslationStore


def _count_requests(monkeypatch, fail_after=None, prefix="[UK]"):
    calls = []

    def translate(self, request):
        if fail_after is not None and len(calls) >= fail_after:
            raise EngineUnavailableError("down")
        calls.append(request.text)
        return f"{prefix} {request.text}"

    monkeypatch.setattr(FakeEngine, "translate", translate)
    return calls


def test_retranslate_redoes_the_book_but_keeps_hand_edits(tmp_path, book_epub, monkeypatch):
    calls = _count_requests(monkeypatch)
    assert main(["translate", str(book_epub), "--engine", "fake"]) == 0
    total = len(calls)
    md = book_epub.with_name("book.uk.md")
    md.write_text(md.read_text().replace("[UK] Another paragraph about Frodo.", "Ручна правка."))
    assert main(["rebuild", str(book_epub)]) == 0

    calls.clear()
    assert main(["translate", str(book_epub), "--engine", "fake"]) == 0
    assert calls == []  # a normal run takes everything from the cache

    calls = _count_requests(monkeypatch, prefix="[NEW]")
    assert main(["translate", str(book_epub), "--engine", "fake", "--retranslate"]) == 0
    assert len(calls) == total - 1  # everything but the hand edit
    text = md.read_text()
    assert "Ручна правка." in text and "[NEW] Frodo walked" in text and "[UK]" not in text
    assert not (tmp_path / "tmp" / "book.cache" / "uk" / RETRANSLATE_MARK).exists()


def test_interrupted_retranslate_resumes_instead_of_starting_over(tmp_path, book_epub, monkeypatch):
    calls = _count_requests(monkeypatch)
    assert main(["translate", str(book_epub), "--engine", "fake"]) == 0
    total = len(calls)
    mark = tmp_path / "tmp" / "book.cache" / "uk" / RETRANSLATE_MARK

    first = _count_requests(monkeypatch, fail_after=2, prefix="[NEW]")
    assert main(["translate", str(book_epub), "--engine", "fake", "--retranslate"]) == 3
    assert len(first) == 2 and mark.exists()

    # the next run continues the re-translation even without the flag
    rest = _count_requests(monkeypatch, prefix="[NEW]")
    assert main(["translate", str(book_epub), "--engine", "fake"]) == 0
    assert len(rest) == total - 2 and not set(rest) & set(first)
    assert not mark.exists()
    with zipfile.ZipFile(book_epub.with_name("book.uk.epub")) as z:
        assert "[UK]" not in "".join(z.read(n).decode() for n in z.namelist() if n.endswith(".xhtml"))


def test_store_positions_and_cut_off_last_line(tmp_path):
    path = tmp_path / "t.jsonl"
    store = JsonlTranslationStore(path)
    store.save(SegmentTranslation("a", Status.TRANSLATED, "A", "e", ""))
    store.save(SegmentTranslation("b", Status.TRANSLATED, "B", "e", ""))
    path.write_text(path.read_text() + '{"key": "c", "sta')  # killed in the middle of a write

    store = JsonlTranslationStore(path)
    assert set(store.load()) == {"a", "b"} and store.line_count() == 3
    assert store.position("a") == 0 and store.position("c") == -1
    store.save(SegmentTranslation("a", Status.TRANSLATED, "A2", "e", ""))
    assert store.position("a") == 3

    loaded = JsonlTranslationStore(path).load()  # the new record was not glued to the broken line
    assert loaded["a"].text == "A2"
