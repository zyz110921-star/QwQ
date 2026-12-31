"""Small stdio MCP server used as QwQ's hardcoded Phase 1 demo server.

Speaks newline-delimited JSON-RPC 2.0 over stdin/stdout (stdout is protocol-only;
diagnostic logs go to stderr).  Tools: ``text_stats`` and ``fetch_web_text``.
"""

from __future__ import annotations

import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core import net_guard  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "text_stats",
        "description": "统计一段文本的字符数、非空白字符数和行数",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要统计的文本内容"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "fetch_web_text",
        "description": "抓取网页并去掉 HTML 标签和脚本，返回纯文本正文",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "网页 URL（http/https）"},
                "max_chars": {"type": "integer", "description": "最多返回多少字符，默认 3000"},
            },
            "required": ["url"],
        },
    },
]


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip_depth += 1
        elif tag in ("p", "div", "h1", "h2", "h3", "li", "br", "tr", "section", "article"):
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self.chunks.append(data)


def html_to_text(raw_html: str) -> str:
    parser = TextExtractor()
    parser.feed(raw_html)
    parser.close()
    lines = []
    for line in "".join(parser.chunks).splitlines():
        cleaned = " ".join(line.split())
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines)


def _text_result(payload: Any, is_error: bool = False) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _do_text_stats(arguments: dict[str, Any]) -> dict[str, Any]:
    text = arguments.get("text")
    if not isinstance(text, str):
        return _text_result("参数 text 必须是字符串", is_error=True)
    return _text_result(
        {
            "chars": len(text),
            "non_space_chars": sum(1 for ch in text if not ch.isspace()),
            "lines": len(text.splitlines()),
        }
    )


def _ssl_context() -> ssl.SSLContext:
    cafile = os.environ.get("QWQ_LLM_CAFILE")
    if cafile:
        return ssl.create_default_context(cafile=cafile)
    try:
        import certifi  # type: ignore
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def _private_fetch_allowed() -> bool:
    """Escape hatch for local tests/development; off by default."""
    return os.environ.get("QWQ_MCP_ALLOW_PRIVATE_FETCH", "") == "1"


def _check_public_url(url: str) -> None:
    if not _private_fetch_allowed():
        net_guard.validate_public_url(url)


def _do_fetch_web_text(arguments: dict[str, Any]) -> dict[str, Any]:
    url = arguments.get("url")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return _text_result("参数 url 必须是以 http:// 或 https:// 开头的网址", is_error=True)
    max_chars = arguments.get("max_chars", 3000)
    if not isinstance(max_chars, int) or max_chars <= 0:
        max_chars = 3000
    try:
        _check_public_url(url)
        req = urllib.request.Request(url, headers={"User-Agent": "QwQ-MCP-Demo/0.1"})
        if _private_fetch_allowed():
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=_ssl_context()),
            )
        else:
            opener = net_guard.public_opener_for(
                url, context=_ssl_context(), proxies=False
            )
        with opener.open(req, timeout=12) as resp:
            raw = resp.read(400_000)
        html = raw.decode("utf-8", "replace")
        text = html_to_text(html)
        return _text_result(
            {"url": url, "char_count": len(text), "text": text[:max_chars], "truncated": len(text) > max_chars}
        )
    except (net_guard.URLSafetyError, urllib.error.URLError, OSError) as exc:
        return _text_result(f"抓取网页失败：{exc}", is_error=True)


def _send(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        method = msg.get("method")
        msg_id = msg.get("id")

        if method == "initialize":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": msg.get("params", {}).get("protocolVersion", PROTOCOL_VERSION),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "qwq-local-stdio-tools", "version": "0.1.0"},
                    },
                }
            )
            continue
        if method == "notifications/initialized":
            continue
        if method == "ping" and msg_id is not None:
            _send({"jsonrpc": "2.0", "id": msg_id, "result": {}})
            continue
        if method == "tools/list" and msg_id is not None:
            _send({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}})
            continue
        if method == "tools/call" and msg_id is not None:
            params = msg.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                _send({"jsonrpc": "2.0", "id": msg_id, "result": _text_result("arguments 必须是对象", is_error=True)})
                continue
            _send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/message",
                    "params": {"level": "info", "logger": "qwq-demo", "data": f"calling tool {name}"},
                }
            )
            if name == "text_stats":
                result = _do_text_stats(arguments)
            elif name == "fetch_web_text":
                result = _do_fetch_web_text(arguments)
            else:
                _send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": f"Unknown tool: {name}"}})
                continue
            _send({"jsonrpc": "2.0", "id": msg_id, "result": result})
            continue
        if msg_id is not None:
            _send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})


if __name__ == "__main__":
    main()
