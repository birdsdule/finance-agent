"""LLM access via an OpenAI-compatible endpoint (Agent Maestro / Azure / direct).

Mirrors Ev2PipeGen_Agent_New's llm layer: one OpenAI-style client, chat.completions,
json_object for structured output. This lets us call Claude through a local Maestro
gateway with no public Anthropic key.
"""

from __future__ import annotations

import logging
import time

from . import config

log = logging.getLogger(__name__)

# Deployments that rejected response_format=json_object — skip it next time.
_strict_json_disabled: set[str] = set()


def get_client():
    from openai import AzureOpenAI, OpenAI

    p = (config.LLM_PROVIDER or "maestro").lower()
    if p in ("maestro", "openai"):
        return OpenAI(base_url=config.MAESTRO_BASE_URL, api_key=config.MAESTRO_API_KEY,
                      timeout=config.LLM_TIMEOUT, max_retries=0)
    if p == "azure":
        return AzureOpenAI(
            azure_endpoint=config.AZURE_OPENAI_ENDPOINT,
            api_key=config.AZURE_OPENAI_API_KEY,
            api_version=config.AZURE_OPENAI_API_VERSION,
            timeout=config.LLM_TIMEOUT,
            max_retries=0,
        )
    raise ValueError(f"unknown LLM provider: {config.LLM_PROVIDER}")


def _retry(fn, *args, attempts: int = 5, **kwargs):
    """Own the retry loop (client is created with max_retries=0) so a flaky gateway
    can't stack SDK retries × ours into a multi-minute stall. The Maestro gateway
    intermittently 500s with 'Response too long' regardless of size, so we retry."""
    import openai

    last = None
    for i in range(attempts):
        try:
            return fn(*args, **kwargs)
        except (openai.RateLimitError, openai.APIConnectionError,
                openai.APITimeoutError, openai.InternalServerError) as e:
            last = e
            if i + 1 >= attempts:
                raise
            time.sleep(min(2 ** i, 8))
    raise last  # pragma: no cover


def _strip_fences(s: str) -> str:
    s = (s or "").strip()
    if not s.startswith("```"):
        return s
    s = s[3:]
    if s.lstrip().lower().startswith("json"):
        s = s.lstrip()[4:]
    s = s.lstrip("\n")
    if s.rstrip().endswith("```"):
        s = s.rstrip()[:-3]
    return s.strip()


def call_text(system: str, user: str, *, model: str | None = None, client=None,
              max_tokens: int = 2000) -> str:
    client = client or get_client()
    model = model or config.LLM_MODEL
    resp = _retry(
        client.chat.completions.create,
        model=model,
        max_tokens=max_tokens,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
    )
    return (resp.choices[0].message.content or "").strip()


def call_json(system: str, user: str, *, model: str | None = None, client=None,
              max_tokens: int = 4000) -> str:
    """Return raw JSON text. Prompts must demand JSON; we also request json_object
    mode where supported and fall back gracefully when the model rejects it."""
    import openai

    client = client or get_client()
    model = model or config.LLM_MODEL
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]

    if model not in _strict_json_disabled:
        try:
            resp = _retry(
                client.chat.completions.create,
                model=model,
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
                messages=messages,
            )
            return _strip_fences(resp.choices[0].message.content or "")
        except openai.BadRequestError as e:
            if "unsupported" not in str(e).lower() and "response_format" not in str(e).lower():
                raise
            _strict_json_disabled.add(model)

    resp = _retry(client.chat.completions.create, model=model, max_tokens=max_tokens, messages=messages)
    return _strip_fences(resp.choices[0].message.content or "")
