import pytest

from epub_translator.book import BlockKind
from epub_translator.cli import main
from epub_translator.publishing.markdown import render_markdown
from epub_translator.runtime.openai_compat import build_messages, clean_output
from epub_translator.translation.domain import Glossary, GlossaryTerm, TranslationContext, TranslationRequest
from epub_translator.translation.languages import LANGUAGES, UKRAINIAN
from epub_translator.translation.ports import EngineUnavailableError, TranslationFailedError
from epub_translator.translation.service import BookTranslator
from epub_translator.translation.store import JsonlTranslationStore

from conftest import segments_of


class RecordingEngine:
    name = "rec"

    def __init__(self, fail_after=None, bad=()):
        self.requests = []
        self.fail_after = fail_after
        self.bad = bad

    def translate(self, req):
        if self.fail_after is not None and len(self.requests) >= self.fail_after:
            raise EngineUnavailableError("down")
        self.requests.append(req)
        if any(b in req.text for b in self.bad):
            raise TranslationFailedError("bad")
        return "Фродо: " + req.text


def make(tmp_path, engine, glossary=None):
    store = JsonlTranslationStore(tmp_path / "w" / "t.jsonl")
    return BookTranslator(engine, store, glossary or Glossary.empty(), UKRAINIAN.profile("fiction")), store


def test_full_run_and_markdown(tmp_path, book_epub):
    engine = RecordingEngine()
    translator, _ = make(tmp_path, engine)
    md = render_markdown("Book", translator.run(segments_of(book_epub)))
    assert translator.report.failed == 0 and translator.report.verbatim == 2  # code + image
    assert all(r.kind is not BlockKind.CODE for r in engine.requests)
    assert "# Фродо: Chapter One" in md
    assert '```\nprint("hello")\n```' in md
    assert "<!-- epub document 2 -->" in md


def test_resume_after_engine_goes_down(tmp_path, book_epub):
    translator, store = make(tmp_path, RecordingEngine(fail_after=2))
    with pytest.raises(EngineUnavailableError):
        list(translator.run(segments_of(book_epub)))
    assert len(store.load()) >= 2

    engine = RecordingEngine()
    translator, _ = make(tmp_path, engine)
    list(translator.run(segments_of(book_epub)))
    assert translator.report.reused >= 2
    assert len(engine.requests) == translator.report.translated


def test_failed_segment_does_not_stop_job_and_is_marked(tmp_path, book_epub):
    translator, _ = make(tmp_path, RecordingEngine(bad=("Chapter Two",)))
    md = render_markdown("Book", translator.run(segments_of(book_epub)))
    assert translator.report.failed == 1
    assert "<!-- NOT TRANSLATED -->\n# Chapter Two" in md


def test_glossary_terms_go_to_context_and_change_invalidates(tmp_path, book_epub):
    engine = RecordingEngine()
    translator, _ = make(tmp_path, engine, Glossary([GlossaryTerm("Frodo", "Фродо")]))
    list(translator.run(segments_of(book_epub)))
    para = next(r for r in engine.requests if r.kind is BlockKind.PARAGRAPH)
    assert [t.source for t in para.context.terms] == ["Frodo"]

    engine2 = RecordingEngine()
    translator, _ = make(tmp_path, engine2, Glossary([GlossaryTerm("Frodo", "Фродо Беггінс")]))
    list(translator.run(segments_of(book_epub)))
    assert engine2.requests and all("Frodo" in r.text for r in engine2.requests)


def test_context_goes_as_chat_history():
    req = TranslationRequest(
        "Frodo left.",
        BlockKind.PARAGRAPH,
        TranslationContext((GlossaryTerm("Frodo", "Фродо", "гобіт"),), (("Hi.", "Привіт."),), ("R1",)),
    )
    msgs = build_messages(req)
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert "- R1" in msgs[0]["content"] and "<<<\nHi.\n>>>" in msgs[0]["content"]
    assert msgs[1]["content"] == "Привіт."
    assert "Frodo → Фродо (гобіт)" in msgs[2]["content"]
    assert msgs[2]["content"].endswith("<<<\nFrodo left.\n>>>")


def test_single_message_without_context():
    msgs = build_messages(TranslationRequest("Hi.", BlockKind.HEADING))
    assert len(msgs) == 1 and "Правила:" in msgs[0]["content"] and "заголовок" in msgs[0]["content"]


