"""
Labels news articles and press releases on sociodemographic topics with Claude.

One request covers a batch of up to BATCH_SIZE items (title, teaser and lead
text). The module paces the requests, tells an exhausted credit from a rate
limit, splits a batch in halves when the response is refused or invalid,
and cleans the validated labels. The returned labels are aligned with the
input items; an item without usable labels gets None.

``ClaudeAnnotator.prefetch`` requests the labels of a run through the Message
Batches API, which costs half of the list prices and answers within minutes to
hours. Requests without an answer after CLAUDE_BATCH_WAIT_MINUTES are
canceled, which is free of charge, and sent as normal requests.

A ``ClaudeAnnotator`` may be called from several threads at once (see
CLAUDE_CONCURRENCY); the call budget, the pacing and the usage counters are
shared between them.
"""
import hashlib
import importlib.metadata
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional, get_args

import anthropic
import httpx2
from pydantic import ValidationError

from schema import (
    ANNOTATION_MODELS,
    AnnotationBatch,
    EventType,
    Institution,
    ItemAnnotation,
    PopulationGroup,
    SocialIndicator,
    SocialTopic,
    StateCode,
    describe_models,
)
from settings import Settings

logger = logging.getLogger(__name__)

BATCH_SIZE = 10
# The labels are a classification of short texts. The thinking of Claude Sonnet 5.6 cannot be turned off; the
# effort controls it, and thinking tokens are billed as output.
EFFORT = "low"
# About twice the output of a batch of ten items with many labels; thinking counts towards this limit
MAX_OUTPUT_TOKENS = 16_000
# A batch of ten items takes about a minute; the timeout bounds the time a run needs after its deadline
REQUEST_TIMEOUT_S = 150.0
# The SDK repeats requests after connection errors, 408, 409, 429 and 5xx responses
SDK_MAX_RETRIES = 2
# Minimum time between the starts of two requests, also with several requests at once
MIN_CALL_INTERVAL_S = 1.0
RATE_LIMIT_RETRIES = 3
BATCH_POLL_INTERVAL_S = 20.0
# Time that a canceled message batch gets to finish the requests that are already being processed
BATCH_CANCEL_WAIT_S = 600.0
BATCH_RESULT_ATTEMPTS = 3
DEFAULT_RATE_LIMIT_WAIT_S = 60.0
MAX_RATE_LIMIT_WAIT_S = 120.0
MAX_TITLE_CHARS = 300
MAX_TEASER_CHARS = 600
MAX_LEAD_CHARS = 1500
MAX_ISSUE_CHARS = 60
MAX_GROUPS = 5
MAX_COUNTRIES = 10
UPCOMING_EVENT_MAX_DAYS = 730
# Codes that the model may use instead of ISO 3166-1 alpha-2
COUNTRY_ALIASES = {"UK": "GB", "EL": "GR"}

SYSTEM_INSTRUCTION = """\
You label German news articles and press releases about the population of Germany and its living conditions for a research dataset.

Rules:
1. Label only what the given text states or clearly implies. Do not add knowledge about events, figures or groups that the text does not mention.
2. Population groups are groups of people, never single persons. List a group only if the item is mainly about it, at most five groups.
3. Do not list persons. Names of politicians, experts, victims, suspects or other persons are not labelled.
4. Tone describes how the text presents a group or the subject (positive, neutral, negative or mixed), not whether you consider the event good or bad.
5. Indicators and their direction: use the development the text reports for the current period (e.g. 'Rising' for 'Die Zahl der Asylanträge stieg um 20 Prozent'). Use 'Not stated' if the text names the indicator without a development.
6. Crime counts as sociodemographic when the item is about crime as a social phenomenon (statistics, trends, policies). Reports on a single crime, accident or court case about individuals are not sociodemographic.
7. For press releases, the issuing actor is the author.
8. Fill communication_type only for press releases; for news articles use 'Not applicable'.
9. Return exactly one entry per item, with the item number of the request.
"""

ITEM_TEMPLATE = """\
Item {number}
Kind: {kind}
Source: {source}
Published: {published}
Title: {title}
Teaser: {teaser}
Lead text: {lead}
"""

PROMPT_TEMPLATE = """\
Label the following {count} items. Most are German texts, some English; answer in English except for issue_detail, which may stay in the original language.

{items}
Fill the response schema with one entry per item."""


