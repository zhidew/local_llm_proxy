from __future__ import annotations

import json
import os
import sys
import argparse
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


JsonDict = dict[str, Any]
EventLogger = Any


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def now_ts() -> int:
    return int(time.time())


def json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def coerce_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def join_url(base_url: str, path: str) -> str:
    return base_url.rstrip("/") + "/" + path.lstrip("/")


def load_dotenv_file(path: str | os.PathLike[str] = ".env") -> dict[str, str]:
    dotenv_path = Path(path)
    if not dotenv_path.exists():
        return {}

    values: dict[str, str] = {}
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        values[key] = value
    return values


def env_get(env: dict[str, str], key: str, default: str | None = None) -> str | None:
    value = env.get(key)
    return default if value is None or value == "" else value


def split_csv(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(part.strip() for part in value.split(",") if part.strip())


def parse_jsonish_object(value: str | None) -> JsonDict:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def parse_interaction_mode(value: str | None) -> tuple[str, str]:
    default_mode = ("response", "chat")
    if not value:
        return default_mode
    parts = [part.strip().lower() for part in value.split(":", 1)]
    if len(parts) != 2:
        return default_mode
    if parts[0] not in {"chat", "response"} or parts[1] not in {"chat", "response"}:
        return default_mode
    return parts[0], parts[1]


@dataclass(frozen=True)
class UpstreamRoute:
    route_id: str
    base_url: str
    chat_path: str = "/chat/completions"
    response_path: str = "/responses"
    models_path: str = "/models"
    api_key: str | None = None
    label: str | None = None
    models: tuple[str, ...] = ()
    extra_headers: JsonDict = field(default_factory=dict)
    limits: JsonDict = field(default_factory=dict)
    enabled: bool = True
    interaction_mode: str = "response:chat"

    @property
    def primary_model(self) -> str | None:
        return self.models[0] if self.models else None

    @property
    def input_api(self) -> str:
        return parse_interaction_mode(self.interaction_mode)[0]

    @property
    def output_api(self) -> str:
        return parse_interaction_mode(self.interaction_mode)[1]


@dataclass(frozen=True)
class ProxyConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    upstream_base_url: str = "http://127.0.0.1:11434/v1"
    upstream_chat_path: str = "/chat/completions"
    upstream_models_path: str = "/models"
    upstream_api_key: str | None = None
    request_timeout: float = 600.0
    default_model: str | None = None
    default_route_id: str | None = None
    routes: tuple[UpstreamRoute, ...] = ()
    debug: bool = False

    @classmethod
    def from_env(cls) -> "ProxyConfig":
        file_env = load_dotenv_file()
        merged_env = {**file_env, **os.environ}
        return cls.from_mapping(merged_env)

    @classmethod
    def from_mapping(cls, env: dict[str, str]) -> "ProxyConfig":
        default_model = env_get(env, "DEFAULT_MODEL")
        routes = load_routes_from_env(env, default_model=default_model)
        default_route_id = env_get(env, "DEFAULT_ROUTE")
        if not default_route_id and routes:
            default_route_id = routes[0].route_id
        primary_route = routes[0] if routes else None
        return cls(
            host=env_get(env, "PROXY_HOST", "127.0.0.1") or "127.0.0.1",
            port=int(env_get(env, "PROXY_PORT", "8765") or "8765"),
            upstream_base_url=(primary_route.base_url if primary_route else "http://127.0.0.1:11434/v1"),
            upstream_chat_path=(primary_route.chat_path if primary_route else "/chat/completions"),
            upstream_models_path=(primary_route.models_path if primary_route else "/models"),
            upstream_api_key=(primary_route.api_key if primary_route else None),
            request_timeout=float(env_get(env, "REQUEST_TIMEOUT", "600") or "600"),
            default_model=default_model,
            default_route_id=default_route_id,
            routes=routes,
            debug=(env_get(env, "DEBUG", "false") or "false").lower() in {"1", "true", "yes", "on"},
        )

    @classmethod
    def from_json_file(cls, path: str | os.PathLike[str]) -> "ProxyConfig":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        proxy = data.get("proxy") or {}
        routes_data = data.get("routes") or []
        routes: list[UpstreamRoute] = []
        for index, route_data in enumerate(routes_data):
            if not isinstance(route_data, dict):
                continue
            route_id = str(route_data.get("id") or f"route{index + 1}")
            base_url = str(route_data.get("baseUrl") or "").strip()
            if not base_url:
                continue
            model_ids = route_data.get("modelIds") or route_data.get("models") or route_data.get("modelId") or []
            if isinstance(model_ids, str):
                model_ids = [part.strip() for part in model_ids.split(",") if part.strip()]
            routes.append(
                UpstreamRoute(
                    route_id=route_id,
                    label=(str(route_data.get("label")).strip() if route_data.get("label") else None),
                    base_url=base_url,
                    chat_path=str(route_data.get("chatPath") or "/chat/completions"),
                    response_path=str(route_data.get("responsePath") or "/responses"),
                    models_path=str(route_data.get("modelsPath") or "/models"),
                    api_key=(str(route_data.get("apiKey")).strip() if route_data.get("apiKey") else None),
                    models=tuple(str(model).strip() for model in model_ids if str(model).strip()),
                    extra_headers=dict(route_data.get("headers") or {}),
                    limits=dict(route_data.get("limits") or {}),
                    enabled=bool(route_data.get("enabled", True)),
                    interaction_mode=str(route_data.get("interactionMode") or "response:chat"),
                )
            )

        default_route_id = proxy.get("defaultRoute") or proxy.get("defaultRouteId")
        if not default_route_id and routes:
            default_route_id = routes[0].route_id
        primary_route = routes[0] if routes else None
        return cls(
            host=str(proxy.get("host") or "127.0.0.1"),
            port=int(proxy.get("port") or 8765),
            upstream_base_url=(primary_route.base_url if primary_route else "http://127.0.0.1:11434/v1"),
            upstream_chat_path=(primary_route.chat_path if primary_route else "/chat/completions"),
            upstream_models_path=(primary_route.models_path if primary_route else "/models"),
            upstream_api_key=(primary_route.api_key if primary_route else None),
            request_timeout=float(proxy.get("requestTimeout") or 600),
            default_model=(str(proxy.get("defaultModel")).strip() if proxy.get("defaultModel") else None),
            default_route_id=(str(default_route_id).strip() if default_route_id else None),
            routes=tuple(routes),
            debug=bool(proxy.get("debug", False)),
        )


def load_routes_from_env(env: dict[str, str], default_model: str | None) -> tuple[UpstreamRoute, ...]:
    route_ids: list[str] = []
    for key in env:
        if key.startswith("ROUTE__"):
            parts = key.split("__", 2)
            if len(parts) == 3 and parts[1] and parts[1] not in route_ids:
                route_ids.append(parts[1])

    routes: list[UpstreamRoute] = []
    if route_ids:
        for route_id in route_ids:
            prefix = f"ROUTE__{route_id}__"
            base_url = env_get(env, f"{prefix}BASE_URL")
            if not base_url:
                continue
            route = UpstreamRoute(
                route_id=route_id,
                label=env_get(env, f"{prefix}LABEL"),
                base_url=base_url,
                chat_path=env_get(env, f"{prefix}CHAT_PATH", "/chat/completions") or "/chat/completions",
                response_path=env_get(env, f"{prefix}RESPONSE_PATH", "/responses") or "/responses",
                models_path=env_get(env, f"{prefix}MODELS_PATH", "/models") or "/models",
                api_key=env_get(env, f"{prefix}API_KEY"),
                models=split_csv(env_get(env, f"{prefix}MODELS")),
                extra_headers=parse_jsonish_object(env_get(env, f"{prefix}HEADERS_JSON")),
                limits=parse_jsonish_object(env_get(env, f"{prefix}LIMITS_JSON")),
                enabled=(env_get(env, f"{prefix}ENABLED", "true") or "true").lower() in {"1", "true", "yes", "on"},
                interaction_mode=env_get(env, f"{prefix}INTERACTION_MODE", "response:chat") or "response:chat",
            )
            routes.append(route)
        if routes:
            return tuple(routes)

    legacy_models = split_csv(default_model)
    return (
        UpstreamRoute(
            route_id="default",
            base_url=env_get(env, "UPSTREAM_BASE_URL", "http://127.0.0.1:11434/v1") or "http://127.0.0.1:11434/v1",
            chat_path=env_get(env, "UPSTREAM_CHAT_PATH", "/chat/completions") or "/chat/completions",
            response_path=env_get(env, "UPSTREAM_RESPONSE_PATH", "/responses") or "/responses",
            models_path=env_get(env, "UPSTREAM_MODELS_PATH", "/models") or "/models",
            api_key=env_get(env, "UPSTREAM_API_KEY"),
            models=legacy_models,
            extra_headers=parse_jsonish_object(env_get(env, "UPSTREAM_HEADERS_JSON")),
            limits=parse_jsonish_object(env_get(env, "UPSTREAM_LIMITS_JSON")),
            interaction_mode=env_get(env, "INTERACTION_MODE", "response:chat") or "response:chat",
        ),
    )


def route_for_model(config: ProxyConfig, model_name: str | None) -> UpstreamRoute:
    enabled_routes = tuple(route for route in config.routes if route.enabled)
    if not enabled_routes:
        raise ProxyError(500, "No upstream routes configured")

    if model_name:
        lowered_model = model_name.lower()
        for route in enabled_routes:
            if any(candidate.lower() == lowered_model for candidate in route.models):
                return route

    if config.default_route_id:
        for route in enabled_routes:
            if route.route_id == config.default_route_id:
                return route

    return enabled_routes[0]


def route_for_request(config: ProxyConfig, model_name: str | None, incoming_api: str) -> UpstreamRoute:
    enabled_routes = tuple(route for route in config.routes if route.enabled and route.input_api == incoming_api)
    if not enabled_routes:
        raise ProxyError(500, f"No enabled routes configured for incoming `{incoming_api}` requests")

    if model_name:
        lowered_model = model_name.lower()
        for route in enabled_routes:
            if any(candidate.lower() == lowered_model for candidate in route.models):
                return route

    if config.default_route_id:
        for route in enabled_routes:
            if route.route_id == config.default_route_id:
                return route

    return enabled_routes[0]


def list_configured_models(config: ProxyConfig) -> list[JsonDict]:
    seen: set[str] = set()
    models: list[JsonDict] = []
    for route in config.routes:
        if not route.enabled:
            continue
        for model_name in route.models:
            lowered = model_name.lower()
            if lowered in seen:
                continue
            seen.add(lowered)
            models.append(
                {
                    "id": model_name,
                    "object": "model",
                    "owned_by": route.route_id,
                }
            )
    return models


class ResponseStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._responses: dict[str, JsonDict] = {}

    def save(self, response_id: str, record: JsonDict) -> None:
        with self._lock:
            self._responses[response_id] = record

    def get(self, response_id: str) -> JsonDict | None:
        with self._lock:
            return self._responses.get(response_id)


class ProxyError(Exception):
    def __init__(self, status_code: int, message: str, details: Any | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.details = details

    def to_openai_error(self) -> JsonDict:
        payload: JsonDict = {"message": self.message, "type": "invalid_request_error"}
        if self.details is not None:
            payload["details"] = self.details
        return {"error": payload}


def normalize_json_string(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def normalize_content_part(part: Any, role: str) -> JsonDict:
    if isinstance(part, str):
        part_type = "output_text" if role == "assistant" else "input_text"
        return {"type": part_type, "text": part}
    if not isinstance(part, dict):
        return {"type": "input_text", "text": coerce_to_text(part)}

    part_type = part.get("type") or ("output_text" if role == "assistant" else "input_text")
    if part_type in {"input_text", "output_text", "text"}:
        return {"type": part_type, "text": coerce_to_text(part.get("text"))}
    if part_type in {"input_image", "image"}:
        url = part.get("image_url") or part.get("url") or "[image]"
        return {"type": part_type, "image_url": url}
    if part_type in {"input_file", "file"}:
        file_id = part.get("file_id") or part.get("filename") or "[file]"
        return {"type": part_type, "file_id": file_id}
    if part_type in {"refusal", "output_refusal"}:
        text = part.get("refusal") or part.get("text") or ""
        return {"type": part_type, "text": coerce_to_text(text)}
    return part


def normalize_content_parts(content: Any, role: str) -> list[JsonDict]:
    if content is None:
        return []
    if isinstance(content, str):
        part_type = "output_text" if role == "assistant" else "input_text"
        return [{"type": part_type, "text": content}]
    if isinstance(content, dict):
        return [normalize_content_part(content, role=role)]
    if isinstance(content, list):
        return [normalize_content_part(part, role=role) for part in content]
    return [{"type": "input_text", "text": coerce_to_text(content)}]


def normalize_input_item(item: Any) -> JsonDict:
    if not isinstance(item, dict):
        raise ProxyError(400, "Each `input` item must be a string or object")

    if "type" not in item and "role" in item:
        message_item = dict(item)
        message_item["type"] = "message"
        return normalize_input_item(message_item)

    item_type = item.get("type")
    if item_type == "message":
        role = item.get("role", "user")
        return {
            "type": "message",
            "role": role,
            "content": normalize_content_parts(item.get("content"), role=role),
        }
    if item_type == "function_call":
        return {
            "type": "function_call",
            "call_id": item.get("call_id") or item.get("id") or new_id("call"),
            "name": item.get("name") or item.get("function", {}).get("name"),
            "arguments": normalize_json_string(
                item.get("arguments") or item.get("function", {}).get("arguments") or "{}"
            ),
        }
    if item_type == "function_call_output":
        return {
            "type": "function_call_output",
            "call_id": item.get("call_id"),
            "output": coerce_to_text(item.get("output")),
        }
    return item


def normalize_request_input(raw_input: Any) -> list[JsonDict]:
    if raw_input is None:
        return []
    if isinstance(raw_input, str):
        return [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": raw_input}],
            }
        ]
    if isinstance(raw_input, dict):
        return [normalize_input_item(raw_input)]
    if isinstance(raw_input, list):
        normalized: list[JsonDict] = []
        for item in raw_input:
            if isinstance(item, str):
                normalized.append(
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": item}],
                    }
                )
            else:
                normalized.append(normalize_input_item(item))
        return normalized
    raise ProxyError(400, "Unsupported `input` payload", {"input_type": type(raw_input).__name__})


def flatten_text_content(parts: Any) -> str:
    if isinstance(parts, str):
        return parts
    if not isinstance(parts, list):
        return coerce_to_text(parts)

    chunks: list[str] = []
    for part in parts:
        if isinstance(part, str):
            chunks.append(part)
            continue
        if not isinstance(part, dict):
            chunks.append(coerce_to_text(part))
            continue
        part_type = part.get("type")
        if part_type in {"input_text", "output_text", "text"}:
            chunks.append(coerce_to_text(part.get("text")))
        elif part_type in {"refusal", "output_refusal"}:
            chunks.append(coerce_to_text(part.get("refusal") or part.get("text")))
        elif part_type in {"input_image", "image"}:
            chunks.append("[image omitted]")
        elif part_type in {"input_file", "file"}:
            chunks.append("[file omitted]")
    return "".join(chunks)


def items_to_chat_messages(items: list[JsonDict], instructions: str | None = None) -> list[JsonDict]:
    messages: list[JsonDict] = []
    if instructions:
        messages.append({"role": "system", "content": instructions})

    pending_tool_calls: list[JsonDict] = []
    for item in items:
        item_type = item.get("type")
        if item_type == "function_call":
            pending_tool_calls.append(
                {
                    "id": item.get("call_id") or new_id("call"),
                    "type": "function",
                    "function": {
                        "name": item.get("name") or "tool",
                        "arguments": normalize_json_string(item.get("arguments") or "{}"),
                    },
                }
            )
            continue

        if pending_tool_calls:
            messages.append({"role": "assistant", "content": "", "tool_calls": pending_tool_calls})
            pending_tool_calls = []

        if item_type == "function_call_output":
            call_id = item.get("call_id")
            if not call_id:
                raise ProxyError(400, "`function_call_output` items require `call_id`")
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": coerce_to_text(item.get("output")),
                }
            )
            continue

        if item_type == "message":
            role = item.get("role", "user")
            chat_role = "system" if role in {"developer", "system"} else role
            content = flatten_text_content(item.get("content", []))
            if chat_role == "assistant" or content:
                messages.append({"role": chat_role, "content": content})
            continue

    if pending_tool_calls:
        messages.append({"role": "assistant", "content": "", "tool_calls": pending_tool_calls})
    return messages


