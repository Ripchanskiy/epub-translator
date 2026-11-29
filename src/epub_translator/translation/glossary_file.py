"""Load the hand-written glossary.yaml.

Format (the forms can be mixed):

    Frodo: Фродо                     # fixed translation
    Shire:
      target: Шир
      note: a region name, do not translate as "county"
    like the clappers:               # hint only: the model picks the words
      note: idiom, means "very fast"
"""

from __future__ import annotations

from pathlib import Path

import yaml

from epub_translator.translation.domain import Glossary, GlossaryTerm


class GlossaryFileError(ValueError):
    pass


def load_glossary(path: Path, language: str = "en") -> Glossary:
    """`language`: the book's (its terms are in it), "en" unless the book is in another language."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise GlossaryFileError(f"{path}: expected a mapping 'term in the book: translation'")
    terms = []
    for source, value in data.items():
        if isinstance(value, str):
            terms.append(GlossaryTerm(str(source), value))
        elif isinstance(value, dict) and (isinstance(value.get("target"), str) or isinstance(value.get("note"), str)):
            target, note = value.get("target"), value.get("note")
            terms.append(GlossaryTerm(str(source), target or None, note or None))
        else:
            raise GlossaryFileError(f"{path}: invalid entry for '{source}'")
    return Glossary(terms, language)
