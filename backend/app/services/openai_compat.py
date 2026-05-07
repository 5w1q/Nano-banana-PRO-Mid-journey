import base64
from typing import Any

import httpx

from app.config import get_settings
from app.services import circuit_breaker as cb
from app.services.credential_pool import has_bailian_credentials, next_bailian_api_key
from app.services.prompts_config import get_natural_chinese_prompts


def _chat_completions(
    url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    timeout: float = 120.0,
    circuit_name: str | None = None,
) -> str:
    if circuit_name:
        cb.assert_closed(circuit_name)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body: dict[str, Any] = {"model": model, "messages": messages, "temperature": 0.6}
    try:
        with httpx.Client(timeout=timeout) as client:
            r = client.post(url.rstrip("/") + "/chat/completions", headers=headers, json=body)
            r.raise_for_status()
            out = r.json()
        if circuit_name:
            cb.record_success(circuit_name)
        return str(out["choices"][0]["message"]["content"]).strip()
    except httpx.HTTPStatusError as e:
        if circuit_name and cb.should_trip_http_status(e.response.status_code):
            cb.record_failure(circuit_name)
        raise
    except httpx.RequestError:
        if circuit_name:
            cb.record_failure(circuit_name)
        raise


def _optimize_system_prompt() -> str:
    sp, _ = get_natural_chinese_prompts()
    if sp:
        return sp
    return (
        "You rewrite image generation prompts to be vivid and specific. "
        "Reply with the final prompt text only, no quotes or preamble."
    )


def _optimize_user_content(user_prompt: str) -> str:
    _, tmpl = get_natural_chinese_prompts()
    if tmpl and "{{user_input}}" in tmpl:
        return (
            tmpl.replace("{{user_input}}", user_prompt)
            .replace("{{image_description}}", "")
            .replace("{{#if image_description}}", "")
            .replace("{{#if user_input}}", "")
            .replace("{{/if}}", "")
            .replace("{{#unless image_description}}", "")
            .replace("{{#unless user_input}}", "")
            .replace("{{/unless}}", "")
            .strip()
        )
    return f"用户需求：{user_prompt}"


def _reverse_user_text() -> str:
    _, tmpl = get_natural_chinese_prompts()
    if tmpl:
        t = tmpl
        for token in (
            "{{#if image_description}}",
            "{{/if}}",
            "{{#if user_input}}",
            "{{#unless image_description}}",
            "{{#unless user_input}}",
            "{{/unless}}",
            "{{image_description}}",
            "{{user_input}}",
        ):
            t = t.replace(token, "")
        t = t.strip()
        if t:
            return "请根据图片内容反推详细的中文绘画提示词。\n" + t
    return "请根据图片内容反推详细的中文绘画提示词，自然语言为主，可穿插必要英文质量词。直接输出提示词正文。"


def optimize_prompt(user_prompt: str) -> str:
    s = get_settings()
    if not user_prompt.strip():
        return user_prompt
    model = (s.openai_compat_model or "gpt-4o-mini").strip()
    messages = [
        {"role": "system", "content": _optimize_system_prompt()},
        {"role": "user", "content": _optimize_user_content(user_prompt)},
    ]
    if s.openai_compat_base_url:
        try:
            return _chat_completions(
                s.openai_compat_base_url,
                s.openai_compat_api_key,
                model,
                messages,
                90.0,
                circuit_name="openai_compat",
            ) or user_prompt
        except Exception:
            return user_prompt
    if has_bailian_credentials():
        key = next_bailian_api_key()
        bm = model if model.startswith("qwen") else "qwen-turbo"
        try:
            return _chat_completions(s.bailian_base_url, key, bm, messages, 90.0, circuit_name="bailian") or user_prompt
        except Exception:
            return user_prompt
    return user_prompt


def _reverse_provider_choice() -> str:
    s = get_settings()
    mode = (s.reverse_provider or "auto").lower().strip()
    if mode in ("bailian", "openai"):
        return mode
    if has_bailian_credentials():
        return "bailian"
    if s.openai_compat_base_url.strip():
        return "openai"
    return "none"


def caption_image(image_bytes: bytes, mime: str) -> str:
    s = get_settings()
    b64 = base64.standard_b64encode(image_bytes).decode("ascii")
    data_url = f"data:{mime};base64,{b64}"
    system = _optimize_system_prompt()
    user_text = _reverse_user_text()
    messages = [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        },
    ]
    choice = _reverse_provider_choice()
    model = (s.reverse_model or "qwen3-vl-plus").strip()
    if choice == "bailian" and has_bailian_credentials():
        key = next_bailian_api_key()
        return _chat_completions(s.bailian_base_url, key, model, messages, 180.0, circuit_name="bailian")
    if choice == "openai" and s.openai_compat_base_url:
        om = (s.openai_compat_model or "gpt-4o-mini").strip()
        return _chat_completions(
            s.openai_compat_base_url,
            s.openai_compat_api_key,
            om,
            messages,
            180.0,
            circuit_name="openai_compat",
        )
    return (
        f"[mock reverse caption] ~{max(1, len(image_bytes) // 1024)}KB. "
        "Configure BAILIAN_API_KEY / BAILIAN_API_KEYS (qwen3-vl-plus) or OPENAI_COMPAT_* for real captioning."
    )
