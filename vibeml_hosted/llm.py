"""Optional agent guidance via an OpenAI-compatible provider (server-side key only).

No key configured -> MockProvider (deterministic, zero spend). The browser never
sees LLM_BASE_URL/LLM_API_KEY; only the suggestion text and token count.
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any, Protocol

from vibeml_hosted.config import Config

SYSTEM = (
    "You advise on fine-tuning a small chat model with LoRA. Suggest epochs, "
    "learning-rate care, and data pitfalls in <=120 words."
)


class Provider(Protocol):
    name: str

    def suggest(self, goal: str, audit: dict[str, Any]) -> tuple[str, int, int]:
        """Return (suggestion, prompt_tokens, completion_tokens)."""
        ...


class MockProvider:
    name = "mock"

    def suggest(self, goal: str, audit: dict[str, Any]) -> tuple[str, int, int]:
        prompt = f"goal={goal} audit={json.dumps(audit, sort_keys=True)}"
        text = (
            f"Mock guidance for goal '{goal[:80]}': train 3 epochs, keep the "
            f"group-safe split ({audit.get('samples', 0)} samples), and rely on "
            "the held-out eval gate before publishing."
        )
        return text, max(1, len(prompt) // 4), max(1, len(text) // 4)


class OpenAICompatibleProvider:
    name = "openai-compatible"

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def suggest(self, goal: str, audit: dict[str, Any]) -> tuple[str, int, int]:
        payload = json.dumps({
            "model": self.cfg.llm_model,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"Goal: {goal}\nAudit: {json.dumps(audit)}"},
            ],
            "max_tokens": 200,
        }).encode()
        req = urllib.request.Request(
            f"{self.cfg.llm_base_url}/chat/completions",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.cfg.llm_api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode())
        text = str(body["choices"][0]["message"]["content"]).strip()
        usage = body.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        if not prompt_tokens and not completion_tokens:
            prompt_tokens, completion_tokens = (len(goal) + 200) // 4, len(text) // 4
        return text, prompt_tokens, completion_tokens


def get_provider(cfg: Config) -> Provider:
    if cfg.llm_provider == "mock":
        return MockProvider()
    if cfg.llm_provider == "openai" or (cfg.llm_provider == "auto" and cfg.llm_api_key):
        if not cfg.llm_api_key:
            raise ValueError("LLM_PROVIDER=openai requires LLM_API_KEY (server env only)")
        return OpenAICompatibleProvider(cfg)
    return MockProvider()
