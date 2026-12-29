# -*- coding: utf-8 -*-
"""HTTP client for the Anthropic Claude API (Messages endpoint).

Anthropic's wire format:

  * Endpoint:  POST /v1/messages
  * Auth:      ``x-api-key: <key>`` (NOT Bearer)
  * Required:  ``anthropic-version: 2023-06-01`` header
  * Request:   ``system`` is a TOP-LEVEL field (not a message),
               ``messages`` only carries user/assistant turns.
  * Tools:     ``[{"name":"...", "description":"...",
                    "input_schema": {...JSON Schema...}}]``
  * Response:  ``content`` is a list of blocks
               ([{"type":"text","text":"..."},
                 {"type":"tool_use","id":"...","name":"...","input":{}}])
  * Tool result: passed back as a user message with
                 ``[{"type":"tool_result","tool_use_id":"...",
                     "content":"..."}]`` content blocks.
  * Required:  ``max_tokens`` is REQUIRED on every call (not optional).
  * No /v1/embeddings — Anthropic does not provide an embeddings API.

Docs: https://docs.anthropic.com/en/api/messages
"""
import json
import logging
import re
from typing import List, Mapping, Optional, Sequence

import requests

from odoo.exceptions import UserError
from odoo.tools.translate import _

from . import key_fallback

_logger = logging.getLogger(__name__)


# Chat / completion models we expose. Keep in sync with ai_agent.py's selection.
# As of 2026-05: Claude 4.7 (Opus), 4.6 (Sonnet), 4.5 family (Haiku/Sonnet/Opus).
SUPPORTED_MODELS = (
    "claude-opus-4-7",
    "claude-sonnet-4-6",
    "claude-haiku-4-5-20251001",
    # Compatibility / older snapshots — keep so existing agent records
    # don't break after a model retirement.
    "claude-opus-4-5",
    "claude-sonnet-4-5",
    "claude-haiku-4-5",
)


# Anthropic's API version header. Required on every request.
# https://docs.anthropic.com/en/api/versioning
DEFAULT_ANTHROPIC_VERSION = "2023-06-01"

# Hard ceiling for max_tokens. Anthropic's actual per-model limits are
# higher (e.g. 200k context, 8k–64k output), but we cap at a sane default
# so a mis-saved override can't run up a huge bill on a runaway loop.
_DEFAULT_MAX_TOKENS = 4096
_HARD_MAX_TOKENS = 64000


# Keys that ``extra`` is allowed to set on a messages payload. Anything
# outside this set is silently dropped — preventing a misbehaving
# caller from overriding ``messages`` / ``tools`` / ``model`` via the
# convenience kwarg.
_ALLOWED_EXTRA_KEYS = frozenset({
    "top_p",
    "top_k",
    "stop_sequences",
    "metadata",
    "service_tier",
})


def is_claude_model(model_id: str) -> bool:
    """Return True if ``model_id`` is one we should route to Claude."""
    if not model_id:
        return False
    return model_id in SUPPORTED_MODELS or model_id.startswith("claude-")


# The Claude 5 family (claude-sonnet-5, claude-fable-5, and any future
# claude-<name>-5[-suffix]) rejects the ``temperature`` parameter with
# HTTP 400 "`temperature` is deprecated for this model". Matching those
# models here lets us drop the parameter proactively; unknown future
# models are additionally covered by the reactive retry in
# ``create_message``.
_TEMPERATURE_UNSUPPORTED_RE = re.compile(r"^claude-[a-z]+-([5-9]|\d{2,})($|-)")


def model_supports_temperature(model_id: str) -> bool:
    return not _TEMPERATURE_UNSUPPORTED_RE.match(model_id or "")


def _stringify_error(value) -> str:
    """Coerce an Anthropic JSON error field to a one-line string.

    Anthropic's error shape::

        {"type": "error",
         "error": {"type": "invalid_request_error", "message": "..."}}
    """
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        msg = value.get("message") or value.get("msg")
        if msg:
            return _stringify_error(msg)
        if "error" in value:
            return _stringify_error(value["error"])
        if "detail" in value:
            return _stringify_error(value["detail"])
        return json.dumps(value)[:500]
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                msg = item.get("message") or item.get("msg") or ""
                if msg:
                    parts.append(str(msg))
                else:
                    parts.append(json.dumps(item)[:200])
            else:
                parts.append(str(item))
        return "; ".join(parts)[:500]
    return str(value)[:300]


