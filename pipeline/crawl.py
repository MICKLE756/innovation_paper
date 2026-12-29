#!/usr/bin/env python3
"""只爬虫：按日期窗口写入资讯源表和论文源表。不打分，不写 middle。

  python pipeline/crawl.py --days 2 --workers 5
  python pipeline/crawl.py --start 2026-01-01 --end 2026-12-24 --workers 5
  python pipeline/crawl.py --init-only
  python pipeline/crawl.py --only paper --days 2
"""
from __future__ import annotations

import argparse
import os
import sys

_PIPELINE_DIR = os.path.dirname(os.path.abspath(__file__))
if _PIPELINE_DIR not in sys.path:
    sys.path.insert(0, _PIPELINE_DIR)

import common  # noqa: E402

os.environ["INFOPAPER_LOG_STEP"] = "crawl"


def main() -> int:
    parser = argparse.ArgumentParser(description="按日期窗口只爬取，写入源表")
    parser.add_argument("--days", type=int, default=2, help="从今天往前推的天数，默认 2；与 --start 同时给时以起止日为准")
    parser.add_argument("--start", help="开始日期 YYYY-MM-DD，回补时使用")
    parser.add_argument("--end", help="结束日期 YYYY-MM-DD，默认今天")
    parser.add_argument("--init-only", action="store_true", help="只建库建空表")
    parser.add_argument("--only", choices=["innovation", "paper"], help="只跑资讯或只跑论文")
    parser.add_argument("--workers", type=int, default=5, help="同时爬取的站点数，默认 5")
    args = parser.parse_args()
    if not args.start and args.days < 1:
        common.log("[错误] --days 至少为 1")
        return 1

    try:
        start_s, end_s = common.apply_window(days=args.days, start=args.start, end=args.end)
    except ValueError as exc:
        common.log(f"[错误] {exc}")
        return 1
    db = common.ensure_schema()
    common.log("========== crawl 开始 ==========")
    common.log(
        f"目标库={db} 日期={start_s} ~ {end_s} only={args.only} workers={args.workers} "
        f"backfill={os.environ.get('INFOPAPER_BACKFILL', '0')}"
    )
    if args.init_only:
        common.log("只建表，未爬取")
        return 0

    paper_out = os.path.join(common.ROOT, "output", "daily", "papers")
    os.makedirs(paper_out, exist_ok=True)

    jobs: list[tuple[str, str, dict | None, list[str] | None]] = []
    if args.only in (None, "innovation"):
        jobs.extend((f"innovation/{name}", script, None, None) for name, script in common.INNOVATION_SPIDERS)
    if args.only in (None, "paper"):
        jobs.extend(
            (f"paper/{name}", script, {"PAPER_OUTPUT_FILE": os.path.join(paper_out, f"{name}.xlsx")}, None)
            for name, script in common.PAPER_SPIDERS
        )
        preprint_script = os.path.join(common.ROOT, "spider", "papers_spider", "preprint", "crawl.py")
        if os.path.isfile(preprint_script):
            preprint_argv = [
                "--start", start_s,
                "--end", end_s,
                "--sources", "arxiv", "biorxiv", "medrxiv",
                "--bio-pages", os.environ.get("PREPRINT_BIO_PAGES", "40"),
                "--arxiv-pages", os.environ.get("PREPRINT_ARXIV_PAGES", "30"),
                "--write-mysql",
            ]
            jobs.append((
                "paper/preprint",
                preprint_script,
                None,
                preprint_argv,
            ))

    failed = common.run_sites(jobs, args.workers) if jobs else []
    common.log(f"爬虫完成 {len(jobs) - len(failed)}/{len(jobs)}")
    if failed:
        common.log("爬虫失败站点: " + ", ".join(failed))
        common.log("========== crawl 结束（有失败） ==========")
        return 1
    common.log("========== crawl 完成 ==========")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
