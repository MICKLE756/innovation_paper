#!/usr/bin/env python3
"""只清洗：站内去重、v2 打分写入 middle，再把 relevant=1 同步到 final。不启动爬虫。

  python pipeline/clean.py --workers 5
  python pipeline/clean.py --only innovation
"""
from __future__ import annotations

import argparse
import os
import sys

_PIPELINE_DIR = os.path.dirname(os.path.abspath(__file__))
if _PIPELINE_DIR not in sys.path:
    sys.path.insert(0, _PIPELINE_DIR)

import common  # noqa: E402
from sync_final import sync_final_tables  # noqa: E402

os.environ["INFOPAPER_LOG_STEP"] = "clean"


def main() -> int:
    parser = argparse.ArgumentParser(description="清洗源表中尚未进入 middle 的数据并同步 final")
    parser.add_argument("--only", choices=["innovation", "paper"], help="只清洗资讯或只清洗论文")
    parser.add_argument("--workers", type=int, default=5, help="同时清洗的站点数，默认 5")
    args = parser.parse_args()

    db = common.ensure_schema()
    common.log("========== clean 开始 ==========")
    common.log(f"目标库={db} only={args.only} workers={args.workers}")
    os.environ["INNOVATION_CLEAN_WORKERS"] = str(max(1, args.workers))
    os.environ["PAPER_CLEAN_WORKERS"] = str(max(1, args.workers))

    clean_failed = False
    if args.only in (None, "innovation"):
        common.log("---- 资讯去重 + 清洗 ----")
        if not common.run_innovation_clean(max_total=0):
            clean_failed = True
            common.log("[警告] 资讯清洗未全部完成，继续后续步骤")
    if args.only in (None, "paper"):
        common.log("---- 论文去重 + 清洗（含预印本，v2 论文规则）----")
        if not common.run_paper_clean(max_total=0):
            clean_failed = True
            common.log("[警告] 论文清洗未全部完成，继续 final 同步")

    sync_failed = False
    try:
        sync_final_tables(db, log=common.log)
    except Exception as exc:
        sync_failed = True
        common.log(f"[警告] final 表同步失败: {exc}")

    if clean_failed or sync_failed:
        common.log("========== clean 结束（有失败） ==========")
        return 1
    common.log("========== clean 完成 ==========")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
