# -*- coding: utf-8 -*-
"""轻量 .env 加载器（不依赖 python-dotenv）

行为：
- 默认读取项目根目录下的 `.env`（本文件位于 spider/innovation_spider/common/，向上三级）
- 可通过环境变量 `INNOVATION_ENV_PATH` 指定 .env 路径
- 不覆盖已存在于系统环境变量中的同名 key
- 支持简单的 KEY=VALUE，忽略空行与 # 注释行
"""
from __future__ import annotations

import os
from typing import Optional

_LOADED = False


def _pick_env_path() -> Optional[str]:
    env_path = (os.environ.get("INNOVATION_ENV_PATH") or "").strip()
    if env_path:
        return env_path
    # spider/innovation_spider/common/env.py -> 项目根/.env（向上三级）
    _root = os.path.dirname(os.path.abspath(__file__))
    for _ in range(3):
        _root = os.path.dirname(_root)
    return os.path.join(_root, ".env")


def load_env_file() -> None:
    global _LOADED
    if _LOADED:
        return

    path = _pick_env_path()
    if not path or not os.path.isfile(path):
        _LOADED = True
        return

    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = (raw or "").strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                key = (k or "").strip()
                val = (v or "").strip()
                if not key:
                    continue
                # 去掉两侧引号
                if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
                    val = val[1:-1]
                # 不覆盖系统环境变量
                if key not in os.environ:
                    os.environ[key] = val
    finally:
        _LOADED = True