def test_cleanup_strips_wrappers_and_echoed_context():
    assert clean_output("Переклад:\n<<<\nФродо пішов.\n>>>") == "Фродо пішов."
    echoed = "Перше речення.\nДруге речення.\nНове речення."
    assert clean_output(echoed, ("Перше речення.", "Друге речення.")) == "Нове речення."
    assert clean_output("Перше речення.", ("Перше речення.",)) == "Перше речення."
    assert clean_output("«Весь абзац у лапках.»") == "Весь абзац у лапках."
    assert clean_output("«Він» сказав «так».") == "«Він» сказав «так»."


@pytest.mark.parametrize(
    "source, answer, expected",
    [
        ("‘You’ve what?’", "««Що ти сказав?»»", "«Що ти сказав?»"),
        ("‘My clack.’", "««Мій кляк».»", "«Мій кляк»."),
        ("‘My clack.’", "««««««Мій кляк».»»»»»", "«Мій кляк»."),
        ("‘I’ve sucked my clack,’ I croaked.", "««Я висмоктав свій кляк», — прохрипів я»,»",
         "«Я висмоктав свій кляк», — прохрипів я,"),
        ("Geezer shrugged. ‘I think so,’ he said.", "«Ґізер знизав плечима. «Думаю, так», — сказав він.",
         "Ґізер знизав плечима. «Думаю, так», — сказав він."),
        ("With my biggest fan.", "««««««З моїм найбільшим шанувальником.»»»»»»", "З моїм найбільшим шанувальником."),
        # quotes that are really in the text stay
        ("Black Sabbath was born.", "«Black Sabbath» народився.", "«Black Sabbath» народився."),
        ("‘Ah,’ said Tony.", "«А», — сказав Тоні.", "«А», — сказав Тоні."),
    ],
)
def test_cleanup_strips_snowballed_quotes_the_source_does_not_have(source, answer, expected):
    assert clean_output(answer, source=source) == expected


def test_cache_is_not_reused_by_another_engine(tmp_path, book_epub):
    translator, _ = make(tmp_path, RecordingEngine())
    list(translator.run(segments_of(book_epub)))

    other = RecordingEngine()
    other.name = "other-model@prompt-v9"
    translator, _ = make(tmp_path, other)
    list(translator.run(segments_of(book_epub)))
    unique = {s.source for s in segments_of(book_epub) if not s.verbatim}
    assert sorted(r.text for r in other.requests) == sorted(unique)  # each re-translated once


def test_cli_translates_whole_book_with_fake_engine(tmp_path, book_epub):
    assert main(["translate", str(book_epub), "--engine", "fake", "-f", "md"]) == 0
    out = book_epub.with_name("book.uk.md").read_text()
    assert "[UK] Frodo walked" in out and "# [UK] Chapter Two" in out
    assert (book_epub.parent / "tmp" / "book.cache" / "uk" / "translations.jsonl").exists()


def test_cli_rejects_non_epub(tmp_path):
    (tmp_path / "x.pdf").write_bytes(b"%PDF")
    assert main(["translate", str(tmp_path / "x.pdf"), "--engine", "fake"]) == 2


def test_another_target_language_gets_own_prompt_output_and_cache(tmp_path, book_epub, monkeypatch):
    import dataclasses
    import zipfile

    from epub_translator.runtime.openai_compat import OpenAICompatibleEngine

    # only Ukrainian ships today; a second language must work by adding it to LANGUAGES
    other = dataclasses.replace(
        UKRAINIAN, code="xx", intro="XX translator.", translate="XX-translate:",
        heading_hint="XX heading.", answer_prefixes=("xx translation",),
    )
    monkeypatch.setitem(LANGUAGES, "xx", other)

    msgs = build_messages(TranslationRequest("Hello", BlockKind.HEADING), other)
    assert msgs[0]["content"].startswith("XX translator.")
    assert "XX-translate:" in msgs[0]["content"] and "XX heading." in msgs[0]["content"]
    assert clean_output("XX translation: Hi", lang=other) == "Hi"
    assert OpenAICompatibleEngine("http://x", "m", other).name.endswith("@xx")

    assert main(["translate", str(book_epub), "--engine", "fake"]) == 0
    assert main(["translate", str(book_epub), "--engine", "fake", "--lang", "xx"]) == 0
    assert (tmp_path / "tmp" / "book.cache" / "uk" / "translations.jsonl").exists()
    assert (tmp_path / "tmp" / "book.cache" / "xx" / "translations.jsonl").exists()
    assert "[XX] Frodo walked" in (tmp_path / "book.xx.md").read_text()
    assert "[UK] Frodo walked" in (tmp_path / "book.uk.md").read_text()
    with zipfile.ZipFile(tmp_path / "book.xx.epub") as z:
        assert "[XX] Frodo walked" in z.read("OEBPS/text/ch 1.xhtml").decode()


