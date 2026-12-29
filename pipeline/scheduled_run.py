#!/usr/bin/env python3
"""日常值守：到点先爬，再清洗。

  python pipeline/scheduled_run.py
  python pipeline/scheduled_run.py --at 15:10 --days 2 --workers 5

关掉窗口、重启或休眠后，循环会断，需要再执行一次。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

_PIPELINE_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_PIPELINE_DIR)
if _PIPELINE_DIR not in sys.path:
    sys.path.insert(0, _PIPELINE_DIR)

import common  # noqa: E402
import daily_log  # noqa: E402


def _log(msg: str) -> None:
    daily_log.append_daily(_ROOT, "scheduled", msg)


def _next_run_at(hhmm: str, now: datetime | None = None) -> datetime:
    now = now or datetime.now()
    try:
        hour, minute = int(hhmm[:2]), int(hhmm[3:5])
    except ValueError:
        raise SystemExit(f"[错误] --at 格式应为 HH:MM，当前是 {hhmm}")
    if not (0 <= hour <= 23 and 0 <= minute <= 59) or len(hhmm) != 5 or hhmm[2] != ":":
        raise SystemExit(f"[错误] --at 格式应为 HH:MM，当前是 {hhmm}")
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now >= target:
        target += timedelta(days=1)
    return target


def _wait_until_next(hhmm: str) -> None:
    target = _next_run_at(hhmm)
    wait_s = (target - datetime.now()).total_seconds()
    _log(f"等待至 {target.strftime('%Y-%m-%d %H:%M:%S')}（约 {int(wait_s)} 秒）…")
    while True:
        left = (target - datetime.now()).total_seconds()
        if left <= 0:
            return
        time.sleep(min(left, 30))


def _run(script_name: str, extra: list[str]) -> int:
    script = os.path.join(_PIPELINE_DIR, script_name)
    cmd = [sys.executable, script] + extra
    _log("启动: %s" % " ".join(cmd))
    result = subprocess.run(cmd, cwd=_ROOT)
    if result.returncode == 0:
        _log(f"{script_name} 完成")
    else:
        _log(f"{script_name} 退出码={result.returncode}")
    return result.returncode


def _run_daily(days: int, workers: int) -> int:
    try:
        db = common.ensure_schema()
        _log(f"数据库初始化完成: {db}")
    except Exception as exc:
        _log(f"[错误] 数据库初始化失败: {exc}")
        return 1
    crawl_rc = _run("crawl.py", ["--days", str(days), "--workers", str(workers)])
    if crawl_rc != 0:
        _log("爬虫未全部成功，仍继续清洗已入库的数据")
    clean_rc = _run("clean.py", ["--workers", str(workers)])
    if crawl_rc != 0 or clean_rc != 0:
        _log("本轮结束（有失败）")
        return 1
    _log("本轮爬取和清洗完成")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="等到指定时间后，先爬取再清洗")
    parser.add_argument("--at", default="15:10", help="每天触发时间，格式 HH:MM，默认 15:10")
    parser.add_argument("--days", type=int, default=2, help="爬取窗口天数，默认 2")
    parser.add_argument("--workers", type=int, default=5, help="并发站点数，默认 5")
    args = parser.parse_args()

    os.environ["INFOPAPER_LOG_STEP"] = "scheduled"
    _log("========== scheduled 常驻启动 ==========")
    _log(
        f"每天 {args.at} 先爬近 {args.days} 天，再清洗，并发 {args.workers}。"
        "关闭本窗口即停止。"
    )
    try:
        while True:
            _wait_until_next(args.at)
            _log("到点，先爬取，再清洗")
            _run_daily(args.days, args.workers)
    except KeyboardInterrupt:
        _log("已手动停止常驻循环")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