class ClaudeClient:
    """Thin wrapper around requests for Anthropic's Messages API.

    Stateless and instantiated per-call from the dispatch overrides on
    ``ai.agent``. The ``from_env`` factory pulls config from
    ``ir.config_parameter`` so no model env binding is needed at import
    time.
    """

    def __init__(self, api_key: str, base_url: str, timeout: int = 60,
                 anthropic_version: str = DEFAULT_ANTHROPIC_VERSION,
                 env=None):
        if not api_key:
            raise UserError(_(
                "No Anthropic API key is configured. Enable 'Use your own "
                "Anthropic account' in General Settings → AI and paste your "
                "key from console.anthropic.com."
            ))
        normalised = (base_url or "https://api.anthropic.com/v1").rstrip("/")
        if env is not None:
            from odoo.addons.daadit_ai_claude.models.res_config_settings import (
                ResConfigSettings,
            )
            try:
                # Use Claude-specific name to avoid colliding with
                # Mistral's _validate_base_url on the merged class.
                ResConfigSettings._daadit_claude_validate_base_url(
                    env, normalised,
                )
            except Exception:
                raise
        try:
            timeout = max(1, min(int(timeout or 60), 600))
        except (TypeError, ValueError):
            timeout = 60
        self.api_key = api_key
        self._env = env
        self.base_url = normalised
        self.timeout = timeout
        self.anthropic_version = anthropic_version or DEFAULT_ANTHROPIC_VERSION

    # --- factory ---------------------------------------------------------

    @staticmethod
    def resolve_api_key(env) -> str:
        """Return the Anthropic API key from ``daadit_ai_claude.claude_key``
        (when enabled) or fall back to stock's ``ai.anthropic_key``."""
        if env is None:
            return ""
        ICP = env["ir.config_parameter"].sudo()
        enabled = ICP.get_param("daadit_ai_claude.claude_key_enabled") in (
            "True",
            "1",
            True,
        )
        if enabled:
            key = (ICP.get_param("daadit_ai_claude.claude_key", default="") or "").strip()
            if key:
                return key
        return (ICP.get_param("ai.anthropic_key", default="") or "").strip()

    @classmethod
    def from_env(cls, env) -> "ClaudeClient":
        """Build a client from ``ir.config_parameter`` values."""
        ICP = env["ir.config_parameter"].sudo()
        api_key = cls.resolve_api_key(env)
        if not api_key and ICP.get_param("daadit_ai_claude.claude_key_enabled") not in (
            "True",
            "1",
            True,
        ):
            raise UserError(_(
                "Anthropic API key is not enabled. Toggle 'Use your own "
                "Anthropic account' in General Settings → AI."
            ))
        return cls(
            api_key=api_key,
            base_url=ICP.get_param(
                "daadit_ai_claude.claude_base_url",
                default="https://api.anthropic.com/v1",
            ),
            timeout=int(
                ICP.get_param("daadit_ai_claude.claude_timeout", default="60")
                or 60
            ),
            anthropic_version=ICP.get_param(
                "daadit_ai_claude.claude_api_version",
                default=DEFAULT_ANTHROPIC_VERSION,
            ),
            env=env,
        )

    # --- internal HTTP helper -------------------------------------------

    def _send(self, send):
        env = getattr(self, "_env", None)
        if env is None:
            return send(self.api_key)
        resp, secrets = key_fallback.request(env, self.api_key, send)
        self._key_secrets = secrets
        return resp

    def _redact(self, text):
        secrets = list(getattr(self, "_key_secrets", []) or [])
        secrets.append(self.api_key)
        return key_fallback.redact(text, secrets)

    def _post(self, path: str, payload: dict) -> dict:
        url = f"{self.base_url}{path}"
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": self.anthropic_version,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        data = json.dumps(payload)

        def send(key):
            request_headers = dict(headers)
            request_headers["x-api-key"] = key
            return requests.post(
                url,
                headers=request_headers,
                data=data,
                timeout=self.timeout,
            )

        try:
            resp = self._send(send)
        except requests.RequestException as exc:
            raise RuntimeError(
                f"Anthropic request failed: {self._redact(str(exc))}"
            ) from exc

        if 400 <= resp.status_code < 500:
            try:
                err = resp.json() or {}
            except ValueError:
                err = {}

            detail = (
                _stringify_error(err.get("error"))
                or _stringify_error(err.get("message"))
                or _stringify_error(err.get("detail"))
                or resp.text[:500]
            )
            detail = self._redact(detail)

            _logger.warning(
                "Anthropic API %d on %s | model=%s msgs=%d tools=%d | "
                "detail=%s",
                resp.status_code, path,
                payload.get("model") if isinstance(payload, dict) else "?",
                len(payload.get("messages") or []) if isinstance(payload, dict) else 0,
                len(payload.get("tools") or []) if isinstance(payload, dict) else 0,
                (detail or "")[:300],
            )
            raise UserError(_(
                "Anthropic API rejected the request (HTTP %(status)s): %(detail)s",
                status=resp.status_code,
                detail=detail,
            ))
        if resp.status_code >= 500:
            raise RuntimeError(
                f"Anthropic API server error {resp.status_code}: "
                f"{self._redact(resp.text)[:200]}"
            )

        return resp.json()

    # --- internal HTTP GET helper ---------------------------------------

    def _get(self, path: str, params: Optional[Mapping[str, object]] = None) -> dict:
        url = f"{self.base_url}{path}"
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": self.anthropic_version,
            "Accept": "application/json",
        }

        def send(key):
            request_headers = dict(headers)
            request_headers["x-api-key"] = key
            return requests.get(
                url,
                headers=request_headers,
                params=dict(params or {}),
                timeout=self.timeout,
            )

        try:
            resp = self._send(send)
        except requests.RequestException as exc:
            raise RuntimeError(
                f"Anthropic request failed: {self._redact(str(exc))}"
            ) from exc

        if 400 <= resp.status_code < 500:
            try:
                err = resp.json() or {}
            except ValueError:
                err = {}
            detail = (
                _stringify_error(err.get("error"))
                or _stringify_error(err.get("message"))
                or resp.text[:500]
            )
            detail = self._redact(detail)
            raise UserError(_(
                "Anthropic API rejected the request (HTTP %(status)s): "
                "%(detail)s",
                status=resp.status_code,
                detail=detail,
            ))
        if resp.status_code >= 500:
            raise RuntimeError(
                f"Anthropic API server error {resp.status_code}: "
                f"{self._redact(resp.text)[:200]}"
            )
        return resp.json()

    def list_models(self) -> list:
        """Return available models from ``GET /v1/models``.

        Anthropic paginates via ``has_more`` / ``last_id``. Each item is
        ``{"id": "claude-...", "display_name": "Claude ...",
        "type": "model", "created_at": "..."}``. We follow pages until
        exhausted (with a hard safety cap) and return a flat list of
        ``{"id", "display_name", "created_at"}`` dicts.
        """
        out = []
        params = {"limit": 100}
        seen = 0
        while True:
            data = self._get("/models", params=params) or {}
            items = data.get("data") or []
            for it in items:
                if not isinstance(it, Mapping):
                    continue
                mid = (it.get("id") or "").strip()
                if not mid:
                    continue
                out.append({
                    "id": mid,
                    "display_name": (it.get("display_name") or mid).strip(),
                    "created_at": it.get("created_at") or "",
                })
            seen += len(items)
            if not data.get("has_more") or not data.get("last_id"):
                break
            if seen > 1000:  # safety valve against a runaway pagination loop
                _logger.warning(
                    "daadit_ai_claude: list_models stopped at 1000 items"
                )
                break
            params = {"limit": 100, "after_id": data["last_id"]}
        return out

    # --- messages (chat) -------------------------------------------------

    def create_message(
        self,
        model: str,
        messages: List[Mapping[str, object]],
        *,
        system: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[Sequence[Mapping[str, object]]] = None,
        tool_choice: Optional[object] = None,
        extra: Optional[Mapping[str, object]] = None,
    ) -> dict:
        """Call ``POST /messages``.

        ``messages`` must contain only user/assistant turns. The
        ``system`` prompt (if any) goes in the top-level ``system``
        field. ``max_tokens`` is REQUIRED by the Anthropic API — if the
        caller didn't provide one we fall back to ``_DEFAULT_MAX_TOKENS``.

        Tools follow Anthropic's envelope:

            tools = [{"name": "...", "description": "...",
                      "input_schema": {...JSON Schema...}}]
            tool_choice = {"type": "auto"}
                        | {"type": "any"}
                        | {"type": "tool", "name": "..."}
                        | {"type": "none"}
        """
        # max_tokens is mandatory.
        try:
            mt = int(max_tokens) if max_tokens else _DEFAULT_MAX_TOKENS
        except (TypeError, ValueError):
            mt = _DEFAULT_MAX_TOKENS
        mt = max(1, min(mt, _HARD_MAX_TOKENS))

        payload: dict = {
            "model": model,
            "messages": list(messages),
            "max_tokens": mt,
        }
        if system:
            payload["system"] = str(system)
        if temperature is not None:
            if model_supports_temperature(model):
                try:
                    payload["temperature"] = float(temperature)
                except (TypeError, ValueError):
                    pass
            else:
                _logger.debug(
                    "Anthropic messages: dropped temperature=%r — model %s "
                    "does not accept it", temperature, model,
                )
        if tools:
            payload["tools"] = list(tools)
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        if extra:
            for k, v in extra.items():
                if k in _ALLOWED_EXTRA_KEYS:
                    payload[k] = v
                else:
                    _logger.debug(
                        "Anthropic messages: dropped non-allowlisted extra "
                        "kwarg %r", k,
                    )

        _logger.debug(
            "Anthropic → model=%s msgs=%d tools=%d max_tokens=%d",
            model, len(messages), len(tools or []), mt,
        )
        try:
            return self._post("/messages", payload)
        except UserError as exc:
            # Reactive fallback for models we didn't anticipate: if the
            # API rejects the temperature parameter, retry once without.
            msg = str(exc)
            if "temperature" in payload and "temperature" in msg.lower():
                _logger.warning(
                    "Anthropic rejected temperature for model %s — "
                    "retrying without it", model,
                )
                payload.pop("temperature", None)
                return self._post("/messages", payload)
            raise

    # --- convenience extractors -----------------------------------------

    @staticmethod
    def extract_text(response: Mapping[str, object]) -> str:
        """Concatenate all text blocks from a Claude response."""
        content = response.get("content") or []
        if not isinstance(content, list):
            return ""
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text") or "")
        return "".join(parts)

    @staticmethod
    def extract_tool_uses(response: Mapping[str, object]) -> list:
        """Return the ``tool_use`` content blocks from the response.

        Each tool_use block::

            {"type": "tool_use",
             "id": "toolu_…",
             "name": "ir_actions_server_search",
             "input": {...}}
        """
        content = response.get("content") or []
        if not isinstance(content, list):
            return []
        return [
            block for block in content
            if isinstance(block, dict) and block.get("type") == "tool_use"
        ]

    @staticmethod
    def extract_stop_reason(response: Mapping[str, object]) -> str:
        return str(response.get("stop_reason") or "")

    @staticmethod
    def extract_usage(response: Mapping[str, object]) -> dict:
        """Normalise Anthropic's usage block to the
        ``prompt_tokens`` / ``completion_tokens`` shape the usage
        recorder expects."""
        u = dict(response.get("usage") or {})
        return {
            "prompt_tokens": u.get("input_tokens") or 0,
            "completion_tokens": u.get("output_tokens") or 0,
            "cache_creation_input_tokens": u.get("cache_creation_input_tokens") or 0,
            "cache_read_input_tokens": u.get("cache_read_input_tokens") or 0,
        }