def responses_tools_to_chat_tools(tools: Any) -> list[JsonDict]:
    if not isinstance(tools, list):
        return []

    translated: list[JsonDict] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") != "function":
            continue

        function_def = tool["function"] if isinstance(tool.get("function"), dict) else tool
        name = function_def.get("name")
        if not name:
            continue

        translated.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": function_def.get("description", ""),
                    "parameters": function_def.get(
                        "parameters",
                        {"type": "object", "properties": {}, "additionalProperties": True},
                    ),
                },
            }
        )
    return translated


def responses_tool_choice_to_chat(tool_choice: Any) -> Any:
    if isinstance(tool_choice, str):
        return tool_choice
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        name = tool_choice.get("name") or tool_choice.get("function", {}).get("name")
        if name:
            return {"type": "function", "function": {"name": name}}
    return None


def responses_text_format_to_chat_response_format(text_config: Any) -> JsonDict | None:
    if not isinstance(text_config, dict):
        return None
    format_config = text_config.get("format")
    if not isinstance(format_config, dict):
        return None

    format_type = format_config.get("type")
    if format_type == "json_object":
        return {"type": "json_object"}
    if format_type == "json_schema":
        payload: JsonDict = {"type": "json_schema", "json_schema": {}}
        if "name" in format_config:
            payload["json_schema"]["name"] = format_config["name"]
        if "schema" in format_config:
            payload["json_schema"]["schema"] = format_config["schema"]
        if "strict" in format_config:
            payload["json_schema"]["strict"] = format_config["strict"]
        return payload
    return None


