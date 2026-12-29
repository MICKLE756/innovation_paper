# -*- coding: utf-8 -*-
"""论文爬虫共用启动：加载项目根目录的共享 .env。

各站脚本在读取 PAPER_* / 站点环境变量之前调用 load_shared_env()。
不覆盖已经存在的系统环境变量。

按文件路径加载 spider/innovation_spider/common/env.py，避免 sys.path 上
innovation_spider/common 与 papers_spider/common 两个同名包的遮蔽问题。
"""
from __future__ import annotations

import importlib.util
import os


def load_shared_env(papers_root: str | None = None) -> None:
    """加载共享 .env（不覆盖已存在的环境变量）。"""
    root = papers_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # papers_root 即 spider/papers_spider/；与 innovation_spider 同属 spider/
    env_mod_path = os.path.join(os.path.dirname(root), "innovation_spider", "common", "env.py")
    if not os.path.isfile(env_mod_path):
        return
    try:
        spec = importlib.util.spec_from_file_location("innovation_common_env", env_mod_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.load_env_file()
    except Exception:
        return
