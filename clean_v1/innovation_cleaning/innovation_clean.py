"""
创新资讯 —— 打分入库（写 aiot_spider_innovation_middle_v1）

流程：站内去重已在 innovation_dedup 完成。本脚本只处理尚未进 middle 的行，
跳过已标 is_duplicate=1 的行，其余交给 clean_pipeline_v2 的资讯规则
（filter_innovation_articles，auto_route_by_website=False）。
relevant 与 title_cn 写入 middle。GPT 失败立即暂停，不写假数据。

站点：arstechnica / engadget / scienceorg / techcrunch / technode / theverge / 2firsts
"""

from __future__ import annotations

import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = _SCRIPT_DIR
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
_INNOVATION_DIR = os.path.abspath(os.path.join(_SCRIPT_DIR, "..", "..", "spider", "innovation_spider"))
if os.path.isdir(_INNOVATION_DIR) and _INNOVATION_DIR not in sys.path:
    sys.path.insert(0, _INNOVATION_DIR)
_CLEAN_V1 = os.path.abspath(os.path.join(_SCRIPT_DIR, ".."))
if _CLEAN_V1 not in sys.path:
    sys.path.insert(0, _CLEAN_V1)

try:
    try:
        from common.env import load_env_file
    except Exception:
        from env_loader import load_env_file
except Exception:
    def load_env_file(*_a, **_k):
        import os as _os
        for _d in (_os.path.dirname(_os.path.abspath(__file__)), _os.getcwd()):
            _p = _os.path.join(_d, ".env")
            if _os.path.isfile(_p):
                with open(_p, encoding="utf-8") as _f:
                    for _ln in _f:
                        _ln = _ln.strip()
                        if _ln and not _ln.startswith("#") and "=" in _ln:
                            _key, _val = _ln.split("=", 1)
                            _os.environ.setdefault(_key.strip(), _val.strip().strip('"').strip("'"))
                break

load_env_file()

import innovation_mysql_middle as db
import v2_score

WEBSITE_KEYS = [
    "arstechnica", "engadget", "scienceorg", "techcrunch", "technode", "theverge", "2firsts",
]

_LOG = logging.getLogger("innovation_clean")


def _setup_logger() -> str:
    root = os.path.abspath(os.path.join(_SCRIPT_DIR, "..", ".."))
    pipeline_dir = os.path.join(root, "pipeline")
    if pipeline_dir not in sys.path:
        sys.path.insert(0, pipeline_dir)
    import daily_log

    log_path = (os.environ.get("INNOVATION_CLEAN_LOG") or "").strip()
    if not log_path:
        log_path = daily_log.daily_log_path(root)
    return daily_log.attach_file_logger(_LOG, log_path, "innovation_clean_v1")


def _abort_clean(*, website: str, err: Exception, log_path: str, done: int, kept: int) -> None:
    is_gpt = v2_score.is_gpt_error(err)
    kind = "GPT 调用失败" if is_gpt else "运行出错（非 GPT，可能是数据库/字段/网络）"
    _LOG.error(
        "%s，清洗已暂停 | website=%s | 本站点已处理=%d 入库=%d | 错误: %s",
        kind, website, done, kept, err,
        exc_info=not is_gpt,
    )
    print("\n[错误] %s，清洗已暂停（未写入本批失败数据）" % kind)
    print("  站点: %s" % website)
    print("  原因: %s" % err)
    print("  日志: %s" % log_path)
    if is_gpt:
        print("  提示: 修复 OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_PROXY / 网络后重新运行；失败前已入库的数据无需重跑")
    else:
        print("  提示: 若是 \"Unknown column\" 则表结构缺列，请按 innovation_mysql_middle.py 里的 ALTER 语句补列后重跑；")
        print("        若是连接类错误，检查数据库网络与 INNOVATION_MYSQL_* 配置。")