def build_chat_request(
    body: JsonDict,
    conversation_items: list[JsonDict],
    config: ProxyConfig,
    route: UpstreamRoute,
) -> JsonDict:
    payload: JsonDict = {
        "model": body.get("model") or config.default_model or route.primary_model,
        "messages": items_to_chat_messages(conversation_items, instructions=body.get("instructions")),
        "stream": bool(body.get("stream")),
    }

    if not payload["model"]:
        raise ProxyError(400, "No model provided. Set `model` in the request or `DEFAULT_MODEL` in env.")

    passthrough_fields = (
        "temperature",
        "top_p",
        "presence_penalty",
        "frequency_penalty",
        "parallel_tool_calls",
        "stop",
        "user",
        "seed",
    )
    for field in passthrough_fields:
        if field in body:
            payload[field] = body[field]

    if "max_output_tokens" in body:
        payload["max_tokens"] = body["max_output_tokens"]
    elif route.limits.get("defaultMaxOutputTokens") is not None:
        payload["max_tokens"] = route.limits["defaultMaxOutputTokens"]

    route_max_output_tokens = route.limits.get("maxOutputTokens")
    if route_max_output_tokens is not None and payload.get("max_tokens") is not None:
        try:
            payload["max_tokens"] = min(int(payload["max_tokens"]), int(route_max_output_tokens))
        except (TypeError, ValueError):
            pass

    chat_tools = responses_tools_to_chat_tools(body.get("tools"))
    if chat_tools:
        payload["tools"] = chat_tools

    tool_choice = responses_tool_choice_to_chat(body.get("tool_choice"))
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice

    response_format = responses_text_format_to_chat_response_format(body.get("text"))
    if response_format is not None:
        payload["response_format"] = response_format

    return payload


def chat_messages_to_response_input(messages: Any) -> tuple[list[JsonDict], str | None]:
    if not isinstance(messages, list):
        raise ProxyError(400, "`messages` must be a list")

    input_items: list[JsonDict] = []
    instruction_parts: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user")
        content = message.get("content", "")
        if role in {"system", "developer"}:
            text = coerce_to_text(content)
            if text:
                instruction_parts.append(text)
            continue
        if role == "tool":
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": message.get("tool_call_id"),
                    "output": coerce_to_text(content),
                }
            )
            continue
        if role == "assistant" and message.get("tool_calls"):
            for tool_call in message.get("tool_calls") or []:
                function_block = tool_call.get("function") or {}
                input_items.append(
                    {
                        "type": "function_call",
                        "call_id": tool_call.get("id") or new_id("call"),
                        "name": function_block.get("name") or "tool",
                        "arguments": normalize_json_string(function_block.get("arguments") or "{}"),
                    }
                )
            assistant_text = coerce_to_text(content)
            if assistant_text:
                input_items.append(
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": assistant_text}],
                    }
                )
            continue
        item_role = "assistant" if role == "assistant" else "user"
        input_items.append(
            {
                "type": "message",
                "role": item_role,
                "content": normalize_content_parts(content, role=item_role),
            }
        )

    instructions = "\n\n".join(part for part in instruction_parts if part).strip() or None
    return input_items, instructions


