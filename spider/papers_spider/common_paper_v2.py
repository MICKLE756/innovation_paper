"""
「papers」各站 v2 采集共用：统一 Excel 列、日期规范化、增量合并，并可选同步写入 MySQL 表。

目标：
- 各站点爬虫输出字段统一，便于后续清洗与界面呈现
- 增量：Excel 按「详情页URL」去重；MySQL 按 (website, detail_url) 去重
- 各站 v2 列表默认全量翻页；可选环境变量 PAPER_MAX_PAGES 限制列表页数（调试）
- MySQL：默认每采满 PAPER_MYSQL_BATCH_SIZE 条（默认 10）批量写入；同时合并写入 Excel，避免「库里有、文件未更新或中断丢文件」。
  设为 0 则仅在 save_merged_excel 末尾一次性写 Excel + MySQL（旧行为）。
  （innovation 未设 INNOVATION_MYSQL_BATCH_SIZE 时也会读取 PAPER_MYSQL_BATCH_SIZE，两处可统一配置。）

说明：
- 本模块仅负责“行结构与保存”；各站点的抓取逻辑在各自的 *_v2.py 中实现
- 图片不采集（按说明要求）
"""

import os
import re
from datetime import datetime, timedelta, timezone

import pandas as pd
from dateutil import parser as date_parser

_PAPERS_SPIDER_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_PAPERS_SPIDER_DIR))


def default_paper_output_dir() -> str:
    raw = (os.environ.get("PAPER_OUTPUT_DIR") or "").strip()
    if raw:
        return raw
    return os.path.join(_PROJECT_ROOT, "output", "daily", "papers")


def resolve_output_file(website_key: str, default_name: str | None = None) -> str:
    """论文 Excel 副本路径。默认写到 output/daily/papers，不落到爬虫目录。"""
    env_file = (os.environ.get("PAPER_OUTPUT_FILE") or "").strip()
    out_dir = default_paper_output_dir()
    if env_file:
        path = env_file if os.path.isabs(env_file) else os.path.join(out_dir, env_file)
    else:
        name = (default_name or "").strip() or ("%s.xlsx" % ((website_key or "").strip() or "paper"))
        path = name if os.path.isabs(name) else os.path.join(out_dir, name)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    return path


# 论文采集统一字段（中文表头）
# 界面主要用：标题、详情页URL、摘要、来源信息（期刊）
OUTPUT_COLUMNS = [
    "标题",
    "发布时间",
    "发布日期",
    "作者",
    "摘要",
    "详情页URL",
    "来源信息",
    "标签",
    "文章类型",
    "原文内容",
]


def _strip(s):
    return (s or "").strip() if isinstance(s, str) else (str(s).strip() if s is not None else "")

def normalize_publish_time(publish_time: str) -> str:
    """
    将各站点的「发布时间」统一为 YYYY-MM-DD HH:MM:SS（便于按时间检索/排序）。
    - 若字符串可解析：输出到秒；无具体时间时默认 00:00:00
    - 若解析失败：原样返回
    """
    raw = _strip(publish_time)
    if not raw:
        return ""
    try:
        dt = date_parser.parse(raw, fuzzy=True)
        # 若原始时间自带时区（如 ...Z、+00:00），统一换算到北京时间（UTC+8），与库里口径一致
        if getattr(dt, "tzinfo", None) is not None:
            bj_tz = timezone(timedelta(hours=8))
            dt = dt.astimezone(bj_tz)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return raw


def derive_publish_date(publish_time):
    """
    将「发布时间」推导为「发布日期」（YYYY-MM-DD）。
    解析失败则返回空串。
    """
    raw = _strip(publish_time)
    if not raw:
        return ""
    try:
        dt = date_parser.parse(raw, fuzzy=True)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        # 兜底：尝试从字符串中抽取 YYYY-MM-DD / YYYY/MM/DD
        m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", raw)
        if not m:
            return ""
        y, mo, d = m.group(1), m.group(2), m.group(3)
        try:
            return datetime(int(y), int(mo), int(d)).strftime("%Y-%m-%d")
        except Exception:
            return ""


