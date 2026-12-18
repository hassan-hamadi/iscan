"""Provider-agnostic tool-calling client for OpenAI-compatible and Anthropic APIs."""

from dataclasses import dataclass
import json
import time
from typing import Any

import httpx2

from . import connections

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# Spend reservations use this same cap, so the cost reserved before a call covers the most the call can output.
MAX_OUTPUT_TOKENS = 4096


class LLMError(Exception):
    """User-safe provider or transport error that never embeds credentials."""

    def __init__(self, message: str, *, sent: bool = True):
        super().__init__(message)
        self.sent = sent


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] | None
    parse_error: str | None = None


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[ToolCall]
    input_tokens: int | None
    output_tokens: int | None
    elapsed_ms: int
    stop_reason: str | None = None


def _safe_int(mapping: dict, field: str) -> int | None:
    value = mapping.get(field)
    return value if type(value) is int and 0 <= value < 2**63 else None


def _openai_messages(system_prompt: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for msg in messages:
        role = msg["role"]
        if role == "user":
            converted.append({"role": "user", "content": msg["content"]})
        elif role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": msg.get("text") or ""}
            if msg.get("tool_calls"):
                entry["content"] = msg.get("text") or None
                entry["tool_calls"] = [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": json.dumps(tc["arguments"], ensure_ascii=False),
                        },
                    }
                    for tc in msg["tool_calls"]
                ]
            converted.append(entry)
        elif role == "tool":
            converted.append({
                "role": "tool",
                "tool_call_id": msg["tool_call_id"],
                "content": msg["content"],
            })
    return converted


def _anthropic_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []

    def append_user_block(block: dict[str, Any]):
        if converted and converted[-1]["role"] == "user":
            converted[-1]["content"].append(block)
        else:
            converted.append({"role": "user", "content": [block]})

    for msg in messages:
        role = msg["role"]
        if role == "user":
            append_user_block({"type": "text", "text": msg["content"]})
        elif role == "tool":
            append_user_block({
                "type": "tool_result",
                "tool_use_id": msg["tool_call_id"],
                "content": msg["content"],
            })
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            text = msg.get("text") or ""
            if text:
                blocks.append({"type": "text", "text": text})
            for tc in msg.get("tool_calls") or []:
                blocks.append({
                    "type": "tool_use",
                    "id": tc["id"],
                    "name": tc["name"],
                    "input": tc["arguments"],
                })
            if not blocks:
                blocks.append({"type": "text", "text": ""})
            converted.append({"role": "assistant", "content": blocks})
    return converted


def _parse_openai(payload: dict[str, Any], elapsed_ms: int) -> LLMResponse:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMError("The provider returned an unexpected response format.")
    first = choices[0]
    if not isinstance(first, dict):
        raise LLMError("The provider returned an unexpected response format.")
    message = first.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise LLMError("The provider returned an unexpected response format.")

    raw_content = message.get("content")
    if isinstance(raw_content, str):
        text = raw_content
    elif isinstance(raw_content, list):
        parts = [
            item.get("text", "")
            for item in raw_content
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
        ]
        text = "\n".join(part for part in parts if part)
    else:
        text = ""

    tool_calls: list[ToolCall] = []
    raw_calls = message.get("tool_calls")
    if isinstance(raw_calls, list):
        for idx, item in enumerate(raw_calls):
            if not isinstance(item, dict):
                continue
            fn = item.get("function")
            if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
                continue
            call_id = str(item.get("id") or f"call_{idx + 1}")
            raw_args = fn.get("arguments")
            if isinstance(raw_args, dict):
                tool_calls.append(ToolCall(id=call_id, name=fn["name"], arguments=raw_args))
            elif isinstance(raw_args, str):
                try:
                    parsed = json.loads(raw_args) if raw_args.strip() else {}
                except ValueError:
                    tool_calls.append(ToolCall(
                        id=call_id,
                        name=fn["name"],
                        arguments=None,
                        parse_error="Tool arguments were not valid JSON.",
                    ))
                    continue
                if not isinstance(parsed, dict):
                    tool_calls.append(ToolCall(
                        id=call_id,
                        name=fn["name"],
                        arguments=None,
                        parse_error="Tool arguments must be a JSON object.",
                    ))
                else:
                    tool_calls.append(ToolCall(id=call_id, name=fn["name"], arguments=parsed))
            else:
                tool_calls.append(ToolCall(
                    id=call_id,
                    name=fn["name"],
                    arguments=None,
                    parse_error="Tool arguments were missing.",
                ))

    usage = payload.get("usage")
    if isinstance(usage, dict):
        in_tokens = _safe_int(usage, "prompt_tokens")
        out_tokens = _safe_int(usage, "completion_tokens")
    else:
        in_tokens, out_tokens = None, None

    stop_reason = first.get("finish_reason")
    return LLMResponse(
        text=text,
        tool_calls=tool_calls,
        input_tokens=in_tokens,
        output_tokens=out_tokens,
        elapsed_ms=elapsed_ms,
        stop_reason=stop_reason if isinstance(stop_reason, str) else None,
    )


