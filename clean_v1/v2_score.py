"""把源表行交给 v2_filter 打分。按调用方指定资讯或论文，不按站点改道。"""
from __future__ import annotations

import os
import sys
from typing import Any

_V2_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v2_filter")

GptApiError = RuntimeError
_FILTERS: tuple | None = None


def _filters():
    global GptApiError, _FILTERS
    if _FILTERS is not None:
        return _FILTERS
    if _V2_DIR not in sys.path:
        sys.path.insert(0, _V2_DIR)
    from filter_core import GptApiError as _GptApiError
    from innovation_filter import filter_innovation_articles
    from paper_filter import filter_paper_articles

    GptApiError = _GptApiError
    _FILTERS = (filter_innovation_articles, filter_paper_articles)
    return _FILTERS


def is_gpt_error(err: BaseException) -> bool:
    _filters()
    return isinstance(err, GptApiError)


def _article(row: dict) -> dict[str, Any]:
    pub = row.get("publish_date")
    return {
        "id": row.get("id") or row.get("detail_url") or "",
        "website": row.get("website") or "",
        "title": row.get("title") or "",
        "summary": row.get("summary") or "",
        "content": row.get("content") or "",
        "detail_url": row.get("detail_url") or "",
        "publish_date": str(pub or "")[:10],
        "publish_time": str(row.get("publish_time") or ""),
    }


def to_middle(res: dict | None) -> dict[str, Any]:
    """压成 middle 能写入的字段。relevant 为真才带 title_cn；批内重复写 is_duplicate=1。"""
    item = res or {}
    gate = str(item.get("gate_stage") or "")
    relevant = item.get("relevant") is True
    return {
        "relevant": relevant,
        "title_cn": str(item.get("title_cn") or "").strip() if relevant else "",
        "is_duplicate": 1 if gate.startswith("l3_dup") else 0,
        "gate_stage": gate,
        "ecig_hnb_score": item.get("ecig_hnb_score"),
        "beauty_device_score": item.get("beauty_device_score"),
        "medical_atomization_score": item.get("medical_atomization_score"),
        "note": str(item.get("note") or item.get("reason") or gate)[:255],
    }


def apply_rows(rows: list[dict], kind: str, upsert) -> tuple[int, int]:
    """打分并逐条 upsert。返回 (写入条数, relevant 条数)。"""
    results = score_rows(rows, kind)
    kept = 0
    for row, res in zip(rows, results):
        upsert(row, res)
        if res.get("relevant"):
            kept += 1
        mark = "✓ 相关" if res.get("relevant") else "- 无关"
        scores = (
            f"{res.get('ecig_hnb_score')}/{res.get('beauty_device_score')}/{res.get('medical_atomization_score')}"
        )
        print(
            f"  {mark} | {res.get('gate_stage') or '-'} | {scores}"
            f" | {(res.get('title_cn') or str(row.get('title') or ''))[:24]}"
        )
    return len(rows), kept


def score_rows(rows: list[dict], kind: str) -> list[dict]:
    """kind 为 innovation 或 paper。返回与 rows 等长、可直接 upsert 的判定。"""
    if kind not in ("innovation", "paper"):
        raise ValueError("kind 必须是 innovation 或 paper")
    if not rows:
        return []
    filter_innovation_articles, filter_paper_articles = _filters()
    runner = filter_innovation_articles if kind == "innovation" else filter_paper_articles
    results, _summary = runner(
        [_article(r) for r in rows],
        auto_route_by_website=False,
        enable_cross_site_dedup=True,
        translate_titles=True,
    )
    if len(results) != len(rows):
        raise GptApiError(f"v2 返回 {len(results)} 条，输入 {len(rows)} 条")
    return [to_middle(item) for item in results]
