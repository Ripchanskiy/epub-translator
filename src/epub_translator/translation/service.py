"""TranslateBook use case (streaming)."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from epub_translator.translation.domain import (
    MANUAL_ENGINE,
    Glossary,
    Segment,
    SegmentTranslation,
    Status,
    TranslationContext,
    TranslationRequest,
)
from epub_translator.translation.languages import TranslationProfile
from epub_translator.translation.ports import TranslationEngine, TranslationFailedError, TranslationStore


@dataclass
class Report:
    total: int = 0
    translated: int = 0
    reused: int = 0
    verbatim: int = 0
    failed: int = 0
    violations: list[tuple[int, tuple[str, ...]]] = field(default_factory=list)  # (page, terms)


def lost_lines(seg: Segment, t: SegmentTranslation) -> bool:
    """A poem (a block with <br/>) translated when the reader still turned its line breaks into spaces:
    it is translated once more, with them. A hand edit is never redone."""
    return "\n" in seg.source and "\n" not in t.text and not t.lines and t.engine != MANUAL_ENGINE


class BookTranslator:
    def __init__(
        self,
        engine: TranslationEngine,
        store: TranslationStore,
        glossary: Glossary,
        profile: TranslationProfile,
        context_window: int = 2,
        retranslate_from: int | None = None,
    ):
        """`retranslate_from`: translate the whole book again, keeping hand edits; records the store
        wrote at this position or later already belong to the new translation (resuming)."""
        self.engine = engine
        self.store = store
        self.glossary = glossary
        self.profile = profile
        self.context_window = context_window
        self.retranslate_from = retranslate_from
        self.report = Report()

    def run(self, segments: Iterable[Segment]) -> Iterator[tuple[Segment, SegmentTranslation]]:
        """Translate segments in order, yielding each result as soon as it is ready.

        Every result is persisted before it is yielded, so the job can be resumed at any point.
        Raises EngineUnavailableError (progress is kept).
        """
        done = self.store.load()
        report = self.report = Report()
        previous: list[tuple[str, str]] = []
        chapter = None

        for seg in segments:
            report.total += 1
            if seg.chapter != chapter:  # context does not leak across chapters
                chapter, previous = seg.chapter, []

            result = done.get(seg.key)
            if result is not None and self._reusable(seg, result):
                report.reused += 1
            else:
                result = self._translate(seg, tuple(previous))
                self.store.save(result)
                done[seg.key] = result
                if seg.verbatim:
                    report.verbatim += 1
                elif result.ok:
                    report.translated += 1
            if not result.ok:
                report.failed += 1
            if result.violations:
                report.violations.append((seg.page, result.violations))
            if result.ok and result.text and not seg.verbatim:
                previous = (previous + [(seg.source, result.text)])[-self.context_window :]
            yield seg, result

    def _reusable(self, seg: Segment, t: SegmentTranslation) -> bool:
        if not t.ok:
            return False  # retry failures
        if seg.verbatim or t.engine == MANUAL_ENGINE:
            return True  # hand edits survive a model or glossary change
        if lost_lines(seg, t):
            return False
        if self.retranslate_from is not None and self.store.position(t.key) < self.retranslate_from:
            return False  # translated before the re-translation started
        if t.engine != self.engine.name:
            return False  # other model or prompt version -> re-translate
        # glossary changed and this segment uses terms -> stale, re-translate
        return t.glossary_version == self.glossary.version or not self.glossary.terms_in(seg.source)

    def _translate(self, seg: Segment, previous: tuple[tuple[str, str], ...]) -> SegmentTranslation:
        gv = self.glossary.version
        if seg.verbatim:
            return SegmentTranslation(seg.key, Status.TRANSLATED, seg.source, "verbatim", gv)

        context = TranslationContext(
            terms=tuple(self.glossary.terms_in(seg.source)),
            previous=previous,
            rules=self.profile.rules,
        )
        try:
            text = self.engine.translate(TranslationRequest(seg.source, seg.kind, context))
        except TranslationFailedError as e:
            return SegmentTranslation(seg.key, Status.FAILED, "", self.engine.name, gv, error=str(e))

        violations = tuple(t.source for t in self.glossary.violations(seg.source, text))
        return SegmentTranslation(seg.key, Status.TRANSLATED, text, self.engine.name, gv, violations,
                                  lines="\n" in seg.source)
