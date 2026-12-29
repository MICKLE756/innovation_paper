"""
OpenAI Python SDK 环境：代理、公司 AIMP 网关 base_url 规范化、客户端创建。

.env 常用项：
- OPENAI_API_KEY / INNOVATION_OPENAI_API_KEY
- OPENAI_BASE_URL：公司网关示例（不要加 /v1）：
  https://agi.smooretechtest.com/aimp-gateway/proxy/32046775936686067713
- OPENAI_PROXY：仅访问 api.openai.com 时需要；走 AIMP 网关时应留空或设 OPENAI_SKIP_PROXY=1
- OPENAI_SKIP_PROXY=1：强制不走本地 VPN/代理（与 AIMP 网关搭配）
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openai import OpenAI

_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "OPENAI_PROXY",
    "OPENAI_HTTP_PROXY",
    "OPENAI_HTTPS_PROXY",
    "ALL_PROXY",
    "all_proxy",
)


def is_aimp_gateway(base_url: str = "") -> bool:
    u = (base_url or os.environ.get("OPENAI_BASE_URL") or "").strip().lower()
    return "aimp-gateway" in u


def should_skip_openai_proxy() -> bool:
    flag = (os.environ.get("OPENAI_SKIP_PROXY") or "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    return is_aimp_gateway()


def clear_openai_http_proxy_env() -> None:
    for k in _PROXY_ENV_KEYS:
        os.environ.pop(k, None)


def apply_openai_http_proxy_for_sdk() -> None:
    """根据 OPENAI_* 代理变量写入 HTTP_PROXY/HTTPS_PROXY；AIMP 网关或 OPENAI_SKIP_PROXY 时跳过。"""
    if should_skip_openai_proxy():
        clear_openai_http_proxy_env()
        return

    combined = (os.environ.get("OPENAI_PROXY") or "").strip()
    http_p = (os.environ.get("OPENAI_HTTP_PROXY") or "").strip()
    https_p = (os.environ.get("OPENAI_HTTPS_PROXY") or "").strip()

    if combined:
        os.environ["HTTP_PROXY"] = combined
        os.environ["HTTPS_PROXY"] = combined
        return

    if http_p:
        os.environ["HTTP_PROXY"] = http_p
        os.environ["HTTPS_PROXY"] = https_p or http_p
        return

    if https_p:
        os.environ["HTTPS_PROXY"] = https_p


def normalize_openai_base_url(base_url: str) -> str:
    """
    规范化 base_url。
    - AIMP 网关：去掉末尾 /v1（该网关拼 /v1 会 404）
    - 其它兼容接口：若无 /v1 则补上
    """
    u = (base_url or "").strip().rstrip("/")
    if not u:
        return ""
    if is_aimp_gateway(u):
        if u.endswith("/v1"):
            u = u[:-3].rstrip("/")
        return u
    if not u.endswith("/v1"):
        u = u + "/v1"
    return u


def resolve_openai_api_key() -> str:
    return (
        os.environ.get("OPENAI_API_KEY")
        or os.environ.get("INNOVATION_OPENAI_API_KEY")
        or ""
    ).strip()


def uses_max_completion_tokens(model: str = "") -> bool:
    """
    gpt-5.x / AIMP 网关要求使用 max_completion_tokens，不能用 max_tokens。
    可通过 OPENAI_USE_MAX_COMPLETION_TOKENS=0 强制改回 max_tokens。
    """
    flag = (os.environ.get("OPENAI_USE_MAX_COMPLETION_TOKENS") or "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    if flag in ("1", "true", "yes", "on"):
        return True
    if is_aimp_gateway():
        return True
    m = (model or "").strip().lower()
    return m.startswith("gpt-5") or m.startswith("o1") or m.startswith("o3")


def token_limit_kwargs(limit: int, *, model: str = "") -> dict[str, int]:
    n = max(1, int(limit))
    if uses_max_completion_tokens(model):
        return {"max_completion_tokens": n}
    return {"max_tokens": n}


def temperature_kwargs(value: float, *, model: str = "") -> dict[str, float]:
    """
    gpt-5.x / o1 / o3（与 AIMP 网关）只支持默认 temperature=1，显式传 0.0/0.1 会 400：
    "Unsupported value: 'temperature' does not support 0.0 with this model."
    对这些模型返回空 dict（即用服务端默认值），旧模型正常传 temperature。
    """
    if uses_max_completion_tokens(model):
        return {}
    return {"temperature": float(value)}


def create_openai_client():
    """创建 OpenAI 客户端（已处理代理与 AIMP base_url）。"""
    from openai import OpenAI

    apply_openai_http_proxy_for_sdk()

    api_key = resolve_openai_api_key()
    if not api_key:
        raise RuntimeError(
            "未设置 OPENAI_API_KEY 或 INNOVATION_OPENAI_API_KEY，请在 .env 中配置。"
        )

    raw_base = (os.environ.get("OPENAI_BASE_URL") or "").strip()
    if raw_base:
        return OpenAI(api_key=api_key, base_url=normalize_openai_base_url(raw_base))
    return OpenAI(api_key=api_key)
