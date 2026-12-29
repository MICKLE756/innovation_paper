"""把预印本窗口内论文写入论文源表 aiot_spider_paper。

复用 papers_spider/paper_mysql：按 (website, detail_url) INSERT IGNORE。
连接读 PAPER_MYSQL_* / INNOVATION_MYSQL_*；PAPER_MYSQL_DISABLE=1 时跳过。
"""

from __future__ import annotations

import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Mapping

_PREPRINT_DIR = Path(__file__).resolve().parent
_PAPERS_SPIDER = _PREPRINT_DIR.parent  # spider/papers_spider
_PROJECT_ROOT = _PREPRINT_DIR.parent.parent.parent  # inforpaper

SOURCE_NAMES = {
    "arxiv": "arXiv预印本",
    "biorxiv": "bioRxiv预印本",
    "medrxiv": "medRxiv预印本",
}


def load_project_env() -> None:
    """加载项目根 .env，不覆盖已有环境变量。"""
    env_path = _PROJECT_ROOT / ".env"
    if not env_path.is_file():
        return
    with env_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


def _import_paper_mysql():
    path = str(_PAPERS_SPIDER)
    if path not in sys.path:
        sys.path.insert(0, path)
    import paper_mysql  # noqa: WPS433

    return paper_mysql


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _tags_from_paper(row: Mapping[str, Any]) -> str:
    tags = []
    for name, key in (
        ("论文编号", "paper_id"),
        ("版本", "version"),
        ("DOI", "doi"),
        ("论文更新时间", "updated"),
        ("分类", "category"),
    ):
        val = _text(row.get(key))
        if val:
            tags.append(f"{name}:{val}")
    return "；".join(tags)


def paper_to_zh_row(row: Mapping[str, Any]) -> tuple[str, dict[str, str]]:
    """窗口内论文行 → (website, 中文列 dict)，供 paper_mysql 使用。"""
    website = _text(row.get("source") or row.get("website")).lower()
    title = _text(row.get("title"))
    url = _text(row.get("url") or row.get("detail_url"))
    if not website or not title or not url:
        raise ValueError("缺少 website/source、title 或详情链接")

    published = _text(row.get("published") or row.get("publish_time"))
    abstract = _text(row.get("abstract") or row.get("summary"))
    content = _text(row.get("content")) or abstract
    tags = _text(row.get("tags")) or _tags_from_paper(row)

    zh = {
        "标题": title,
        "发布时间": published,
        "发布日期": published[:10] if published else _text(row.get("publish_date")),
        "作者": _text(row.get("authors") or row.get("author")),
        "摘要": abstract,
        "详情页URL": url,
        "来源信息": SOURCE_NAMES.get(website, website),
        "标签": tags,
        "文章类型": _text(row.get("article_type")) or "科研论文-预印本",
        "原文内容": content,
    }
    return website, zh


def en_record_to_zh_row(record: Mapping[str, Any]) -> tuple[str, dict[str, str]]:
    """db_papers 英文字段 → (website, 中文列 dict)。"""
    website = _text(record.get("website")).lower()
    title = _text(record.get("title"))
    url = _text(record.get("detail_url"))
    if not website or not title or not url:
        raise ValueError("缺少 website、title 或 detail_url")
    abstract = _text(record.get("summary"))
    content = _text(record.get("content")) or abstract
    zh = {
        "标题": title,
        "发布时间": _text(record.get("publish_time")),
        "发布日期": _text(record.get("publish_date")) or _text(record.get("publish_time"))[:10],
        "作者": _text(record.get("author")),
        "摘要": abstract,
        "详情页URL": url,
        "来源信息": _text(record.get("source")) or SOURCE_NAMES.get(website, website),
        "标签": _text(record.get("tags")),
        "文章类型": _text(record.get("article_type")) or "科研论文-预印本",
        "原文内容": content,
    }
    return website, zh


def write_zh_rows_by_website(rows_by_website: Mapping[str, list[dict[str, str]]]) -> dict[str, int]:
    """按 website 批量 INSERT IGNORE，返回各站新插入条数。"""
    load_project_env()
    paper_mysql = _import_paper_mysql()
    inserted: dict[str, int] = {}
    for website, rows in rows_by_website.items():
        if not website or not rows:
            inserted[website] = 0
            continue
        inserted[website] = int(paper_mysql.upsert_paper_rows(rows, website) or 0)
    return inserted


def write_papers_to_mysql(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """窗口内论文 → aiot_spider_paper。返回统计。"""
    by_site: dict[str, list[dict[str, str]]] = defaultdict(list)
    errors = []
    for row in rows:
        try:
            website, zh = paper_to_zh_row(row)
            by_site[website].append(zh)
        except Exception as exc:
            errors.append({
                "paper_id": row.get("paper_id"),
                "title": row.get("title"),
                "error": str(exc),
            })
    inserted = write_zh_rows_by_website(by_site)
    return {
        "mapped": sum(len(v) for v in by_site.values()),
        "inserted": inserted,
        "inserted_total": sum(inserted.values()),
        "errors": errors,
        "table": os.environ.get("PAPER_MYSQL_TABLE", "aiot_spider_paper"),
        "database": os.environ.get(
            "PAPER_MYSQL_DATABASE",
            os.environ.get("INNOVATION_MYSQL_DATABASE", ""),
        ),
    }


def write_en_records_to_mysql(records: list[Mapping[str, Any]]) -> dict[str, Any]:
    """db_papers 英文字段行 → aiot_spider_paper。"""
    by_site: dict[str, list[dict[str, str]]] = defaultdict(list)
    errors = []
    for record in records:
        try:
            website, zh = en_record_to_zh_row(record)
            by_site[website].append(zh)
        except Exception as exc:
            errors.append({
                "title": record.get("title"),
                "detail_url": record.get("detail_url"),
                "error": str(exc),
            })
    inserted = write_zh_rows_by_website(by_site)
    return {
        "mapped": sum(len(v) for v in by_site.values()),
        "inserted": inserted,
        "inserted_total": sum(inserted.values()),
        "errors": errors,
        "table": os.environ.get("PAPER_MYSQL_TABLE", "aiot_spider_paper"),
        "database": os.environ.get(
            "PAPER_MYSQL_DATABASE",
            os.environ.get("INNOVATION_MYSQL_DATABASE", ""),
        ),
    }