def run() -> int:
    log_path = _setup_logger()
    batch = int(os.environ.get("INNOVATION_CLEAN_BATCH", "30"))
    max_total = int(os.environ.get("INNOVATION_CLEAN_MAX_TOTAL", "0"))

    print("== 创新资讯清洗（v2 资讯规则，不按站点改道）==")
    print(f"batch={batch}, max_total(每站点上限，0=不限制)={max_total}")
    print(f"源表: {db.SOURCE_TABLE} -> 目标表: {db.MIDDLE_TABLE}")
    print(f"日志: {log_path}")
    _gpt_model = os.environ.get("INNOVATION_GPT_MODEL_FILTER", "gpt-5.4")
    _gpt_base = (os.environ.get("OPENAI_BASE_URL") or "").strip() or "(OpenAI 官方)"
    print(f"GPT 模型: {_gpt_model} | 网关: {_gpt_base}")
    _LOG.info("清洗任务启动 batch=%s max_total=%s model=%s base=%s", batch, max_total, _gpt_model, _gpt_base)

    grand_done = grand_kept = grand_dupskip = grand_scored = 0

    def _clean_one(website):
        print(f"\n--- 开始: {website} ---")
        _LOG.info("开始站点: %s", website)
        done = kept = dupskip = scored = 0
        try:
            while True:
                if max_total > 0 and done >= max_total:
                    break
                pending = db.fetch_pending_source_rows(website, limit=batch)
                if not pending:
                    break
                if max_total > 0:
                    pending = pending[: max_total - done]
                for row in pending:
                    row.setdefault("website", website)
                dup_urls = db.fetch_duplicate_urls([str(r.get("detail_url") or "") for r in pending])
                keep = []
                for row in pending:
                    if str(row.get("detail_url") or "") in dup_urls:
                        done += 1
                        dupskip += 1
                        print(f"  - 跳过(已判重复) | {str(row.get('title') or '')[:40]}")
                        _LOG.info("跳过重复: url=%s", row.get("detail_url"))
                    else:
                        keep.append(row)
                if not keep:
                    continue
                scored += len(keep)
                n, n_kept = v2_score.apply_rows(keep, "innovation", db.upsert_middle_row)
                done += n
                kept += n_kept
        except Exception as exc:
            _abort_clean(website=website, err=exc, log_path=log_path, done=done, kept=kept)
            raise
        print(f"--- 完成: {website} | 拉取 {done} | 重复跳过 {dupskip} | 送v2 {scored} | 相关 {kept} ---")
        _LOG.info("完成站点: %s | 拉取=%d 重复跳过=%d 送v2=%d 相关=%d", website, done, dupskip, scored, kept)
        return done, kept, dupskip, scored

    sites = list(WEBSITE_KEYS)
    only_site = (os.environ.get("INNOVATION_CLEAN_ONLY_WEBSITE") or "").strip()
    if only_site:
        sites = [s for s in sites if s == only_site]
    workers = max(1, int(os.environ.get("INNOVATION_CLEAN_WORKERS", "1") or "1"))
    print(f"站点并发: {min(workers, max(1, len(sites)))} / 站点数 {len(sites)}")

    def _acc(stats):
        nonlocal grand_done, grand_kept, grand_dupskip, grand_scored
        grand_done += stats[0]
        grand_kept += stats[1]
        grand_dupskip += stats[2]
        grand_scored += stats[3]

    failed_sites: list[str] = []

    def _note_fail(website, exc: Exception) -> None:
        failed_sites.append(website)
        print(f"[站点失败] {website}: {type(exc).__name__}: {exc}")
        _LOG.error("站点失败，继续其余站点: %s | %s", website, exc)

    if workers <= 1 or len(sites) <= 1:
        for website in sites:
            try:
                _acc(_clean_one(website))
            except Exception as exc:
                _note_fail(website, exc)
    else:
        with ThreadPoolExecutor(max_workers=min(workers, len(sites))) as ex:
            futs = {ex.submit(_clean_one, w): w for w in sites}
            for fut in as_completed(futs):
                website = futs[fut]
                try:
                    _acc(fut.result())
                except Exception as exc:
                    _note_fail(website, exc)

    if failed_sites:
        print(f"\n[清洗未完成] {', '.join(failed_sites)} | 已完成站点仍已写入 middle")
        _LOG.error("清洗未完成站点: %s | 拉取=%d 相关=%d", ",".join(failed_sites), grand_done, grand_kept)
        return 1

    print(f"\n全部完成 | 拉取 {grand_done} | 重复跳过 {grand_dupskip} | 送v2 {grand_scored} | 相关 {grand_kept}")
    _LOG.info("清洗任务正常结束 | 拉取=%d 重复跳过=%d 送v2=%d 相关=%d", grand_done, grand_dupskip, grand_scored, grand_kept)
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