def chat_tools_to_response_tools(tools: Any) -> list[JsonDict]:
    if not isinstance(tools, list):
        return []
    translated: list[JsonDict] = []
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            continue
        function_block = tool.get("function") or {}
        name = function_block.get("name")
        if not name:
            continue
        translated.append(
            {
                "type": "function",
                "name": name,
                "description": function_block.get("description", ""),
                "parameters": function_block.get(
                    "parameters",
                    {"type": "object", "properties": {}, "additionalProperties": True},
                ),
            }
        )
    return translated


def chat_tool_choice_to_response(tool_choice: Any) -> Any:
    if isinstance(tool_choice, str):
        return tool_choice
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        function_block = tool_choice.get("function") or {}
        name = function_block.get("name")
        if name:
            return {"type": "function", "name": name}
    return None


def chat_response_format_to_responses_text(response_format: Any) -> JsonDict | None:
    if not isinstance(response_format, dict):
        return None
    format_type = response_format.get("type")
    if format_type == "json_object":
        return {"format": {"type": "json_object"}}
    if format_type == "json_schema":
        schema_block = response_format.get("json_schema") or {}
        return {
            "format": {
                "type": "json_schema",
                "name": schema_block.get("name"),
                "schema": schema_block.get("schema"),
                "strict": schema_block.get("strict"),
            }
        }
    return None


def build_responses_request_from_chat(body: JsonDict, config: ProxyConfig, route: UpstreamRoute) -> JsonDict:
    input_items, instructions = chat_messages_to_response_input(body.get("messages"))
    payload: JsonDict = {
        "model": body.get("model") or config.default_model or route.primary_model,
        "input": input_items,
        "stream": bool(body.get("stream")),
    }
    if not payload["model"]:
        raise ProxyError(400, "No model provided. Set `model` in the request or configuration.")

    if instructions:
        payload["instructions"] = instructions

    passthrough_fields = (
        "temperature",
        "top_p",
        "presence_penalty",
        "frequency_penalty",
        "user",
        "seed",
    )
    for field in passthrough_fields:
        if field in body:
            payload[field] = body[field]

    if "max_tokens" in body:
        payload["max_output_tokens"] = body["max_tokens"]

    response_tools = chat_tools_to_response_tools(body.get("tools"))
    if response_tools:
        payload["tools"] = response_tools

    tool_choice = chat_tool_choice_to_response(body.get("tool_choice"))
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice

    text_config = chat_response_format_to_responses_text(body.get("response_format"))
    if text_config is not None:
        payload["text"] = text_config

    return payload


def make_message_output_item(text: str, item_id: str | None = None) -> JsonDict:
    return {
        "id": item_id or new_id("msg"),
        "type": "message",
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def make_function_call_output_item(tool_call: JsonDict, item_id: str | None = None) -> JsonDict:
    function_block = tool_call.get("function", {})
    return {
        "id": item_id or new_id("fc"),
        "type": "function_call",
        "status": "completed",
        "call_id": tool_call.get("id") or new_id("call"),
        "name": function_block.get("name") or "tool",
        "arguments": normalize_json_string(function_block.get("arguments") or "{}"),
    }


def chat_message_to_response_output(chat_message: JsonDict) -> tuple[list[JsonDict], str]:
    output_items: list[JsonDict] = []
    output_text = ""

    for tool_call in chat_message.get("tool_calls") or []:
        output_items.append(make_function_call_output_item(tool_call))

    content = chat_message.get("content")
    if isinstance(content, list):
        output_text = "".join(
            coerce_to_text(part.get("text") if isinstance(part, dict) else part)
            for part in content
        )
    else:
        output_text = coerce_to_text(content)

    if output_text or not output_items:
        output_items.append(make_message_output_item(output_text))
    return output_items, output_text


def build_usage(chat_usage: JsonDict | None) -> JsonDict:
    chat_usage = chat_usage or {}
    input_tokens = int(chat_usage.get("prompt_tokens") or 0)
    output_tokens = int(chat_usage.get("completion_tokens") or 0)
    total_tokens = int(chat_usage.get("total_tokens") or (input_tokens + output_tokens))
    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": total_tokens,
    }


def build_response_object(
    *,
    response_id: str,
    body: JsonDict,
    upstream_payload: JsonDict,
    output_items: list[JsonDict],
    output_text: str,
) -> JsonDict:
    return {
        "id": response_id,
        "object": "response",
        "created_at": now_ts(),
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "instructions": body.get("instructions"),
        "max_output_tokens": body.get("max_output_tokens"),
        "metadata": body.get("metadata") or {},
        "model": upstream_payload.get("model") or body.get("model"),
        "output": output_items,
        "output_text": output_text,
        "parallel_tool_calls": bool(body.get("parallel_tool_calls", True)),
        "previous_response_id": body.get("previous_response_id"),
        "store": bool(body.get("store", True)),
        "temperature": body.get("temperature"),
        "text": body.get("text") or {"format": {"type": "text"}},
        "tool_choice": body.get("tool_choice", "auto"),
        "tools": body.get("tools") or [],
        "top_p": body.get("top_p"),
        "truncation": body.get("truncation", "disabled"),
        "usage": build_usage(upstream_payload.get("usage")),
        "user": body.get("user"),
        "upstream_id": upstream_payload.get("id"),
    }


def response_output_to_chat_message(output_items: list[JsonDict], output_text: str) -> JsonDict:
    tool_calls: list[JsonDict] = []
    content = output_text
    for item in output_items:
        if item.get("type") == "function_call":
            tool_calls.append(
                {
                    "id": item.get("call_id") or new_id("call"),
                    "type": "function",
                    "function": {
                        "name": item.get("name") or "tool",
                        "arguments": normalize_json_string(item.get("arguments") or "{}"),
                    },
                }
            )
    message: JsonDict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return message


