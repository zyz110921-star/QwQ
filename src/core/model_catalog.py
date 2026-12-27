"""Curated provider and model presets for the QwQ settings page.

Everything here is metadata only.  The client still speaks the OpenAI
chat-completions protocol; presets just save users from combining a key from
one provider with another provider's Base URL or an invalid model display name.
"""

from __future__ import annotations

from typing import Any

PROVIDERS: list[dict[str, Any]] = [
    {
        "id": "deepseek",
        "label": "DeepSeek 开放平台",
        "base_url": "https://api.deepseek.com/v1",
        "models": [
            {"id": "deepseek-flash", "label": "DeepSeek Flash"},
            {"id": "deepseek-v4-pro", "label": "DeepSeek V4 Pro"},
        ],
        "docs_url": "https://platform.deepseek.com/api_keys",
        "note": "使用 DeepSeek 开放平台的 API Key。",
    },
    {
        "id": "moonshot",
        "label": "Moonshot（Kimi）",
        "base_url": "https://api.moonshot.cn/v1",
        "models": [
            {"id": "kimi-k3.1-pro", "label": "Kimi K3.1 Pro"},
            {"id": "kimi-k3.1-pro-highspeed", "label": "Kimi K3.1 Pro Highspeed"},
            {"id": "kimi-k3", "label": "Kimi K3"},
        ],
        "docs_url": "https://platform.kimi.com/console/api-keys",
        "note": "使用 Moonshot / Kimi 开放平台的 API Key。",
    },
    {
        "id": "qwen",
        "label": "阿里云百炼（通义千问）",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "models": [
            {"id": "qwen4-max", "label": "Qwen4 Max"},
            {"id": "qwen3.8-max", "label": "Qwen3.8 Max"},
            {"id": "qwen-plus", "label": "Qwen Plus"},
            {"id": "qwen-flash", "label": "Qwen Flash"},
        ],
        "docs_url": "https://bailian.console.aliyun.com/",
        "note": "使用阿里云百炼 / DashScope 的 API Key。",
    },
    {
        "id": "zhipu",
        "label": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "models": [
            {"id": "glm-5.4", "label": "GLM-5.4"},
            {"id": "glm-5.3", "label": "GLM-5.3"},
            {"id": "glm-4.6", "label": "GLM-4.6"},
        ],
        "docs_url": "https://open.bigmodel.cn/",
        "note": "使用智谱开放平台的 API Key。",
    },
    {
        "id": "openai",
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "models": [
            {"id": "gpt-5.4", "label": "GPT-5.4"},
            {"id": "gpt-5.4-mini", "label": "GPT-5.4 mini"},
            {"id": "gpt-5.1", "label": "GPT-5.1"},
            {"id": "gpt-5-mini", "label": "GPT-5 mini"},
        ],
        "docs_url": "https://platform.openai.com/api-keys",
        "note": "使用 OpenAI 平台的 API Key。",
    },
    {
        "id": "gemini",
        "label": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "models": [
            {"id": "gemini-3-flash-preview", "label": "Gemini 3 Flash Preview"},
            {"id": "gemini-3-pro-preview", "label": "Gemini 3 Pro Preview"},
            {"id": "gemini-2.5-pro", "label": "Gemini 2.5 Pro"},
            {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash"},
        ],
        "docs_url": "https://aistudio.google.com/apikey",
        "note": "通过 Google 的 OpenAI 兼容端点调用 Gemini。",
    },
    {
        "id": "openrouter",
        "label": "OpenRouter（多模型网关）",
        "base_url": "https://openrouter.ai/api/v1",
        "models": [],
        "docs_url": "https://openrouter.ai/models",
        "note": "从 openrouter.ai/models 复制模型 ID 填入自定义模型，可用于 Claude 等模型。",
    },
    {
        "id": "ollama",
        "label": "Ollama（本地模型）",
        "base_url": "http://127.0.0.1:11434/v1",
        "models": [],
        "docs_url": "https://ollama.com/",
        "note": "模型填本机已安装的模型名（如 qwen3:8b）；API Key 可填任意非空文本（如 ollama）。",
    },
    {
        "id": "custom",
        "label": "自定义 / 其他 OpenAI 兼容服务",
        "base_url": "",
        "models": [],
        "docs_url": "",
        "note": "填写服务商提供的 OpenAI 兼容 Base URL 和模型 ID。",
    },
]


def list_providers() -> list[dict[str, Any]]:
    """Return a defensive copy of the provider catalog."""
    import copy

    return copy.deepcopy(PROVIDERS)
