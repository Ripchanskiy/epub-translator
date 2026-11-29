"""Target languages and translation profiles, loaded from languages.yaml next to this file.

The YAML holds everything language-specific the translator tells the model; see its header
for how to add a language or a profile. Each target language lists the source languages it can be
translated from (`sources`); a book is in English unless said otherwise (`--source`).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

LANGUAGES_FILE = Path(__file__).with_name("languages.yaml")
DEFAULT_PROFILE = "fiction"
DEFAULT_SOURCE = "en"  # the language of the book when nothing else is said

_TEXTS = ("name", "intro", "rules_title", "glossary_title", "hints_title", "heading_hint", "translate")
_LISTS = ("rules", "answer_prefixes")


class LanguagesFileError(ValueError):
    pass


@dataclass(frozen=True)
class TranslationProfile:
    name: str
    rules: tuple[str, ...]


@dataclass(frozen=True)
class Language:
    code: str  # BCP 47, goes into the EPUB (`lang`, `dc:language`) and output file names
    name: str  # in the language itself, for messages
    intro: str  # who the model is
    rules_title: str
    rules: tuple[str, ...]  # always apply
    profiles: dict[str, tuple[str, ...]]  # extra rules per profile name
    glossary_title: str
    hints_title: str  # before glossary hints (terms with a note but no fixed translation)
    heading_hint: str
    translate: str  # "Translate:" before the text
    answer_prefixes: tuple[str, ...]  # "Translation:" the model may put before its answer
    # source languages this one can be translated from: code -> its name as `intro` needs it
    # ("англійської" in "з англійської на українську"); empty: English only, `intro` names it itself
    sources: dict[str, str] = field(default_factory=dict)
    source: str = DEFAULT_SOURCE  # the language of the book being translated
    intro_template: str = ""  # `intro` with {source}; empty: `intro` does not depend on the source

    def profile(self, name: str) -> TranslationProfile:
        return TranslationProfile(name, self.profiles[name])

    @property
    def pair(self) -> str:
        """"en→uk": for messages."""
        return f"{self.source}→{self.code}"

    def with_source(self, code: str) -> Language:
        """This target language for a book in another language (its `intro` names that language)."""
        if code == self.source:
            return self
        if code not in self.sources:
            known = ", ".join(sorted(self.sources or {DEFAULT_SOURCE: ""}))
            raise LanguagesFileError(
                f"Translation from '{code}' into '{self.code}' is not set up in languages.yaml "
                f"(sources of '{self.code}': {known})"
            )
        return replace(self, source=code, intro=self.intro_template.format(source=self.sources[code]))


def _strings(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise LanguagesFileError(f"{where}: expected a list of texts")
    return tuple(v.strip() for v in value)


def _language(code: str, d: object, where: str) -> Language:
    if not isinstance(d, dict):
        raise LanguagesFileError(f"{where}: expected a mapping")
    unknown = set(d) - set(_TEXTS) - set(_LISTS) - {"profiles", "sources"}
    if unknown:
        raise LanguagesFileError(f"{where}: unknown field(s) {', '.join(sorted(unknown))}")
    texts = {}
    for f in _TEXTS:
        if not isinstance(d.get(f), str) or not d[f].strip():
            raise LanguagesFileError(f"{where}.{f}: missing or not a text")
        texts[f] = d[f].strip()
    profiles = d.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise LanguagesFileError(f"{where}.profiles: expected at least one profile")
    sources = d.get("sources") or {}
    if not isinstance(sources, dict) or not all(isinstance(v, str) and v.strip() for v in sources.values()):
        raise LanguagesFileError(f"{where}.sources: expected a mapping 'code: name of the language'")
    sources = {str(k): v.strip() for k, v in sources.items()}
    if code in sources:
        raise LanguagesFileError(f"{where}.sources: '{code}' cannot be translated into itself")
    template = texts["intro"]
    if "{source}" in template:
        if not sources:
            raise LanguagesFileError(f"{where}.intro: uses {{source}}, but there are no sources")
        source = DEFAULT_SOURCE if DEFAULT_SOURCE in sources else next(iter(sources))
        texts["intro"] = template.format(source=sources[source])
    elif sources:
        raise LanguagesFileError(f"{where}.intro: must name the source language as {{source}}")
    else:
        source, template = DEFAULT_SOURCE, ""
    return Language(
        code=code,
        rules=_strings(d.get("rules"), f"{where}.rules"),
        answer_prefixes=_strings(d.get("answer_prefixes"), f"{where}.answer_prefixes"),
        profiles={str(p): _strings(r, f"{where}.profiles.{p}") for p, r in profiles.items()},
        sources=sources,
        source=source,
        intro_template=template,
        **texts,
    )


def load_languages(path: Path) -> dict[str, Language]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not data:
        raise LanguagesFileError(f"{path}: expected at least one language, e.g. 'uk:'")
    languages = {str(code): _language(str(code), d, f"{path.name}: {code}") for code, d in data.items()}

    # every language must offer the same profiles, so --profile means the same for all of them
    first = next(iter(languages.values()))
    for lang in languages.values():
        if set(lang.profiles) != set(first.profiles):
            raise LanguagesFileError(
                f"{path.name}: languages '{first.code}' and '{lang.code}' define different profiles: "
                f"{', '.join(sorted(first.profiles))} vs {', '.join(sorted(lang.profiles))}"
            )
    if DEFAULT_PROFILE not in first.profiles:
        raise LanguagesFileError(f"{path.name}: the default profile '{DEFAULT_PROFILE}' is missing")
    return languages


LANGUAGES = load_languages(LANGUAGES_FILE)
PROFILE_NAMES = tuple(next(iter(LANGUAGES.values())).profiles)
UKRAINIAN = LANGUAGES["uk"]
DEFAULT_LANGUAGE = UKRAINIAN.code
