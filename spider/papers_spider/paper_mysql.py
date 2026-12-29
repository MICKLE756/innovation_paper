"""
论文采集 v2：将论文/文章行写入 MySQL（与 Excel 列一致）。

增量策略：仅插入库中尚不存在的 (website + detail_url)；已存在的行不修改、不覆盖（INSERT IGNORE）。

表名固定为：aiot_spider_paper
关闭写入：PAPER_MYSQL_DISABLE=1

数据库连接优先读环境变量（便于生产不落盘密码）：
PAPER_MYSQL_HOST / PORT / USER / PASSWORD / DATABASE
"""

import os

from typing import Any, Mapping

import common_paper_v2 as _com_v2


_ROW_KEYS = list(_com_v2.OUTPUT_COLUMNS)

TABLE_NAME = os.environ.get("PAPER_MYSQL_TABLE", "aiot_spider_paper").strip() or "aiot_spider_paper"

_COL_MAP_ZH_TO_EN = {
    "标题": "title",
    "发布时间": "publish_time",
    "发布日期": "publish_date",
    "作者": "author",
    "摘要": "summary",
    "详情页URL": "detail_url",
    "来源信息": "source",
    "标签": "tags",
    "文章类型": "article_type",
    "原文内容": "content",
}

_DB_COLS = [_COL_MAP_ZH_TO_EN.get(k, k) for k in _ROW_KEYS]

DB_CONFIG = {
    "host": os.environ.get("PAPER_MYSQL_HOST", os.environ.get("INNOVATION_MYSQL_HOST", "10.101.22.206")),
    "port": int(os.environ.get("PAPER_MYSQL_PORT", os.environ.get("INNOVATION_MYSQL_PORT", "3306"))),
    "user": os.environ.get("PAPER_MYSQL_USER", os.environ.get("INNOVATION_MYSQL_USER", "agent")),
    "password": os.environ.get("PAPER_MYSQL_PASSWORD", os.environ.get("INNOVATION_MYSQL_PASSWORD", "Smoore2026@")),
    "database": os.environ.get("PAPER_MYSQL_DATABASE", os.environ.get("INNOVATION_MYSQL_DATABASE", "aiot_agent")),
    "charset": "utf8mb4",
}

_table_ensured = False
_pymysql_missing_warned = False


def _is_db_disabled():
    flag = (os.environ.get("PAPER_MYSQL_DISABLE") or "").strip().lower()
    return flag in ("1", "true", "yes", "on")


def _require_pymysql_or_skip():
    global _pymysql_missing_warned
    try:
        import pymysql  # noqa: F401

        return True
    except Exception:
        if not _pymysql_missing_warned:
            print("  MySQL：未安装 pymysql，跳过写入（pip install pymysql）")
            _pymysql_missing_warned = True
        return False


def _backtick(col):
    return "`" + str(col).replace("`", "``") + "`"


def _mysql_col_type(db_col):
    if db_col == "detail_url":
        return "VARCHAR(2048) NOT NULL"
    if db_col == "publish_date":
        return "VARCHAR(64)"
    if db_col == "article_type":
        return "VARCHAR(512)"
    if db_col == "content":
        return "MEDIUMTEXT"
    return "TEXT"


def _build_create_sql():
    body_lines = [
        "  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,",
        "  `website` VARCHAR(128) NOT NULL COMMENT '子项目目录名',",
    ]
    for db_c in _DB_COLS:
        body_lines.append("  %s %s," % (_backtick(db_c), _mysql_col_type(db_c)))
    body_lines.extend(
        [
            "  `updated_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '首次插入时间（仅 INSERT，不因重复键更新）',",
            "  PRIMARY KEY (`id`),",
            "  UNIQUE KEY `uk_website_detail_url` (`website`, `detail_url`(512))",
        ]
    )
    inner = "\n".join(body_lines)
    return "CREATE TABLE IF NOT EXISTS `%s` (\n%s\n) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;" % (TABLE_NAME, inner)


_CREATE_SQL = _build_create_sql()


def _connect():
    import pymysql

    return pymysql.connect(
        host=DB_CONFIG["host"],
        port=int(DB_CONFIG["port"]),
        user=DB_CONFIG["user"],
        password=DB_CONFIG["password"],
        database=DB_CONFIG["database"],
        charset=DB_CONFIG.get("charset", "utf8mb4"),
        autocommit=False,
    )


