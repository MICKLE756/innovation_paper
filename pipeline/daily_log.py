# -*- coding: utf-8 -*-
"""同一个日历日的采集、去重、清洗追加进 logs/YYYY-MM-DD.log。"""
from __future__ import annotations

import logging
import os
import sys
import time


def daily_log_path(root: str) -> str:
    folder = os.path.join(root, "logs")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, time.strftime("%Y-%m-%d") + ".log")


def append_daily(root: str, step: str, message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] [{step}] {message}"
    print(line, flush=True)
    with open(daily_log_path(root), "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def attach_file_logger(logger: logging.Logger, log_path: str, step: str) -> str:
    """去重/清洗脚本写入按日文件。步骤名写在每一行里，便于和流水线日志放在一起看。"""
    if logger.handlers:
        return log_path
    pipeline = (os.environ.get("INFOPAPER_LOG_STEP") or "").strip()
    tag = f"[{pipeline}] [{step}]" if pipeline else f"[{step}]"
    logger.setLevel(logging.INFO)
    logger.propagate = False
    formatter = logging.Formatter(
        f"[%(asctime)s] {tag} %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(formatter)
    logger.addHandler(stream)
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    return log_path
