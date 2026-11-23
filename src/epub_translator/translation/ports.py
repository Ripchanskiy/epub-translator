"""Ports of the Translation context. Adapters live in epub_translator.runtime / epub_translator.translation.store."""

from __future__ import annotations

from typing import Protocol

from epub_translator.translation.domain import SegmentTranslation, TranslationRequest


class EngineUnavailableError(Exception):
    """The engine cannot be reached or is misconfigured — the job must stop (and can be resumed)."""


class TranslationFailedError(Exception):
    """This particular segment could not be translated — mark it failed and continue."""


class TranslationEngine(Protocol):
    @property
    def name(self) -> str: ...

    def translate(self, request: TranslationRequest) -> str: ...


class TranslationStore(Protocol):
    def load(self) -> dict[str, SegmentTranslation]: ...

    def save(self, translation: SegmentTranslation) -> None: ...

    def position(self, key: str) -> int:
        """Order of the key's latest record (later records have bigger numbers); -1 if none."""
        ...
