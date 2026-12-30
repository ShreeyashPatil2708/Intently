"""A thin, swappable client for the one LLM call Intently makes.

Three things shape this module:

1. **It is optional.** `none` is a valid provider and the default. With no key
   configured the intent agent falls back to its rules pass and the whole
   pipeline still works. A demo must never depend on a third-party API being
   up.

2. **It returns JSON or nothing.** Every supported provider speaks the
   OpenAI chat-completions shape, so one code path covers all of them. A
   malformed or unparseable reply is treated as "no answer", not as an error
   to propagate -- again, degradation over failure.

3. **It is used for classification only.** Nothing here sizes infrastructure
   or writes Terraform.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from enum import StrEnum

import httpx

DEFAULT_TIMEOUT = 25.0
MAX_OUTPUT_TOKENS = 900


class Provider(StrEnum):
    NONE = "none"
    GROQ = "groq"
    OPENROUTER = "openrouter"
    NIM = "nim"


@dataclass(frozen=True)
class ProviderConfig:
    provider: Provider
    base_url: str
    api_key: str
    model: str
    supports_json_mode: bool = True

    @property
    def enabled(self) -> bool:
        return self.provider is not Provider.NONE and bool(self.api_key)


# Every one of these exposes an OpenAI-compatible /chat/completions endpoint.
_ENDPOINTS: dict[Provider, tuple[str, str, str, str]] = {
    # provider: (base_url, key env var, model env var, default model)
    Provider.GROQ: (
        "https://api.groq.com/openai/v1",
        "GROQ_API_KEY",
        "GROQ_MODEL",
        "llama-3.3-70b-versatile",
    ),
    Provider.OPENROUTER: (
        "https://openrouter.ai/api/v1",
        "OPENROUTER_API_KEY",
        "OPENROUTER_MODEL",
        "deepseek/deepseek-chat-v3-0324:free",
    ),
    Provider.NIM: (
        "https://integrate.api.nvidia.com/v1",
        "NIM_API_KEY",
        "NIM_MODEL",
        "meta/llama-3.3-70b-instruct",
    ),
}


def load_config(env: dict[str, str] | None = None) -> ProviderConfig:
    """Read provider settings from the environment.

    Falls back to `none` whenever the configuration is absent or incomplete,
    so a half-filled .env degrades to rules-only rather than crashing.
    """
    env = dict(os.environ if env is None else env)
    raw = (env.get("INTENTLY_LLM_PROVIDER") or "none").strip().lower()
    try:
        provider = Provider(raw)
    except ValueError:
        provider = Provider.NONE

    if provider is Provider.NONE:
        return ProviderConfig(Provider.NONE, "", "", "")

    base_url, key_var, model_var, default_model = _ENDPOINTS[provider]
    return ProviderConfig(
        provider=provider,
        base_url=base_url,
        api_key=(env.get(key_var) or "").strip(),
        model=(env.get(model_var) or default_model).strip(),
        # OpenRouter honours response_format only on some upstream models.
        supports_json_mode=provider is not Provider.OPENROUTER,
    )


def _extract_json(text: str) -> dict | None:
    """Pull a JSON object out of a model reply.

    Even in JSON mode, models wrap output in prose or ```json fences often
    enough that parsing defensively is cheaper than retrying.
    """
    text = text.strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        pass
    # Last resort: the outermost {...} span.
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            value = json.loads(text[start : end + 1])
            return value if isinstance(value, dict) else None
        except json.JSONDecodeError:
            return None
    return None


class LLMUnavailable(RuntimeError):
    """Raised internally when a call fails; callers get `None` instead."""


def complete_json(
    system: str,
    user: str,
    *,
    config: ProviderConfig | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[dict | None, str]:
    """Ask the model for a JSON object.

    Returns `(parsed_or_none, model_name)`. Never raises: a network failure, a
    rate limit, a timeout or an unparseable reply all come back as `None`, and
    the caller carries on with rules only.
    """
    config = config or load_config()
    if not config.enabled:
        return None, ""

    payload: dict[str, object] = {
        "model": config.model,
        "temperature": 0,  # classification should be reproducible
        "max_tokens": MAX_OUTPUT_TOKENS,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    if config.supports_json_mode:
        payload["response_format"] = {"type": "json_object"}

    try:
        response = httpx.post(
            f"{config.base_url}/chat/completions",
            json=payload,
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "Content-Type": "application/json",
            },
            timeout=timeout,
        )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
    except Exception:
        # Deliberately broad: timeouts, 429s, 5xx, schema drift in the
        # response envelope. None of them should break a deployment plan.
        return None, config.model

    return _extract_json(content or ""), config.model