class AnnotationError(Exception):
    """Base class for annotation failures of a batch."""


class TransientAnnotationError(AnnotationError):
    """A server error or timeout persisted after the SDK retries."""


class RunStopError(Exception):
    """Base class for conditions that end the annotation for the whole run."""


class QuotaExhaustedError(RunStopError):
    """The credit or the spend limit of the organization is used up, or a rate limit did not recover after several waits."""


class CallBudgetExceededError(RunStopError):
    """The run reached MAX_CLAUDE_CALLS_PER_RUN."""


class FatalRequestError(RunStopError):
    """The API rejected a request with a client error other than 429 (key, model or schema problem)."""


class _UnusableResponse(Exception):
    """Internal signal that a response cannot be used; triggers the split retry."""


@dataclass(frozen=True)
class AnnotationInput:
    """One item to label.

    Attributes:
        kind (str): "news article" or "press release".
        source (str): Outlet or issuing actor with its type.
        published (Optional[str]): Publication date (YYYY-MM-DD).
        title (str): Title.
        teaser (str): Teaser or summary; may be empty.
        lead_text (str): First paragraphs of the text; may be empty.
    """
    kind: str
    source: str
    published: Optional[str]
    title: str
    teaser: str = ""
    lead_text: str = ""


@dataclass
class UsageTotals:
    """Number of calls and tokens used in a run.

    Attributes:
        calls (int): Requests sent; repetitions by the SDK are not counted.
        input_tokens (int): Input tokens at the full price, without the cached prefix.
        cache_write_tokens (int): Input tokens written to the prompt cache.
        cache_read_tokens (int): Input tokens read from the prompt cache.
        output_tokens (int): Output tokens, including the thinking tokens.
        thinking_tokens (int): The part of the output tokens that the model used for thinking.
    """
    calls: int = 0
    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0

    def add(self, usage: Any) -> None:
        """Adds the token counts of one response.

        Args:
            usage: The ``usage`` of a response; may be None.
        """
        if usage is None:
            return
        self.input_tokens += getattr(usage, "input_tokens", None) or 0
        self.cache_write_tokens += getattr(usage, "cache_creation_input_tokens", None) or 0
        self.cache_read_tokens += getattr(usage, "cache_read_input_tokens", None) or 0
        self.output_tokens += getattr(usage, "output_tokens", None) or 0
        details = getattr(usage, "output_tokens_details", None)
        self.thinking_tokens += getattr(details, "thinking_tokens", None) or 0


def create_client(api_key: Optional[str] = None, timeout_s: float = REQUEST_TIMEOUT_S,
                  max_retries: int = SDK_MAX_RETRIES) -> anthropic.Anthropic:
    """Creates the client of the Claude API with timeout and retry options.

    Args:
        api_key: API key; defaults to the ANTHROPIC_API_KEY environment variable.
        timeout_s: Timeout per request attempt in seconds.
        max_retries: Repetitions of a failed request by the SDK.

    Returns:
        anthropic.Anthropic: The configured client.

    Raises:
        ValueError: If no API key is available.
    """
    key = api_key or os.getenv("ANTHROPIC_API_KEY")
    if not key:
        raise ValueError("ANTHROPIC_API_KEY is not set")
    return anthropic.Anthropic(api_key=key, timeout=timeout_s, max_retries=max_retries)