def test_unknown_language_from_env_is_rejected(tmp_path, book_epub, monkeypatch):
    monkeypatch.setenv("EPUB_TRANSLATOR_LANG", "xx")
    assert main(["translate", str(book_epub), "--engine", "fake"]) == 2


def test_server_error_fails_segment_instead_of_stopping(monkeypatch):
    import io
    import urllib.error
    import urllib.request

    from epub_translator.runtime.openai_compat import OpenAICompatibleEngine

    def boom(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", {}, io.BytesIO(b"model runner crashed"))

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr("time.sleep", lambda s: None)
    engine = OpenAICompatibleEngine("http://localhost:1/v1", "m", UKRAINIAN, retries=1)
    with pytest.raises(TranslationFailedError, match="HTTP 500.*model runner crashed"):
        engine.translate(TranslationRequest("Hello", BlockKind.PARAGRAPH, TranslationContext()))


def test_repeat_limit_is_retried_with_repetition_penalty(monkeypatch):
    import io
    import json
    import urllib.error
    import urllib.request

    from epub_translator.runtime.openai_compat import OpenAICompatibleEngine

    bodies = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout):
        body = json.loads(req.data)
        bodies.append(body)
        if "frequency_penalty" not in body:
            msg = b'{"error":{"message":"prediction aborted, token repeat limit reached"}}'
            raise urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", {}, io.BytesIO(msg))
        return Resp(json.dumps({"choices": [{"message": {"content": "Уаааах!"}}]}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr("time.sleep", lambda s: None)
    engine = OpenAICompatibleEngine("http://localhost:1/v1", "m", UKRAINIAN)
    req = TranslationRequest("Waaaaahhhhhh!", BlockKind.PARAGRAPH, TranslationContext())
    assert engine.translate(req) == "Уаааах!"
    assert len(bodies) == 2 and "frequency_penalty" not in bodies[0]


def _chat_server(monkeypatch, answer):
    """Stub the chat API: `answer(body)` -> (content, finish_reason). Returns the request bodies sent."""
    import io
    import json
    import urllib.request

    bodies = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout):
        body = json.loads(req.data)
        bodies.append(body)
        content, finish = answer(body)
        return Resp(json.dumps({"choices": [{"message": {"content": content}, "finish_reason": finish}]}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr("time.sleep", lambda s: None)
    return bodies


def test_answer_length_is_limited(monkeypatch):
    from epub_translator.runtime.openai_compat import MIN_MAX_TOKENS, OpenAICompatibleEngine

    bodies = _chat_server(monkeypatch, lambda body: ("Привіт.", "stop"))
    engine = OpenAICompatibleEngine("http://localhost:1/v1", "m", UKRAINIAN)
    engine.translate(TranslationRequest("Hi.", BlockKind.PARAGRAPH, TranslationContext()))
    engine.translate(TranslationRequest("x" * 2000, BlockKind.PARAGRAPH, TranslationContext()))
    assert bodies[0]["max_tokens"] == MIN_MAX_TOKENS  # a short segment still has room
    assert bodies[1]["max_tokens"] >= 2000 // 2  # a long one: proportional, far above a real translation


def test_looping_answer_is_retried_without_context(monkeypatch):
    # The model kept repeating the previous segment's translation (it was in the context) until the request
    # timed out, and the queue took that for a dead server (Henry Adams, 01.12)
    loop = "«Якщо добро не веде його, то втома\nМоже закинути його до Моїх грудей».\n\n" * 50

    def answer(body):
        with_context = len(body["messages"]) > 2  # system + previous turns + this segment
        return (loop, "length") if with_context else ("Нудьга пояснювала зміну.", "stop")

    from epub_translator.runtime.openai_compat import OpenAICompatibleEngine

    bodies = _chat_server(monkeypatch, answer)
    engine = OpenAICompatibleEngine("http://localhost:1/v1", "m", UKRAINIAN)
    prev = (("“If goodness lead him not, yet weariness May toss him to My breast.”", loop.split("\n\n")[0]),)
    req = TranslationRequest(
        "Ennui accounted for change.", BlockKind.PARAGRAPH, TranslationContext(previous=prev)
    )
    assert engine.translate(req) == "Нудьга пояснювала зміну."
    assert len(bodies) == 2
    assert "frequency_penalty" not in bodies[0] and bodies[1]["frequency_penalty"] > 0
    assert len(bodies[1]["messages"]) < len(bodies[0]["messages"])  # the previous segments are left out


def test_segment_that_loops_even_without_context_fails_alone(monkeypatch):
    from epub_translator.runtime.openai_compat import OpenAICompatibleEngine

    bodies = _chat_server(monkeypatch, lambda body: ("ла " * 500, "length"))
    engine = OpenAICompatibleEngine("http://localhost:1/v1", "m", UKRAINIAN)
    req = TranslationRequest("La la la.", BlockKind.PARAGRAPH, TranslationContext())
    with pytest.raises(TranslationFailedError, match="looped"):  # this segment only: not EngineUnavailable
        engine.translate(req)
    assert len(bodies) == 2


LANG_YAML = """
uk:
  name: українська
  intro: Ти — перекладач.
  rules_title: "Правила:"
  rules: [Лише переклад.]
  profiles:
    fiction: [Художньо.]
    technical: [Точно.]
  glossary_title: "Глосарій:"
  hints_title: "Підказки:"
  heading_hint: Це заголовок.
  translate: "Переклади:"
  answer_prefixes: [переклад]
"""


def test_languages_file_is_loaded_and_checked(tmp_path):
    from epub_translator.translation.languages import LanguagesFileError, load_languages

    path = tmp_path / "languages.yaml"
    path.write_text(LANG_YAML, encoding="utf-8")
    uk = load_languages(path)["uk"]
    assert uk.profile("technical").rules == ("Точно.",) and uk.translate == "Переклади:"

    # a second language with other profiles
    other = LANG_YAML.replace("uk:", "xx:").replace("    technical: [Точно.]\n", "")
    path.write_text(LANG_YAML + other, encoding="utf-8")
    with pytest.raises(LanguagesFileError, match="different profiles"):
        load_languages(path)

    path.write_text(LANG_YAML.replace('  translate: "Переклади:"\n', ""), encoding="utf-8")
    with pytest.raises(LanguagesFileError, match="translate"):
        load_languages(path)

    path.write_text(LANG_YAML.replace("fiction:", "poetry:"), encoding="utf-8")
    with pytest.raises(LanguagesFileError, match="default profile"):
        load_languages(path)


def test_glossary_hint_explains_without_fixing_the_words(tmp_path):
    from epub_translator.translation.glossary_file import load_glossary

    path = tmp_path / "g.yaml"
    path.write_text(
        "Sharon: Шарон\nlike the clappers:\n  note: ідіома, означає «дуже швидко»\n", encoding="utf-8"
    )
    g = load_glossary(path)
    src = "Sharon drove like the clappers."
    terms = tuple(g.terms_in(src))
    msg = build_messages(TranslationRequest(src, BlockKind.PARAGRAPH, TranslationContext(terms)))[0]["content"]
    assert "- Sharon → Шарон" in msg
    assert UKRAINIAN.hints_title in msg and "- like the clappers: ідіома, означає «дуже швидко»" in msg
    assert msg.index(UKRAINIAN.glossary_title) < msg.index(UKRAINIAN.hints_title)
    # the hint fixes no words: any wording passes the check
    assert [t.source for t in g.violations(src, "Шарон гнала на всіх парах.")] == []

    # changing a hint changes the glossary version (its note is its content)
    path.write_text("Sharon: Шарон\nlike the clappers:\n  note: дуже швидко\n", encoding="utf-8")
    assert load_glossary(path).version != g.version

    path.write_text("like the clappers: {}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_glossary(path)


def test_api_key_is_sent_and_a_wrong_key_stops_the_run(monkeypatch):
    import io
    import urllib.error
    import urllib.request

    from epub_translator.runtime.openai_compat import OpenAICompatibleEngine
    from epub_translator.translation.ports import EngineUnavailableError

    seen = []

    def denied(req, timeout):
        seen.append(req.get_header("Authorization"))
        assert req.get_header("User-agent") == "epub-translator/0.1"  # not Python-urllib: Cloudflare blocks it
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"invalid key"))

    monkeypatch.setattr(urllib.request, "urlopen", denied)
    engine = OpenAICompatibleEngine("https://api.example/v1", "m", UKRAINIAN, api_key="secret")
    with pytest.raises(EngineUnavailableError, match="EPUB_TRANSLATOR_API_KEY"):
        engine.translate(TranslationRequest("Hello", BlockKind.PARAGRAPH, TranslationContext()))
    assert seen == ["Bearer secret"]  # sent once: a wrong key is not retried


def test_rate_limit_waits_as_asked_and_retries(monkeypatch):
    import io
    import json
    import urllib.error
    import urllib.request

    from epub_translator.runtime.openai_compat import OpenAICompatibleEngine

    calls, sleeps = [], []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def limited(req, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "7"}, io.BytesIO(b""))
        return Resp(json.dumps({"choices": [{"message": {"content": "Привіт"}}]}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", limited)
    monkeypatch.setattr("time.sleep", sleeps.append)
    engine = OpenAICompatibleEngine("https://api.example/v1", "m", UKRAINIAN)
    assert engine.translate(TranslationRequest("Hello", BlockKind.PARAGRAPH, TranslationContext())) == "Привіт"
    assert sleeps == [7.0]


def test_rpm_spaces_requests_apart(monkeypatch):
    import io
    import json
    import urllib.request

    from epub_translator.runtime import openai_compat
    from epub_translator.runtime.openai_compat import OpenAICompatibleEngine

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    clock, sleeps = [100.0], []

    def sleep(s):
        sleeps.append(s)
        clock[0] += s

    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda req, timeout: Resp(json.dumps({"choices": [{"message": {"content": "Привіт"}}]}).encode()),
    )
    monkeypatch.setattr(openai_compat.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(openai_compat.time, "sleep", sleep)
    engine = OpenAICompatibleEngine("https://api.example/v1", "m", UKRAINIAN, rpm=20)
    req = TranslationRequest("Hello", BlockKind.PARAGRAPH, TranslationContext())
    engine.translate(req)
    clock[0] += 1.0  # the next paragraph is ready a second later
    engine.translate(req)
    assert sleeps == [2.0]  # 20 rpm = one request every 3 s


def test_env_file_fills_missing_variables_only(tmp_path, monkeypatch):
    from epub_translator.cli import load_env_file

    env = tmp_path / ".env"
    env.write_text(
        '# comment\nEPUB_TRANSLATOR_X1="from-file"\nexport EPUB_TRANSLATOR_X2=file\nEPUB_TRANSLATOR_X3=file\n\n'
    )
    monkeypatch.delenv("EPUB_TRANSLATOR_X1", raising=False)
    monkeypatch.setenv("EPUB_TRANSLATOR_X2", "shell")
    monkeypatch.setenv("EPUB_TRANSLATOR_X3", "")  # empty in the shell: .env fills it
    load_env_file(env)
    import os

    assert os.environ["EPUB_TRANSLATOR_X1"] == "from-file"
    assert os.environ["EPUB_TRANSLATOR_X2"] == "shell"
    assert os.environ["EPUB_TRANSLATOR_X3"] == "file"
    monkeypatch.delenv("EPUB_TRANSLATOR_X1")


def test_ukrainian_books_are_translated_into_english(tmp_path, book_epub):
    import zipfile

    from epub_translator.runtime.openai_compat import FakeEngine, OpenAICompatibleEngine

    en = LANGUAGES["en"]
    assert en.source == "uk" and en.pair == "uk→en"  # English has one source: Ukrainian
    msgs = build_messages(TranslationRequest("Реве та стогне Дніпр широкий", BlockKind.PARAGRAPH), en)
    assert msgs[0]["content"].startswith("You are a professional literary translator of books from Ukrainian into English.")
    assert "Translate:" in msgs[0]["content"]
    assert clean_output("Here is the translation: The wide Dnipro roars", lang=en) == "The wide Dnipro roars"
    assert OpenAICompatibleEngine("http://x", "m", en).name.endswith("@uk-en")
    assert FakeEngine(en).name == "fake@uk-en"

    assert main(["translate", str(book_epub), "--engine", "fake", "-l", "en", "-s", "uk"]) == 0
    assert "[EN] Frodo walked" in (tmp_path / "book.en.md").read_text()
    assert (tmp_path / "tmp" / "book.cache" / "en" / "translations.jsonl").exists()
    with zipfile.ZipFile(tmp_path / "book.en.epub") as z:
        assert "[EN] Frodo walked" in z.read("OEBPS/text/ch 1.xhtml").decode()


def test_english_into_ukrainian_is_unchanged_by_sources():
    from epub_translator.runtime.openai_compat import OpenAICompatibleEngine

    # the same prompt and engine name as before sources existed: caches of translated books stay valid
    assert UKRAINIAN.intro == "Ти — професійний перекладач книжок з англійської на українську."
    assert UKRAINIAN.pair == "en→uk" and UKRAINIAN.with_source("en") is UKRAINIAN
    assert OpenAICompatibleEngine("http://x", "m", UKRAINIAN).name.endswith("@uk")


def test_a_language_pair_that_is_not_set_up_is_refused(book_epub, capsys):
    from epub_translator.translation.languages import LanguagesFileError

    with pytest.raises(LanguagesFileError, match="from 'fr' into 'uk'"):
        UKRAINIAN.with_source("fr")
    assert main(["translate", str(book_epub), "--engine", "fake", "-l", "uk", "-s", "fr"]) == 2
    assert "not set up" in capsys.readouterr().err


def test_sources_in_the_languages_file_are_checked(tmp_path):
    from epub_translator.translation.languages import LanguagesFileError, load_languages

    path = tmp_path / "languages.yaml"
    with_sources = LANG_YAML.replace("intro: Ти — перекладач.", "intro: Ти — перекладач з {source}.\n  sources: {en: англійської, de: німецької}")
    path.write_text(with_sources, encoding="utf-8")
    uk = load_languages(path)["uk"]
    assert uk.intro == "Ти — перекладач з англійської." and uk.with_source("de").intro == "Ти — перекладач з німецької."

    path.write_text(LANG_YAML.replace("intro: Ти — перекладач.", "intro: Ти — перекладач з {source}."), encoding="utf-8")
    with pytest.raises(LanguagesFileError, match="no sources"):
        load_languages(path)
    path.write_text(LANG_YAML.replace("intro: Ти — перекладач.", "intro: Ти — перекладач.\n  sources: {en: англійської}"), encoding="utf-8")
    with pytest.raises(LanguagesFileError, match=r"\{source\}"):
        load_languages(path)


def test_glossary_terms_are_found_in_ukrainian_text_in_any_case():
    g = Glossary([GlossaryTerm("Катерина", "Kateryna"), GlossaryTerm("Запорозька Січ", "Zaporozhian Sich"),
                  GlossaryTerm("кобзар", "kobzar")], "uk")
    found = lambda text: sorted(t.source for t in g.terms_in(text))  # noqa: E731
    assert found("Ой не цурайтесь Катерини, побачили Катерину") == ["Катерина"]
    assert found("Пішов на Запорозьку Січ, а кобзаря не стало") == ["Запорозька Січ", "кобзар"]
    assert found("Кобзарем його звали") == ["кобзар"]
    assert found("Катеринослав далеко") == []  # another word, not a form of the term
    # English books keep the old matching: plural only
    assert [t.source for t in Glossary([GlossaryTerm("hobbit", "гобіт")]).terms_in("two hobbits")] == ["hobbit"]


def test_line_breaks_keep_the_old_cache_key_and_redo_poems_translated_without_them(tmp_path):
    from epub_translator.runtime.openai_compat import FakeEngine
    from epub_translator.translation.domain import Segment, SegmentTranslation, Status
    from epub_translator.translation.languages import TranslationProfile

    poem = Segment("0.0", 0, 1, BlockKind.PARAGRAPH, 0, "He prayeth well\nwho loveth well")
    flat = Segment("0.0", 0, 1, BlockKind.PARAGRAPH, 0, "He prayeth well who loveth well")
    assert poem.key == flat.key  # translations made before line breaks were kept are still found

    store = JsonlTranslationStore(tmp_path / "t.jsonl")
    engine = FakeEngine()
    store.save(SegmentTranslation(poem.key, Status.TRANSLATED, "Добре молиться той, хто любить", engine.name, Glossary([]).version))
    translator = BookTranslator(engine, store, Glossary([]), TranslationProfile("fiction", ()))
    [(_, t)] = list(translator.run([poem]))
    assert "\n" in t.text and t.lines  # translated again, with its lines
    [(_, again)] = list(translator.run([poem]))
    assert again == t and translator.report.reused == 1  # and kept from then on
