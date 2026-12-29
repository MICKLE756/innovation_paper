"""资讯过滤薄入口（对应原 innovation_filter_v2.py，内部复用 filter_core + INNOVATION_CONFIG）。

特点：
- 默认使用「差异板块 A（资讯版略宽松）」+ 按方向阈值（ecig_hnb > 55, beauty > 60, medical > 60）。
- 兼容原脚本常用函数签名：score_one_article / score_articles_batch / translate_titles_batch。
- 新增推荐全链路入口：filter_innovation_articles（含 L3.1 跨站语义去重 + L3.2 付费墙闸 + L4/L5/L6）。
"""
from __future__ import annotations

from typing import Any

from filter_core import (
    GptApiError,
    run_filter_pipeline,
    translate_titles_batch,
)
from prompts_config import (
    INNOVATION_CONFIG,
    INNOVATION_SYSTEM_PROMPT,
    PolicyConfig,
    build_configs,
)

__all__ = [
    "GptApiError",
    "INNOVATION_CONFIG",
    "INNOVATION_SYSTEM_PROMPT",
    "filter_innovation_articles",
    "score_one_article",
    "score_articles_batch",
    "translate_titles_batch",
]


def filter_innovation_articles(
    articles: list[dict[str, Any]],
    *,
    history_articles: list[dict[str, Any]] | None = None,
    auto_route_by_website: bool = True,
    enable_cross_site_dedup: bool = True,
    cross_site_shadow: bool = False,
    embedding_mode: str = "auto",
    translate_titles: bool = True,
    thresholds: dict[str, int] | None = None,
    model: str | None = None,
    skip_gpt: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """推荐主入口：运行完整 L3 -> L4 -> L5 -> L6 资讯过滤流水线。"""
    cfg: PolicyConfig = INNOVATION_CONFIG
    if thresholds:
        cfg, _, _ = build_configs(innovation_thresholds=thresholds)
    return run_filter_pipeline(
        articles,
        default_config=cfg,
        auto_route_by_website=auto_route_by_website,
        history_articles=history_articles,
        enable_cross_site_dedup=enable_cross_site_dedup,
        cross_site_shadow=cross_site_shadow,
        embedding_mode=embedding_mode,
        translate_titles=translate_titles,
        model=model,
        skip_gpt=skip_gpt,
    )


def score_one_article(
    *,
    title: str,
    summary: str = "",
    content: str = "",
    website: str = "",
    model: str | None = None,
    thresholds: dict[str, int] | None = None,
) -> dict[str, Any]:
    """向后兼容单条打分接口（不翻译标题）。"""
    res, _ = filter_innovation_articles(
        [{"id": "single", "title": title, "summary": summary, "content": content, "website": website}],
        enable_cross_site_dedup=False,
        translate_titles=False,
        thresholds=thresholds,
        model=model,
    )
    return res[0]


def score_articles_batch(
    *,
    articles: list[dict[str, Any]],
    history_articles: list[dict[str, Any]] | None = None,
    model: str | None = None,
    thresholds: dict[str, int] | None = None,
    enable_cross_site_dedup: bool = True,
    translate_titles: bool = False,
) -> list[dict[str, Any]]:
    """向后兼容批量打分接口（默认不翻译，可按需开启 translate_titles=True）。"""
    res, _ = filter_innovation_articles(
        articles,
        history_articles=history_articles,
        enable_cross_site_dedup=enable_cross_site_dedup,
        translate_titles=translate_titles,
        thresholds=thresholds,
        model=model,
    )
    return res