def extraction_hash(settings: Settings) -> str:
    """Returns a hash of everything that influences the labels.

    Args:
        settings: The run settings.

    Returns:
        str: 16 hexadecimal digits.
    """
    parts = {
        "system_instruction": SYSTEM_INSTRUCTION,
        "item_template": ITEM_TEMPLATE,
        "prompt_template": PROMPT_TEMPLATE,
        "schema": describe_models(ANNOTATION_MODELS, include_descriptions=True),
        "model": settings.claude_model,
        "effort": EFFORT,
        "batch_size": BATCH_SIZE,
        "max_chars": [MAX_TITLE_CHARS, MAX_TEASER_CHARS, MAX_LEAD_CHARS],
        "anthropic": importlib.metadata.version("anthropic"),
    }
    payload = json.dumps(parts, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _shorten(text: Optional[str], limit: int) -> str:
    """Collapses whitespace and cuts a text to a maximum length."""
    collapsed = " ".join((text or "").split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 3].rstrip() + "..."


def build_prompt(items: Sequence[AnnotationInput]) -> str:
    """Builds the prompt for a batch of items.

    Args:
        items: The items, numbered from 1 in this order.

    Returns:
        str: The prompt.
    """
    blocks = [
        ITEM_TEMPLATE.format(
            number=number, kind=item.kind, source=item.source, published=item.published or "(unknown)",
            title=_shorten(item.title, MAX_TITLE_CHARS), teaser=_shorten(item.teaser, MAX_TEASER_CHARS) or "(none)",
            lead=_shorten(item.lead_text, MAX_LEAD_CHARS) or "(none)",
        )
        for number, item in enumerate(items, start=1)
    ]
    return PROMPT_TEMPLATE.format(count=len(items), items="\n".join(blocks))


def rate_limit_wait_s(error: anthropic.RateLimitError) -> Optional[float]:
    """Returns how long to wait after a 429 response.

    Args:
        error: The API error.

    Returns:
        Optional[float]: Seconds to wait, at most MAX_RATE_LIMIT_WAIT_S; None if the
        monthly spend limit is reached, so that waiting does not help.
    """
    if error.error_code == "enforced_spend_limit_reached":
        return None
    try:
        wait = float(error.response.headers.get("retry-after", ""))
    except ValueError:
        wait = DEFAULT_RATE_LIMIT_WAIT_S
    return min(max(wait, 1.0), MAX_RATE_LIMIT_WAIT_S)


def parse_response(response: Any) -> AnnotationBatch:
    """Validates a response and returns the labels.

    Args:
        response: The ``Message`` returned by the API.

    Returns:
        AnnotationBatch: The validated model output.

    Raises:
        _UnusableResponse: If the model refused, generation did not finish
            normally, the text is empty, or the JSON does not match the schema.
    """
    if response.stop_reason != "end_turn":
        raise _UnusableResponse(f"stop reason {response.stop_reason}")
    # Thinking blocks precede the text block with the JSON
    texts = [block.text for block in response.content if block.type == "text"]
    if not texts or not texts[-1]:
        raise _UnusableResponse("empty response text")
    try:
        return AnnotationBatch.model_validate_json(texts[-1])
    except ValidationError as e:
        raise _UnusableResponse(f"response failed validation ({e.error_count()} errors)") from e


def _clean_optional(value: Optional[str], limit: int) -> Optional[str]:
    """Collapses whitespace, shortens and turns empty text into None."""
    cleaned = _shorten(value, limit)
    return cleaned or None


def clean_country_codes(codes: Sequence[str]) -> list[str]:
    """Keeps the valid ISO 3166-1 alpha-2 codes of a list, without duplicates.

    Args:
        codes: Codes as returned by the model.

    Returns:
        list[str]: Upper-case two-letter codes, at most MAX_COUNTRIES; UK becomes GB and EL becomes GR.
    """
    cleaned: list[str] = []
    for code in codes:
        value = COUNTRY_ALIASES.get(code.strip().upper(), code.strip().upper())
        if re.fullmatch(r"[A-Z]{2}", value) and value not in cleaned:
            cleaned.append(value)
    return cleaned[:MAX_COUNTRIES]


def keep_known(values: Sequence[str], vocabulary: object) -> list[str]:
    """Keeps the values of a vocabulary, in their canonical spelling and without duplicates.

    Args:
        values: Values as returned by the model.
        vocabulary: A ``Literal`` alias.

    Returns:
        list[str]: The values that equal a vocabulary value, ignoring case and repeated spaces.
    """
    canonical = {str(value).casefold(): str(value) for value in get_args(vocabulary)}
    kept: list[str] = []
    for value in values:
        match = canonical.get(" ".join(value.split()).casefold())
        if match is not None and match not in kept:
            kept.append(match)
    return kept


def clean_annotation(annotation: ItemAnnotation, kind: str, published: Optional[str]) -> ItemAnnotation:
    """Normalizes the labels of one item.

    Keeps only values of the vocabularies, removes duplicates, invalid country codes and invalid
    or implausible dates, keeps at most two secondary topics and five population groups, and
    resets the press-release field for news articles.

    Args:
        annotation: The labels returned by the model.
        kind: "news article" or "press release".
        published: Publication date of the item (YYYY-MM-DD), used to check upcoming events.

    Returns:
        ItemAnnotation: The cleaned labels.
    """
    groups = {}
    for mention in annotation.population_groups:
        for group in keep_known([mention.group], PopulationGroup):
            groups.setdefault(group, mention.model_copy(update={"group": group}))
    indicators = {}
    for mention in annotation.indicators:
        for indicator in keep_known([mention.indicator], SocialIndicator):
            indicators.setdefault(indicator, mention.model_copy(update={"indicator": indicator}))
    reference = date.fromisoformat(published) if published else None
    events = []
    for event in annotation.upcoming_events:
        event_types = keep_known([event.event_type], EventType)
        try:
            event_date = date.fromisoformat(event.date.strip())
        except ValueError:
            continue
        if not event_types or (reference is not None
                               and not 0 <= (event_date - reference).days <= UPCOMING_EVENT_MAX_DAYS):
            continue
        events.append(event.model_copy(update={"event_type": event_types[0], "date": event_date.isoformat()}))
    secondary = [topic for topic in keep_known(annotation.topics_secondary, SocialTopic) if topic != annotation.topic]
    is_press = kind == "press release"
    return annotation.model_copy(update={
        "topics_secondary": secondary[:2],
        "issue_detail": _clean_optional(annotation.issue_detail, MAX_ISSUE_CHARS),
        "population_groups": list(groups.values())[:MAX_GROUPS],
        "indicators": list(indicators.values()),
        "institutions": keep_known(annotation.institutions, Institution),
        "countries": clean_country_codes(annotation.countries),
        "states_concerned": keep_known(annotation.states_concerned, StateCode),
        "event_types": keep_known(annotation.event_types, EventType),
        "upcoming_events": events,
        "communication_type": annotation.communication_type if is_press else "Not applicable",
    })


class ClaudeAnnotator:
    """Sends batches of items to Claude and returns the cleaned labels.

    Attributes:
        usage (UsageTotals): Calls and tokens of the normal requests of the run so far.
        batch_usage (UsageTotals): Calls and tokens of the answers from the Message Batches API, billed at half price.
        extraction_hash (str): Hash of the prompt, schema and model settings.
    """

    def __init__(
        self,
        settings: Settings,
        client: Optional[Any] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initializes the annotator.

        Args:
            settings: The run settings.
            client: An ``anthropic.Anthropic`` client or a compatible test double; created from the
                settings' API key if omitted.
            sleep: Function used to wait; replaceable in tests.
            clock: Monotonic clock in seconds; replaceable in tests.
        """
        self._settings = settings
        self._client = client if client is not None else create_client(settings.anthropic_api_key)
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.Lock()
        self._last_call_at: Optional[float] = None
        self._request_options: dict[str, Any] = {
            "model": settings.claude_model,
            "max_tokens": MAX_OUTPUT_TOKENS,
            # The instruction and the schema are the same in every request and are read from the prompt cache
            "system": [{"type": "text", "text": SYSTEM_INSTRUCTION, "cache_control": {"type": "ephemeral"}}],
            "output_config": {
                "effort": EFFORT,
                "format": {"type": "json_schema", "schema": anthropic.transform_schema(AnnotationBatch)},
            },
        }
        self.usage = UsageTotals()
        self.batch_usage = UsageTotals()
        # Answers of the Message Batches API by prompt, used once by _generate
        self._prefetched: dict[str, Any] = {}
        self.extraction_hash = extraction_hash(settings)

    @property
    def model(self) -> str:
        """The Claude model id."""
        return self._settings.claude_model

    def prefetch(self, batches: Sequence[Sequence[AnnotationInput]]) -> float:
        """Requests the labels of several batches through the Message Batches API and waits for the answers.

        The answers are used by the following calls of ``annotate`` with the same items. Requests that have
        no answer after CLAUDE_BATCH_WAIT_MINUTES or that failed are sent as normal requests by these calls.

        Args:
            batches: The batches as they are passed to ``annotate``.

        Returns:
            float: Seconds spent waiting.
        """
        budget = self._settings.max_claude_calls_per_run - self.usage.calls - self.batch_usage.calls
        prompts = [build_prompt(items) for items in batches][:max(budget, 0)]
        if not prompts:
            return 0.0
        started = self._clock()
        batch: Any = None
        try:
            batch = self._client.messages.batches.create(requests=[
                {"custom_id": f"request-{number}",
                 "params": {**self._request_options, "messages": [{"role": "user", "content": prompt}]}}
                for number, prompt in enumerate(prompts)
            ])
            logger.info("Message batch %s with %d requests created.", batch.id, len(prompts))
            if self._wait_for_batch(batch, started):
                for entry in self._batch_results(batch.id):
                    if entry.result.type != "succeeded":
                        logger.warning("Request %s of the message batch: %s.", entry.custom_id, entry.result.type)
                        continue
                    message = entry.result.message
                    self._prefetched[prompts[int(entry.custom_id.removeprefix("request-"))]] = message
                    self.batch_usage.calls += 1
                    self.batch_usage.add(message.usage)
        except (anthropic.APIError, httpx2.HTTPError) as e:
            logger.warning("The message batch failed (%s); the labels are requested with normal requests.", e)
            if batch is not None:
                self._cancel_batch(batch.id)
        waited = self._clock() - started
        logger.info("Message batch: %d of %d requests answered after %.0f s; %s", self.batch_usage.calls, len(prompts),
                    waited, vars(self.batch_usage))
        return waited

    def has_answer(self, items: Sequence[AnnotationInput]) -> bool:
        """Tells whether the message batch answered the request for these items, so that ``annotate`` sends none.

        Args:
            items: The items as they are passed to ``annotate``.

        Returns:
            bool: True if the answer is available.
        """
        with self._lock:
            return build_prompt(items) in self._prefetched

    def _cancel_batch(self, batch_id: str) -> None:
        """Cancels a message batch whose answers are not used, so that its open requests are not billed."""
        try:
            self._client.messages.batches.cancel(batch_id)
        except anthropic.APIError as e:
            # Also the answer for a batch that has already ended
            logger.info("Message batch %s was not canceled: %s", batch_id, e)

    def _batch_results(self, batch_id: str) -> list[Any]:
        """Reads the results of a message batch that has ended.

        The SDK repeats failed requests, but not a download that is interrupted, so this is repeated here.

        Args:
            batch_id: Id of the message batch.

        Returns:
            list[Any]: The results in the order of the API.

        Raises:
            anthropic.APIError: If the request fails.
            httpx2.HTTPError: If the download is interrupted BATCH_RESULT_ATTEMPTS times.
        """
        for attempt in range(1, BATCH_RESULT_ATTEMPTS):
            try:
                return list(self._client.messages.batches.results(batch_id))
            except httpx2.HTTPError as e:
                logger.warning("Download %d of the results of message batch %s was interrupted: %s", attempt, batch_id, e)
        return list(self._client.messages.batches.results(batch_id))

    def _wait_for_batch(self, batch: Any, started: float) -> bool:
        """Waits until a message batch has ended, and cancels it after CLAUDE_BATCH_WAIT_MINUTES.

        Args:
            batch: The message batch.
            started: Time of its creation on the clock of the annotator.

        Returns:
            bool: True if the batch has ended, so that its results can be read.
        """
        deadline = started + self._settings.claude_batch_wait_minutes * 60
        canceled = False
        while batch.processing_status != "ended":
            if self._clock() >= deadline:
                if canceled:
                    logger.warning("The canceled message batch %s has not ended.", batch.id)
                    return False
                logger.warning("Message batch %s has not ended after %d minutes and is canceled.", batch.id,
                               self._settings.claude_batch_wait_minutes)
                batch = self._client.messages.batches.cancel(batch.id)
                canceled = True
                deadline = self._clock() + BATCH_CANCEL_WAIT_S
                continue
            self._sleep(BATCH_POLL_INTERVAL_S)
            try:
                batch = self._client.messages.batches.retrieve(batch.id)
            except anthropic.APIError as e:
                # The batch is processed further; the next poll reads its status again
                logger.warning("The status of message batch %s could not be read: %s", batch.id, e)
        return True

    def annotate(self, items: Sequence[AnnotationInput]) -> list[Optional[ItemAnnotation]]:
        """Labels a batch of items.

        Args:
            items: At most BATCH_SIZE items.

        Returns:
            list[Optional[ItemAnnotation]]: Cleaned labels aligned with ``items``;
            None for items without usable labels.

        Raises:
            ValueError: If no items or too many items are passed.
            TransientAnnotationError: If a server error or timeout persisted.
            RunStopError: If the credit, a rate limit, the call budget or a client error ends the annotation.
        """
        if not items:
            raise ValueError("annotate() needs at least one item")
        if len(items) > BATCH_SIZE:
            raise ValueError(f"{len(items)} items exceed the batch size of {BATCH_SIZE}")
        try:
            batch = self._request(items)
        except _UnusableResponse as e:
            if len(items) < 2:
                logger.warning("Unusable response for a single item (%s).", e)
                return [None]
            middle = (len(items) + 1) // 2
            logger.warning("Unusable response for %d items (%s). Retrying in two halves.", len(items), e)
            return self.annotate(items[:middle]) + self.annotate(items[middle:])
        by_number: dict[int, ItemAnnotation] = {}
        for annotation in batch.items:
            by_number.setdefault(annotation.item_number, annotation)
        results: list[Optional[ItemAnnotation]] = []
        for number, item in enumerate(items, start=1):
            annotation = by_number.get(number)
            results.append(clean_annotation(annotation, item.kind, item.published) if annotation else None)
        missing = sum(1 for result in results if result is None)
        if missing:
            logger.warning("The response missed %d of %d items.", missing, len(items))
        return results

    def _request(self, items: Sequence[AnnotationInput]) -> AnnotationBatch:
        """Sends one request and validates the response."""
        return parse_response(self._generate(build_prompt(items)))

    def _wait_for_slot(self) -> None:
        """Waits until MIN_CALL_INTERVAL_S has passed since the start of the previous call."""
        if self._last_call_at is None:
            return
        remaining = MIN_CALL_INTERVAL_S - (self._clock() - self._last_call_at)
        if remaining > 0:
            self._sleep(remaining)

    def _generate(self, prompt: str) -> Any:
        """Returns the prefetched answer or calls the model with budget, pacing and rate limit handling.

        Args:
            prompt: The prompt.

        Returns:
            The ``Message`` returned by the API.

        Raises:
            CallBudgetExceededError: If the call budget of the run is used up.
            QuotaExhaustedError: If the credit or spend limit is used up or a rate limit does not recover.
            FatalRequestError: For other client errors.
            TransientAnnotationError: For server errors, timeouts and connection errors.
        """
        with self._lock:
            prefetched = self._prefetched.pop(prompt, None)
        if prefetched is not None:
            return prefetched
        waits = 0
        while True:
            # The lock makes the budget check, the pacing and the call count one step across threads
            with self._lock:
                if self.usage.calls + self.batch_usage.calls >= self._settings.max_claude_calls_per_run:
                    raise CallBudgetExceededError(
                        f"MAX_CLAUDE_CALLS_PER_RUN ({self._settings.max_claude_calls_per_run}) reached"
                    )
                self._wait_for_slot()
                self.usage.calls += 1
                call_number = self.usage.calls
                self._last_call_at = self._clock()
            try:
                response = self._client.messages.create(
                    messages=[{"role": "user", "content": prompt}], **self._request_options
                )
            except anthropic.RateLimitError as e:
                wait = rate_limit_wait_s(e)
                if wait is None:
                    raise QuotaExhaustedError(f"Spend limit reached: {e.message}") from e
                if waits >= RATE_LIMIT_RETRIES:
                    raise QuotaExhaustedError(f"Rate limit still exceeded after {waits} waits: {e.message}") from e
                waits += 1
                logger.warning("Rate limit reached. Waiting %.0f s before retry %d.", wait, waits)
                self._sleep(wait)
                continue
            except anthropic.PaymentRequiredError as e:
                raise QuotaExhaustedError(f"Credit used up or billing problem: {e.message}") from e
            except (anthropic.InternalServerError, anthropic.RequestTimeoutError, anthropic.ConflictError) as e:
                raise TransientAnnotationError(f"Claude API error after retries: {e}") from e
            except anthropic.APIStatusError as e:
                raise FatalRequestError(f"The Claude API rejected the request: {e}") from e
            except anthropic.APIConnectionError as e:
                raise TransientAnnotationError(f"Network error after retries: {e!r}") from e
            usage = response.usage
            with self._lock:
                self.usage.add(usage)
            logger.info(
                "Claude call %d: input %s tokens, cache write %s, cache read %s, output %s.",
                call_number, usage.input_tokens, usage.cache_creation_input_tokens, usage.cache_read_input_tokens,
                usage.output_tokens,
            )
            return response