def build_excel_row(article):
    """
    将站点爬虫产出的 article dict 规范成统一 Excel 行结构。
    期望输入字段（尽量兼容）：
    - title/url/summary/content/authors/publish_time/source/tags/article_type
    """
    url = _strip(article.get("url") or article.get("detail_url") or article.get("详情页URL"))
    title = _strip(article.get("title") or article.get("标题"))
    publish_time_raw = _strip(
        article.get("publish_time") or article.get("发布时间") or article.get("date") or article.get("published")
    )
    publish_time = normalize_publish_time(publish_time_raw)
    summary = _strip(article.get("summary") or article.get("摘要") or article.get("abstract"))
    authors = _strip(article.get("authors") or article.get("author") or article.get("作者"))
    source = _strip(article.get("source") or article.get("journal") or article.get("来源信息"))
    tags = _strip(article.get("tags") or article.get("标签"))
    article_type = _strip(article.get("article_type") or article.get("type") or article.get("文章类型"))
    content = _strip(article.get("content") or article.get("原文内容"))

    return {
        "标题": title,
        "发布时间": publish_time,
        "发布日期": derive_publish_date(publish_time),
        "作者": authors,
        "摘要": summary,
        "详情页URL": url,
        "来源信息": source,
        "标签": tags,
        "文章类型": article_type,
        "原文内容": content,
    }


def align_dataframe_for_export(df):
    if df is None or df.empty:
        return df
    out = df.copy()
    for col in OUTPUT_COLUMNS:
        if col not in out.columns:
            out[col] = ""
    # 若发布日期为空，尝试由发布时间推导
    if "发布日期" in out.columns and "发布时间" in out.columns:
        empty_pd = out["发布日期"].fillna("").astype(str).str.strip() == ""
        if empty_pd.any():
            sub = out.loc[empty_pd]
            out.loc[empty_pd, "发布日期"] = sub["发布时间"].apply(derive_publish_date)
    return out[OUTPUT_COLUMNS].fillna("")


def load_existing_excel(output_path):
    if not output_path or not os.path.exists(output_path):
        return pd.DataFrame()
    try:
        return pd.read_excel(output_path)
    except Exception:
        return pd.DataFrame()


def existing_detail_urls(existing_df):
    """
    从已加载的 Excel 提取「详情页URL」集合。
    用于：跳过已采集详情（单条 URL 级别，不用于「连续重复 N 次就停爬」）。
    """
    if existing_df is None or existing_df.empty:
        return set()
    if "详情页URL" not in existing_df.columns:
        return set()
    s = existing_df["详情页URL"].dropna().astype(str).str.strip()
    return set(s[s != ""])


def load_existing_urls(website, existing_df=None):
    """
    合并 Excel + MySQL 中已有详情页 URL，供增量跳过。
    MySQL 不可用时仅使用 Excel。
    """
    urls = existing_detail_urls(existing_df if existing_df is not None else pd.DataFrame())
    w = (website or "").strip()
    if not w:
        return urls
    try:
        import paper_mysql as _paper_db

        db_urls = _paper_db.fetch_existing_detail_urls(w)
        if db_urls:
            urls |= db_urls
    except Exception as e:
        print("  MySQL 已有 URL 加载失败（仅使用 Excel）: %s" % (e,))
    return urls


def parse_mysql_batch_size_env():
    """
    采集过程中批量写库的条数。
    - 未设置：默认 10。
    - PAPER_MYSQL_BATCH_SIZE=0：不在采集中写库，仅在 save_merged_excel 末尾写一次（与早期逻辑一致）。
    """
    raw = (os.environ.get("PAPER_MYSQL_BATCH_SIZE") or "10").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return 0
    try:
        n = int(raw)
        return n if n > 0 else 0
    except ValueError:
        return 10


def flush_paper_mysql_rows(rows, website):
    """
    将已 build_excel_row 的行列表写入 MySQL（INSERT IGNORE）。
    供采集中分批调用；失败打印异常，不抛给上层。
    返回：本次成功插入条数（与 paper_mysql.upsert_paper_rows 一致）。
    """
    w = (website or "").strip()
    if not w or not rows:
        return 0
    try:
        import paper_mysql as _paper_db

        n = _paper_db.upsert_paper_rows(rows, w)
        if n:
            print("  MySQL 批量写入：新增 %s 条（website=%s）" % (n, w))
        return int(n or 0)
    except Exception as e:
        print("  MySQL 批量写入异常: %s" % (e,))
        return 0


def write_merged_excel_only(existing_df, new_rows, output_path, dedupe_key="详情页URL"):
    """
    仅将「启动时已存在的 existing_df」与「本 run 的 new_rows」合并去重后写入 Excel，不写 MySQL。
    new_rows 为 list[dict]（与 save_merged_excel 相同）。
    """
    new_df = pd.DataFrame(new_rows) if new_rows else pd.DataFrame()
    if existing_df is None or existing_df.empty:
        all_df = new_df
    elif new_df.empty:
        all_df = existing_df
    else:
        all_df = pd.concat([existing_df, new_df], ignore_index=True)

    if dedupe_key in all_df.columns and not all_df.empty:
        all_df = all_df.drop_duplicates(subset=[dedupe_key], keep="first")

    all_df = align_dataframe_for_export(all_df)
    all_df.to_excel(output_path, index=False, engine="openpyxl")