def responses_usage_to_chat_usage(usage: JsonDict | None) -> JsonDict:
    usage = usage or {}
    return {
        "prompt_tokens": int(usage.get("input_tokens") or 0),
        "completion_tokens": int(usage.get("output_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or 0),
    }


def response_to_chat_completion(response_payload: JsonDict) -> JsonDict:
    output_items = response_payload.get("output") or []
    output_text = coerce_to_text(response_payload.get("output_text"))
    tool_calls = [item for item in output_items if item.get("type") == "function_call"]
    finish_reason = "tool_calls" if tool_calls else "stop"
    message = response_output_to_chat_message(output_items, output_text)
    return {
        "id": response_payload.get("id") or new_id("chatcmpl"),
        "object": "chat.completion",
        "created": int(response_payload.get("created_at") or now_ts()),
        "model": response_payload.get("model"),
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": responses_usage_to_chat_usage(response_payload.get("usage")),
    }


def response_items_to_input_items(output_items: list[JsonDict]) -> list[JsonDict]:
    items: list[JsonDict] = []
    for item in output_items:
        if item.get("type") == "message":
            items.append(
                {
                    "type": "message",
                    "role": item.get("role", "assistant"),
                    "content": item.get("content", []),
                }
            )
        elif item.get("type") == "function_call":
            items.append(
                {
                    "type": "function_call",
                    "call_id": item.get("call_id"),
                    "name": item.get("name"),
                    "arguments": item.get("arguments", "{}"),
                }
            )
    return items


def read_json_response(response: Any) -> JsonDict:
    return json.loads(response.read().decode("utf-8"))


def extract_bearer_token(headers: JsonDict) -> str | None:
    authorization = headers.get("Authorization") or headers.get("authorization")
    if not authorization:
        return None
    return authorization


def make_upstream_headers(route: UpstreamRoute, request_headers: JsonDict, stream: bool) -> JsonDict:
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
    }
    auth_value = route.api_key
    if auth_value:
        headers["Authorization"] = auth_value if auth_value.lower().startswith("bearer ") else f"Bearer {auth_value}"
    else:
        forwarded_auth = extract_bearer_token(request_headers)
        if forwarded_auth:
            headers["Authorization"] = forwarded_auth
    for key, value in route.extra_headers.items():
        headers[str(key)] = str(value)
    return headers


def open_upstream_json(
    *,
    config: ProxyConfig,
    route: UpstreamRoute,
    request_headers: JsonDict,
    path: str,
    method: str,
    payload: JsonDict | None = None,
    stream: bool = False,
) -> Any:
    headers = make_upstream_headers(route, request_headers, stream=stream)
    request = urllib.request.Request(
        url=join_url(route.base_url, path),
        data=json_bytes(payload) if payload is not None else None,
        headers=headers,
        method=method,
    )
    timeout = config.request_timeout
    try:
        if route.limits.get("requestTimeout") is not None:
            timeout = float(route.limits["requestTimeout"])
    except (TypeError, ValueError):
        timeout = config.request_timeout
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raw_body = exc.read()
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except Exception:
            parsed = {"error": {"message": raw_body.decode("utf-8", errors="replace")}}
        message = parsed.get("error", {}).get("message") or f"Upstream HTTP {exc.code}"
        raise ProxyError(exc.code, message, parsed) from exc
    except urllib.error.URLError as exc:
        raise ProxyError(502, f"Could not reach upstream: {exc.reason}") from exc


class StreamingBridge:
    def __init__(
        self,
        *,
        handler: "ProxyHandler",
        body: JsonDict,
        conversation_items: list[JsonDict],
        upstream_response: Any,
        route: UpstreamRoute,
    ) -> None:
        self.handler = handler
        self.body = body
        self.conversation_items = conversation_items
        self.upstream_response = upstream_response
        self.route = route
        self.started_at = time.time()

        self.response_id = new_id("resp")
        self.created_at = now_ts()
        self.model = body.get("model")
        self.sequence_number = 1

        self.message_item_id: str | None = None
        self.message_output_index: int | None = None
        self.message_text_parts: list[str] = []

        self.tool_items: dict[int, JsonDict] = {}
        self.tool_output_indices: dict[int, int] = {}
        self.next_non_tool_output_index = 0
        self.final_usage: JsonDict | None = None
        self.upstream_id: str | None = None

    def run(self) -> None:
        self._send_event(
            "response.created",
            {
                "type": "response.created",
                "sequence_number": self._next_sequence(),
                "response": self._partial_response(status="in_progress"),
            },
        )
        try:
            self._consume_upstream_events()
            self._finalize_stream()
        except ProxyError as exc:
            self._send_event(
                "error",
                {
                    "type": "error",
                    "sequence_number": self._next_sequence(),
                    "error": exc.to_openai_error()["error"],
                },
            )
        finally:
            try:
                self.upstream_response.close()
            except Exception:
                pass

    def _consume_upstream_events(self) -> None:
        data_lines: list[str] = []
        for raw_line in self.upstream_response:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                if data_lines:
                    payload = "\n".join(data_lines)
                    data_lines = []
                    self._handle_sse_data(payload)
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines:
            self._handle_sse_data("\n".join(data_lines))

    def _handle_sse_data(self, payload: str) -> None:
        if payload == "[DONE]":
            return
        try:
            chunk = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ProxyError(502, "Upstream returned invalid SSE JSON", payload) from exc

        self.upstream_id = chunk.get("id") or self.upstream_id
        self.model = chunk.get("model") or self.model
        if "usage" in chunk:
            self.final_usage = chunk.get("usage")

        choices = chunk.get("choices") or []
        if not choices:
            return

        delta = choices[0].get("delta") or {}
        for tool_call_delta in delta.get("tool_calls") or []:
            self._handle_tool_call_delta(tool_call_delta)

        content_delta = delta.get("content")
        if content_delta:
            self._handle_content_delta(content_delta)

    def _handle_content_delta(self, delta_text: str) -> None:
        if self.message_item_id is None:
            self.message_item_id = new_id("msg")
            self.message_output_index = self._allocate_non_tool_output_index()
            self._send_event(
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "sequence_number": self._next_sequence(),
                    "output_index": self.message_output_index,
                    "item": {
                        "id": self.message_item_id,
                        "type": "message",
                        "status": "in_progress",
                        "role": "assistant",
                        "content": [],
                    },
                },
            )
            self._send_event(
                "response.content_part.added",
                {
                    "type": "response.content_part.added",
                    "sequence_number": self._next_sequence(),
                    "item_id": self.message_item_id,
                    "output_index": self.message_output_index,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []},
                },
            )

        self.message_text_parts.append(delta_text)
        self._send_event(
            "response.output_text.delta",
            {
                "type": "response.output_text.delta",
                "sequence_number": self._next_sequence(),
                "item_id": self.message_item_id,
                "output_index": self.message_output_index,
                "content_index": 0,
                "delta": delta_text,
            },
        )

    def _handle_tool_call_delta(self, tool_call_delta: JsonDict) -> None:
        index = int(tool_call_delta.get("index") or 0)
        tool_item = self.tool_items.get(index)
        if tool_item is None:
            tool_item = {
                "id": new_id("fc"),
                "type": "function_call",
                "status": "in_progress",
                "arguments": "",
                "call_id": tool_call_delta.get("id") or new_id("call"),
                "name": "",
            }
            self.tool_items[index] = tool_item
            self.tool_output_indices[index] = index
            self._send_event(
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "sequence_number": self._next_sequence(),
                    "output_index": self.tool_output_indices[index],
                    "item": dict(tool_item),
                },
            )

        function_block = tool_call_delta.get("function") or {}
        if function_block.get("name"):
            tool_item["name"] = function_block["name"]
        if tool_call_delta.get("id"):
            tool_item["call_id"] = tool_call_delta["id"]

        arguments_delta = function_block.get("arguments")
        if arguments_delta:
            tool_item["arguments"] += arguments_delta
            self._send_event(
                "response.function_call_arguments.delta",
                {
                    "type": "response.function_call_arguments.delta",
                    "sequence_number": self._next_sequence(),
                    "item_id": tool_item["id"],
                    "output_index": self.tool_output_indices[index],
                    "delta": arguments_delta,
                },
            )

    def _finalize_stream(self) -> None:
        output_items: list[tuple[int, JsonDict]] = []
        for index, tool_item in sorted(self.tool_items.items()):
            tool_item["status"] = "completed"
            output_index = self.tool_output_indices[index]
            completed_item = dict(tool_item)
            self._send_event(
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "sequence_number": self._next_sequence(),
                    "output_index": output_index,
                    "item": completed_item,
                },
            )
            output_items.append((output_index, completed_item))

        output_text = "".join(self.message_text_parts)
        if self.message_item_id is not None:
            self._send_event(
                "response.output_text.done",
                {
                    "type": "response.output_text.done",
                    "sequence_number": self._next_sequence(),
                    "item_id": self.message_item_id,
                    "output_index": self.message_output_index,
                    "content_index": 0,
                    "text": output_text,
                },
            )
            message_item = make_message_output_item(output_text, item_id=self.message_item_id)
            self._send_event(
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "sequence_number": self._next_sequence(),
                    "output_index": self.message_output_index,
                    "item": message_item,
                },
            )
            output_items.append((self.message_output_index or 0, message_item))

        ordered_output = [item for _, item in sorted(output_items, key=lambda pair: pair[0])]
        final_response = {
            "id": self.response_id,
            "object": "response",
            "created_at": self.created_at,
            "status": "completed",
            "error": None,
            "incomplete_details": None,
            "instructions": self.body.get("instructions"),
            "max_output_tokens": self.body.get("max_output_tokens"),
            "metadata": self.body.get("metadata") or {},
            "model": self.model or self.body.get("model"),
            "output": ordered_output,
            "output_text": output_text,
            "parallel_tool_calls": bool(self.body.get("parallel_tool_calls", True)),
            "previous_response_id": self.body.get("previous_response_id"),
            "store": bool(self.body.get("store", True)),
            "temperature": self.body.get("temperature"),
            "text": self.body.get("text") or {"format": {"type": "text"}},
            "tool_choice": self.body.get("tool_choice", "auto"),
            "tools": self.body.get("tools") or [],
            "top_p": self.body.get("top_p"),
            "truncation": self.body.get("truncation", "disabled"),
            "usage": build_usage(self.final_usage),
            "user": self.body.get("user"),
            "upstream_id": self.upstream_id,
        }

        self.handler.server.response_store.save(
            self.response_id,
            {
                "response": final_response,
                "input_items": list(self.body.get("_normalized_input_items", [])),
                "conversation_items": self.conversation_items + response_items_to_input_items(ordered_output),
            },
        )
        self.handler.server.emit_event(
            "info",
            "route.stream_completed",
            route_id=self.route.route_id,
            route_label=self.route.label,
            model=final_response.get("model"),
            duration_ms=int((time.time() - self.started_at) * 1000),
            output_text_preview=output_text[:160],
        )
        self._send_event(
            "response.completed",
            {
                "type": "response.completed",
                "sequence_number": self._next_sequence(),
                "response": final_response,
            },
        )

    def _allocate_non_tool_output_index(self) -> int:
        if self.tool_output_indices:
            candidate = max(self.tool_output_indices.values()) + 1
            self.next_non_tool_output_index = max(self.next_non_tool_output_index, candidate)
        output_index = self.next_non_tool_output_index
        self.next_non_tool_output_index += 1
        return output_index

    def _partial_response(self, status: str) -> JsonDict:
        return {
            "id": self.response_id,
            "object": "response",
            "created_at": self.created_at,
            "status": status,
            "error": None,
            "incomplete_details": None,
            "instructions": self.body.get("instructions"),
            "max_output_tokens": self.body.get("max_output_tokens"),
            "metadata": self.body.get("metadata") or {},
            "model": self.model or self.body.get("model"),
            "output": [],
            "parallel_tool_calls": bool(self.body.get("parallel_tool_calls", True)),
            "previous_response_id": self.body.get("previous_response_id"),
            "store": bool(self.body.get("store", True)),
            "temperature": self.body.get("temperature"),
            "text": self.body.get("text") or {"format": {"type": "text"}},
            "tool_choice": self.body.get("tool_choice", "auto"),
            "tools": self.body.get("tools") or [],
            "top_p": self.body.get("top_p"),
            "truncation": self.body.get("truncation", "disabled"),
            "usage": build_usage(None),
            "user": self.body.get("user"),
        }

    def _send_event(self, event_name: str, payload: JsonDict) -> None:
        self.handler.wfile.write(f"event: {event_name}\n".encode("utf-8"))
        self.handler.wfile.write(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.handler.wfile.flush()

    def _next_sequence(self) -> int:
        value = self.sequence_number
        self.sequence_number += 1
        return value


class ResponseToChatStreamingBridge:
    def __init__(self, handler: "ProxyHandler", upstream_response: Any) -> None:
        self.handler = handler
        self.upstream_response = upstream_response
        self.response_id: str | None = None
        self.model: str | None = None
        self.created = now_ts()
        self.tool_items: dict[str, JsonDict] = {}
        self.tool_order: list[str] = []
        self.saw_tool_calls = False

    def run(self) -> None:
        data_lines: list[str] = []
        try:
            for raw_line in self.upstream_response:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    if data_lines:
                        self._handle_sse_data("\n".join(data_lines))
                        data_lines = []
                    continue
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if data_lines:
                self._handle_sse_data("\n".join(data_lines))
        finally:
            try:
                self.upstream_response.close()
            except Exception:
                pass
        self._write_done()

    def _handle_sse_data(self, payload: str) -> None:
        if payload == "[DONE]":
            return
        event = json.loads(payload)
        event_type = event.get("type")
        response_block = event.get("response") or {}
        self.response_id = response_block.get("id") or self.response_id or event.get("response_id") or new_id("chatcmpl")
        self.model = response_block.get("model") or self.model

        if event_type == "response.output_text.delta":
            self._write_chunk({"content": event.get("delta", "")}, finish_reason=None)
            return

        if event_type == "response.output_item.added":
            item = event.get("item") or {}
            if item.get("type") == "function_call":
                item_id = item.get("id") or new_id("fc")
                self.saw_tool_calls = True
                self.tool_items[item_id] = {
                    "index": len(self.tool_order),
                    "id": item.get("call_id") or new_id("call"),
                    "name": item.get("name") or "",
                    "arguments": item.get("arguments") or "",
                }
                self.tool_order.append(item_id)
                delta: JsonDict = {
                    "tool_calls": [
                        {
                            "index": self.tool_items[item_id]["index"],
                            "id": self.tool_items[item_id]["id"],
                            "type": "function",
                            "function": {
                                "name": self.tool_items[item_id]["name"],
                                "arguments": "",
                            },
                        }
                    ]
                }
                self._write_chunk(delta, finish_reason=None)
            return

        if event_type == "response.function_call_arguments.delta":
            item_id = event.get("item_id")
            tool_item = self.tool_items.get(item_id)
            if not tool_item:
                return
            arguments_delta = event.get("delta", "")
            tool_item["arguments"] += arguments_delta
            self._write_chunk(
                {
                    "tool_calls": [
                        {
                            "index": tool_item["index"],
                            "function": {"arguments": arguments_delta},
                        }
                    ]
                },
                finish_reason=None,
            )
            return

        if event_type == "response.completed":
            finish_reason = "tool_calls" if self.saw_tool_calls else "stop"
            self._write_chunk({}, finish_reason=finish_reason)

    def _write_chunk(self, delta: JsonDict, finish_reason: str | None) -> None:
        payload = {
            "id": self.response_id or new_id("chatcmpl"),
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        self.handler.wfile.write(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.handler.wfile.flush()

    def _write_done(self) -> None:
        self.handler.wfile.write(b"data: [DONE]\n\n")
        self.handler.wfile.flush()


class ProxyHTTPServer(ThreadingHTTPServer):
    def __init__(self, server_address: tuple[str, int], config: ProxyConfig, event_logger: EventLogger | None = None):
        if not config.routes:
            fallback_route = UpstreamRoute(
                route_id=config.default_route_id or "default",
                base_url=config.upstream_base_url,
                chat_path=config.upstream_chat_path,
                models_path=config.upstream_models_path,
                api_key=config.upstream_api_key,
                models=split_csv(config.default_model),
            )
            config = ProxyConfig(
                host=config.host,
                port=config.port,
                upstream_base_url=config.upstream_base_url,
                upstream_chat_path=config.upstream_chat_path,
                upstream_models_path=config.upstream_models_path,
                upstream_api_key=config.upstream_api_key,
                request_timeout=config.request_timeout,
                default_model=config.default_model,
                default_route_id=config.default_route_id or "default",
                routes=(fallback_route,),
            )
        super().__init__(server_address, ProxyHandler)
        self.config = config
        self.response_store = ResponseStore()
        self.event_logger = event_logger

    def emit_event(self, level: str, event: str, **data: Any) -> None:
        payload = {"ts": now_ts(), "level": level, "event": event, **data}
        if self.event_logger is not None:
            try:
                self.event_logger(payload)
            except Exception:
                pass
        if level != "debug" or self.config.debug:
            print(json.dumps(payload, ensure_ascii=False), file=sys.stdout, flush=True)


class ProxyHandler(BaseHTTPRequestHandler):
    server: ProxyHTTPServer
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        try:
            if self.path == "/healthz":
                self._send_json(200, {"status": "ok"})
                return
            if self.path == "/v1/models":
                configured_models = list_configured_models(self.server.config)
                if configured_models:
                    self._send_json(200, {"object": "list", "data": configured_models})
                    return

                route = route_for_model(self.server.config, self.server.config.default_model)
                with open_upstream_json(
                    config=self.server.config,
                    route=route,
                    request_headers=dict(self.headers.items()),
                    path=route.models_path,
                    method="GET",
                ) as upstream_response:
                    payload = read_json_response(upstream_response)
                self._send_json(200, payload)
                return
            if self.path.startswith("/v1/responses/"):
                self._handle_get_response_record()
                return
            self._send_json(404, {"error": {"message": f"Unknown path: {self.path}"}})
        except ProxyError as exc:
            self.server.emit_event("error", "http.get_failed", path=self.path, status=exc.status_code, message=exc.message)
            self._send_json(exc.status_code, exc.to_openai_error())

    def do_POST(self) -> None:
        try:
            if self.path == "/v1/responses":
                self._handle_create_response()
                return
            if self.path == "/v1/chat/completions":
                self._handle_create_chat_completion()
                return
            self._send_json(404, {"error": {"message": f"Unknown path: {self.path}"}})
        except ProxyError as exc:
            self.server.emit_event("error", "http.post_failed", path=self.path, status=exc.status_code, message=exc.message)
            self._send_json(exc.status_code, exc.to_openai_error())

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _handle_get_response_record(self) -> None:
        parts = self.path.rstrip("/").split("/")
        if len(parts) < 4:
            self._send_json(404, {"error": {"message": "Not found"}})
            return
        response_id = parts[3]
        record = self.server.response_store.get(response_id)
        if record is None:
            self._send_json(404, {"error": {"message": f"Unknown response id: {response_id}"}})
            return
        if len(parts) == 5 and parts[4] == "input_items":
            self._send_json(200, {"object": "list", "data": record.get("input_items", [])})
            return
        self._send_json(200, record["response"])

    def _handle_create_response(self) -> None:
        started_at = time.time()
        body = self._read_json_body()
        normalized_input_items = normalize_request_input(body.get("input"))
        body["_normalized_input_items"] = normalized_input_items
        requested_model = body.get("model") or self.server.config.default_model
        route = route_for_request(self.server.config, requested_model, incoming_api="response")
        self.server.emit_event(
            "info",
            "route.selected",
            route_id=route.route_id,
            route_label=route.label,
            model=requested_model or route.primary_model,
            stream=bool(body.get("stream")),
            interaction_mode=route.interaction_mode,
        )
        self.server.emit_event(
            "debug",
            "route.debug",
            route_id=route.route_id,
            base_url=route.base_url,
            chat_path=route.chat_path,
            models=route.models,
            header_keys=sorted(route.extra_headers.keys()),
            limits=route.limits,
        )

        previous_response_id = body.get("previous_response_id")
        prior_conversation_items: list[JsonDict] = []
        if previous_response_id:
            previous_record = self.server.response_store.get(previous_response_id)
            if previous_record is None:
                raise ProxyError(404, f"Unknown previous_response_id: {previous_response_id}")
            prior_conversation_items = list(previous_record.get("conversation_items", []))

        conversation_items = prior_conversation_items + normalized_input_items
        if route.output_api == "chat":
            upstream_payload = build_chat_request(body, conversation_items, self.server.config, route)
            upstream_path = route.chat_path
        else:
            upstream_payload = dict(body)
            upstream_path = route.response_path

        if body.get("stream"):
            if route.output_api == "chat":
                self._stream_response(body, conversation_items, upstream_payload, route)
            else:
                self._stream_passthrough(body, upstream_payload, route, upstream_path)
            return

        try:
            with open_upstream_json(
                config=self.server.config,
                route=route,
                request_headers=dict(self.headers.items()),
                path=upstream_path,
                method="POST",
                payload=upstream_payload,
            ) as upstream_response:
                upstream_response_payload = read_json_response(upstream_response)
        except ProxyError:
            self.server.emit_event(
                "error",
                "route.request_failed",
                route_id=route.route_id,
                model=upstream_payload.get("model"),
                duration_ms=int((time.time() - started_at) * 1000),
            )
            raise

        if route.output_api == "chat":
            choices = upstream_response_payload.get("choices") or []
            if not choices:
                raise ProxyError(502, "Upstream returned no choices", upstream_response_payload)
            chat_message = choices[0].get("message") or {}
            output_items, output_text = chat_message_to_response_output(chat_message)
            response_id = new_id("resp")
            response_object = build_response_object(
                response_id=response_id,
                body=body,
                upstream_payload=upstream_response_payload,
                output_items=output_items,
                output_text=output_text,
            )
        else:
            response_object = upstream_response_payload
            response_id = response_object.get("id") or new_id("resp")
            output_items = response_object.get("output") or []
            output_text = coerce_to_text(response_object.get("output_text"))
        self.server.response_store.save(
            response_id,
            {
                "response": response_object,
                "input_items": normalized_input_items,
                "conversation_items": conversation_items + response_items_to_input_items(output_items),
            },
        )
        self.server.emit_event(
            "info",
            "route.request_completed",
            route_id=route.route_id,
            route_label=route.label,
            model=upstream_payload.get("model"),
            status=response_object.get("status"),
            duration_ms=int((time.time() - started_at) * 1000),
            output_text_preview=output_text[:160],
        )
        self._send_json(200, response_object)

    def _stream_response(
        self,
        body: JsonDict,
        conversation_items: list[JsonDict],
        upstream_payload: JsonDict,
        route: UpstreamRoute,
    ) -> None:
        try:
            upstream_response = open_upstream_json(
                config=self.server.config,
                route=route,
                request_headers=dict(self.headers.items()),
                path=route.chat_path,
                method="POST",
                payload=upstream_payload,
                stream=True,
            )
        except ProxyError:
            self.server.emit_event(
                "error",
                "route.stream_open_failed",
                route_id=route.route_id,
                model=upstream_payload.get("model"),
            )
            raise
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        StreamingBridge(
            handler=self,
            body=body,
            conversation_items=conversation_items,
            upstream_response=upstream_response,
            route=route,
        ).run()
        self.close_connection = True

    def _stream_passthrough(
        self,
        body: JsonDict,
        upstream_payload: JsonDict,
        route: UpstreamRoute,
        upstream_path: str,
    ) -> None:
        try:
            upstream_response = open_upstream_json(
                config=self.server.config,
                route=route,
                request_headers=dict(self.headers.items()),
                path=upstream_path,
                method="POST",
                payload=upstream_payload,
                stream=True,
            )
        except ProxyError:
            self.server.emit_event(
                "error",
                "route.stream_open_failed",
                route_id=route.route_id,
                model=upstream_payload.get("model"),
            )
            raise

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            for chunk in upstream_response:
                self.wfile.write(chunk)
                self.wfile.flush()
        finally:
            try:
                upstream_response.close()
            except Exception:
                pass
        self.close_connection = True

    def _handle_create_chat_completion(self) -> None:
        started_at = time.time()
        body = self._read_json_body()
        requested_model = body.get("model") or self.server.config.default_model
        route = route_for_request(self.server.config, requested_model, incoming_api="chat")
        self.server.emit_event(
            "info",
            "route.selected",
            route_id=route.route_id,
            route_label=route.label,
            model=requested_model or route.primary_model,
            stream=bool(body.get("stream")),
            interaction_mode=route.interaction_mode,
        )

        if route.output_api == "chat":
            upstream_payload = dict(body)
            upstream_path = route.chat_path
        else:
            upstream_payload = build_responses_request_from_chat(body, self.server.config, route)
            upstream_path = route.response_path

        if body.get("stream"):
            if route.output_api == "chat":
                self._stream_passthrough(body, upstream_payload, route, upstream_path)
            else:
                self._stream_chat_from_response(route, upstream_payload)
            return

        try:
            with open_upstream_json(
                config=self.server.config,
                route=route,
                request_headers=dict(self.headers.items()),
                path=upstream_path,
                method="POST",
                payload=upstream_payload,
            ) as upstream_response:
                upstream_response_payload = read_json_response(upstream_response)
        except ProxyError:
            self.server.emit_event(
                "error",
                "route.request_failed",
                route_id=route.route_id,
                model=upstream_payload.get("model"),
                duration_ms=int((time.time() - started_at) * 1000),
            )
            raise

        if route.output_api == "chat":
            response_payload = upstream_response_payload
        else:
            response_payload = response_to_chat_completion(upstream_response_payload)

        self.server.emit_event(
            "info",
            "route.request_completed",
            route_id=route.route_id,
            route_label=route.label,
            model=response_payload.get("model"),
            duration_ms=int((time.time() - started_at) * 1000),
        )
        self._send_json(200, response_payload)

    def _stream_chat_from_response(self, route: UpstreamRoute, upstream_payload: JsonDict) -> None:
        try:
            upstream_response = open_upstream_json(
                config=self.server.config,
                route=route,
                request_headers=dict(self.headers.items()),
                path=route.response_path,
                method="POST",
                payload=upstream_payload,
                stream=True,
            )
        except ProxyError:
            self.server.emit_event(
                "error",
                "route.stream_open_failed",
                route_id=route.route_id,
                model=upstream_payload.get("model"),
            )
            raise

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        ResponseToChatStreamingBridge(self, upstream_response).run()
        self.close_connection = True

    def _read_json_body(self) -> JsonDict:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ProxyError(400, "Invalid Content-Length header") from exc
        raw_body = self.rfile.read(content_length)
        try:
            return json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ProxyError(400, "Request body is not valid JSON") from exc

    def _send_json(self, status_code: int, payload: JsonDict) -> None:
        encoded = json_bytes(payload)
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def create_server(config: ProxyConfig, event_logger: EventLogger | None = None) -> ProxyHTTPServer:
    return ProxyHTTPServer((config.host, config.port), config, event_logger=event_logger)


def main() -> None:
    parser = argparse.ArgumentParser(description="Responses-to-chat proxy")
    parser.add_argument("--config-json", help="Path to JSON config file", default=None)
    args = parser.parse_args()

    config = ProxyConfig.from_json_file(args.config_json) if args.config_json else ProxyConfig.from_env()
    server = create_server(config)
    route_summaries = ", ".join(
        f"{route.route_id}:{route.base_url} [{', '.join(route.models) if route.models else '*'}]"
        for route in config.routes
    )
    print(
        f"Starting proxy on http://{config.host}:{config.port} "
        f"with routes: {route_summaries or 'none'}"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
