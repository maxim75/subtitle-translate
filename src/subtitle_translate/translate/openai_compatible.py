"""Translator for any OpenAI-compatible chat completions API.

Works with OpenRouter (the default), OpenAI, and anything else that serves
``/chat/completions``: Groq, Together, DeepInfra, Mistral, Ollama, LM Studio,
vLLM, llama.cpp, ...
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

import openai
from pydantic import ValidationError

from subtitle_translate.translate.base import (
    InvalidResponseError,
    TranslationError,
    TranslationRequest,
    TranslationResponse,
)
from subtitle_translate.translate.prompts import RESPONSE_SCHEMA, SYSTEM_PROMPT, user_message

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
APP_URL = "https://github.com/maxim75/subtitle-translate"
#: Sent when no key is configured; the openai client refuses an empty one and
#: local servers ignore the value.
NO_API_KEY = "not-needed"
_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)
#: Words in a 400/422 error that mean the server does not support
#: ``response_format`` structured outputs (wording differs per provider).
_STRUCTURED_OUTPUT_HINTS = ("response_format", "json_schema", "schema", "structured")


class OpenAICompatibleTranslator:
    """Sends one chat completion per request and parses the JSON answer.

    Network errors, timeouts, rate limits and 5xx responses are retried by
    the openai client with exponential backoff (``max_retries``).
    """

    def __init__(
        self,
        api_key: str | None,
        model: str,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = 180.0,
        max_retries: int = 5,
        client: Any | None = None,
    ) -> None:
        self.model = model
        parsed = urlparse(base_url)
        self.provider = parsed.netloc or base_url
        headers = {}
        if parsed.hostname == "openrouter.ai":  # app attribution, only meaningful to OpenRouter
            headers = {"HTTP-Referer": APP_URL, "X-Title": "subtitle-translate"}
        self._client = client or openai.OpenAI(
            api_key=api_key or NO_API_KEY,
            base_url=base_url,
            timeout=timeout,
            max_retries=max_retries,
            default_headers=headers,
        )
        self._structured = True  # switched off if the server rejects response_format

    def translate(self, request: TranslationRequest) -> TranslationResponse:
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_message(request)},
        ]
        while True:
            try:
                return self._parse(self._create(messages))
            except (openai.BadRequestError, openai.UnprocessableEntityError) as e:
                if self._structured and _mentions_structured_output(e):
                    self._structured = False  # no structured outputs here; rely on the prompt
                    continue
                raise TranslationError(f"{self.provider} rejected the request: {e}") from None
            except (openai.AuthenticationError, openai.PermissionDeniedError) as e:
                raise TranslationError(f"{self.provider} authentication failed: {e}") from None
            except openai.NotFoundError as e:
                raise TranslationError(
                    f"{self.provider}: unknown model {self.model!r} or wrong base URL: {e}"
                ) from None
            except openai.APIConnectionError as e:
                raise TranslationError(f"cannot reach {self.provider}: {e}") from None
            except openai.APIError as e:
                raise TranslationError(f"{self.provider} request failed: {e}") from None

    def _create(self, messages: list[dict]) -> Any:
        kwargs: dict[str, Any] = {"model": self.model, "messages": messages}
        if self._structured:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "subtitle_translation", "strict": True, "schema": RESPONSE_SCHEMA},
            }
        return self._client.chat.completions.create(**kwargs)

    @staticmethod
    def _parse(completion: Any) -> TranslationResponse:
        if not completion.choices:
            raise InvalidResponseError("empty response from model")
        choice = completion.choices[0]
        if choice.finish_reason == "length":
            raise InvalidResponseError("response was cut off (output token limit); try a smaller --batch-size")
        content = choice.message.content or ""
        if m := _FENCE.match(content):
            content = m.group(1)
        try:
            return TranslationResponse.model_validate(json.loads(content))
        except (json.JSONDecodeError, ValidationError) as e:
            raise InvalidResponseError(f"model did not return the expected JSON: {e}") from None


def _mentions_structured_output(error: openai.APIStatusError) -> bool:
    text = f"{error} {error.body or ''}".lower()
    return any(hint in text for hint in _STRUCTURED_OUTPUT_HINTS)


#: Backwards-compatible name from when only OpenRouter was supported.
OpenRouterTranslator = OpenAICompatibleTranslator