def _parse_anthropic(payload: dict[str, Any], elapsed_ms: int) -> LLMResponse:
    if payload.get("type") != "message" or not isinstance(payload.get("content"), list):
        raise LLMError("The provider returned an unexpected response format.")

    text_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    for idx, block in enumerate(payload["content"]):
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif btype == "tool_use" and isinstance(block.get("name"), str):
            call_id = str(block.get("id") or f"toolu_{idx + 1}")
            raw_input = block.get("input")
            if isinstance(raw_input, dict):
                tool_calls.append(ToolCall(id=call_id, name=block["name"], arguments=raw_input))
            else:
                tool_calls.append(ToolCall(
                    id=call_id,
                    name=block["name"],
                    arguments=None,
                    parse_error="Tool input must be a JSON object.",
                ))

    usage = payload.get("usage")
    if isinstance(usage, dict):
        in_tokens = _safe_int(usage, "input_tokens")
        out_tokens = _safe_int(usage, "output_tokens")
    else:
        in_tokens, out_tokens = None, None

    stop_reason = payload.get("stop_reason")
    return LLMResponse(
        text="\n".join(part for part in text_parts if part),
        tool_calls=tool_calls,
        input_tokens=in_tokens,
        output_tokens=out_tokens,
        elapsed_ms=elapsed_ms,
        stop_reason=stop_reason if isinstance(stop_reason, str) else None,
    )


def chat_with_tools(
    *,
    provider: str,
    base_url: str,
    api_key: str | None,
    model: str,
    system_prompt: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    max_output_tokens: int = MAX_OUTPUT_TOKENS,
    temperature: float | None = None,
    timeout: float = 120.0,
) -> LLMResponse:
    url = connections.endpoint(provider, base_url)
    headers = {"Accept-Encoding": "identity"}
    if provider == "Anthropic":
        if not api_key:
            raise LLMError("Anthropic requires a configured API key.", sent=False)
        headers.update({"x-api-key": api_key, "anthropic-version": "2023-06-01"})
        body: dict[str, Any] = {
            "model": model,
            "system": system_prompt,
            "messages": _anthropic_messages(messages),
            "max_tokens": max_output_tokens,
        }
        if tools:
            body["tools"] = [
                {
                    "name": tool["name"],
                    "description": tool["description"],
                    "input_schema": tool["parameters"],
                }
                for tool in tools
            ]
        if temperature is not None:
            body["temperature"] = temperature
    else:
        if api_key:
            headers["Authorization"] = "Bearer " + api_key
        body = {
            "model": model,
            "messages": _openai_messages(system_prompt, messages),
        }
        body["max_completion_tokens" if provider == "OpenAI" else "max_tokens"] = max_output_tokens
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool["description"],
                        "parameters": tool["parameters"],
                    },
                }
                for tool in tools
            ]
        if temperature is not None:
            body["temperature"] = temperature

    started = time.monotonic()
    try:
        with httpx2.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            with client.stream("POST", url, headers=headers, json=body) as response:
                if not response.is_success:
                    raise LLMError(
                        f"Provider returned HTTP {response.status_code}. Check the endpoint, credentials, and model."
                    )
                raw = bytearray()
                for chunk in response.iter_raw():
                    raw.extend(chunk)
                    if len(raw) > MAX_RESPONSE_BYTES:
                        raise LLMError("Provider response exceeded the review response size limit.")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise LLMError("The provider returned an unexpected response format.")
    except LLMError:
        raise
    except httpx2.TimeoutException:
        raise LLMError("Model request timed out. Check the endpoint or retry.") from None
    except (httpx2.HTTPError, httpx2.InvalidURL, UnicodeError):
        raise LLMError("Could not reach the model provider. Check the endpoint and credentials.") from None
    except (ValueError, KeyError, IndexError, TypeError, RecursionError):
        raise LLMError("The provider returned an unexpected response format.") from None

    elapsed_ms = round((time.monotonic() - started) * 1000)
    if provider == "Anthropic":
        return _parse_anthropic(payload, elapsed_ms)
    return _parse_openai(payload, elapsed_ms)