class MysqlBatchSink:
    """
    采集中按批累积并写入 MySQL；每次批量写库后可选同步写 Excel。
    结束前务必调用 flush() 刷掉余量。
    与 save_merged_excel(..., skip_mysql=...) 配合：批量开启时跳过末尾重复全量写库。
    """

    def __init__(self, website, excel_progress=None):
        """
        excel_progress: 可选，dict，需含键：
          - existing_df：run 开始时 load_existing_excel 的结果（勿中途替换对象）
          - output_path：xlsx 路径
          - rows：本 run 内累积的 new_rows 列表（与爬虫共用同一 list 引用）
        当 PAPER_MYSQL_BATCH_SIZE>0 时，每次 flush 写库后会 write_merged_excel_only。
        """
        self.website = (website or "").strip() or None
        self.batch_size = parse_mysql_batch_size_env()
        self._buf = []
        self._excel_progress = excel_progress if isinstance(excel_progress, dict) else None

    def _maybe_save_excel_incremental(self):
        if self.batch_size <= 0 or not self._excel_progress:
            return
        path = self._excel_progress.get("output_path")
        rows = self._excel_progress.get("rows")
        existing = self._excel_progress.get("existing_df")
        if not path or rows is None:
            return
        try:
            write_merged_excel_only(existing, rows, path)
            print("  Excel 已增量保存: %s（本 run 已采 %s 条）" % (path, len(rows)))
        except Exception as e:
            print("  Excel 增量保存失败（请关闭正在打开的表格）: %s" % (e,))

    def push(self, row):
        if not self.website or not row:
            return
        if self.batch_size <= 0:
            return
        self._buf.append(row)
        if len(self._buf) >= self.batch_size:
            self.flush()

    def flush(self):
        if not self.website or not self._buf:
            return
        flush_paper_mysql_rows(self._buf, self.website)
        self._buf.clear()
        self._maybe_save_excel_incremental()

    @property
    def skip_mysql_on_excel_save(self):
        """为 True 时 save_merged_excel 不应再全量 upsert（已在采集中分批写入）。"""
        return self.batch_size > 0


def parse_optional_max_pages_env(env_key="PAPER_MAX_PAGES"):
    """
    未设置或为空：不限制列表页数（一直翻到列表无数据或增量收敛）。
    设置为正整数：最多抓取该页数（便于本地调试）。
    """
    raw = (os.environ.get(env_key) or "").strip()
    if not raw:
        return None
    try:
        n = int(raw)
        return n if n > 0 else None
    except ValueError:
        return None


def parse_paper_start_date_env():
    """
    论文采集起始日期（含），用于限制采集范围：默认 2024-01-01。
    可用环境变量 PAPER_START_DATE 覆盖。
    返回 YYYY-MM-DD 字符串；若配置非法则回退默认值。
    """
    raw = (os.environ.get("PAPER_START_DATE") or "2024-01-01").strip()
    if not raw:
        return "2024-01-01"
    try:
        d = date_parser.parse(raw, fuzzy=True).date()
        return d.strftime("%Y-%m-%d")
    except Exception:
        return "2024-01-01"


def is_publish_date_too_old(publish_date: str, start_date: str) -> bool:
    """
    判断 publish_date 是否早于 start_date（均按日期比较）。
    任一为空/解析失败时返回 False（不做拦截）。
    """
    pd = _strip(publish_date)
    sd = _strip(start_date)
    if not pd or not sd:
        return False
    try:
        pd_d = date_parser.parse(pd, fuzzy=True).date()
        sd_d = date_parser.parse(sd, fuzzy=True).date()
        return pd_d < sd_d
    except Exception:
        return False


def save_merged_excel(existing_df, new_rows, output_path, dedupe_key="详情页URL", website=None, skip_mysql=False):
    """
    new_rows: list[dict]（已 build_excel_row）
    website: 非空且 skip_mysql=False 时，写 Excel 后同步写入 MySQL（表 aiot_spider_paper）
    skip_mysql: 为 True 时只写 Excel（采集中已用 MysqlBatchSink 分批写库时使用）
    """
    write_merged_excel_only(existing_df, new_rows, output_path, dedupe_key=dedupe_key)

    if website and new_rows and not skip_mysql:
        try:
            import paper_mysql as _paper_db

            n = _paper_db.upsert_paper_rows(new_rows, website)
            if n:
                print("  MySQL：新增 %s 条（website=%s）" % (n, website))
        except Exception as e:
            print("  MySQL 同步异常（已保留 Excel）: %s" % (e,))

