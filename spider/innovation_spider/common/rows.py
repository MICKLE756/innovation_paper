"""
「innovation」各站 v2 爬虫共用：统一 Excel 列、日期规范化、增量合并。

子目录中的脚本通过 sys.path 引入本模块（与 arstechnica_v2 导出列一致）。

SSL（企业代理 / 自建 CA 导致 CERTIFICATE_VERIFY_FAILED 时）：
- 浏览器能访问、Python 报错：多半是 Python 用 certifi，未用系统证书库。Windows 下请先安装 truststore，本模块在导入
  requests 前会尝试注入系统 CA（与 Edge/Chrome 一致）；可用 INNOVATION_USE_TRUSTSTORE=0 关闭。
  若 pip 报「No matching distribution」且索引为 http 阿里云镜像：该源常被 pip 忽略，请改用
  `pip install truststore -i https://pypi.org/simple/` 或
  `pip install truststore --trusted-host mirrors.aliyun.com -i http://mirrors.aliyun.com/pypi/simple/`。
- 设置 INNOVATION_SSL_CA_BUNDLE=证书.pem 或沿用 REQUESTS_CA_BUNDLE / SSL_CERT_FILE（企业根证书 PEM）。
- 仅内网调试可设 INNOVATION_SSL_VERIFY=0 关闭校验（有中间人风险）。

HTTP 429：fetch_html 会读取 Retry-After（若存在）并等待后重试；单次等待上限由 INNOVATION_429_MAX_WAIT（秒，默认 180）限制。

重定向：遇 TooManyRedirects 时会尝试有限次手工跟随 Location（可识别环路）；仍失败则按重试次数退避后抛出。

MySQL：save_merged_excel(..., website=子项目目录名) 时在写 Excel 后同步写入表 innovation_news（见 innovation_mysql.py）；
仅插入新 URL，库中已有行不覆盖。
关闭：INNOVATION_MYSQL_DISABLE=1；连接参数可用 INNOVATION_MYSQL_* 环境变量覆盖。

批量落盘：InnovationBatchSink 按 INNOVATION_MYSQL_BATCH_SIZE（未设则用 PAPER_MYSQL_BATCH_SIZE，默认 10）每满一批写库并合并写 Excel；
设为 0 则仅在 save_merged_excel 末尾一次性写 Excel + MySQL。
"""

import importlib.util
import os
import random
import re
import sys
import time
from datetime import datetime
from typing import Set
from urllib.parse import urljoin

_TRUSTSTORE_DONE = False


