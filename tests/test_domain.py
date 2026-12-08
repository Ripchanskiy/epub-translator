import pytest

from epub_translator.book import Block, BlockKind
from epub_translator.translation.domain import DuplicateTermError, Glossary, GlossaryTerm, segment_blocks


def test_glossary_finds_terms_whole_word_and_plural():
    g = Glossary([GlossaryTerm("hobbit", "гобіт"), GlossaryTerm("Shire", "Шир")])
    assert {t.source for t in g.terms_in("Two hobbits left the shire.")} == {"hobbit", "Shire"}
    assert g.terms_in("Shirewood") == []


def test_glossary_rejects_duplicates():
    with pytest.raises(DuplicateTermError):
        Glossary([GlossaryTerm("Frodo", "Фродо"), GlossaryTerm("frodo", "Фродо")])


def test_violation_tolerates_ukrainian_inflection():
    g = Glossary([GlossaryTerm("Frodo", "Фродо"), GlossaryTerm("Shire", "Шир")])
    assert g.violations("Frodo saw the Shire", "Фродові сподобався Шир") == []
    assert [t.source for t in g.violations("Frodo saw the Shire", "Фродо побачив Графство")] == ["Shire"]


def test_glossary_version_changes_with_content():
    a = Glossary([GlossaryTerm("Frodo", "Фродо")])
    assert a.version != Glossary([GlossaryTerm("Frodo", "Фродо Беггінс")]).version
    assert a.version == Glossary([GlossaryTerm("Frodo", "Фродо")]).version


def test_long_paragraph_is_split_by_sentences_and_keeps_block_key():
    text = " ".join(f"Sentence number {i} is here." for i in range(100))
    segs = list(segment_blocks([Block(BlockKind.PARAGRAPH, text, 1)], max_chars=300))
    assert len(segs) > 1
    assert all(len(s.source) <= 300 for s in segs)
    assert {s.block_key for s in segs} == {"0.0"}
    assert " ".join(s.source for s in segs) == text


def test_chapters_start_at_level1_headings():
    blocks = [
        Block(BlockKind.HEADING, "One", 1, 1), Block(BlockKind.PARAGRAPH, "a.", 1),
        Block(BlockKind.HEADING, "Sub", 1, 2), Block(BlockKind.HEADING, "Two", 2, 1),
    ]
    assert [s.chapter for s in segment_blocks(blocks)] == [0, 0, 0, 1]


def test_segment_key_depends_on_content_not_position():
    b = Block(BlockKind.PARAGRAPH, "Same text.", 1)
    s1 = list(segment_blocks([b]))[0]
    s2 = list(segment_blocks([Block(BlockKind.HEADING, "X", 1, 1), b]))[1]
    assert s1.key == s2.key and s1.block_key != s2.block_key


def test_text_without_letters_is_kept_as_is():
    blocks = [Block(BlockKind.PARAGRAPH, "↩︎", 1), Block(BlockKind.PARAGRAPH, "* * *", 1), Block(BlockKind.PARAGRAPH, "Hello.", 1)]
    assert [s.verbatim for s in segment_blocks(blocks)] == [True, True, False]
