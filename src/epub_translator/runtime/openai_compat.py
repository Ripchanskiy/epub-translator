"""Model Runtime (ACL): TranslationEngine over an OpenAI-compatible chat API.

Works with Ollama (http://localhost:11434/v1) or any other server with the same API.
Prompts, HTTP and output clean-up live here; the domain only sees TranslationRequest -> str.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import replace

from epub_translator.book import BlockKind
from epub_translator.translation.domain import TranslationRequest
from epub_translator.translation.languages import DEFAULT_SOURCE, UKRAINIAN, Language
from epub_translator.translation.ports import EngineUnavailableError, TranslationFailedError

PROMPT_VERSION = "v3"
# frequency_penalty for a retry after the server aborted a looping generation ("token repeat limit")
REPEAT_PENALTY = 1.0
# The answer's length limit, in tokens per character of the source (a translation takes ~0.3-0.4; the rest is
# slack), and its floor for short segments. Without a limit a model that loops (e.g. repeating the previous
# segment's translation from the context) writes until the request times out, which looks like a dead server.
MAX_TOKENS_PER_CHAR = 1.0
MIN_MAX_TOKENS = 256


def max_tokens(text: str) -> int:
    return max(MIN_MAX_TOKENS, int(len(text) * MAX_TOKENS_PER_CHAR))


def _instructions(req: TranslationRequest, lang: Language) -> str:
    parts = [lang.intro, "", lang.rules_title]
    parts += [f"- {r}" for r in lang.rules + req.context.rules]
    return "\n".join(parts)


def _wrap(text: str) -> str:
    return f"<<<\n{text}\n>>>"


def build_messages(req: TranslationRequest, lang: Language = UKRAINIAN) -> list[dict[str, str]]:
    """Previous segments become earlier chat turns (user: source, assistant: translation).

    Small models tend to re-translate context pasted into the prompt; as dialogue history
    they treat it as already done and translate only the last message.
    """
    ctx = req.context
    last = []
    fixed = [t for t in ctx.terms if not t.is_hint]
    hints = [t for t in ctx.terms if t.is_hint]
    if fixed:
        last.append(lang.glossary_title)
        last += [f"- {t.source} → {t.target}" + (f" ({t.note})" if t.note else "") for t in fixed]
        last.append("")
    if hints:
        last.append(lang.hints_title)
        last += [f"- {t.source}: {t.note}" for t in hints]
        last.append("")
    if req.kind is BlockKind.HEADING:
        last.append(lang.heading_hint)
    last += [lang.translate, _wrap(req.text)]

    turns: list[tuple[str, str]] = []
    for src, tgt in ctx.previous:
        turns += [("user", f"{lang.translate}\n" + _wrap(src)), ("assistant", tgt)]
    turns.append(("user", "\n".join(last)))

    # instructions go into the first user turn (Gemma has no real system role)
    role, content = turns[0]
    turns[0] = (role, _instructions(req, lang) + "\n\n" + content)
    return [{"role": r, "content": c} for r, c in turns]


def _prefix_pattern(lang: Language) -> re.Pattern[str]:
    words = "|".join(re.escape(w) for w in (*lang.answer_prefixes, "translation"))
    return re.compile(rf"^\s*({words})\s*:?\s*\n?", re.IGNORECASE)


_OPEN_QUOTES = "«“„‘\"'"
_TRAILING_PUNCT = ".,!?…:;"


def _leading_quotes(text: str) -> int:
    return len(text) - len(text.lstrip(_OPEN_QUOTES))


def _wraps_whole(text: str) -> bool:
    """The first « is closed by the last » (only punctuation may follow it)."""
    depth = 0
    for i, ch in enumerate(text):
        if ch == "«":
            depth += 1
        elif ch == "»":
            depth -= 1
            if depth == 0:
                return not text[i + 1 :].strip(_TRAILING_PUNCT)
        if depth <= 0:
            return False
    return False


def _strip_wrapping_quotes(text: str, source: str) -> str:
    """Remove «» the model put around its answer that the source does not have.

    Small models wrap the answer in quotes; with previous answers sent back as chat history the
    wrapping snowballs (««««…»»»»), so strip as many layers as exceed the source's opening quotes.
    """
    # "« «««" / "» » »»": glue spaced runs of quotes so the layers below can be counted and stripped
    text = re.sub(r"«(?:\s*«)+\s*", lambda m: re.sub(r"\s", "", m.group()), text)
    text = re.sub(r"\s*»(?:\s*»)+", lambda m: re.sub(r"\s", "", m.group()), text)
    keep = _leading_quotes(source.strip())
    while _leading_quotes(text) > keep and text.startswith("«"):
        if _wraps_whole(text):
            end = text.rstrip(_TRAILING_PUNCT)
            text = (text[1 : len(end) - 1] + text[len(end) :]).strip()
        elif text.count("«") > text.count("»"):
            text = text[1:].lstrip()  # opening quote without a closing one
        elif text.count("»") > text.count("«") and text.rstrip(_TRAILING_PUNCT).endswith("»"):
            end = text.rstrip(_TRAILING_PUNCT)
            text = (end[:-1] + text[len(end) :]).strip()  # stray closing quote at the end
        else:
            break
    # leftovers inside the text ("сказала вона. «««««««Нам"): 3+ quotes in a row never occur in real text
    return re.sub(r"«{3,}", "«", re.sub(r"»{3,}", "»", text))


def clean_output(
    text: str, previous: tuple[str, ...] = (), lang: Language = UKRAINIAN, source: str = ""
) -> str:
    text = text.strip()
    text = re.sub(r"^```\w*\n?|\n?```$", "", text).strip()
    text = text.replace("<<<", "").replace(">>>", "").strip()
    text = _prefix_pattern(lang).sub("", text).strip()
    # the model sometimes wraps the whole answer in quotes
    text = _strip_wrapping_quotes(text, source)
    for left, right in (('"', '"'), ("“", "”")):
        if text.startswith(left) and text.endswith(right) and text.count(left) == 1:
            text = text[1:-1].strip()
    # drop echoed translations of previous segments at the start of the answer
    changed = True
    while changed:
        changed = False
        for prev in previous:
            if prev and text.startswith(prev) and len(text) > len(prev):
                text = text[len(prev):].strip()
                changed = True
    return _strip_wrapping_quotes(text, source)


USER_AGENT = "epub-translator/0.1"
_http_log = logging.getLogger("epub_translator.http")  # each call to the model server, for a live view
_http_log.addHandler(logging.NullHandler())  # silent unless an application listens

RATE_LIMIT_WAIT = 20.0  # seconds to wait after HTTP 429 without a Retry-After header (times the attempt)
RATE_LIMIT_MAX_WAIT = 300.0


def _retry_after(headers) -> float:
    """Seconds from a Retry-After header (0 when missing or a date)."""
    try:
        return min(max(float(headers.get("Retry-After", "")), 0.0), RATE_LIMIT_MAX_WAIT)
    except (TypeError, ValueError, AttributeError):
        return 0.0


class OpenAICompatibleEngine:
    def __init__(
        self,
        base_url: str,
        model: str,
        language: Language = UKRAINIAN,
        temperature: float = 0.2,
        timeout: float = 120,  # a paragraph takes seconds; a hung server must not hold the run for long
        retries: int = 2,
        api_key: str | None = None,
        rpm: float = 0,
    ):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.language = language
        self.temperature = temperature
        self.timeout = timeout
        self.retries = retries
        self.api_key = api_key
        # a hosted API's requests-per-minute limit: keep requests (retries too) this many seconds apart
        self.min_interval = 60.0 / rpm if rpm > 0 else 0.0
        self._last_sent: float | None = None

    @property
    def name(self) -> str:
        # the languages are part of the name: a cached translation into another language is never reused
        return f"{self.model}@prompt-{PROMPT_VERSION}@{_languages(self.language)}"

    def translate(self, request: TranslationRequest) -> str:
        body = {
            "model": self.model,
            "messages": build_messages(request, self.language),
            "temperature": self.temperature,
            "max_tokens": max_tokens(request.text),
            "stream": False,
        }
        content, finish = self._answer(body)
        if finish == "length":
            # Hit the length limit: the model looped. The context is the usual trigger (it keeps repeating the
            # previous segment's translation), so ask again without the previous segments and with a
            # repetition penalty. Still too long: this segment fails, the book goes on (retried on the next run).
            alone = TranslationRequest(
                request.text, request.kind, replace(request.context, previous=())
            )
            content, finish = self._answer(
                {**body, "messages": build_messages(alone, self.language), "frequency_penalty": REPEAT_PENALTY}
            )
            if finish == "length":
                raise TranslationFailedError(
                    f"The model looped: no end within {body['max_tokens']} tokens, even without context"
                )
        text = clean_output(
            content, tuple(t for _, t in request.context.previous), self.language, request.text
        )
        if not text:
            raise TranslationFailedError("Model returned an empty translation")
        return text

    def _answer(self, body: dict) -> tuple[str, str]:
        """The answer's text and why it ended ("stop"; "length": cut off by `max_tokens`)."""
        data = self._post(body)
        try:
            choice = data["choices"][0]
            return choice["message"]["content"] or "", choice.get("finish_reason") or ""
        except (KeyError, IndexError, TypeError, AttributeError) as e:
            raise TranslationFailedError(f"Unexpected response: {str(data)[:200]}") from e

    def _throttle(self) -> None:
        if self.min_interval and self._last_sent is not None:
            gap = self.min_interval - (time.monotonic() - self._last_sent)
            if gap > 0:
                time.sleep(gap)
        self._last_sent = time.monotonic()

    def _log_call(self, body: dict, attempt: int, started: float, status: int | None, answer) -> None:
        """One HTTP call, for whoever listens to the "epub_translator.http" logger: what was sent and what
        came back (never the key). Nothing is logged unless the application turns that logger on."""
        if not _http_log.isEnabledFor(logging.INFO):
            return
        usage = answer.get("usage") if isinstance(answer, dict) else None
        _http_log.log(
            logging.INFO if status == 200 else logging.WARNING,
            "%s · %s · %.1f s%s%s",
            self.model,
            f"HTTP {status}" if status else "no connection",
            time.monotonic() - started,
            f" · {usage.get('total_tokens')} tokens" if usage and usage.get("total_tokens") else "",
            f" · attempt {attempt + 1}" if attempt else "",
            extra={"payload": {"url": self.url, "request": body, "response": answer}},
        )

    def _post(self, body: dict) -> dict:
        # Cloudflare in front of hosted APIs rejects urllib's default "Python-urllib" agent (HTTP 403, code 1010)
        headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = json.dumps(body).encode()
        last_error: Exception | None = None
        server_error = ""  # the server answered, but with 5xx
        wait = 0.0  # set by a rate limit (HTTP 429)
        for attempt in range(self.retries + 1):
            if attempt:
                time.sleep(wait or 2 * attempt)
                wait = 0.0
            self._throttle()
            req = urllib.request.Request(self.url, payload, headers, method="POST")
            started = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read())
                    self._log_call(body, attempt, started, getattr(resp, "status", 200), data)
                    return data
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:300]
                self._log_call(body, attempt, started, e.code, detail)
                if e.code >= 500:
                    last_error = e
                    server_error = f"HTTP {e.code} from {self.url}: {detail or e.reason}"
                    if "repeat" in detail and "frequency_penalty" not in body:
                        # the model got stuck in a loop (e.g. on "Waaaaahhhhhh!"); the same request
                        # loops again, a repetition penalty breaks it
                        body = {**body, "frequency_penalty": REPEAT_PENALTY}
                        payload = json.dumps(body).encode()
                    continue
                if e.code == 429:
                    # a hosted API's rate limit: wait as long as it asks (or a while) and try again
                    last_error = e
                    server_error = f"HTTP 429 (rate limit) from {self.url}: {detail or e.reason}"
                    wait = _retry_after(e.headers) or RATE_LIMIT_WAIT * (attempt + 1)
                    continue
                if e.code in (401, 403):
                    # a wrong key fails every request: stop instead of marking the whole book untranslated
                    hint = (
                        "The server's firewall (Cloudflare) blocked this client, not the key."
                        if "1010" in detail
                        else "Check the key in EPUB_TRANSLATOR_API_KEY."
                    )
                    raise EngineUnavailableError(
                        f"HTTP {e.code} from {self.url}: {detail.strip() or e.reason}. {hint}"
                    ) from e
                if e.code == 404:
                    raise EngineUnavailableError(
                        f"Model '{self.model}' not found at {self.url}: {detail}"
                    ) from e
                raise TranslationFailedError(f"HTTP {e.code}: {detail}") from e
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                self._log_call(body, attempt, started, None, str(e))
                last_error = e
                server_error = ""
        if server_error:
            # the server is reachable but fails on this request: skip the segment (retried on the next run)
            raise TranslationFailedError(server_error)
        raise EngineUnavailableError(f"Cannot connect to {self.url}: {last_error}")


def _languages(lang: Language) -> str:
    """"uk" for English books (as before sources existed: their caches stay valid), else "uk-en"."""
    return lang.code if lang.source == DEFAULT_SOURCE else f"{lang.source}-{lang.code}"


class FakeEngine:
    """Offline engine for quick checks of ingestion/publishing (`--engine fake`)."""

    def __init__(self, language: Language = UKRAINIAN):
        self.language = language
        self.name = f"fake@{_languages(language)}"

    def translate(self, request: TranslationRequest) -> str:
        return f"[{self.language.code.upper()}] {request.text}"