def _maybe_inject_truststore():
    """
    使用操作系统信任库校验 HTTPS（Windows/macOS 上通常与浏览器一致）。
    须在 import requests / urllib3 之前调用。
    """
    global _TRUSTSTORE_DONE
    if _TRUSTSTORE_DONE:
        return
    flag = (os.environ.get("INNOVATION_USE_TRUSTSTORE") or "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return
    # Windows 默认启用（若已安装 truststore）；其他系统需显式 INNOVATION_USE_TRUSTSTORE=1
    want = os.name == "nt" or flag in ("1", "true", "yes", "on")
    if not want:
        return
    try:
        import truststore  # type: ignore[import-untyped]

        truststore.inject_into_ssl()
        _TRUSTSTORE_DONE = True
    except ImportError:
        pass


_maybe_inject_truststore()

import pandas as pd
import requests
import urllib3
from dateutil import parser as date_parser

# 全 v2 写 Excel / innovation_mysql 建表与 INSERT 的列唯一来源（无图片列；无冗余「链接」「时间」）
OUTPUT_COLUMNS = [
    "标题",
    "发布时间",
    "发布日期",
    "作者",
    "摘要",
    "详情页URL",
    "板块来源",
    "标签",
    "文章类型",
    "原文内容",
]

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

REQUEST_TIMEOUT = 30
REQUEST_SLEEP_MIN = 0.8
REQUEST_SLEEP_MAX = 2.0

# WAF 按「UA 自称 Chrome 但 TLS 指纹是 Python」拦截时会返回这些状态码（如 engadget 403）。
# 命中后用 curl_cffi 的 Chrome 指纹补一次；INNOVATION_USE_CURL_CFFI=0 可关。
SITE_BLOCKED_STATUS = {401, 403, 405}
# 429 时 Respect Retry-After，无则指数退避；单次 sleep 不超过此值（秒）
_INNOVATION_429_MAX_WAIT = int(os.environ.get("INNOVATION_429_MAX_WAIT", "180"))

_SSL_WARNINGS_DISABLED = False
_SSL_TRUSTSTORE_HINT_SHOWN = False


def _ssl_verify_for_session():
    """
    返回 requests 的 verify 参数：True / False / CA 文件路径。
    """
    flag = (os.environ.get("INNOVATION_SSL_VERIFY") or "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        global _SSL_WARNINGS_DISABLED
        if not _SSL_WARNINGS_DISABLED:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            _SSL_WARNINGS_DISABLED = True
        return False
    for key in ("INNOVATION_SSL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE"):
        path = (os.environ.get(key) or "").strip()
        if path and os.path.isfile(path):
            return path
    return True


def _coerce_to_iso_date(date_str):
    s = (date_str or "").strip().split()[0].replace("/", "-")
    if not s:
        return ""
    parts = s.split("-")
    if len(parts) != 3:
        return s
    try:
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        return datetime(y, m, d).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return s


def get_effective_date_range(start_const, end_const, env_start_key=None, env_end_key=None):
    """
    起止日期 YYYY-MM-DD。常量 + 可选环境变量覆盖（未设 END 则用运行当天）。
    """
    raw_start = ((os.environ.get(env_start_key) if env_start_key else None) or start_const or "").strip()
    raw_end = ((os.environ.get(env_end_key) if env_end_key else None) or end_const or "").strip()
    start = _coerce_to_iso_date(raw_start) if raw_start else "2025-01-01"
    if not start:
        start = "2025-01-01"
    if raw_end:
        end = _coerce_to_iso_date(raw_end)
    else:
        end = datetime.today().strftime("%Y-%m-%d")
    return start, end


def make_session(extra_headers=None):
    s = requests.Session()
    s.verify = _ssl_verify_for_session()
    h = dict(DEFAULT_HEADERS)
    if extra_headers:
        h.update(extra_headers)
    s.headers.update(h)
    return s


def _retry_after_seconds(response):
    """解析响应头 Retry-After（秒或 HTTP 日期），返回建议等待秒数，上限 _INNOVATION_429_MAX_WAIT。"""
    cap = max(1, _INNOVATION_429_MAX_WAIT)
    ra = (response.headers.get("Retry-After") or "").strip()
    if not ra:
        return None
    if ra.isdigit():
        return min(int(ra), cap)
    try:
        from datetime import datetime, timezone
        from email.utils import parsedate_to_datetime

        dt = parsedate_to_datetime(ra)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        sec = (dt - datetime.now(timezone.utc)).total_seconds()
        if sec > 0:
            return min(int(sec) + 1, cap)
    except Exception:
        pass
    return None


def _maybe_print_ssl_truststore_hint(exc):
    """证书错误且未装 truststore 时，在 Windows 上提示一次（与浏览器行为对齐）。"""
    global _SSL_TRUSTSTORE_HINT_SHOWN
    if _SSL_TRUSTSTORE_HINT_SHOWN or os.name != "nt":
        return
    low = str(exc).lower()
    if "certificate" not in low and "ssl" not in low:
        return
    if importlib.util.find_spec("truststore") is not None:
        return
    _SSL_TRUSTSTORE_HINT_SHOWN = True
    print(
        "SSL 提示：浏览器能打开而 Python 报错，多半是未使用系统证书库。请执行: pip install truststore",
        file=sys.stderr,
    )


def _response_html_text(r: requests.Response) -> str:
    """
    将响应体解码为 HTML 文本。避免用 chardet 的 apparent_encoding 覆盖
    Content-Type 里已声明的 UTF-8（否则弯引号等会变成 â€™ 一类乱码）。
    """
    enc = (r.encoding or "").strip().lower()
    if enc and enc not in ("iso-8859-1", "latin-1"):
        return r.text
    try:
        return r.content.decode("utf-8")
    except UnicodeDecodeError:
        r.encoding = r.apparent_encoding or r.encoding or "utf-8"
        return r.text


def _fetch_with_manual_redirects(session, url, timeout, max_hops=24):
    """
    自动跟随重定向在环路或异常链上会触发 TooManyRedirects。
    改为不自动跟随、逐跳解析 Location，并在重复 URL 时中止；成功拿到 200 则返回 HTML。
    """
    current = (url or "").strip()
    if not current:
        return None
    seen_norm: Set[str] = set()
    for _ in range(max_hops):
        norm = current.split("#", 1)[0]
        if norm in seen_norm:
            return None
        seen_norm.add(norm)
        r = session.get(current, timeout=timeout, allow_redirects=False)
        if r.status_code == 429:
            return None
        if r.status_code == 200:
            return _response_html_text(r)
        if r.status_code in (301, 302, 303, 307, 308):
            loc = (r.headers.get("Location") or "").strip()
            if not loc:
                return None
            current = urljoin(current, loc)
            continue
        return None
    return None


def _fetch_with_curl_cffi(url, timeout, headers=None):
    """requests 被 WAF 按 TLS 指纹拦截（401/403/405）时的兜底：用 Chrome 指纹重试一次。

    未安装 curl_cffi、被环境变量关闭、或非 200 时返回 None（调用方继续走原报错路径）。
    INNOVATION_USE_CURL_CFFI=0 可关闭。代理读取 HTTPS_PROXY / ALL_PROXY（与 requests 一致）。
    """
    flag = (os.environ.get("INNOVATION_USE_CURL_CFFI") or "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return None
    try:
        from curl_cffi import requests as curl_requests
    except Exception:
        return None
    kw = {"timeout": timeout, "impersonate": "chrome"}
    if headers:
        kw["headers"] = headers
    proxy = (
        os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        or os.environ.get("ALL_PROXY") or os.environ.get("all_proxy") or ""
    ).strip()
    if proxy:
        kw["proxy"] = proxy
    try:
        r = curl_requests.get(url, **kw)
    except Exception:
        return None
    if int(getattr(r, "status_code", 0) or 0) != 200:
        return None
    return r.text


def fetch_html(
    session,
    url,
    retries=3,
    timeout=REQUEST_TIMEOUT,
    merge_headers=None,
    request_sleep_min=None,
    request_sleep_max=None,
):
    """
    抓取页面 HTML（或 JSON 文本体）。

    merge_headers: 仅本次 GET 额外合并的请求头（与 Session 默认头合并），
    用于 wp-json 等需带 Accept/Origin/Referer 才不易被限流的接口。
    request_sleep_min / request_sleep_max: 覆盖每次请求前的随机 sleep 区间（秒）；
    不传则使用全局 REQUEST_SLEEP_MIN / REQUEST_SLEEP_MAX。
    """
    smin = REQUEST_SLEEP_MIN if request_sleep_min is None else float(request_sleep_min)
    smax = REQUEST_SLEEP_MAX if request_sleep_max is None else float(request_sleep_max)
    if smax < smin:
        smin, smax = smax, smin
    last_err = None
    for attempt in range(retries):
        try:
            time.sleep(random.uniform(smin, smax))
            get_kw = {"timeout": timeout}
            if merge_headers:
                get_kw["headers"] = merge_headers
            r = session.get(url, **get_kw)
            if r.status_code == 429:
                wait = _retry_after_seconds(r)
                if wait is None:
                    wait = min(
                        _INNOVATION_429_MAX_WAIT,
                        int(20 * (2**attempt) + random.uniform(0, 8)),
                    )
                last_err = requests.exceptions.HTTPError(
                    f"429 Client Error: Too Many Requests for url: {url}",
                    response=r,
                )
                if attempt < retries - 1:
                    print(f"  [限速 429] {wait:.0f} 秒后重试 ({attempt + 1}/{retries}) …")
                    time.sleep(wait)
                    continue
                raise last_err
            if r.status_code in SITE_BLOCKED_STATUS:
                text = _fetch_with_curl_cffi(url, timeout, headers=merge_headers)
                if text:
                    print(f"  [指纹拦截 {r.status_code}] curl_cffi 兜底成功: {url[:80]}")
                    return text
            r.raise_for_status()
            return _response_html_text(r)
        except Exception as e:
            last_err = e
            if isinstance(e, requests.exceptions.TooManyRedirects):
                manual = _fetch_with_manual_redirects(session, url, timeout)
                if manual is not None:
                    return manual
            if attempt < retries - 1:
                time.sleep(2 + attempt * 2)
    _maybe_print_ssl_truststore_hint(last_err)
    raise last_err


def strip_updated_prefix(s):
    return re.sub(r"(?i)^updated\s+", "", (s or "").strip()).strip()


def _dt_to_naive(dt):
    """带时区的 datetime 先转北京时间（UTC+8）再去时区；无时区的原样返回。"""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        from datetime import timezone, timedelta
        bj = timezone(timedelta(hours=8))
        dt = dt.astimezone(bj)
        return dt.replace(tzinfo=None)
    return dt


def _looks_like_only_time(s):
    """判断字符串是否仅含时间（如 '05:50:53'）而无任何日期成分。"""
    # 含星期名（Mon, Tue, ...）、月份名（Jan, Feb, ...）、日期分隔符、T 等均视为有日期
    if any(c in s for c in "年月日/-"):
        return False
    if "T" in s:
        return False
    # RFC 2822: "Wed, 25 Mar 2026 ..." — 含逗号 + 字母月份
    if re.search(r"[A-Za-z]", s):
        return False
    # 纯数字日期如 "20260325 05:50"
    if re.search(r"\b\d{8}\b", s):
        return False
    # 剩下的只有冒号且无日期特征，才认为是纯时间
    return ":" in s


def parse_pub_datetime(raw):
    s = strip_updated_prefix((raw or "").strip())
    if not s:
        return None
    today = datetime.today()
    # 仅当字符串确实只有时间（如 "05:50:53"）时才拼当天日期
    if _looks_like_only_time(s):
        s = f"{today.strftime('%Y-%m-%d')} {s}"
    try:
        dt = date_parser.parse(s, dayfirst=False, yearfirst=True)
        return _dt_to_naive(dt)
    except (ValueError, TypeError, OverflowError):
        pass
    # 兜底：尝试 email.utils 解析 RFC 2822（如 "Wed, 25 Mar 2026 05:50:53 +0000"）
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(s)
        return _dt_to_naive(dt)
    except Exception:
        pass
    return None


def format_pub_display(dt):
    if not dt:
        return ""
    return _dt_to_naive(dt).strftime("%Y-%m-%d %H:%M:%S")


def normalize_publication_fields(dt_attr, text_raw):
    dt_attr = (dt_attr or "").strip()
    text_raw = (text_raw or "").strip()
    dt = None
    if dt_attr:
        dt = parse_pub_datetime(dt_attr)
    if dt is None and text_raw:
        dt = parse_pub_datetime(text_raw)
    disp = format_pub_display(dt) if dt else strip_updated_prefix(text_raw)
    iso = ""
    if dt_attr:
        iso = dt_attr
    elif dt:
        iso = _dt_to_naive(dt).strftime("%Y-%m-%dT%H:%M:%S")
    return disp, iso


def parse_date(date_str):
    if not date_str or not str(date_str).strip():
        return None
    dt = parse_pub_datetime(str(date_str).strip())
    if dt:
        return _dt_to_naive(dt).date()
    s = strip_updated_prefix(str(date_str)).replace("/", "-").split()[0]
    try:
        y, m, d = [int(x) for x in s.split("-")[:3]]
        return datetime(y, m, d).date()
    except (ValueError, TypeError):
        return None


def is_date_in_range(date_str, start_date_str, end_date_str):
    if not start_date_str and not end_date_str:
        return True
    article_date = parse_date(date_str)
    if not article_date:
        return True
    start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()
    end_date = datetime.strptime(end_date_str, "%Y-%m-%d").date()
    return start_date <= article_date <= end_date


def derive_publish_date(pub_display, pub_iso=""):
    disp = (
        ""
        if pub_display is None or (isinstance(pub_display, float) and pd.isna(pub_display))
        else str(pub_display).strip()
    )
    iso = "" if pub_iso is None or (isinstance(pub_iso, float) and pd.isna(pub_iso)) else str(pub_iso).strip()
    d = parse_date(disp)
    if d:
        return d.strftime("%Y-%m-%d")
    if iso:
        d = parse_date(iso)
        if d:
            return d.strftime("%Y-%m-%d")
    return ""


def coalesce_legacy_columns(df):
    if df is None or df.empty:
        return df
    out = df.copy()
    if "详情页URL" not in out.columns and "原文链接" in out.columns:
        out["详情页URL"] = out["原文链接"]
    elif "原文链接" in out.columns and "详情页URL" in out.columns:
        m = out["详情页URL"].fillna("").astype(str).str.strip() == ""
        out.loc[m, "详情页URL"] = out.loc[m, "原文链接"]

    if "原文内容" not in out.columns:
        if "正文内容" in out.columns:
            out["原文内容"] = out["正文内容"]
        elif "正文" in out.columns:
            out["原文内容"] = out["正文"]
    else:
        mc = out["原文内容"].fillna("").astype(str).str.strip() == ""
        if "正文内容" in out.columns:
            out.loc[mc, "原文内容"] = out.loc[mc, "正文内容"]
            mc = out["原文内容"].fillna("").astype(str).str.strip() == ""
        if "正文" in out.columns:
            out.loc[mc, "原文内容"] = out.loc[mc, "正文"]

    if "详情页URL" not in out.columns and "链接" in out.columns:
        out["详情页URL"] = out["链接"]
    elif "链接" in out.columns and "详情页URL" in out.columns:
        m = out["详情页URL"].fillna("").astype(str).str.strip() == ""
        out.loc[m, "详情页URL"] = out.loc[m, "链接"]
    return out


def build_excel_row(article):
    url = (article.get("详情页URL") or "").strip()
    content = (article.get("原文内容") or "").strip()
    pub_disp = article.get("发布时间", "") or ""
    # 内存中可有 发布时间ISO，仅用于推导发布日期，不导出列
    pub_iso = article.get("发布时间ISO", "") or ""
    return {
        "标题": article.get("标题", "") or "",
        "发布时间": pub_disp,
        "发布日期": derive_publish_date(pub_disp, pub_iso),
        "作者": article.get("作者", "") or "",
        "摘要": article.get("摘要", "") or "",
        "详情页URL": url,
        "板块来源": article.get("板块来源", "") or "",
        "标签": article.get("标签", "") or "",
        "文章类型": article.get("文章类型", "") or "",
        "原文内容": content,
    }


def align_dataframe_for_export(df):
    if df is None or df.empty:
        return df
    out = coalesce_legacy_columns(df)
    for col in OUTPUT_COLUMNS:
        if col not in out.columns:
            out[col] = ""
    if "发布日期" in out.columns:
        empty_pd = out["发布日期"].fillna("").astype(str).str.strip() == ""
        if empty_pd.any():
            sub = out.loc[empty_pd]
            out.loc[empty_pd, "发布日期"] = sub.apply(
                lambda r: derive_publish_date(r.get("发布时间", ""), r.get("发布时间ISO", "")),
                axis=1,
            )
    return out[OUTPUT_COLUMNS].fillna("")


def parse_incremental_batch_size_env():
    """
    采集中批量写 innovation_news + Excel 的条数。
    优先 INNOVATION_MYSQL_BATCH_SIZE，未设则用 PAPER_MYSQL_BATCH_SIZE（与 papers 共用），默认 10。
    0 / false / off：采集中不写，仅在 save_merged_excel 末尾一次性写 Excel + MySQL。
    """
    raw = (
        os.environ.get("INNOVATION_MYSQL_BATCH_SIZE") or os.environ.get("PAPER_MYSQL_BATCH_SIZE") or "10"
    ).strip().lower()
    if raw in ("0", "false", "no", "off"):
        return 0
    try:
        n = int(raw)
        return n if n > 0 else 0
    except ValueError:
        return 10


def flush_innovation_mysql_rows(rows, website):
    """将已 build_excel_row 的行写入 innovation_news（INSERT 仅新 URL）。"""
    w = (website or "").strip()
    if not w or not rows:
        return 0
    try:
        from . import mysql as _inno_db

        n = _inno_db.upsert_article_rows(rows, w)
        if n:
            print(f"  MySQL 批量写入：新增 {n} 条（website={w}）")
        elif rows:
            print(
                f"  MySQL 批量写入：本批 {len(rows)} 条未新增（URL 可能已在库，INSERT IGNORE 不覆盖）"
            )
        return int(n or 0)
    except Exception as e:
        print(f"  MySQL 批量写入异常: {e}")
        return 0


def write_merged_excel_only(existing_df, new_rows, output_path, dedupe_key="详情页URL"):
    """仅合并去重写 Excel，不写 MySQL（与 save_merged_excel 的表格部分一致）。"""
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


class InnovationBatchSink:
    """
    采集中按批写 MySQL + 合并写 Excel；结束前须 flush()。
    """

    def __init__(self, website, excel_progress=None):
        self.website = (website or "").strip() or None
        self.batch_size = parse_incremental_batch_size_env()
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
            print(f"  Excel 已增量保存: {path}（本 run 已采 {len(rows)} 条）")
        except Exception as e:
            print(f"  Excel 增量保存失败（请关闭正在打开的表格）: {e}")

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
        flush_innovation_mysql_rows(self._buf, self.website)
        self._buf.clear()
        self._maybe_save_excel_incremental()

    @property
    def skip_mysql_on_excel_save(self):
        return self.batch_size > 0


def save_merged_excel(existing_df, new_rows, output_path, dedupe_key="详情页URL", website=None, skip_mysql=False):
    """new_rows: list of dict（已 build_excel_row）。website 非空且 skip_mysql=False 时写库。"""
    write_merged_excel_only(existing_df, new_rows, output_path, dedupe_key=dedupe_key)
    if website and new_rows and not skip_mysql:
        try:
            from . import mysql as _inno_db

            n = _inno_db.upsert_article_rows(new_rows, website)
            if n:
                print(f"  MySQL：新增 {n} 条（website={website}，已存在的 URL 未改动）")
        except Exception as e:
            print(f"  MySQL 同步异常（已保留 Excel）: {e}")