def ensure_table(conn):
    global _table_ensured
    with conn.cursor() as cur:
        cur.execute(_CREATE_SQL)
    conn.commit()
    _table_ensured = True


def _row_tuple(website, row):
    if not (row.get("详情页URL") or "").strip():
        return None
    vals = [website]
    for k in _ROW_KEYS:
        v = row.get(k, "")
        if v is None:
            v = ""
        vals.append(str(v))
    return tuple(vals)


def fetch_existing_detail_urls(website):
    """
    读取库中该站点已有 detail_url，用于采集中跳过已入库文章。
    失败或未启用 MySQL 时返回空集合。
    """
    if _is_db_disabled() or not _require_pymysql_or_skip():
        return set()

    w = (website or "").strip()
    if not w:
        return set()

    conn = _connect()
    try:
        if not _table_ensured:
            ensure_table(conn)
        sql = (
            "SELECT detail_url FROM `%s` WHERE website = %%s "
            "AND detail_url IS NOT NULL AND detail_url <> ''"
        ) % TABLE_NAME
        with conn.cursor() as cur:
            cur.execute(sql, (w,))
            rows = cur.fetchall()
        return {str(r[0]).strip() for r in rows if r and r[0]}
    except Exception as e:
        print("  MySQL 读取已有 URL 失败: %s" % (e,))
        return set()
    finally:
        conn.close()


def fetch_detail_urls_matching(website, url_contains=None, title_equals=None):
    """
    按 URL 子串、标题精确匹配查询 detail_url（供重采筛选）。
    失败或未启用 MySQL 时返回空集合。
    """
    if _is_db_disabled() or not _require_pymysql_or_skip():
        return set()

    w = (website or "").strip()
    if not w:
        return set()

    conn = _connect()
    try:
        if not _table_ensured:
            ensure_table(conn)
        sql = (
            "SELECT detail_url FROM `%s` WHERE website = %%s "
            "AND detail_url IS NOT NULL AND detail_url <> ''"
        ) % TABLE_NAME
        params = [w]
        if url_contains:
            sql += " AND detail_url LIKE %s"
            params.append("%%%s%%" % url_contains)
        if title_equals is not None:
            sql += " AND title = %s"
            params.append(title_equals)
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        return {str(r[0]).strip() for r in rows if r and r[0]}
    except Exception as e:
        print("  MySQL 条件查询 URL 失败: %s" % (e,))
        return set()
    finally:
        conn.close()


def delete_paper_rows_by_urls(website, urls):
    """
    按 (website, detail_url) 删除行，供重采前清理旧数据。
    返回删除行数。
    """
    if _is_db_disabled() or not _require_pymysql_or_skip():
        return 0

    w = (website or "").strip()
    if not w:
        return 0
    url_list = [str(u).strip() for u in (urls or []) if str(u).strip()]
    if not url_list:
        return 0

    conn = _connect()
    deleted = 0
    try:
        if not _table_ensured:
            ensure_table(conn)
        sql = "DELETE FROM `%s` WHERE website = %%s AND detail_url = %%s" % TABLE_NAME
        with conn.cursor() as cur:
            for url in url_list:
                cur.execute(sql, (w, url))
                if cur.rowcount and cur.rowcount > 0:
                    deleted += cur.rowcount
        conn.commit()
        return deleted
    except Exception as e:
        print("  MySQL 删除待重采 URL 失败: %s" % (e,))
        return 0
    finally:
        conn.close()


def upsert_paper_rows(rows, website):
    """
    rows: list[dict]，键为中文列名（与 common_paper_v2.OUTPUT_COLUMNS 一致）
    返回：成功插入的行数（已存在的不计）
    """
    global _table_ensured
    if _is_db_disabled() or not _require_pymysql_or_skip():
        return 0

    w = (website or "").strip()
    if not w:
        return 0

    cols = ["website"] + _DB_COLS
    cols_sql = ", ".join([_backtick(c) for c in cols])
    placeholders = ", ".join(["%s"] * len(cols))
    sql = "INSERT IGNORE INTO `%s` (%s) VALUES (%s)" % (TABLE_NAME, cols_sql, placeholders)

    inserted = 0
    conn = _connect()
    try:
        if not _table_ensured:
            ensure_table(conn)
        with conn.cursor() as cur:
            for r in rows:
                tup = _row_tuple(w, r)
                if not tup:
                    continue
                cur.execute(sql, tup)
                if cur.rowcount and cur.rowcount > 0:
                    inserted += 1
        conn.commit()
        return inserted
    finally:
        conn.close()

