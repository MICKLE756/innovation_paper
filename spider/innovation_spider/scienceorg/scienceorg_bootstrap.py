# -*- coding: utf-8 -*-
"""
将「创新资讯」公共模块目录加入 sys.path。

Linux 常只部署 information/scienceorg/，公共文件在上一级或 INNOVATION_COMMON_ROOT。
"""
from __future__ import annotations

import os
import sys


def ensure_innovation_common_on_path(script_dir: str | None = None) -> str:
    """
    查找含资讯公共包 common/ 的目录并 insert 到 sys.path。
    返回选用的根目录；找不到时仍 insert 默认上级目录（便于给出明确 import 报错）。
    """
    base = script_dir or os.path.dirname(os.path.abspath(__file__))
    candidates: list[str] = []
    env_root = (os.environ.get("INNOVATION_COMMON_ROOT") or "").strip()
    if env_root:
        candidates.append(os.path.normpath(env_root))
    candidates.extend(
        [
            os.path.normpath(os.path.join(base, "..")),
            os.path.normpath(os.path.join(base, "../..")),
            os.path.normpath(os.path.join(base, "..", "innovation_spider")),
            os.path.normpath(os.path.join(base, "../../innovation_spider")),
        ]
    )
    seen: set[str] = set()
    for root in candidates:
        if not root or root in seen:
            continue
        seen.add(root)
        marker = os.path.join(root, "common", "rows.py")
        if os.path.isfile(marker):
            if root not in sys.path:
                sys.path.insert(0, root)
            return root

    fallback = os.path.normpath(os.path.join(base, ".."))
    if fallback not in sys.path:
        sys.path.insert(0, fallback)
    return fallback


def common_modules_missing_hint(script_dir: str | None = None) -> str:
    base = script_dir or os.path.dirname(os.path.abspath(__file__))
    parent = os.path.normpath(os.path.join(base, ".."))
    return (
        "缺少资讯公共包 common/（含 rows.py / mysql.py）。\n"
        "说明：仅刷新 Cookie 可运行 refresh_scienceorg_cookie.py（无需公共模块）。\n"
        "正式采集 scienceorg_v2.py 请将 common 目录复制到服务器（与 scienceorg 同级目录）：\n"
        "  · common/rows.py（必须）\n"
        "  · common/mysql.py（仅写 MySQL 时需要；或设 INNOVATION_MYSQL_DISABLE=1）\n"
        "  （配置已内置在 scienceorg_v2.py，无需 common/config.py）\n"
        "推荐目录: %s\n"
        "或设置: export INNOVATION_COMMON_ROOT=/path/to/spider/innovation_spider"
    ) % parent
