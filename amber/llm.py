"""Model access. Three providers:
  * anthropic  - Claude via the Messages API (ANTHROPIC_API_KEY)
  * openai     - any OpenAI-compatible endpoint: OpenAI, Groq, Together, vLLM, or a local
                 Ollama server (OPENAI_BASE_URL=http://localhost:11434/v1, model e.g. qwen3:8b)
  * rules      - no model: deterministic extractors and templates (default, offline, $0)
Every call is metered (tokens, latency, estimated cost) into the run's stats."""
from __future__ import annotations

import json
import os
import re
import time

import httpx

# USD per million tokens (input, output). Override with AMBER_PRICE_IN / AMBER_PRICE_OUT.
DEFAULT_PRICES = {
    "claude-haiku-5-5": (1.0, 5.0),
    "claude-sonnet-5-5": (3.0, 15.0),
    "gpt-4.1-mini": (0.4, 1.6),
}


class LLMError(Exception):
    pass


class LLM:
    def __init__(self, provider: str | None = None, model: str | None = None):
        self.provider = provider or os.getenv("AMBER_PROVIDER") or (
            "anthropic" if os.getenv("ANTHROPIC_API_KEY") else "openai" if os.getenv("OPENAI_API_KEY") or os.getenv("OPENAI_BASE_URL") else "rules")
        self.model = model or os.getenv("AMBER_MODEL") or {
            "anthropic": "claude-haiku-5-5", "openai": "gpt-4.1-mini", "rules": "rules-v1"}[self.provider]
        self.stats = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "seconds": 0.0, "usd": 0.0, "failures": 0}

    @property
    def enabled(self) -> bool:
        return self.provider != "rules"

    def price(self) -> tuple[float, float]:
        if os.getenv("AMBER_PRICE_IN"):
            return float(os.getenv("AMBER_PRICE_IN")), float(os.getenv("AMBER_PRICE_OUT", "0"))
        return DEFAULT_PRICES.get(self.model, (0.0, 0.0))

    def json(self, system: str, user: str, max_tokens: int = 800) -> dict:
        """Ask for a single JSON object. Raises LLMError on transport or parse failure."""
        t0 = time.time()
        try:
            if self.provider == "anthropic":
                r = httpx.post(
                    os.getenv("AMBER_ANTHROPIC_URL", "https://api.anthropic.com/v1/messages"),
                    headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
                             "content-type": "application/json"},
                    json={"model": self.model, "max_tokens": max_tokens, "temperature": 0, "system": system,
                          "messages": [{"role": "user", "content": user}]}, timeout=60)
                r.raise_for_status()
                body = r.json()
                text = "".join(b.get("text", "") for b in body["content"])
                tin, tout = body["usage"]["input_tokens"], body["usage"]["output_tokens"]
            elif self.provider == "openai":
                base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
                r = httpx.post(f"{base}/chat/completions",
                               headers={"Authorization": f"Bearer {os.getenv('OPENAI_API_KEY', 'ollama')}"},
                               json={"model": self.model, "temperature": 0, "max_tokens": max_tokens,
                                     "response_format": {"type": "json_object"},
                                     "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
                               timeout=120)
                r.raise_for_status()
                body = r.json()
                text = body["choices"][0]["message"]["content"]
                u = body.get("usage") or {}
                tin, tout = u.get("prompt_tokens", 0), u.get("completion_tokens", 0)
            else:
                raise LLMError("rules provider has no model")
        except (httpx.HTTPError, KeyError) as e:
            self.stats["failures"] += 1
            raise LLMError(str(e)) from e
        dt = time.time() - t0
        pin, pout = self.price()
        self.stats["calls"] += 1
        self.stats["input_tokens"] += tin
        self.stats["output_tokens"] += tout
        self.stats["seconds"] += dt
        self.stats["usd"] += (tin * pin + tout * pout) / 1e6
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            self.stats["failures"] += 1
            raise LLMError("no JSON object in model output")
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError as e:
            self.stats["failures"] += 1
            raise LLMError(f"bad JSON: {e}") from e
