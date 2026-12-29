# -*- coding: utf-8 -*-
"""
创新资讯：统一配置读取（全局默认 + 站点覆盖）。

设计目标：
- 让资讯类各站脚本与论文侧保持一致的“统一配置入口”风格
- 兼容历史：保留各站既有的环境变量前缀（如 ARSTECH_*、ENGADGET_*、TC_* 等）
- 允许全局一套默认配置（INNOVATION_*），站点再按需覆盖

优先级（从高到低）：
1) 站点专用环境变量（如 ARSTECH_START_DATE）
2) 全局环境变量（如 INNOVATION_START_DATE）
3) 脚本内默认值

日期：
- END_DATE 若为空：默认使用运行当天（避免截止日期过期导致采不到新数据）
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Optional, Tuple


_COMMON_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_COMMON_DIR)))

_SITE_PREFIX: dict[str, str] = {
    "arstechnica": "ARSTECH",
    "engadget": "ENGADGET",
    "techcrunch": "TC",
    "technode": "TECHNODE",
    "theverge": "VERGE",
    "scienceorg": "SCIENCEORG",
    "2firsts": "FIRSTS",
}


def _site_prefix(site_key: str) -> str:
    return _SITE_PREFIX.get((site_key or "").strip().lower(), (site_key or "").strip().upper())


def _coerce_to_iso_date(date_str: str) -> str:
    """将日期统一为 YYYY-MM-DD，兼容 2025-1-1、2025/01/01 等写法。"""
    s = (date_str or "").strip().split()[0].replace("/", "-")
    if not s:
        return ""
    parts = s.split("-")
    if len(parts) != 3:
        return s
    try:
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        return datetime(y, m, d).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return s


def _env_first(*keys: str) -> str:
    for k in keys:
        v = (os.environ.get(k) or "").strip()
        if v != "":
            return v
    return ""


def _parse_bool(v: str, default: Optional[bool] = None) -> Optional[bool]:
    s = (v or "").strip().lower()
    if s in ("1", "true", "yes", "on", "y", "t"):
        return True
    if s in ("0", "false", "no", "off", "n", "f"):
        return False
    return default


def get_date_range(site_key: str, *, default_start: str = "2025-01-01", default_end: str = "") -> Tuple[str, str]:
    """
    返回 (start, end)，均为 YYYY-MM-DD。

    环境变量：
    - 全局：INNOVATION_START_DATE / INNOVATION_END_DATE
    - 站点：{PREFIX}_START_DATE / {PREFIX}_END_DATE
    """
    prefix = _site_prefix(site_key)
    raw_start = _env_first(f"{prefix}_START_DATE", "INNOVATION_START_DATE") or (default_start or "2025-01-01")
    raw_end = _env_first(f"{prefix}_END_DATE", "INNOVATION_END_DATE") or (default_end or "")

    start = _coerce_to_iso_date(raw_start) if raw_start else "2025-01-01"
    if not start:
        start = "2025-01-01"
    if raw_end:
        end = _coerce_to_iso_date(raw_end)
    else:
        end = datetime.today().strftime("%Y-%m-%d")
    return start, end


def default_output_dir() -> str:
    raw = (os.environ.get("INNOVATION_OUTPUT_DIR") or "").strip()
    if raw:
        return raw
    return os.path.join(_PROJECT_ROOT, "output", "daily", "innovation")


def get_output_file(site_key: str, *, default_name: str) -> str:
    """
    获取输出 Excel 文件路径。

    环境变量：
    - 全局：INNOVATION_OUTPUT_DIR（可选）
    - 站点：{PREFIX}_OUTPUT_FILE（可选）

    未指定目录时写到项目 output/daily/innovation，不回退到当前目录。
    """
    prefix = _site_prefix(site_key)
    site_file = (os.environ.get(f"{prefix}_OUTPUT_FILE") or "").strip()
    out_dir = default_output_dir()

    name = site_file or (default_name or "").strip()
    if not name:
        name = f"{site_key}_articles_v2.xlsx"

    path = name if os.path.isabs(name) else os.path.join(out_dir, name)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    return path


def get_skip_source(site_key: str, *, default: str = "both") -> str:
    """
    获取跳过来源（去重来源）：excel/mysql/both

    环境变量：
    - 全局：INNOVATION_SKIP_SOURCE
    - 站点：{PREFIX}_SKIP_SOURCE（如 ENGADGET_SKIP_SOURCE）
    """
    prefix = _site_prefix(site_key)
    v = _env_first(f"{prefix}_SKIP_SOURCE", "INNOVATION_SKIP_SOURCE") or default
    v = (v or "").strip().lower()
    if v in ("excel", "mysql", "both"):
        return v
    return (default or "both").strip().lower()


def get_full_backfill_enabled(site_key: str, *, default: bool = True) -> bool:
    """
    获取“历史补采/深翻页”是否开启。

    环境变量：
    - 全局：INNOVATION_FULL_BACKFILL=0/1
    - 站点：{PREFIX}_FULL_BACKFILL（兼容各站已有开关，如 ENGADGET_FULL_BACKFILL / TC_FULL_BACKFILL）
    """
    prefix = _site_prefix(site_key)
    raw = _env_first(f"{prefix}_FULL_BACKFILL", "INNOVATION_FULL_BACKFILL")
    b = _parse_bool(raw, None)
    return bool(default if b is None else b)


def get_proxy(site_key: str) -> str:
    """
    获取代理（优先站点专用，再到通用环境变量）。

    说明：requests 默认会读取 HTTP_PROXY/HTTPS_PROXY/ALL_PROXY（trust_env=True），
    这里主要提供给“自己手动设置 session.proxies 的脚本”统一入口。
    """
    prefix = _site_prefix(site_key)
    return _env_first(
        f"{prefix}_PROXY",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
    )

