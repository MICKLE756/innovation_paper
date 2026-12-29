"""
paper_mysql_middle.py —— 数据库读写层
读表：aiot_spider_paper（论文源表）
写表：aiot_spider_paper_middle_v1（relevant / is_duplicate / 翻译结果 / 三分数）

连接用环境变量（见你的 .env）：
  INNOVATION_MYSQL_HOST / INNOVATION_MYSQL_PORT / INNOVATION_MYSQL_USER
  INNOVATION_MYSQL_PASSWORD / INNOVATION_MYSQL_DATABASE

依赖：pip install pymysql

说明：
- “待处理”= 源表里 detail_url 尚未出现在 middle 表 => 天然支持断点续跑 / 每日增量。
- middle 每条都写入（无论 relevant 0/1、is_duplicate 0/1）。
- 在旧 middle 列之外落库 GPT 三分数、gate_stage、note，供后续评测。
  未送 GPT 的去重行三分数为空；content_cn 仍不落库。
"""

from __future__ import annotations

import hashlib
import os
import pymysql
from pymysql.cursors import DictCursor

SOURCE_TABLE = "aiot_spider_paper"
# v1：写入独立的 middle 表，便于与 clean/ 旧版做 A/B 对比，互不干扰
MIDDLE_TABLE = "aiot_spider_paper_middle_v1"


def _conn():
    return pymysql.connect(
        host=os.environ.get("INNOVATION_MYSQL_HOST", ""),
        port=int(os.environ.get("INNOVATION_MYSQL_PORT", "3306")),
        user=os.environ.get("INNOVATION_MYSQL_USER", ""),
        password=os.environ.get("INNOVATION_MYSQL_PASSWORD", ""),
        database=os.environ.get("INNOVATION_MYSQL_DATABASE", ""),
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=False,
    )


# 评测用打分列。已有表靠 ensure_score_columns 补齐，不重建、不改旧数据。
SCORE_COLUMNS = (
    ("ecig_hnb_score", "TINYINT UNSIGNED NULL COMMENT '电子烟/HNB 分；未打分为空'"),
    ("beauty_device_score", "TINYINT UNSIGNED NULL COMMENT '美容仪分；未打分为空'"),
    ("medical_atomization_score", "TINYINT UNSIGNED NULL COMMENT '医用雾化分；未打分为空'"),
    ("gate_stage", "VARCHAR(64) NULL COMMENT '过滤闸门阶段'"),
    ("note", "VARCHAR(255) NULL COMMENT '打分理由或闸门说明'"),
)

# ============================================================
# middle 表结构：旧列保留，并增加打分列
# ============================================================
MIDDLE_DDL = f"""
CREATE TABLE IF NOT EXISTS {MIDDLE_TABLE} (
    id                    BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    website               VARCHAR(128) NOT NULL,
    title                 TEXT NULL,
    title_cn              TEXT NULL,
    relevant              TINYINT(1) NOT NULL DEFAULT 0,
    dup_group_id          VARCHAR(64) NULL,
    is_duplicate          TINYINT(1) NOT NULL DEFAULT 0,
    publish_time          TEXT NULL,
    publish_date          VARCHAR(64) NULL,
    author                TEXT NULL,
    summary               TEXT NULL,
    detail_url            VARCHAR(2048) NOT NULL,
    source                TEXT NULL,
    tags                  TEXT NULL,
    article_type          VARCHAR(512) NULL,
    content               MEDIUMTEXT NULL,
    ecig_hnb_score        TINYINT UNSIGNED NULL COMMENT '电子烟/HNB 分；未打分为空',
    beauty_device_score   TINYINT UNSIGNED NULL COMMENT '美容仪分；未打分为空',
    medical_atomization_score TINYINT UNSIGNED NULL COMMENT '医用雾化分；未打分为空',
    gate_stage            VARCHAR(64) NULL COMMENT '过滤闸门阶段',
    note                  VARCHAR(255) NULL COMMENT '打分理由或闸门说明',
    updated_at            TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '首次插入时间（仅 INSERT，不因重复键更新）',
    PRIMARY KEY (id),
    UNIQUE KEY uk_website_detail_url (website, detail_url(512)),
    KEY idx_publish_date_id (publish_date, id),
    KEY idx_article_type (article_type(128)),
    KEY idx_relevant_publish (relevant, publish_date, id),
    KEY idx_source (source(255)),
    KEY idx_updated_at_id (updated_at, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""

# 写入 middle 的列（唯一键 website+detail_url；顺序即插入顺序）
_MIDDLE_COLUMNS = [
    "website", "title", "title_cn", "relevant", "dup_group_id", "is_duplicate",
    "publish_time", "publish_date", "author", "summary", "detail_url",
    "source", "tags", "article_type", "content",
    "ecig_hnb_score", "beauty_device_score", "medical_atomization_score",
    "gate_stage", "note",
]


def _optional_score(value):
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_text(value, limit: int):
    text = str(value or "").strip()
    return text[:limit] if text else None


def ensure_score_columns(table_name: str | None = None) -> list[str]:
    """已有表缺打分列则补上。不改已有行。返回本次新增的列名。"""
    table = table_name or MIDDLE_TABLE
    conn = _conn()
    added: list[str] = []
    try:
        with conn.cursor() as cur:
            cur.execute(f"SHOW COLUMNS FROM `{table}`")
            existing = {r["Field"] for r in cur.fetchall()}
            for name, ddl in SCORE_COLUMNS:
                if name in existing:
                    continue
                cur.execute(f"ALTER TABLE `{table}` ADD COLUMN `{name}` {ddl}")
                added.append(name)
        conn.commit()
        return added
    finally:
        conn.close()


def ensure_middle_table() -> None:
    """建表（若不存在），并给已有表补齐打分列。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(MIDDLE_DDL)
        conn.commit()
    finally:
        conn.close()
    ensure_score_columns()


def truncate_middle() -> None:
    """清空 middle 表（仅供 test 小批试跑前重置用；正式 all 不会调用）。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"TRUNCATE TABLE {MIDDLE_TABLE}")
        conn.commit()
    finally:
        conn.close()


def table_exists() -> bool:
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS c FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = %s",
                (MIDDLE_TABLE,),
            )
            return int(cur.fetchone()["c"]) > 0
    finally:
        conn.close()


def count_pending_by_site() -> dict:
    """各站点“待处理”（源表里未进 middle）条数。需 middle 表已存在。"""
    sql = f"""
        SELECT s.website AS website, COUNT(*) AS c
        FROM {SOURCE_TABLE} s
        LEFT JOIN {MIDDLE_TABLE} m ON s.detail_url = m.detail_url
        WHERE m.detail_url IS NULL
        GROUP BY s.website
    """
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            return {r["website"]: int(r["c"]) for r in cur.fetchall()}
    finally:
        conn.close()


def middle_stats() -> dict:
    """middle 表统计：总数 / relevant=1 / is_duplicate=1。"""
    sql = (
        f"SELECT COUNT(*) AS total, COALESCE(SUM(relevant=1),0) AS relevant, "
        f"COALESCE(SUM(is_duplicate=1),0) AS duplicate FROM {MIDDLE_TABLE}"
    )
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            r = cur.fetchone()
            return {"total": int(r["total"]), "relevant": int(r["relevant"]), "duplicate": int(r["duplicate"])}
    finally:
        conn.close()


# ============================================================
# 读：源表里尚未进 middle 的“待处理”行
# ============================================================
def fetch_pending_source_rows(website: str, limit: int = 1000) -> list[dict]:
    sql = f"""
        SELECT s.*
        FROM {SOURCE_TABLE} s
        LEFT JOIN {MIDDLE_TABLE} m ON s.detail_url = m.detail_url
        WHERE s.website = %s AND m.detail_url IS NULL
        ORDER BY s.id
        LIMIT %s
    """
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, (website, int(limit)))
            return list(cur.fetchall())
    finally:
        conn.close()


def fetch_duplicate_urls(detail_urls: list[str]) -> set[str]:
    """在给定的一批 detail_url 中，返回 middle 里已标记 is_duplicate=1 的那些。
    用于 clean 打分前的“双保险”：即使执行顺序有误或并发，也不给重复项花 GPT。"""
    urls = [u for u in (detail_urls or []) if u]
    if not urls:
        return set()
    placeholders = ",".join(["%s"] * len(urls))
    sql = f"SELECT detail_url FROM {MIDDLE_TABLE} WHERE is_duplicate = 1 AND detail_url IN ({placeholders})"
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, urls)
            return {r["detail_url"] for r in cur.fetchall()}
    finally:
        conn.close()


def fetch_middle_reps(days: int = 0) -> list[dict]:
    """取 middle 里的“代表”行(is_duplicate=0)作为去重锚点。
    days>0：仅最近 N 天；days<=0：全部（增量全量查重用）。
    只取指纹所需字段(title/summary)，不取 content，保持轻量。"""
    base = f"SELECT detail_url, title, summary, website FROM {MIDDLE_TABLE} WHERE is_duplicate = 0"
    conn = _conn()
    try:
        with conn.cursor() as cur:
            if days and days > 0:
                cur.execute(base + " AND updated_at >= (NOW() - INTERVAL %s DAY)", (int(days),))
            else:
                cur.execute(base)
            return list(cur.fetchall())
    finally:
        conn.close()


# ============================================================
# 写：把分析结果 upsert 进 middle（按 detail_url 去重更新）
# ============================================================
def _build_record(row: dict, res: dict) -> dict:
    # content_cn 仍不落库。未送 GPT 的行三分数保持为空。
    return {
        "website": row.get("website"),
        "title": row.get("title"),
        "title_cn": res.get("title_cn", "") or "",
        "relevant": 1 if bool(res.get("relevant")) else 0,
        "dup_group_id": (res.get("dup_group_id") or "")[:64],
        "is_duplicate": 1 if int(res.get("is_duplicate", 0) or 0) else 0,
        "publish_time": row.get("publish_time"),
        "publish_date": row.get("publish_date"),
        "author": row.get("author"),
        "summary": row.get("summary"),
        "detail_url": row.get("detail_url"),
        "source": row.get("source") or row.get("section_source"),
        "tags": row.get("tags"),
        "article_type": row.get("article_type"),
        "content": row.get("content"),
        "ecig_hnb_score": _optional_score(res.get("ecig_hnb_score")),
        "beauty_device_score": _optional_score(res.get("beauty_device_score")),
        "medical_atomization_score": _optional_score(res.get("medical_atomization_score")),
        "gate_stage": _optional_text(res.get("gate_stage"), 64),
        "note": _optional_text(res.get("note"), 255),
    }


def _upsert_sql() -> str:
    col_sql = ",".join("`%s`" % c for c in _MIDDLE_COLUMNS)
    ph = ",".join(["%s"] * len(_MIDDLE_COLUMNS))
    upd = ",".join("`%s`=VALUES(`%s`)" % (c, c) for c in _MIDDLE_COLUMNS if c != "detail_url")
    return f"INSERT INTO {MIDDLE_TABLE} ({col_sql}) VALUES ({ph}) ON DUPLICATE KEY UPDATE {upd}"


def upsert_middle_row(row: dict, res: dict) -> bool:
    """写入/更新一行 middle。res 可含 relevant/is_duplicate/dup_group_id/title_cn 和打分列。"""
    rec = _build_record(row, res)
    sql = _upsert_sql()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, [rec[c] for c in _MIDDLE_COLUMNS])
        conn.commit()
        return True
    finally:
        conn.close()


def upsert_middle_rows(items: list[tuple[dict, dict]]) -> int:
    """批量写入/更新 middle。items = [(row, res), ...]。返回写入条数。一条连接 executemany，适合去重批量标记。"""
    if not items:
        return 0
    sql = _upsert_sql()
    params = [[_build_record(row, res)[c] for c in _MIDDLE_COLUMNS] for row, res in items]
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.executemany(sql, params)
        conn.commit()
        return len(params)
    finally:
        conn.close()


def mark_duplicate_rows(pairs: list[tuple[dict, str]]) -> int:
    """把重复项批量写入 middle：relevant=0, is_duplicate=1, dup_group_id=同组共享的短哈希。
    pairs=[(row, rep_url),...]；同一代表下的所有重复项共享同一个 dup_group_id，便于分组查询。"""
    items = []
    for row, rep_url in pairs:
        gid = "g_" + hashlib.md5((rep_url or "").encode("utf-8")).hexdigest()[:16]
        res = {
            "relevant": False, "is_duplicate": 1, "dup_group_id": gid,
            "title_cn": "", "gate_stage": "dedup",
        }
        items.append((row, res))
    return upsert_middle_rows(items)


def fetch_relevant_missing_title_cn(websites: list[str]) -> list[dict]:
    """middle 里 relevant=1、标题译文为空的行。只取补翻译需要的列。"""
    sites = [w for w in websites if w]
    if not sites:
        return []
    placeholders = ",".join(["%s"] * len(sites))
    sql = f"""
        SELECT detail_url, title
        FROM {MIDDLE_TABLE}
        WHERE relevant = 1 AND is_duplicate = 0
          AND website IN ({placeholders})
          AND (title_cn IS NULL OR title_cn = '')
        ORDER BY id
    """
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, sites)
            return list(cur.fetchall())
    finally:
        conn.close()


def update_title_cn(pairs: list[tuple[str, str]]) -> int:
    """按 detail_url 只更新 title_cn，不改判定结果和其他列。"""
    rows = [(cn, url) for url, cn in pairs if url and cn]
    if not rows:
        return 0
    sql = f"UPDATE {MIDDLE_TABLE} SET title_cn=%s WHERE detail_url=%s"
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.executemany(sql, rows)
        conn.commit()
        return len(rows)
    finally:
        conn.close()


def list_source_websites() -> list[str]:
    """从源表取所有 website 取值（paper 的来源可能与 innovation 不同，动态获取避免写死）。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT DISTINCT website FROM {SOURCE_TABLE} WHERE website IS NOT NULL")
            return [r["website"] for r in cur.fetchall() if r.get("website")]
    finally:
        conn.close()
