"""
Science.org（v2）新闻/文章采集 —— 创新资讯版

- 输出字段统一：使用 innovation/common_innovation_v2.py 的 OUTPUT_COLUMNS
- 增量：按「详情页URL」去重；同 DOI 或同「标题+摘要+正文」指纹只保留一条（反爬占位页常多 URL 内容相同）
- 可选 MySQL：写入表 innovation_news（website=scienceorg）

说明：
- 采集栏目：/news、/news/all-news、/news/scienceinsider、/news/features（HTML 翻页）
- 每次 HTML 新闻之后再拉三本子刊当期目录：Science、Science Advances、Science Translational Medicine
- 爬虫进程仅 HTTP（curl_cffi），不用 Selenium/Playwright
- 【Win/Linux 通用推荐】scienceorg_cookies.txt：浏览器导出一次，各环境共用，无需 Docker
- FlareSolverr 可选：仅用于「刷新 Cookie 文件」（python refresh_scienceorg_cookie.py），非每次采集必开
- 无 Cookie 时：SCIENCEORG_LIST_MODE=rss/auto（RSS 约 10 条增量）
- SCIENCEORG_LIST_MODE=html|rss|auto。爬取过程默认不改 scienceorg_cookies.txt（SCIENCEORG_COOKIE_AUTO_SAVE=0）。
  每天换一次 Cookie 用 refresh_scienceorg_cookie_daily.py（有 SCIENCEORG_EMAIL/PASSWORD 时先浏览器登录）。
  列表页 403/520 先再请求 3 次（间隔 5 秒、8 秒、10 秒）。520 只重试。
  3 次仍是 403 且首页也是 403 时，当次任务最多强制再登录一次，成功才换 Cookie 并重试该页一次。
  登录失败不覆盖现有 Cookie。详情页不走这套重试。
- 默认抓取详情页（SCIENCEORG_SKIP_DETAIL=0），才有发布时间/作者/摘要/正文；设 1 仅保留标题+URL

采集起止日期：START_DATE / END_DATE 配置即可；可选通过 SCIENCEORG_START_DATE、SCIENCEORG_END_DATE 覆盖。
MySQL：与 innovation_mysql 同步写入表 innovation_news，website=scienceorg（有标题+URL 即入库，字段可空）。
封禁/反爬页（标题 Science | AAAS、IP blocked 等）不入库，且 URL 不占「已采」以便后续重试。
免费阅读限额页（3 篇/30 天、Thank you for reading… sign in/subscribe）视为无效，不入库。
"""

import json
import os
import random
import re
import sys
import time
from calendar import monthrange
from datetime import date
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from scienceorg_bootstrap import common_modules_missing_hint, ensure_innovation_common_on_path

_ROOT = ensure_innovation_common_on_path(_SCRIPT_DIR)

try:
    from common import rows as com
except ModuleNotFoundError as e:
    if "common" in str(e):
        raise ModuleNotFoundError(common_modules_missing_hint(_SCRIPT_DIR)) from e
    raise


def _cfg_env_first(*keys: str) -> str:
    for k in keys:
        v = (os.environ.get(k) or "").strip()
        if v:
            return v
    return ""


def _cfg_iso_date(date_str: str) -> str:
    from datetime import datetime as _dt

    s = (date_str or "").strip().split()[0].replace("/", "-")
    if not s:
        return ""
    parts = s.split("-")
    if len(parts) != 3:
        return s
    try:
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        return _dt(y, m, d).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return s


def _cfg_date_range(default_start: str = "2025-01-01", default_end: str = "") -> tuple[str, str]:
    """本脚本内置配置（原 common_innovation_config），支持 SCIENCEORG_* / INNOVATION_*。"""
    from datetime import datetime as _dt

    raw_start = _cfg_env_first("SCIENCEORG_START_DATE", "INNOVATION_START_DATE") or default_start
    raw_end = _cfg_env_first("SCIENCEORG_END_DATE", "INNOVATION_END_DATE") or default_end
    start = _cfg_iso_date(raw_start) or "2025-01-01"
    end = _cfg_iso_date(raw_end) if raw_end else _dt.today().strftime("%Y-%m-%d")
    return start, end


def _cfg_output_file(default_name: str) -> str:
    name = _cfg_env_first("SCIENCEORG_OUTPUT_FILE") or default_name
    out_dir = _cfg_env_first("INNOVATION_OUTPUT_DIR") or os.path.normpath(
        os.path.join(_SCRIPT_DIR, "..", "..", "..", "output", "daily", "innovation")
    )
    path = name if os.path.isabs(name) else os.path.join(out_dir, name)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    return path


def _cfg_full_backfill(default: bool = True) -> bool:
    raw = _cfg_env_first("SCIENCEORG_FULL_BACKFILL", "INNOVATION_FULL_BACKFILL")
    if raw.lower() in ("1", "true", "yes", "on"):
        return True
    if raw.lower() in ("0", "false", "no", "off"):
        return False
    return default

WEBSITE_KEY = "scienceorg"


BASE_URL = "https://www.science.org"
HOME_URL = "https://www.science.org/"
RSS_URL = "https://www.science.org/rss/news_current.xml"
# 新闻 RSS + 与电子烟/HNB 相关的 7 本期刊当期目录（etoc）。期刊链接为 /doi/abs/ 形式。
_ETOC_FEED = "https://www.science.org/action/showFeed?type=etoc&feed=rss&jc=%s"
_JOURNAL_FEEDS = (
    ("science", "Science (RSS)"),
    ("sciadv", "Science Advances (RSS)"),
    ("stm", "Science Translational Medicine (RSS)"),
    ("bmef", "BME Frontiers (RSS)"),
    ("adi", "Advanced Devices & Instrumentation (RSS)"),
    ("energymatadv", "Energy Material Advances (RSS)"),
    ("bmr", "Biomaterials Research (RSS)"),
)
_JOURNAL_SECTION_LABELS = frozenset(label for _, label in _JOURNAL_FEEDS)
# Journal 菜单下每次都要采的三本。其余期刊仍留在 RSS_FEEDS，仅 rss 模式或整站 RSS 时使用。
_ALWAYS_JOURNAL_CODES = ("science", "sciadv", "stm")
RSS_FEEDS = [{"url": RSS_URL, "label": "Science.org News (RSS)"}] + [
    {"url": _ETOC_FEED % jc, "label": label} for jc, label in _JOURNAL_FEEDS
]
_ALWAYS_JOURNAL_FEEDS = [
    {"url": _ETOC_FEED % jc, "label": label}
    for jc, label in _JOURNAL_FEEDS
    if jc in _ALWAYS_JOURNAL_CODES
]
# 用户要求的四个新闻入口（均可 pageSize/startPage 翻页；前三项配合按月 Earliest）
NEWS_SOURCES = [
    {"url": "https://www.science.org/news/all-news", "label": "Science.org All News", "use_earliest": True},
    {"url": "https://www.science.org/news/scienceinsider", "label": "Science.org ScienceInsider", "use_earliest": True},
    {"url": "https://www.science.org/news/features", "label": "Science.org Features", "use_earliest": True},
    {"url": "https://www.science.org/news", "label": "Science.org News", "use_earliest": False},
]
FULL_BACKFILL_MODE = _cfg_full_backfill(True)
# 403 时依次尝试的 TLS 指纹（可用 INNOVATION_CURL_IMPERSONATE 指定首选，其余为回退）
_IMPERSONATE_FALLBACKS = ("chrome131", "chrome124", "chrome120", "chrome110", "safari17_0", "edge101")

# 默认日期/输出（可用 SCIENCEORG_START_DATE / SCIENCEORG_OUTPUT_FILE 等覆盖）
START_DATE = "2025-01-01"
END_DATE = ""
OUTPUT_FILE = _cfg_output_file("scienceorg_articles_v2.xlsx")
PAGE_SIZE = int((os.environ.get("INNOVATION_PAGE_SIZE") or "20").strip() or "20")

# 导出列与 common_innovation_v2 / MySQL 一致
OUTPUT_COLUMNS = list(com.OUTPUT_COLUMNS)


def _log(msg):
    print(msg, flush=True)


_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _cookie_file_path():
    env_file = (os.environ.get("SCIENCEORG_COOKIE_FILE") or "").strip()
    default = os.path.join(_SCRIPT_DIR, "scienceorg_cookies.txt")
    if not env_file:
        return default
    if os.path.isdir(env_file):
        return os.path.join(env_file, "scienceorg_cookies.txt")
    return env_file


def _parse_cookie_file_text(text):
    """
    支持两种常见导出格式：
    1) 一行 Header：cf_clearance=xx; __cf_bm=yy
    2) Netscape（Cookie-Editor 等扩展）：制表符分隔的 cookies.txt
    """
    text = (text or "").strip()
    if not text:
        return ""
    netscape_parts = []
    header_parts = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "\t" in line:
            cols = line.split("\t")
            if len(cols) >= 7:
                name, val = cols[5].strip(), cols[6].strip()
                if name and val:
                    netscape_parts.append("%s=%s" % (name, val))
            continue
        if "=" in line:
            header_parts.append(line.rstrip(";"))
    if netscape_parts:
        return "; ".join(netscape_parts)
    if header_parts:
        return "; ".join(header_parts)
    return text.replace("\n", "; ")


_COOKIE_STRING_CACHE = None
_COOKIE_STRING_LOADED = False


def _load_cookie_string():
    """进程内只读一次。爬取中即使文件被改，仍用启动时那一份。"""
    global _COOKIE_STRING_CACHE, _COOKIE_STRING_LOADED
    if _COOKIE_STRING_LOADED:
        return _COOKIE_STRING_CACHE or ""
    raw = (
        os.environ.get("SCIENCEORG_COOKIE")
        or os.environ.get("SCIENCEORG_BROWSER_COOKIE")
        or ""
    ).strip()
    if raw:
        loaded = _parse_cookie_file_text(raw)
    else:
        loaded = ""
        for path in [_cookie_file_path()]:
            if path and os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        loaded = _parse_cookie_file_text(f.read())
                except Exception as e:
                    _log("读取 Cookie 文件失败 %s: %s" % (path, e))
                break
    _COOKIE_STRING_CACHE = loaded
    _COOKIE_STRING_LOADED = True
    return loaded


def _cookie_names_preview(cookie_str):
    names = []
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if "=" in part:
            names.append(part.partition("=")[0].strip())
    return names


def _cookie_looks_valid(cookie_str):
    s = (cookie_str or "").strip()
    if len(s) < 20:
        return False
    low = s.lower()
    # cf_clearance：通过 Cloudflare 验证后才有，过期后需重新导出
    return "cf_clearance" in low or "__cf_bm" in low


_BLOCK_TEXT_MARKERS = (
    "your ip has been blocked",
    "ip has been blocked",
    "has been blocked. please contact",
    "membership@aaas.org",
    "request blocked",
    "access to this site has been blocked",
    "cf-error-details",
    "reached your limit of 3 free news",
    "free news stories in the past 30 days",
    "gain unlimited access to news from science",
)

_BAD_PAGE_TITLES = frozenset(
    {
        "science | aaas",
        "science",
        "aaas",
        "just a moment...",
        "attention required! | cloudflare",
        "attention required",
        "请稍候",
        "please wait",
        "access denied",
    }
)


def _page_title_from_html(html):
    m = re.search(r"<title[^>]*>([^<]*)</title>", (html or "")[:10000], re.I | re.S)
    return (m.group(1) if m else "").strip()


def _cell_to_str(val, default=""):
    """Excel/pandas 空单元格常为 NaN，不能对返回值直接 .strip()。"""
    if val is None:
        return default
    if isinstance(val, float) and val != val:
        return default
    try:
        if val != val:
            return default
    except Exception:
        pass
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "<na>", "nat"):
        return default
    return s


def _normalize_title_for_check(title):
    t = _strip_science_title_suffix(_cell_to_str(title))
    return re.sub(r"\s+", " ", t).strip().lower()


def _html_has_block_markers(html):
    low = (html or "").lower()
    return any(m in low for m in _BLOCK_TEXT_MARKERS)


def _html_has_paywall_limit(html):
    """
    Science.org 免费新闻阅读限额页（约 3 篇/30 天），无正文，勿入库。
    页面常见：Thank you for reading News from Science… sign in or subscribe…
    """
    low = re.sub(r"\s+", " ", (html or "").lower())
    if not low:
        return False
    if "reached your limit" in low and "free news" in low:
        return True
    if "thank you for reading news from" in low and "subscribe" in low:
        return True
    if "free news stories in the past 30 days" in low:
        return True
    return False


def _is_bad_page_title(title):
    low = _normalize_title_for_check(title)
    if not low:
        return False
    if low in _BAD_PAGE_TITLES:
        return True
    if re.fullmatch(r"science(\s*\|\s*aaas)?", low):
        return True
    return False


def _html_looks_like_real_article(html):
    """页面是否含正常文章结构（用于区分封禁页与真文章）。"""
    low = (html or "").lower()
    return any(
        x in low
        for x in (
            "citation_title",
            "news-article__hero",
            "news-article-content",
            "bodysection",
            "article:published_time",
            "editor-summary",
        )
    )


def _is_access_blocked_page(html, status_code=None):
    """Cloudflare、AAAS IP 封禁、阅读限额/订阅墙、仅站点默认标题的占位页。"""
    if _is_cloudflare_challenge(html, status_code):
        return True
    body = html or ""
    if _html_has_paywall_limit(body):
        return True
    if _html_has_block_markers(body):
        return True
    page_title = _page_title_from_html(body)
    if _is_bad_page_title(page_title):
        if not _html_looks_like_real_article(body):
            return True
        if len(body) < 80000 and _html_has_block_markers(body[:25000]):
            return True
    return False


def _is_cloudflare_challenge(html, status_code=None):
    """判断是否为 Cloudflare 拦截页（避免把 200 + 大体积正文误判）。"""
    body = html or ""
    n = len(body)
    if not n:
        return status_code == 403

    low_head = body[:12000].lower()
    if _html_has_block_markers(low_head):
        return True
    title_m = re.search(r"<title[^>]*>([^<]*)</title>", body[:10000], re.I | re.S)
    title = (title_m.group(1) if title_m else "").strip().lower()
    if "just a moment" in title or "attention required" in title or "请稍候" in title:
        return True

    # 正常文章页通常 >30KB，且含文章结构标记（HTML 里常有 cf 脚本，不能据此误判）
    if n > 30000:
        body_low = body.lower()
        if any(
            x in body_low
            for x in (
                "news-article",
                "article:published_time",
                "news-article-content",
                "bodysection",
                "citation_title",
            )
        ):
            return False
        if "og:title" in low_head and "just a moment" not in title:
            return False

    if status_code == 403 and n < 25000:
        return True
    if "just a moment" in low_head or "verify you are human" in low_head:
        return True
    if "enable javascript and cookies" in low_head:
        return True
    return False


def _is_blocked_article(article, html=""):
    """解析后的文章是否为封禁/占位/阅读限额内容，此类不应写入 Excel/MySQL。"""
    if not article:
        return True
    if _html_has_paywall_limit(html):
        return True
    title = (article.get("标题") or "").strip()
    if _is_bad_page_title(title):
        return True
    content = (article.get("原文内容") or "").strip()
    summary = (article.get("摘要") or "").strip()
    author = (article.get("作者") or "").strip()
    blob = ("%s %s %s" % (content, summary, (html or "")[:20000])).lower()
    if _html_has_paywall_limit(blob):
        return True
    if _html_has_block_markers(blob):
        return True
    if _is_bad_page_title(title) and len(content) < 300 and len(summary) < 80:
        return True
    # 反爬失败：除标题外几乎无有效字段（多 URL 会得到相同空壳）
    if title and len(content) < 40 and len(summary) < 25 and not author:
        return True
    return False


def _row_dedupe_key(row, url=""):
    """
    内容去重键：DOI 链接归一为 doi:10.xxx/...；
    新闻/其他链接用 标题+摘要+正文 指纹（反爬占位页 URL 不同但内容相同）。
    """
    u = _normalize_url(_cell_to_str(url or (row or {}).get("详情页URL")))
    doi = _doi_from_science_url(u)
    if doi:
        return "doi:" + doi.lower()
    title = _normalize_title_for_check((row or {}).get("标题"))
    if not title:
        return ""
    content = re.sub(r"\s+", " ", _cell_to_str((row or {}).get("原文内容")).lower())[:400]
    summary = re.sub(r"\s+", " ", _cell_to_str((row or {}).get("摘要")).lower())[:200]
    return "tcs:%s|%s|%s" % (title, content, summary)


def _is_journal_section(section):
    """7 本期刊的板块来源。这些刊用摘要当正文是正常结果，不是新闻降级行。"""
    return (section or "").strip() in _JOURNAL_SECTION_LABELS


def _row_is_placeholder(row):
    """详情页未抓到的降级行：正文为空；新闻另计摘要==原文内容、或空摘要且正文==标题。
    期刊付费文故意让摘要等于原文内容，不算降级，占「已采」。"""
    if row is None:
        return False
    title = _cell_to_str(row.get("标题"))
    summary = _cell_to_str(row.get("摘要"))
    content = _cell_to_str(row.get("原文内容"))
    if not content:
        return True
    if _is_journal_section(row.get("板块来源")):
        return False
    if summary and summary == content:
        return True
    if not summary and title and title == content:
        return True
    return False


def _load_dedupe_keys_from_df(existing_df):
    keys = set()
    if existing_df is None or getattr(existing_df, "empty", True):
        return keys
    if "详情页URL" not in existing_df.columns:
        return keys
    for _, r in existing_df.iterrows():
        if _row_is_placeholder(r):
            continue
        row = {
            "标题": r.get("标题"),
            "摘要": r.get("摘要"),
            "原文内容": r.get("原文内容"),
            "详情页URL": r.get("详情页URL"),
        }
        k = _row_dedupe_key(row, row.get("详情页URL"))
        if k:
            keys.add(k)
    return keys


def _try_store_article_row(
    row, url, existing_urls, new_rows, mysql_sink, existing_dedupe_keys=None, html="", source=""
):
    """校验通过后写入 Excel 缓冲与 MySQL；封禁页不入库且不占「已采」URL。"""
    u = _normalize_url((url or row.get("详情页URL") or "").strip())
    if not row or not u:
        return False
    check = {
        "标题": row.get("标题"),
        "摘要": row.get("摘要"),
        "原文内容": row.get("原文内容"),
        "作者": row.get("作者"),
    }
    if _is_blocked_article(check, html=html):
        reason = "阅读限额/订阅墙" if _html_has_paywall_limit(html) else "反爬/封禁"
        _log(
            "  × 跳过入库（%s%s）: %s | 标题=%s"
            % (
                reason,
                (" " + source) if source else "",
                u[:70],
                (row.get("标题") or "")[:50],
            )
        )
        return False
    dedupe_keys = existing_dedupe_keys if existing_dedupe_keys is not None else set()
    dkey = _row_dedupe_key(row, u)
    if dkey and dkey in dedupe_keys:
        _log(
            "  × 跳过重复内容（同 DOI/标题+正文，仅保留一条%s）: %s | %s"
            % (
                (" " + source) if source else "",
                u[:70],
                (row.get("标题") or "")[:50],
            )
        )
        return False
    new_rows.append(row)
    mysql_sink.push(row)
    existing_urls.add(u)
    if dkey:
        dedupe_keys.add(dkey)
    return True


def _cookie_domains():
    return (".science.org", "www.science.org", "science.org")


def _set_cookies_on_session(sess, cookie_str, domain=None):
    if not cookie_str or sess is None:
        return 0
    domains = [domain] if domain else list(_cookie_domains())
    seen_names = set()
    n = 0
    for part in cookie_str.replace("\n", ";").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, val = part.partition("=")
        name, val = name.strip(), val.strip()
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        ok = False
        for dom in domains:
            try:
                sess.cookies.set(name, val, domain=dom, path="/")
                ok = True
            except Exception:
                try:
                    sess.cookies.set(name, val)
                    ok = True
                except Exception:
                    pass
        if ok:
            n += 1
    return n


def _cookie_auto_save_enabled():
    """默认关闭。预检成功不再覆盖 scienceorg_cookies.txt，避免冲掉登录 Cookie。"""
    return (os.environ.get("SCIENCEORG_COOKIE_AUTO_SAVE") or "0").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _cookies_list_to_string(cookies_list):
    """FlareSolverr solution.cookies → 一行 Header 字符串。"""
    seen = {}
    for c in cookies_list or []:
        if not isinstance(c, dict):
            continue
        name = (c.get("name") or "").strip()
        val = c.get("value")
        if name and val is not None and name not in seen:
            seen[name] = str(val)
    return "; ".join("%s=%s" % (k, v) for k, v in seen.items())


def _session_cookies_to_string(sess):
    """把 Session Cookie jar 写成一行 Header 字符串（兼容 requests / curl_cffi）。"""
    if sess is None:
        return ""

    def _add(seen, name, val):
        if name and val is not None and name not in seen:
            seen[name] = str(val)

    seen = {}
    try:
        jar = getattr(sess, "cookies", None)
        if not jar:
            return ""
        for c in jar:
            name = getattr(c, "name", None)
            val = getattr(c, "value", None)
            if name is None and isinstance(c, (tuple, list)) and len(c) >= 2:
                name, val = c[0], c[1]
            _add(seen, name, val)
        if not seen and callable(getattr(jar, "get_dict", None)):
            d = jar.get_dict()
            if isinstance(d, dict):
                for k, v in d.items():
                    if isinstance(v, dict):
                        for cn, cv in v.items():
                            _add(seen, cn, cv)
                    else:
                        _add(seen, k, v)
        if not seen and callable(getattr(jar, "items", None)):
            for name, val in jar.items():
                _add(seen, name, val)
    except Exception:
        pass
    return "; ".join("%s=%s" % (k, v) for k, v in seen.items())


def _cookie_file_write_candidates():
    primary = _cookie_file_path()
    candidates = [primary]
    alt = os.path.join(_SCRIPT_DIR, "scienceorg_cookies.txt")
    if os.path.normpath(alt) != os.path.normpath(primary):
        candidates.append(alt)
    return candidates


def _write_cookie_string_to_file(cookie_str):
    """写入 Cookie 文件；主路径不可写时尝试脚本同目录。"""
    if len((cookie_str or "").strip()) < 30:
        return False, "Cookie 字符串过短"
    last_err = None
    for path in _cookie_file_write_candidates():
        try:
            dirpath = os.path.dirname(os.path.abspath(path))
            if dirpath:
                os.makedirs(dirpath, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(cookie_str)
            n = len(_cookie_names_preview(cookie_str))
            _log("已保存 Cookie → %s（%s 项，Win/Linux 下次可直接 HTTP）" % (path, n))
            return True, path
        except Exception as e:
            last_err = "%s: %s" % (path, e)
            _log("写入 Cookie 失败 %s" % last_err)
    return False, last_err or "未知错误"


_COOKIE_SAVE_SKIP_LOGGED = False


def _save_session_cookies_to_file(flaresolverr_cookies=None):
    """仅在 SCIENCEORG_COOKIE_AUTO_SAVE=1 时落盘。默认不覆盖 scienceorg_cookies.txt。"""
    global _COOKIE_SAVE_SKIP_LOGGED
    if not _cookie_auto_save_enabled():
        if not _COOKIE_SAVE_SKIP_LOGGED:
            _COOKIE_SAVE_SKIP_LOGGED = True
            _log("已关闭 Cookie 回写：本次固定使用启动时读入的 scienceorg_cookies.txt")
        return False
    cookie_str = _session_cookies_to_string(_HTTP_SESSION)
    if len(cookie_str) < 30:
        fs = (
            flaresolverr_cookies
            if flaresolverr_cookies is not None
            else _LAST_FLARESOLVERR_COOKIES
        )
        cookie_str = _cookies_list_to_string(fs)
    if len(cookie_str) < 30:
        _log(
            "保存 Cookie 跳过：Session jar 无法导出且 FlareSolverr 列表为空（%s 字符）"
            % len(cookie_str)
        )
        return False
    ok, detail = _write_cookie_string_to_file(cookie_str)
    if not ok:
        _log("保存 Cookie 文件失败: %s" % detail)
        _log("可尝试: export SCIENCEORG_COOKIE_FILE=/tmp/scienceorg_cookies.txt")
    return ok


def _copy_session_cookies(src_sess, dst_sess):
    if not src_sess or not dst_sess:
        return
    try:
        jar = getattr(src_sess, "cookies", None)
        if not jar:
            return
        for c in jar:
            try:
                dst_sess.cookies.set(
                    c.name,
                    c.value,
                    domain=getattr(c, "domain", None) or ".science.org",
                    path=getattr(c, "path", None) or "/",
                )
            except Exception:
                try:
                    dst_sess.cookies.set(c.name, c.value)
                except Exception:
                    pass
    except Exception:
        pass


def _read_sidecar(name):
    path = os.path.join(_SCRIPT_DIR, name)
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def _effective_user_agent():
    return (
        os.environ.get("SCIENCEORG_BROWSER_UA")
        or os.environ.get("INNOVATION_USER_AGENT")
        or _read_sidecar("scienceorg_browser_ua.txt")
        or _DEFAULT_UA
    ).strip()


def _sec_ch_ua(ua):
    match = re.search(r"Chrome/(\d+)", ua or "")
    major = match.group(1) if match else "131"
    return '"Google Chrome";v="%s", "Chromium";v="%s", "Not_A Brand";v="24"' % (major, major)


def _headers_for_html(referer=None, same_site=True):
    ua = _effective_user_agent()
    h = {
        "User-Agent": ua,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,image/apng,*/*;q=0.8"
        ),
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Ch-Ua": _sec_ch_ua(ua),
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin" if (referer and same_site) else "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }
    if referer:
        h["Referer"] = referer
    cookie_str = _load_cookie_string()
    if cookie_str and "Cookie" not in h:
        h["Cookie"] = cookie_str
    return h


_HTTP_SESSION = None
# FlareSolverr 最近一次返回的 Cookie（Session jar 不可遍历时用于落盘）
_LAST_FLARESOLVERR_COOKIES: list = []


def _bind_http_session(sess):
    global _HTTP_SESSION
    _HTTP_SESSION = sess


def last_flaresolverr_cookies():
    return list(_LAST_FLARESOLVERR_COOKIES)


def _list_mode():
    """html=仅列表翻页；rss=仅 RSS（服务器无 Cookie 增量）；auto=HTML 失败自动 RSS。"""
    m = (os.environ.get("SCIENCEORG_LIST_MODE") or "auto").strip().lower()
    if m in ("rss", "feed"):
        return "rss"
    if m in ("html", "web", "list"):
        return "html"
    return "auto"


def _scrapingbee_key():
    return (
        os.environ.get("SCIENCEORG_SCRAPINGBEE_KEY")
        or os.environ.get("SCRAPINGBEE_API_KEY")
        or ""
    ).strip()


def _fetch_rss_direct(url):
    """RSS 不走 Cloudflare 拦截路径，普通 requests 即可（已实测 200）。"""
    import requests as rq

    r = rq.get(
        url,
        timeout=45,
        headers={
            "User-Agent": _DEFAULT_UA,
            "Accept": "application/rss+xml, application/xml, text/xml, */*",
        },
    )
    r.raise_for_status()
    return r.text


def _preflight_rss():
    try:
        xml = _fetch_rss_direct(RSS_URL)
        import feedparser

        feed = feedparser.parse(xml)
        if feed.entries:
            _log("预检 OK：RSS 直连可用（%s 条，无需 Cookie/浏览器）" % len(feed.entries))
            return True
    except Exception as e:
        _log("RSS 预检失败: %s" % str(e)[:80])
    return False


def _fetch_html_scrapingbee(url, referer=None):
    import requests as rq

    key = _scrapingbee_key()
    if not key:
        raise RuntimeError("未配置 SCIENCEORG_SCRAPINGBEE_KEY")
    params = {
        "api_key": key,
        "url": url,
        "render_js": "true",
        "premium_proxy": "true",
        "country_code": (os.environ.get("SCIENCEORG_SCRAPINGBEE_COUNTRY") or "us").strip(),
    }
    if referer:
        params["forward_headers"] = "true"
        params["referer"] = referer
    r = rq.get("https://app.scrapingbee.com/api/v1/", params=params, timeout=120)
    if r.status_code != 200:
        raise RuntimeError("ScrapingBee HTTP %s: %s" % (r.status_code, (r.text or "")[:120]))
    html = r.text or ""
    if len(html) < 3000 or "Just a moment" in html or "请稍候" in html:
        raise RuntimeError("ScrapingBee 返回疑似验证页")
    return html, 200


def _server_mode():
    """Linux 部署默认视为服务器模式，要求 Cookie 或 FlareSolverr，不自动弹浏览器。"""
    flag = (os.environ.get("SCIENCEORG_SERVER_MODE") or "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return sys.platform != "win32"


def _flaresolverr_url():
    return (
        os.environ.get("SCIENCEORG_FLARESOLVERR_URL")
        or os.environ.get("FLARESOLVERR_URL")
        or ""
    ).strip().rstrip("/")


def _ip_ban_recovery_hint():
    """AAAS 硬封 IP（非单纯 Cookie 过期）时的处理建议。"""
    return (
        "【AAAS IP 封禁】与 Cloudflare 验证码不同，换 Cookie 往往无效，需换出口 IP 或官方解封。\n"
        "  1) 发邮件 membership@aaas.org 说明机构用途，申请解封当前服务器 IP\n"
        "  2) 住宅/干净代理: export SCIENCEORG_PROXY=http://用户:密码@代理:端口\n"
        "  3) 在未封禁的机器上跑 FlareSolverr + refresh_scienceorg_cookie.py，"
        "Cookie 与生成时 IP 绑定，再在同网络采集\n"
        "  4) 付费中转: export SCIENCEORG_SCRAPINGBEE_KEY=你的密钥\n"
        "  5) 临时维持: export SCIENCEORG_LIST_MODE=rss（仅约 10 条 RSS，无法 HTML 全量）\n"
        "  封禁期间请勿继续 HTML 全量，避免入库「Science | AAAS」占位页。"
    )


def _deploy_auth_hint():
    return (
        "Science.org 被 Cloudflare 拦截（403/验证码页），脚本无法代替人工点验证码：\n"
        "  1) 用 Chrome 打开 https://www.science.org/news/all-news\n"
        "  2) 若出现验证码/「请稍候」，在浏览器里手动完成，直到能看到文章列表\n"
        "  3) 立刻导出 Cookie（二选一）：\n"
        "     · F12 → Application → Cookies → 复制 cf_clearance、__cf_bm 等到一行\n"
        "     · 安装扩展 Cookie-Editor → Export → Netscape → 保存为 scienceorg_cookies.txt\n"
        "  4) 文件放在: %s\n"
        "  5) 再运行: set SCIENCEORG_LIST_MODE=html && python scienceorg_v2.py\n"
        "  6) 同文件可复制到 Linux 使用（无需 Docker）\n"
        "  可选: python check_scienceorg_cookie.py 验证 Cookie 是否有效"
    ) % _cookie_file_path()


def _has_http_auth():
    return bool(_load_cookie_string()) or bool(_flaresolverr_url())


def _apply_solution_cookies(cookies_list):
    """将 FlareSolverr 返回的 Cookie 写入 curl Session，后续请求走纯 HTTP。"""
    global _LAST_FLARESOLVERR_COOKIES
    _LAST_FLARESOLVERR_COOKIES = list(cookies_list or [])
    if not cookies_list or _HTTP_SESSION is None:
        return 0
    n = 0
    for c in cookies_list:
        if not isinstance(c, dict):
            continue
        name = (c.get("name") or "").strip()
        val = c.get("value")
        if not name or val is None:
            continue
        domain = (c.get("domain") or ".science.org").strip() or ".science.org"
        path = (c.get("path") or "/").strip() or "/"
        try:
            _HTTP_SESSION.cookies.set(name, str(val), domain=domain, path=path)
            n += 1
        except Exception:
            try:
                _HTTP_SESSION.cookies.set(name, str(val))
                n += 1
            except Exception:
                pass
    return n


def _flaresolverr_api_v1():
    api = (_flaresolverr_url() or "").strip()
    if not api:
        return ""
    return api if api.endswith("/v1") else (api.rstrip("/") + "/v1")


def _flaresolverr_timeouts():
    timeout_ms = int((os.environ.get("SCIENCEORG_FLARESOLVERR_TIMEOUT_MS") or "120000").strip())
    connect_timeout = int((os.environ.get("SCIENCEORG_FLARESOLVERR_CONNECT_TIMEOUT") or "5").strip() or "5")
    read_timeout = max(10, (timeout_ms // 1000) + 45)
    return timeout_ms, connect_timeout, read_timeout


def _probe_flaresolverr():
    """
    快速检查 FlareSolverr 是否可达（sessions.list）。
    返回 (ok: bool, message: str)。
    """
    import requests as rq

    api = _flaresolverr_api_v1()
    if not api:
        return False, "未配置 SCIENCEORG_FLARESOLVERR_URL"
    _, connect_timeout, _ = _flaresolverr_timeouts()
    try:
        r = rq.post(
            api,
            json={"cmd": "sessions.list"},
            timeout=(connect_timeout, connect_timeout),
        )
        data = r.json()
        if data.get("status") == "ok":
            return True, "FlareSolverr 就绪 (%s)" % api
        return False, "FlareSolverr 异常: %s" % (data.get("message") or str(data)[:200])
    except rq.exceptions.ConnectTimeout:
        return False, "连接超时：%s（容器未启动或 8191 未映射？）" % api
    except Exception as e:
        return False, "无法连接 %s: %s" % (api, e)


def _fetch_html_flaresolverr(url, referer=None):
    import requests as rq

    api = _flaresolverr_api_v1()
    if not api:
        raise RuntimeError("未配置 SCIENCEORG_FLARESOLVERR_URL")
    timeout_ms, connect_timeout, read_timeout = _flaresolverr_timeouts()
    payload = {
        "cmd": "request.get",
        "url": url,
        "maxTimeout": timeout_ms,
    }
    hdrs = {}
    if referer:
        hdrs["Referer"] = referer
    if hdrs:
        payload["headers"] = hdrs
    session_id = (os.environ.get("SCIENCEORG_FLARESOLVERR_SESSION") or "scienceorg").strip()
    if session_id:
        payload["session"] = session_id
    _log(
        "FlareSolverr 请求中: %s（过验证码约 1～3 分钟，read 超时 %ss）…"
        % (url[:70], read_timeout)
    )
    try:
        r = rq.post(api, json=payload, timeout=(connect_timeout, read_timeout))
    except rq.exceptions.ConnectTimeout as e:
        raise RuntimeError("FlareSolverr 连接超时：%s（检查 8191 端口/容器/防火墙）" % e)
    except rq.exceptions.ReadTimeout as e:
        raise RuntimeError("FlareSolverr 响应超时：%s（容器忙/卡住，可重启容器或调大 TIMEOUT_MS）" % e)
    data = r.json()
    if data.get("status") != "ok":
        raise RuntimeError("FlareSolverr: %s" % (data.get("message") or json.dumps(data)[:200]))
    sol = data.get("solution") or {}
    html = sol.get("response") or ""
    status = int(sol.get("status") or 0)
    fs_cookies = sol.get("cookies") or []
    n_ck = _apply_solution_cookies(fs_cookies)
    if n_ck:
        _log("FlareSolverr 已注入 %s 个 Cookie 到 HTTP Session" % n_ck)
        if not _save_session_cookies_to_file(fs_cookies):
            _log("提示：落盘失败时可 export SCIENCEORG_COOKIE_FILE 到当前用户可写目录后重试")
    if status != 200 or len(html or "") < 3000:
        raise RuntimeError(
            "FlareSolverr 页面异常 status=%s len=%s" % (status, len(html or ""))
        )
    return html, status


def _validate_deployment_auth():
    if _has_http_auth() or _scrapingbee_key():
        return True
    if _list_mode() == "rss":
        return True
    if _preflight_rss():
        if _server_mode() and not _has_http_auth():
            _log("提示：无 Cookie 时 RSS 仅增量（约 10 条/次）；补 2025 历史需 Cookie 或 FlareSolverr")
        return True
    if _server_mode():
        _log(_deploy_auth_hint())
        return False
    return True


def _preflight_http(do_get):
    """启动时用一次列表请求验证 Cookie/HTTP 是否可用。"""
    test_url = "https://www.science.org/news/all-news?pageSize=5&startPage=0"
    try:
        r = do_get(test_url, _headers_for_html(referer=HOME_URL, same_site=True))
        body = getattr(r, "text", "") or ""
        code = int(getattr(r, "status_code", 0) or 0)
        if code == 200 and len(body) > 5000 and not _is_cloudflare_challenge(body, code):
            _log("预检 OK：HTTP+Cookie 可访问列表页")
            _save_session_cookies_to_file()
            return True
        if _html_has_block_markers(body) or (
            _is_bad_page_title(_page_title_from_html(body)) and not _html_looks_like_real_article(body)
        ):
            _log("预检：AAAS IP 封禁或站点拒绝访问（非新闻列表页）")
            _log(_ip_ban_recovery_hint())
        elif _is_cloudflare_challenge(body, code):
            _log("预检：返回 Cloudflare 验证页（403/验证码），当前 Cookie 无效或已过期")
        else:
            _log("预检 HTTP %s（将尝试 FlareSolverr/备用方式）" % code)
    except Exception as e:
        _log("预检失败: %s" % str(e)[:80])
    if _flaresolverr_url():
        try:
            html, code = _fetch_html_flaresolverr(test_url, referer=HOME_URL)
            _log("预检 OK：FlareSolverr 可用 (%s 字节)" % len(html or ""))
            _save_session_cookies_to_file()
            return True
        except Exception as e:
            _log("FlareSolverr 预检失败: %s" % str(e)[:80])
    return False


def _explicit_direct_proxy():
    """SCIENCEORG_PROXY=direct/none/off/0：本站直连，不回落到公司 HTTPS_PROXY。"""
    return (os.environ.get("SCIENCEORG_PROXY") or "").strip().lower() in (
        "direct",
        "none",
        "off",
        "0",
    )


def _get_proxy():
    if _explicit_direct_proxy():
        return ""
    return (os.environ.get("SCIENCEORG_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or "").strip()


def _impersonate_candidates():
    primary = (
        os.environ.get("SCIENCEORG_CURL_IMPERSONATE")
        or os.environ.get("INNOVATION_CURL_IMPERSONATE")
        or _read_sidecar("scienceorg_impersonate.txt")
        or "chrome131"
    ).strip() or "chrome131"
    seen = {primary}
    out = [primary]
    for imp in _IMPERSONATE_FALLBACKS:
        if imp not in seen:
            seen.add(imp)
            out.append(imp)
    cap = (os.environ.get("SCIENCEORG_MAX_IMPERSONATE") or "3").strip()
    try:
        n = int(cap)
        if n > 0:
            return out[:n]
    except ValueError:
        pass
    return out[:3]


def _apply_proxy(sess):
    proxy = _get_proxy()
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    elif _explicit_direct_proxy():
        # requests / cloudscraper 默认 trust_env，会自己读 HTTPS_PROXY
        try:
            sess.trust_env = False
        except AttributeError:
            pass
    return proxy


def _make_cloud_session():
    try:
        import cloudscraper

        cs = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "desktop": True},
            delay=10,
        )
        _apply_proxy(cs)
        return cs
    except ImportError:
        return None


def _session_and_getter():
    """单一 curl_cffi Session 持久 Cookie；403 时用 cloudscraper 补 Cookie 再重试。"""
    force_requests = (os.environ.get("INNOVATION_FORCE_REQUESTS") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )
    impersonates = _impersonate_candidates()
    cloud_sess = _make_cloud_session()
    cookie_str = _load_cookie_string()
    cookie_n = 0

    if not force_requests:
        try:
            from curl_cffi import requests as curl_requests

            sess = curl_requests.Session()
            _apply_proxy(sess)
            cookie_n = _set_cookies_on_session(sess, cookie_str)
            primary = impersonates[0]

            def do_get(url, headers):
                last_resp = None
                last_err = None
                short_url = url[:85] + ("…" if len(url) > 85 else "")
                cloud_tried = False

                for imp in impersonates:
                    try:
                        r = sess.get(url, headers=headers, timeout=45, impersonate=imp)
                        last_resp = r
                        if r.status_code == 200:
                            return r
                        if r.status_code == 403:
                            if not cloud_tried and cloud_sess is not None:
                                cloud_tried = True
                                try:
                                    cr = cloud_sess.get(url, headers=headers, timeout=45)
                                    _copy_session_cookies(cloud_sess, sess)
                                    if cr.status_code == 200:
                                        _log("  cloudscraper 补 Cookie 后 200")
                                        return cr
                                    _log("  cloudscraper HTTP %s | %s" % (cr.status_code, short_url))
                                except Exception as e:
                                    _log("  cloudscraper 异常: %s" % str(e)[:60])
                                try:
                                    r2 = sess.get(url, headers=headers, timeout=45, impersonate=imp)
                                    if r2.status_code == 200:
                                        return r2
                                    last_resp = r2
                                except Exception:
                                    pass
                            continue
                        if r.status_code in (502, 503, 504):
                            continue
                        return r
                    except Exception as e:
                        last_err = e
                        _log("  curl_cffi 异常 (%s): %s" % (imp, str(e)[:50]))

                if last_resp is not None:
                    return last_resp
                if last_err:
                    raise last_err
                raise RuntimeError("request failed: %s" % url)

            engine = "curl_cffi(%s+Cookie持久)" % primary
            if cookie_n:
                engine += " +浏览器Cookie(%s项)" % cookie_n
            return sess, do_get, engine, cloud_sess
        except ImportError:
            _log("提示：pip install curl-cffi 可降低 403")

    import requests

    sess = requests.Session()
    _apply_proxy(sess)
    cookie_n = _set_cookies_on_session(sess, cookie_str)
    if cloud_sess is None:
        cloud_sess = _make_cloud_session()

    def do_get(url, headers):
        if cloud_sess is not None:
            r = cloud_sess.get(url, headers=headers, timeout=45)
            _copy_session_cookies(cloud_sess, sess)
            if r.status_code == 200:
                return r
        return sess.get(url, headers=headers, timeout=45)

    engine = "cloudscraper+requests" if cloud_sess is not None else "requests"
    if cookie_n:
        engine += " +浏览器Cookie(%s项)" % cookie_n
    return sess, do_get, engine, cloud_sess


def _sleep():
    time.sleep(random.uniform(0.9, 1.8))


def _warmup_session(do_get, curl_sess=None, cloud_sess=None):
    """先访问首页与列表页，让 Session 拿到与浏览器类似的 Cookie。"""
    steps = [
        (HOME_URL, None, False),
        ("https://www.science.org/news/all-news", HOME_URL, True),
    ]
    ok = 0
    for url, ref, same in steps:
        try:
            r = do_get(url, _headers_for_html(referer=ref, same_site=same))
            if r.status_code == 200:
                ok += 1
                _log("预热 OK: %s (%s 字节)" % (url[:50], len(getattr(r, "text", "") or "")))
            else:
                _log("预热 HTTP %s: %s" % (r.status_code, url[:60]))
        except Exception as e:
            _log("预热失败 %s: %s" % (url[:50], str(e)[:80]))
    if cloud_sess and curl_sess:
        _copy_session_cookies(cloud_sess, curl_sess)
    if ok == 0 and not _cookie_looks_valid(_load_cookie_string()):
        _log(_deploy_auth_hint())


def _get_soup(do_get, url, referer=HOME_URL):
    html, _ = _get_html(do_get, url, referer=referer)
    return BeautifulSoup(html, "html.parser")


def _fallback_fetch_html(url, referer=None, label=""):
    """HTTP 403 备用：FlareSolverr → ScrapingBee（无 Selenium/Playwright）。"""
    tag = ("[%s] " % label) if label else ""
    if _flaresolverr_url():
        _log("%sFlareSolverr 拉取…" % tag)
        html, code = _fetch_html_flaresolverr(url, referer=referer)
        _log("%sFlareSolverr OK，%s 字节" % (tag, len(html or "")))
        return html, code
    if _scrapingbee_key():
        _log("%sScrapingBee 拉取…" % tag)
        html, code = _fetch_html_scrapingbee(url, referer=referer)
        _log("%sScrapingBee OK，%s 字节" % (tag, len(html or "")))
        return html, code
    raise RuntimeError("HTTP 403。\n" + _deploy_auth_hint())


def _get_html(do_get, url, referer=HOME_URL, retries=None, label=""):
    """生产路径：curl_cffi + Cookie；403 时 FlareSolverr / ScrapingBee。"""
    if retries is None:
        raw = (os.environ.get("SCIENCEORG_HTTP_RETRIES") or "1").strip()
        try:
            retries = max(1, int(raw))
        except ValueError:
            retries = 1

    last_err = None
    tag = ("[%s] " % label) if label else ""

    for attempt in range(retries):
        if attempt == 0:
            _log("%s请求: %s" % (tag, url[:100]))
        try:
            r = do_get(url, _headers_for_html(referer=referer, same_site=True))
            code = int(getattr(r, "status_code", 200) or 200)
            if code == 403:
                _log("%sHTTP 403，尝试备用通道…" % tag)
                return _fallback_fetch_html(url, referer=referer, label=label)
            if code in (502, 503, 504) and attempt < retries - 1:
                wait = min(10, 3 + attempt * 2)
                _log("%sHTTP %s，%.0fs 后重试" % (tag, code, wait))
                time.sleep(wait)
                continue
            body = r.text or ""
            if _is_cloudflare_challenge(body, code):
                raise RuntimeError("Cloudflare 验证页（403/验证码），请更新 scienceorg_cookies.txt")
            r.raise_for_status()
            _log("%sOK HTTP %s，%s 字节" % (tag, code, len(body)))
            return body, code
        except Exception as e:
            last_err = e
            err_msg = str(e).lower()
            is_403 = "403" in err_msg or "forbidden" in err_msg
            if is_403:
                return _fallback_fetch_html(url, referer=referer, label=label)
            if attempt < retries - 1:
                wait = min(8, 2 + attempt * 2)
                _log("%s失败: %s，%.0fs 后重试" % (tag, str(e)[:55], wait))
                time.sleep(wait)
                continue
            raise
    raise last_err


def _pick_text(soup, selectors):
    for sel in selectors:
        node = soup.select_one(sel)
        if node:
            txt = node.get_text(" ", strip=True)
            if txt:
                return txt
    return ""


def _parse_date_yyyy_mm_dd(s):
    d = com.parse_date(s)
    return d if d else None


def _month_chunks(start_s, end_s):
    """将起止日期拆成按月区间，供 Earliest 参数分段拉列表。"""
    start_d = _parse_date_yyyy_mm_dd(start_s) or date(2025, 1, 1)
    end_d = _parse_date_yyyy_mm_dd(end_s) or date.today()
    if end_d < start_d:
        start_d, end_d = end_d, start_d
    cur = date(start_d.year, start_d.month, 1)
    while cur <= end_d:
        last_day = monthrange(cur.year, cur.month)[1]
        chunk_end = date(cur.year, cur.month, last_day)
        if chunk_end > end_d:
            chunk_end = end_d
        chunk_start = cur if cur >= start_d else start_d
        yield chunk_start, chunk_end
        if cur.month == 12:
            cur = date(cur.year + 1, 1, 1)
        else:
            cur = date(cur.year, cur.month + 1, 1)


def _earliest_query(chunk_start, chunk_end):
    """站点格式: [20250101+TO+202501312359]"""
    a = chunk_start.strftime("%Y%m%d")
    b = chunk_end.strftime("%Y%m%d") + "2359"
    return quote("[%s+TO+%s]" % (a, b), safe="")


def _is_doi_article_url(url):
    u = (url or "").lower()
    return "/doi/" in u and "10." in u


def _normalize_url(url):
    u = (url or "").strip().split("?")[0].split("#")[0]
    m = re.match(
        r"(https?://(?:www\.)?science\.org)/doi/(?:full/|abs/|epdf/)?(10\.\d+/[^/?#]+)",
        u,
        re.I,
    )
    if m:
        u = "%s/doi/%s" % (m.group(1).lower().replace("http://", "https://"), m.group(2))
    return u.rstrip("/") if not u.endswith(".html") else u


def _strip_science_title_suffix(title):
    t = re.sub(r"\s+", " ", _cell_to_str(title)).strip()
    t = re.sub(r"\s*\|\s*Science\s*\|\s*AAAS\s*$", "", t).strip()
    t = re.sub(r"\s*\|\s*Science\s*$", "", t).strip()
    return t


def _meta_content(soup, *, name=None, prop=None):
    if prop:
        node = soup.select_one("meta[property='%s']" % prop)
    else:
        node = soup.select_one("meta[name='%s']" % name)
    if node and (node.get("content") or "").strip():
        return node.get("content").strip()
    return ""


def _extract_detail_title(soup, url=""):
    """详情页标题：DOI 论文页优先 citation_title，新闻页优先 og:title。"""
    if _is_doi_article_url(url):
        for key in ("citation_title", "dc.Title"):
            t = _meta_content(soup, name=key)
            if t:
                return _strip_science_title_suffix(t)
    t = _meta_content(soup, prop="og:title")
    if t:
        return _strip_science_title_suffix(t)
    t = _pick_text(
        soup,
        [
            "h1.citation__title",
            "h1[data-test='article-title']",
            "h1.news-article__hero__title",
            "h1.article__headline",
            "h1.article-header__title",
            "article h1",
            "h1",
        ],
    )
    if t:
        return _strip_science_title_suffix(t)
    ttag = soup.select_one("title")
    if ttag:
        return _strip_science_title_suffix(ttag.get_text(" ", strip=True))
    return ""


def _list_title_for_url(url, title, card=None):
    """
    列表卡片里的 /doi/ 链接常嵌在新闻块中，h2 是新闻标题而非论文标题。
    此类链接不在列表阶段写入标题，交给详情页 citation_title 解析。
    """
    if not _is_doi_article_url(url):
        return (title or "").strip()
    t = (title or "").strip()
    if card is not None:
        link = card.select_one("a[href*='/doi/']")
        if link:
            lt = link.get_text(" ", strip=True)
            if lt and len(lt) >= 12 and "/doi/" not in lt.lower() and "read" not in lt.lower()[:12]:
                return lt
    return ""


# Science 页面栏目/导航文案，常被 meta-author-group 等误当成作者
_SKIP_AUTHOR_LABELS = frozenset(
    {
        "new products",
        "products",
        "research articles",
        "research article",
        "research",
        "letters",
        "editorial",
        "feature",
        "features",
        "perspective",
        "perspectives",
        "news",
        "books et al.",
        "associations",
        "careers",
        "scienceinsider",
        "from science",
        "technical comment",
        "errata",
        "reviews",
        "podcast",
        "science advances",
        "first release",
        "working life",
        "in depth",
        "news focus",
        "news feature",
    }
)


def _sanitize_author_text(text):
    """去掉 ORCID/外链等混入作者字段的链接文本。"""
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if not t:
        return ""
    t = re.sub(r"https?://\S+", " ", t, flags=re.I)
    t = re.sub(r"www\.\S+", " ", t, flags=re.I)
    t = re.sub(r"orcid\.org/\S+", " ", t, flags=re.I)
    t = re.sub(
        r"\b(?:view|show)\s+(?:orcid|profile|affiliations?)\b",
        " ",
        t,
        flags=re.I,
    )
    t = re.sub(r"\bORCID\b[:\s]*", " ", t, flags=re.I)
    t = re.sub(r"[,;]\s*[,;]+", ",", t)
    t = re.sub(r"\s+", " ", t).strip(" ,;·|")
    return t


def _is_plausible_author_name(name):
    n = _sanitize_author_text(name)
    if not n or len(n) < 2 or len(n) > 120:
        return False
    low = n.lower()
    if low in _SKIP_AUTHOR_LABELS:
        return False
    if low.startswith("by ") or low.startswith("edited by"):
        return False
    if re.search(r"\bproducts\b", low) and len(n.split()) <= 3:
        return False
    if re.search(r"https?://|www\.|\.org/|\.com/|orcid", low):
        return False
    if "@" in n and "." in n.split("@")[-1]:
        return False
    if re.search(r"\d{4}-\d{4}-\d{4}-\d{3}[\dX]", n):
        return False
    return True


def _byline_scope_text(node):
    """hero/byline 区域文本：剔除 figure/figcaption——图说首词会被「By Name」正则误并进作者
    （如「By Erik Stokstad Lanternfish, such as…」中的 Lanternfish 来自主图图说）。"""
    if node is None:
        return ""
    parts = []
    for s in node.find_all(string=True):
        if s.find_parent("figure") or s.find_parent("figcaption"):
            continue
        t = str(s).strip()
        if t:
            parts.append(t)
    return " ".join(parts)


def _extract_author_from_byline_text(text):
    """
    从 hero/byline 混排文本提取作者（Science 新闻常见：日期 + 时间 + By Name）。
    例：「2 Jun 2026 9:00 AM ET By Paul Voosen」→ Paul Voosen
    """
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if not t:
        return ""
    for pat in (
        r"\bBy\s+([A-Za-z\u00C0-\u024F][\w\-'.]*(?:\s+[A-Za-z\u00C0-\u024F][\w\-'.]*){0,4})"
        r"(?=\s*,|\s+and\s|\s*$|\s+\d|\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec|January|February|March|April|June|July|August|September|October|November|December)\b|\s+(?:ET|AM|PM|UTC|GMT)\b)",
        r"\bEdited\s+by\s+([A-Za-z\u00C0-\u024F][\w\-'.]*(?:\s+[A-Za-z\u00C0-\u024F][\w\-'.]*){0,4})"
        r"(?=\s*,|\s+and\s|\s*$|\s+\d|\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b)",
    ):
        m = re.search(pat, t, flags=re.I)
        if m:
            name = _sanitize_author_text(m.group(1))
            if _is_plausible_author_name(name):
                return name
    if t.lower().startswith("by "):
        name = _sanitize_author_text(t[3:])
        if _is_plausible_author_name(name):
            return name
    return ""


def _extract_about_the_author(soup):
    """新闻页底部 About the author 区块（无 hero 链接时常见）。"""
    for h in soup.find_all(["h2", "h3", "h4", "h5", "h6"]):
        label = h.get_text(" ", strip=True).lower()
        if label not in ("about the author", "about the authors"):
            continue
        for sib in h.find_next_siblings():
            if not getattr(sib, "name", None):
                continue
            if sib.name in ("h2", "h3", "h4", "h5", "h6"):
                name = _sanitize_author_text(sib.get_text(" ", strip=True))
                if _is_plausible_author_name(name):
                    return name
                continue
            if sib.name in ("section", "div", "p", "article"):
                for sel in ("h3", "h4", "h5", "strong", "a[href*='author']", "a"):
                    node = sib.select_one(sel)
                    if not node:
                        continue
                    if node.name == "a" and not _author_link_ok(node):
                        continue
                    name = _sanitize_author_text(node.get_text(" ", strip=True))
                    if _is_plausible_author_name(name):
                        return name
        break
    return ""


def _join_author_names(names):
    out = []
    seen = set()
    for raw in names or []:
        n = _sanitize_author_text(raw)
        if not _is_plausible_author_name(n):
            continue
        key = n.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(n)
    return "; ".join(out)


def _is_science_org_href(href: str) -> bool:
    """本站相对或绝对链接（作者页多为 https://www.science.org/...）。"""
    h = (href or "").strip().lower()
    if not h or h.startswith("#") or "javascript:" in h:
        return False
    if h.startswith("/"):
        return True
    return h.startswith(
        (
            "https://www.science.org/",
            "http://www.science.org/",
            "https://science.org/",
            "http://science.org/",
        )
    )


def _author_link_ok(anchor) -> bool:
    """仅保留作者主页类链接，排除 ORCID/外链/机构跳转。"""
    if not anchor:
        return False
    href = (anchor.get("href") or "").strip().lower()
    if not href:
        return _is_plausible_author_name(anchor.get_text(" ", strip=True))
    if any(
        x in href
        for x in (
            "/topic/",
            "/collection/",
            "/toc/",
            "/journal/",
            "/loi/",
            "orcid",
            "mailto:",
            "/aff",
            "institution",
            "linkedin",
            "twitter",
            "facebook",
            "google.",
        )
    ):
        return False
    if href.startswith("http://") or href.startswith("https://"):
        if not _is_science_org_href(href):
            return False
    elif href.startswith("#") or "javascript:" in href:
        return False
    return _is_plausible_author_name(anchor.get_text(" ", strip=True))


def _doi_from_science_url(url):
    m = re.search(r"(10\.\d+/[^\s?#/]+)", url or "", re.I)
    return m.group(1) if m else ""


def _strip_html_tags(text):
    t = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", t).strip()


_CROSSREF_CACHE = {}


def _fetch_crossref_message(doi):
    if not doi:
        return {}
    if doi in _CROSSREF_CACHE:
        return _CROSSREF_CACHE[doi]
    try:
        import requests as rq

        r = rq.get(
            "https://api.crossref.org/works/" + quote(doi, safe=""),
            timeout=20,
            headers={"User-Agent": "smoore-scienceorg/1.0"},
        )
        if r.status_code != 200:
            return {}
        msg = r.json().get("message") or {}
        _CROSSREF_CACHE[doi] = msg
        return msg
    except Exception:
        return {}


def _authors_from_crossref(msg):
    names = []
    for a in msg.get("author") or []:
        if not isinstance(a, dict):
            continue
        given = (a.get("given") or "").strip()
        family = (a.get("family") or "").strip()
        if family:
            names.append(("%s %s" % (given, family)).strip() if given else family)
    return _join_author_names(names)


def _abstract_from_crossref(msg):
    return _strip_html_tags(msg.get("abstract") or "")


def _extract_citation_authors(soup):
    names = []
    bulk = _meta_content(soup, name="citation_authors")
    if bulk:
        for part in re.split(r";\s*", bulk):
            part = part.strip()
            if part:
                names.append(part)
    for m in soup.select(
        'meta[name="citation_author"], meta[name="bepress_citation_author"], '
        'meta[name="dc.creator"]'
    ):
        c = (m.get("content") or "").strip()
        if c:
            names.append(c)
    return _join_author_names(names)


def _extract_highwire_dom_authors(soup):
    """按作者块取姓名，避免 .loa-author 整块 get_text 带上 ORCID 链接。"""
    names = []
    for block in soup.select(
        ".loa-authors .loa-author, .contributor-list .contrib, [class*='contrib-author']"
    ):
        name_node = block.select_one(
            ".loa-author-name a, .loa-author-name, .author-name a, .author-name, "
            "[data-test='author-name']"
        )
        if not name_node:
            continue
        if name_node.name == "a" and not _author_link_ok(name_node):
            # 姓名可能在子节点，跳过 ORCID 外链本身
            inner = name_node.select_one(".loa-author-name, .author-name")
            if inner:
                name_node = inner
            else:
                continue
        t = _sanitize_author_text(name_node.get_text(" ", strip=True))
        if t:
            names.append(t)
    if names:
        return _join_author_names(names)
    for a in soup.select(
        ".loa-authors .loa-author-name a, .author-list .author-name a, "
        "[class*='AuthorList'] a, span[property='author'] a"
    ):
        if _author_link_ok(a):
            t = _sanitize_author_text(a.get_text(" ", strip=True))
            if t:
                names.append(t)
    return _join_author_names(names)


def _extract_news_dom_authors(soup):
    names = []
    for sel in (
        ".news-article__hero__authors a",
        ".article-header__authors a",
        "[class*='hero__authors'] a",
        "a[rel='author']",
        "[class*='byline'] a",
        "[data-test='author-name'] a",
        ".article__authors a",
    ):
        for node in soup.select(sel):
            if _author_link_ok(node):
                names.append(node.get_text(" ", strip=True))
    if not names:
        for sel in (
            ".news-article__hero__authors",
            ".article-header__authors",
            "[class*='hero__authors']",
            "[class*='byline']",
            "[class*='article-author']",
            "[data-test='author-name']",
        ):
            node = soup.select_one(sel)
            if not node:
                continue
            name = _extract_author_from_byline_text(_byline_scope_text(node))
            if name:
                names.append(name)
                break
    if not names:
        for sel in (
            ".news-article__hero",
            "[class*='news-article__hero']",
            ".article-header",
            "header.article-header",
        ):
            node = soup.select_one(sel)
            if not node:
                continue
            name = _extract_author_from_byline_text(_byline_scope_text(node))
            if name:
                names.append(name)
                break
    return _join_author_names(names)


def _extract_meta_article_authors(soup):
    names = []
    for key in ("article:author", "author"):
        for m in soup.select('meta[name="%s"], meta[property="%s"]' % (key, key)):
            c = (m.get("content") or "").strip()
            if c:
                names.append(c)
    return _join_author_names(names)


def _editorial_author_fallback(soup, title=""):
    """News at a glance 等编辑部栏目无个人 citation_author 时用刊物署名。"""
    t = _strip_science_title_suffix(title or "")
    low = t.lower()
    if any(
        k in low
        for k in (
            "news at a glance",
            "news of the week",
            "this week in science",
            "in brief",
        )
    ):
        return "Science"
    for m in soup.select('meta[name="citation_article_type"], meta[name="prism.section"]'):
        c = (m.get("content") or "").strip().lower()
        if c in ("editorial", "news", "news of the week", "news at a glance"):
            return "Science"
    return ""


def _extract_detail_authors(soup, url="", title=""):
    """详情页作者：DOI 论文用 citation_author；新闻用 hero byline。避免栏目名 New Products。"""
    if _is_doi_article_url(url):
        for fn in (_extract_citation_authors, _extract_highwire_dom_authors):
            a = fn(soup)
            if a:
                return a
    else:
        for fn in (
            _extract_news_dom_authors,
            _extract_meta_article_authors,
            _extract_citation_authors,
        ):
            a = fn(soup)
            if a:
                return a
        a = _extract_about_the_author(soup)
        if a:
            return a
    ld = _parse_json_ld_article(soup)
    authors = _join_author_names(
        [x.strip() for x in (ld.get("作者") or "").split(";") if x.strip()]
    )
    if not authors:
        authors = _editorial_author_fallback(soup, title)
    return authors


def _extract_image_text_summary(soup):
    """部分老文章摘要仅为图片，取 abstract 区或正文首图的 alt/figcaption。"""
    scopes = soup.select(
        ".abstract, [class*='abstract'], section[role='doc-abstract'], "
        "div.bodySection, .article__body"
    )
    if not scopes:
        scopes = [soup]
    for scope in scopes:
        for img in scope.select("img[alt]"):
            alt = (img.get("alt") or "").strip()
            if not alt or len(alt) < 25:
                continue
            low = alt.lower()
            if low.startswith("image") or "logo" in low or "icon" in low:
                continue
            return alt[:800]
        fig = scope.select_one("figure figcaption, figcaption")
        if fig:
            t = fig.get_text(" ", strip=True)
            if t and len(t) >= 25:
                return t[:800]
    return ""


def _full_abstract_enabled():
    return (os.environ.get("SCIENCEORG_FULL_ABSTRACT") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _extract_author_abstract(soup):
    """作者 Abstract 全文。保留全部段落，不截断。"""
    node = (
        soup.select_one("section#abstract")
        or soup.select_one("#abstract")
        or soup.select_one("section[role='doc-abstract']")
    )
    if not node:
        return ""
    paras = []
    for p in node.find_all("p"):
        t = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
        if t and t.lower() != "abstract":
            paras.append(t)
    if paras:
        return "\n".join(paras)
    t = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
    return re.sub(r"^abstract\s*", "", t, flags=re.I).strip()


def _clean_editor_summary_text(text):
    t = re.sub(r"\s+", " ", (text or "")).strip()
    t = re.sub(r"^Editor['\u2019]?s?\s+summary\s*", "", t, flags=re.I).strip()
    if _full_abstract_enabled():
        return t
    return t[:1200]


def _extract_editor_summary(soup):
    """
    Science 研究论文的 Editor's summary（编辑导读，常以对编辑的 em dash 署名结尾）。
    优先于 citation_abstract（科学摘要）。
    """
    for sel in (
        ".editor-summary",
        "[class*='editor-summary']",
        "[id*='editor-summary']",
        "[data-test='editor-summary']",
    ):
        node = soup.select_one(sel)
        if node:
            t = _clean_editor_summary_text(node.get_text(" ", strip=True))
            if t and len(t) >= 40:
                return t
    for h in soup.find_all(["h2", "h3", "h4", "h5"]):
        ht = h.get_text(" ", strip=True).lower()
        if "editor" in ht and "summary" in ht:
            chunks = []
            for sib in h.find_next_siblings():
                if sib.name in ("h2", "h3", "h4", "h5"):
                    break
                if sib.name in ("p", "div", "section", "blockquote"):
                    t = sib.get_text(" ", strip=True)
                    if t and "abstract" not in (sib.get("class") or []):
                        chunks.append(t)
            if chunks:
                t = _clean_editor_summary_text(" ".join(chunks))
                if t and len(t) >= 40:
                    return t
            parent = h.find_parent(["section", "div", "article"])
            if parent and parent.select_one(".abstract, [class*='abstract']"):
                block = parent
                for bad in block.select(".abstract, [class*='abstract'], [id*='abstract']"):
                    bad.decompose()
                t = _clean_editor_summary_text(block.get_text(" ", strip=True))
                if t and len(t) >= 40:
                    return t
            elif parent:
                t = _clean_editor_summary_text(parent.get_text(" ", strip=True))
                if t and len(t) >= 40:
                    return t
    for p in soup.select(
        "div.bodySection p, .core-container p, [class*='article-body'] p, main p"
    ):
        t = p.get_text(" ", strip=True)
        if len(t) < 80:
            continue
        if re.search(r"[\u2014\u2013—]\s*[A-Z][\w\u00C0-\u024F\-\.']+(?:\s+[A-Z][\w\u00C0-\u024F\-\.']+)?\s*$", t):
            return _clean_editor_summary_text(t)
    return ""


def _extract_body_lead_summary(soup, title=""):
    """无 meta 摘要时取正文前两段作简短摘要。"""
    div = (
        soup.select_one("div.bodySection")
        or soup.select_one(".article__body")
        or soup.select_one("article.news-article-content")
    )
    if not div:
        return ""
    paras = []
    for p in div.find_all("p", recursive=True):
        t = p.get_text(" ", strip=True)
        if not t or len(t) < 25:
            continue
        if t.lower().startswith("download pdf"):
            continue
        paras.append(t)
        if len(paras) >= 2:
            break
    if not paras:
        return ""
    lead = " ".join(paras)
    title_low = (title or "").strip().lower()
    if title_low and lead.lower().startswith(title_low[: min(50, len(title_low))]):
        return lead[:800]
    return lead[:800]


_PAYWALL_MARKERS = (
    "access the full article",
    "already a subscriber",
    "view all access options to continue reading",
    "sign in as an individual or via your institution",
)


def _is_subscription_wall(text):
    low = re.sub(r"\s+", " ", (text or "").lower())
    return any(marker in low for marker in _PAYWALL_MARKERS)


class PaywallLimitError(RuntimeError):
    """详情页为阅读限额/订阅墙：调用方改用列表/RSS 摘要落降级行（标签标记 订阅墙:摘要代正文）。"""


def _rss_type_from_entry(entry):
    """期刊 RSS 的文章类型。没有 dc_type 时按研究论文。"""
    for key in ("dc_type", "prism_section", "category"):
        val = entry.get(key) if entry else None
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, list) and val:
            text = str(val[0]).strip()
            if text:
                return text[:80]
    return "Research Article"


def _extract_detail_summary(soup, url="", title="", prefer_author_abstract=False):
    """摘要：默认 DOI 论文优先 Editor's summary。期刊或 SCIENCEORG_FULL_ABSTRACT=1 时用作者 Abstract 全文。"""
    if prefer_author_abstract or _full_abstract_enabled():
        author_abs = _extract_author_abstract(soup)
        if author_abs and not _is_subscription_wall(author_abs):
            return author_abs
    if _is_doi_article_url(url):
        editor_sum = _extract_editor_summary(soup)
        if editor_sum:
            return editor_sum
    for key in (
        "citation_abstract",
        "eprints.abstract",
        "dc.Description",
        "prism.teaser",
    ):
        t = _meta_content(soup, name=key)
        if t:
            t = _strip_html_tags(t)
            if t and t != title:
                return t if _full_abstract_enabled() else t[:1200]
    for sel in (
        "meta[property='og:description']",
        "meta[name='description']",
        "meta[name='twitter:description']",
    ):
        meta_desc = soup.select_one(sel)
        if meta_desc and (meta_desc.get("content") or "").strip():
            t = meta_desc.get("content").strip()
            if t and t != title:
                return t if _full_abstract_enabled() else t[:1200]
    for sel in (
        ".abstract p",
        "#abstract p",
        "[class*='abstract-section'] p",
        ".article-abstract p",
    ):
        nodes = soup.select(sel)
        if not _full_abstract_enabled():
            nodes = nodes[:1]
        parts = []
        for node in nodes:
            t = node.get_text(" ", strip=True)
            if t and len(t) >= 20 and t != title:
                parts.append(t)
        if parts:
            joined = "\n".join(parts)
            return joined if _full_abstract_enabled() else joined[:1200]
    dek = _pick_text(
        soup,
        [
            ".news-article__hero__subtitle",
            ".article__dek",
            "[class*='subtitle']",
            "[class*='standfirst']",
        ],
    )
    if dek and dek != title:
        return dek if _full_abstract_enabled() else dek[:1200]
    ld = _parse_json_ld_article(soup)
    if ld.get("摘要"):
        t = str(ld["摘要"]).strip()
        return t if _full_abstract_enabled() else t[:1200]
    img_sum = _extract_image_text_summary(soup)
    if img_sum:
        return img_sum
    lead = _extract_body_lead_summary(soup, title=title)
    return lead if _full_abstract_enabled() else lead[:1200]


def _supplement_fields_from_crossref(url, authors, summary, title=""):
    """DOI 页 HTML 缺字段时用 Crossref 补；摘要仅在没有 Editor's summary 时用科学摘要。"""
    if not _is_doi_article_url(url):
        return authors, summary
    doi = _doi_from_science_url(url)
    if not doi:
        return authors, summary
    msg = _fetch_crossref_message(doi)
    if msg:
        if not authors:
            authors = _authors_from_crossref(msg)
        # Crossref abstract 为论文摘要，不能覆盖页面已解析的 Editor's summary
        if not summary:
            summary = _abstract_from_crossref(msg)
    return authors, summary


def _drop_existing_rows_for_refetch(existing_df, new_rows):
    """重采时从旧 Excel 去掉同 URL，避免 merge 时 keep=first 留下错误标题。"""
    if existing_df is None or getattr(existing_df, "empty", True) or not new_rows:
        return existing_df
    if "详情页URL" not in existing_df.columns:
        return existing_df
    urls = {
        _normalize_url((r.get("详情页URL") or "").strip())
        for r in new_rows
        if (r.get("详情页URL") or "").strip()
    }
    if not urls:
        return existing_df
    mask = existing_df["详情页URL"].fillna("").astype(str).apply(
        lambda u: _normalize_url(u) not in urls
    )
    dropped = int((~mask).sum())
    if dropped:
        _log("重采：从已有 Excel 移除 %s 条同 URL，以便用新标题覆盖" % dropped)
    return existing_df.loc[mask].copy()


def _drop_placeholder_rows_for_replace(existing_df, new_rows):
    """已有 Excel 中的占位降级行，若本次同 URL 采到新行则移除旧行（merge keep=first 会保留旧行）。
    正常行不动；占位行未被重采的保持原样。"""
    if existing_df is None or getattr(existing_df, "empty", True) or not new_rows:
        return existing_df
    if "详情页URL" not in existing_df.columns:
        return existing_df
    urls = {
        _normalize_url((r.get("详情页URL") or "").strip())
        for r in new_rows
        if (r.get("详情页URL") or "").strip()
    }
    if not urls:
        return existing_df
    mask = existing_df.apply(
        lambda r: not (
            _row_is_placeholder(r)
            and _normalize_url(_cell_to_str(r.get("详情页URL"))) in urls
        ),
        axis=1,
    )
    dropped = int((~mask).sum())
    if dropped:
        _log("占位补全：从已有 Excel 移除 %s 条同 URL 降级行，用新采内容覆盖" % dropped)
    return existing_df.loc[mask].copy()


def _load_skip_urls(existing_df):
    """全量补录：仅跳过 MySQL/Excel 中已有 URL（占位降级行除外，留待重采补全）。"""
    source = (os.environ.get("SCIENCEORG_SKIP_SOURCE") or "both").strip().lower()
    urls = set()
    n_excel = n_mysql = n_placeholder = 0
    if source in ("excel", "both", ""):
        if existing_df is not None and not existing_df.empty and "详情页URL" in existing_df.columns:
            for _, r in existing_df.iterrows():
                u = _cell_to_str(r.get("详情页URL"))
                if not u:
                    continue
                if _row_is_placeholder(r):
                    n_placeholder += 1
                    continue
                urls.add(_normalize_url(u))
            n_excel = len(urls)
    if source in ("mysql", "both", ""):
        try:
            from common import mysql as inno_db

            before = len(urls)
            for u in inno_db.fetch_detail_urls(WEBSITE_KEY, exclude_placeholder=True):
                if u:
                    urls.add(_normalize_url(u))
            n_mysql = len(urls) - before
        except Exception as e:
            _log("读取 MySQL 已有 URL 失败: %s" % e)
    _log(
        "跳过 URL：Excel %s、MySQL 新增 %s、合并 %s（占位行 %s 条待重采）"
        % (n_excel, n_mysql, len(urls), n_placeholder)
    )
    return urls


def _refetch_existing():
    return (os.environ.get("SCIENCEORG_REFETCH_EXISTING") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _build_list_url(list_base, page, chunk_start=None, chunk_end=None, use_earliest=True):
    base = (list_base or "").split("?")[0].rstrip("/")
    qs = "pageSize=%s&startPage=%s" % (PAGE_SIZE, page)
    if use_earliest and chunk_start is not None and chunk_end is not None:
        qs = "Earliest=%s&%s" % (_earliest_query(chunk_start, chunk_end), qs)
    return "%s?%s" % (base, qs)


def _use_earliest_chunks():
    flag = (os.environ.get("SCIENCEORG_USE_EARLIEST") or "1").strip().lower()
    return flag not in ("0", "false", "no", "off")


def _max_pages_per_chunk():
    raw = (os.environ.get("SCIENCEORG_MAX_PAGES_PER_CHUNK") or os.environ.get("INNOVATION_MAX_PAGES") or "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return 150


def _stop_when_page_all_exist():
    """默认关闭：本页全重复时继续翻页，否则无法补历史。"""
    return (os.environ.get("SCIENCEORG_STOP_ON_PAGE_ALL_EXIST") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _empty_new_page_stop_streak():
    """连续多少页没有新增就停翻页。默认 2；设 0 关闭。"""
    raw = (os.environ.get("SCIENCEORG_EMPTY_NEW_PAGE_STREAK") or "2").strip()
    try:
        n = int(raw)
    except ValueError:
        return 2
    return max(0, n)


def _extract_list_meta(card):
    """从列表卡片尽量提取时间/作者/摘要（详情 403 时兜底）。"""
    pub_raw = ""
    time_el = card.select_one("time[datetime]")
    if time_el and (time_el.get("datetime") or "").strip():
        pub_raw = time_el.get("datetime").strip()
    if not pub_raw:
        pub_raw = _pick_text(
            card,
            [
                "[class*='hero__date']",
                "[class*='article__date']",
                "[class*='publish-date']",
                "[class*='date']",
            ],
        )
    authors = _extract_news_dom_authors(card)
    if not authors:
        for node in card.select("a[rel='author']"):
            if _author_link_ok(node):
                authors = _join_author_names([node.get_text(" ", strip=True)])
                break
    if not authors:
        byline = _pick_text(
            card,
            ["[class*='byline']", ".news-article__hero__authors", "[class*='hero__authors']"],
        )
        if byline:
            if byline.lower().startswith("by "):
                byline = byline[3:].strip()
            authors = _join_author_names([byline])
    summary = ""
    desc = card.select_one("meta[name='description']")
    if desc and desc.get("content"):
        summary = desc.get("content").strip()
    if not summary:
        summary = _pick_text(
            card,
            ["[class*='dek']", "[class*='summary']", "[class*='excerpt']", "p"],
        )
        if summary and len(summary) > 500:
            summary = summary[:500]
    return pub_raw, authors, summary


def _row_from_list_item(it, section="Science.org"):
    """列表项入库（详情未抓到时的降级行）；含列表页能解析到的时间/作者/摘要。"""
    url = _normalize_url((it.get("url") or "").strip())
    title = (it.get("title") or "").strip()
    if not url:
        return None
    pub_raw = (it.get("published") or it.get("pub_raw") or "").strip()
    authors = (it.get("author") or it.get("authors") or "").strip()
    summary = (it.get("summary") or "").strip()
    pub_disp, pub_iso = com.normalize_publication_fields(pub_raw, pub_raw)
    content = summary or title or ""
    return com.build_excel_row({
        "标题": title or url,
        "发布时间": pub_disp,
        "发布时间ISO": pub_iso,
        "作者": authors,
        "摘要": summary,
        "详情页URL": url,
        "板块来源": section,
        "标签": "",
        "文章类型": _article_type_for_section(section),
        "原文内容": content,
    })


_ARTICLE_FIELD_KEYS = (
    "标题", "发布时间", "发布时间ISO", "作者", "摘要",
    "详情页URL", "板块来源", "标签", "文章类型", "原文内容",
)


def _field_nonempty(val):
    return (val or "").strip() if isinstance(val, str) else val


def _prefer_precise_pub(primary, fallback):
    """详情页发布时间常只有日期（归一化为 00:00:00）；同一日期时保留带精确时分的一方（RSS/列表）。"""
    p, f = (primary or "").strip(), (fallback or "").strip()
    if not p or not f:
        return p or f

    def _date_granular(s):
        t = s.strip()
        return (
            bool(re.match(r"^\d{4}-\d{2}-\d{2}$", t))
            or t.endswith(" 00:00:00")
            or t.endswith("T00:00:00")
        )

    if _date_granular(p) and not _date_granular(f):
        pd_, fd_ = com.parse_date(p), com.parse_date(f)
        if pd_ and fd_ and pd_ == fd_:
            return f
    return p


_CHROME_PREFIXES = (
    "table of contents",
    "related article",
    "related research",
    "download pdf",
)
_ISSUE_CITE_RE = re.compile(r"volume\s+\d+,\s*issue\s+\d+", re.I)


def _collapse_ws(text):
    return re.sub(r"\s+", " ", (text or "")).strip()


def _content_is_page_chrome(text):
    low = _collapse_ws(text).lower()
    return any(low.startswith(prefix) for prefix in _CHROME_PREFIXES)


def _content_is_issue_citation(text):
    """子刊 RSS 说明经常只是「刊名, Volume n, Issue n」。"""
    t = _collapse_ws(text)
    if not t or len(t) > 240:
        return False
    return t.lower().startswith("science") and bool(_ISSUE_CITE_RE.search(t))


def _content_is_usable(content, title=""):
    text = (content or "").strip()
    if not text:
        return False
    if title and text == title.strip():
        return False
    if _content_is_page_chrome(text) or _content_is_issue_citation(text):
        return False
    return len(text) >= 200


_PAYWALL_FALLBACK_TAG = "订阅墙:摘要代正文"
_PAYWALL_FALLBACK_MIN_LEN = 100


def _tag_paywall_fallback(row):
    """给订阅墙降级行打标记：可追踪；且摘要==正文的新闻行仍会被视为占位，后续运行可重采补全文。"""
    if row is None:
        return
    tags = (row.get("标签") or "").strip()
    if _PAYWALL_FALLBACK_TAG in tags:
        return
    row["标签"] = (tags + "；" + _PAYWALL_FALLBACK_TAG) if tags else _PAYWALL_FALLBACK_TAG


def _is_paywall_fallback_row(row):
    return _PAYWALL_FALLBACK_TAG in ((row or {}).get("标签") or "")


def _row_content_ok_for_store(row):
    """入库正文闸门：订阅墙降级行放宽到 100 字符（摘要代正文），其余仍按 _content_is_usable。"""
    content = (row or {}).get("原文内容")
    title = (row or {}).get("标题") or ""
    if _is_paywall_fallback_row(row):
        text = (content or "").strip()
        if not text or (title and text == title.strip()):
            return False
        return len(text) >= _PAYWALL_FALLBACK_MIN_LEN
    return _content_is_usable(content, title)


_MAGAZINE_BANNER_RE = re.compile(
    r"^(?:a version of this story appeared in science,\s*vol\.?\s*\d+,\s*issue\s*\d+\.?\s*)+"
    r"(?:download pdf\s*)*",
    re.I,
)


def _strip_magazine_banner(text):
    """去掉杂志版正文开头的刊头和 Download PDF，留下后面的文章。"""
    lines = (text or "").splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines:
        one = _collapse_ws(lines[0])
        low = one.lower()
        if low.startswith("a version of this story appeared in science"):
            rest = _MAGAZINE_BANNER_RE.sub("", one, count=1).strip()
            lines.pop(0)
            if rest:
                lines.insert(0, rest)
            continue
        if low in ("download pdf", "download pdf."):
            lines.pop(0)
            continue
        break
    return "\n".join(lines).strip()


def _extract_article_content(soup):
    """只取文章主体。不退到整页 article/main，避免目录和相关文章进正文。"""
    content_div = (
        soup.select_one("article.news-article-content")
        or soup.select_one("div.bodySection")
        or soup.select_one(".article__body")
        or soup.select_one("section#bodymatter")
    )
    if not content_div:
        return ""
    for tag in content_div.select(
        "script, style, figure, noscript, form, .ad, .newsletter, aside, nav, "
        "[class*='audio-player'], [class*='related'], [class*='toc'], "
        "[class*='table-of-contents']"
    ):
        tag.decompose()
    text = _strip_magazine_banner(content_div.get_text("\n", strip=True))
    if _content_is_page_chrome(text) or _content_is_issue_citation(text):
        return ""
    return text


def _merge_article_fields(primary, fallback):
    """
    合并两路文章字段：primary（多为详情页）优先，空字段用 fallback（RSS/列表）补。
    避免详情 403 时用空 author/summary 覆盖 RSS 已有数据。
    """
    primary = primary or {}
    fallback = fallback or {}
    out = {}
    for k in _ARTICLE_FIELD_KEYS:
        p = _field_nonempty(primary.get(k))
        f = _field_nonempty(fallback.get(k))
        if k == "原文内容":
            title = primary.get("标题") or fallback.get("标题") or ""
            p_ok = p if _content_is_usable(p, title) else ""
            f_ok = f if _content_is_usable(f, title) else ""
            if p_ok and f_ok:
                out[k] = p_ok if len(str(p_ok)) >= len(str(f_ok)) else f_ok
            else:
                out[k] = p_ok or f_ok or ""
        elif k in ("发布时间", "发布时间ISO"):
            out[k] = _prefer_precise_pub(p, f)
        else:
            out[k] = p or f or ""
    if not (out.get("详情页URL") or "").strip():
        out["详情页URL"] = _field_nonempty(
            primary.get("详情页URL") or fallback.get("详情页URL")
        ) or ""
    return out


def _merge_detail_with_list(detail_dict, it):
    """详情缺字段时用列表页信息补全。"""
    if not detail_dict or not it:
        return detail_dict
    list_fallback = {
        "标题": (it.get("title") or "").strip(),
        "发布时间": "",
        "发布时间ISO": "",
        "作者": (it.get("author") or it.get("authors") or "").strip(),
        "摘要": (it.get("summary") or "").strip(),
        "详情页URL": (it.get("url") or "").strip(),
        "板块来源": detail_dict.get("板块来源") or "",
        "标签": "",
        "文章类型": _article_type_for_section(detail_dict.get("板块来源")),
        "原文内容": (it.get("summary") or it.get("title") or "").strip(),
    }
    pub_raw = (it.get("published") or it.get("pub_raw") or "").strip()
    if pub_raw:
        pub_disp, pub_iso = com.normalize_publication_fields(pub_raw, pub_raw)
        list_fallback["发布时间"] = pub_disp
        list_fallback["发布时间ISO"] = pub_iso
    return _merge_article_fields(detail_dict, list_fallback)


def _parse_json_ld_article(soup):
    """从 JSON-LD NewsArticle 提取作者/时间/摘要。"""
    out = {"作者": "", "发布时间": "", "摘要": ""}
    for script in soup.select("script[type='application/ld+json']"):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            types = node.get("@type") or ""
            if isinstance(types, list):
                type_ok = any("Article" in str(t) for t in types)
            else:
                type_ok = "Article" in str(types)
            if not type_ok:
                continue
            if not out["摘要"] and node.get("description"):
                out["摘要"] = str(node.get("description")).strip()
            if not out["发布时间"]:
                out["发布时间"] = (
                    node.get("datePublished")
                    or node.get("dateCreated")
                    or node.get("dateModified")
                    or ""
                )
                out["发布时间"] = str(out["发布时间"]).strip()
            auth = node.get("author")
            if auth and not out["作者"]:
                names = []
                if isinstance(auth, list):
                    for a in auth:
                        if isinstance(a, dict) and a.get("name"):
                            names.append(a["name"])
                        elif isinstance(a, str):
                            names.append(a)
                elif isinstance(auth, dict) and auth.get("name"):
                    names.append(auth["name"])
                elif isinstance(auth, str):
                    names.append(auth)
                out["作者"] = _join_author_names(names)
            if out["作者"] and out["摘要"] and out["发布时间"]:
                break
        if out["作者"] or out["摘要"]:
            break
    return out


def _author_from_rss_entry(entry):
    a = _join_author_names([(entry.get("author") or "").strip()])
    if a:
        return a
    authors = entry.get("authors") or []
    names = []
    for item in authors:
        if isinstance(item, dict) and (item.get("name") or "").strip():
            names.append(item["name"].strip())
        elif isinstance(item, str) and item.strip():
            names.append(item.strip())
    if names:
        return "; ".join(names)
    detail = entry.get("author_detail") or {}
    if isinstance(detail, dict) and (detail.get("name") or "").strip():
        return detail["name"].strip()
    for key in ("dc_creator", "creator"):
        v = entry.get(key)
        if v and str(v).strip():
            return str(v).strip()
    return ""


def _pub_raw_from_rss_entry(entry):
    for key in ("published", "updated", "created", "pubDate"):
        v = entry.get(key)
        if v and str(v).strip():
            return str(v).strip()
    for key in ("published_parsed", "updated_parsed"):
        tp = entry.get(key)
        if tp:
            try:
                import time
                return time.strftime("%Y-%m-%dT%H:%M:%S", tp[:6])
            except Exception:
                pass
    return ""


def _article_type_for_section(section):
    """新闻固定 News。期刊类型由 RSS dc_type 填写，这里留空以免盖掉。"""
    if _is_journal_section(section):
        return ""
    return "News"


def _article_dict_from_rss_entry(entry, section="Science.org"):
    url = _normalize_url((entry.get("link") or "").strip())
    # RSS 标题常带 <em>/<cite> 排版标签，入库前去标签
    title = _strip_html_tags(entry.get("title") or "")
    pub_raw = _pub_raw_from_rss_entry(entry)
    pub_disp, pub_iso = com.normalize_publication_fields(pub_raw, pub_raw)
    summary = _summary_from_rss_entry(entry)
    return {
        "标题": title,
        "发布时间": pub_disp,
        "发布时间ISO": pub_iso,
        "作者": _author_from_rss_entry(entry),
        "摘要": summary,
        "详情页URL": url,
        "板块来源": section,
        "标签": "",
        "文章类型": _rss_type_from_entry(entry) if _is_journal_section(section) else "News",
        "原文内容": summary or title,
    }


def _parse_list(soup):
    """解析 all-news 等列表页：链接 + 列表可见的时间/作者/摘要。"""
    items = []
    seen_urls = set()

    def _append_item(url, title, card=None):
        title = _list_title_for_url(url, title, card)
        if not url or url in seen_urls or _is_doi_article_url(url):
            return
        if not title or len(title) < 6:
            return
        seen_urls.add(url)
        pub_raw, authors, summary = ("", "", "")
        if card is not None:
            pub_raw, authors, summary = _extract_list_meta(card)
        items.append({
            "url": url,
            "title": title,
            "pub_raw": pub_raw,
            "published": pub_raw,
            "author": authors,
            "authors": authors,
            "summary": summary,
        })

    for card in soup.select(
        "article, [class*='news-article'], [class*='card-list'] > *, li"
    ):
        a = card.select_one(
            "a[href^='/content/article/'], a[href*='/content/article/']"
        )
        if not a:
            continue
        href = (a.get("href") or "").strip()
        url = _normalize_url(urljoin(BASE_URL, href))
        title = ""
        h = card.select_one(
            "h1, h2, h3, [class*='title'], [class*='headline']"
        )
        if h:
            title = h.get_text(" ", strip=True)
        if not title:
            title = a.get_text(" ", strip=True)
        _append_item(url, title, card)

    if not items:
        for a in soup.select("a[href]"):
            href = (a.get("href") or "").strip()
            if not href.startswith("/"):
                continue
            if not href.startswith("/content/article/"):
                continue
            url = _normalize_url(urljoin(BASE_URL, href))
            title = a.get_text(" ", strip=True)
            parent = a.find_parent(["article", "div", "li"])
            if not title and parent:
                h = parent.select_one("h3, h2")
                if h:
                    title = h.get_text(" ", strip=True)
            _append_item(url, title, parent)

    return items


def _parse_detail(do_get, url, referer=None, section="Science.org"):
    """抓取详情页，返回创新资讯字段格式的 dict。"""
    html, code = _get_html(do_get, url, referer=referer or HOME_URL, label="详情")
    if _is_access_blocked_page(html, code):
        if _html_has_paywall_limit(html):
            raise PaywallLimitError("详情页为阅读限额/订阅墙（无正文，需登录或订阅）")
        raise RuntimeError("详情页访问受限（Cloudflare / IP 封禁）")
    soup = BeautifulSoup(html, "html.parser")

    ld = _parse_json_ld_article(soup)

    title = _extract_detail_title(soup, url)

    # 发布时间
    publish_time = ""
    t = soup.select_one("meta[property='article:published_time']")
    if t and t.get("content"):
        publish_time = t.get("content").strip()
    if not publish_time:
        publish_time = _pick_text(
            soup,
            [
                "time[datetime]",
                ".news-article__hero__date",
                ".article-header__publish-date",
                "time",
            ],
        )
    if not publish_time and ld.get("发布时间"):
        publish_time = ld["发布时间"]

    authors = _extract_detail_authors(soup, url, title=title)
    if not authors and ld.get("作者"):
        authors = _join_author_names(
            [x.strip() for x in str(ld.get("作者") or "").split(";") if x.strip()]
        )

    use_author_abstract = _is_journal_section(section) or _full_abstract_enabled()
    summary = _extract_detail_summary(
        soup, url=url, title=title, prefer_author_abstract=use_author_abstract,
    )
    if _is_subscription_wall(summary):
        summary = ""

    authors, summary = _supplement_fields_from_crossref(url, authors, summary, title=title)
    if not authors:
        authors = _editorial_author_fallback(soup, title)

    content = _extract_article_content(soup)
    if _is_subscription_wall(content):
        content = summary if use_author_abstract and _content_is_usable(summary, title) else ""

    # 发布时间规范化（使用 common_innovation_v2 的工具函数）
    pub_disp, pub_iso = com.normalize_publication_fields(publish_time, publish_time)

    result = {
        "标题": title,
        "发布时间": pub_disp,
        "发布时间ISO": pub_iso,
        "作者": authors,
        "摘要": summary,
        "详情页URL": _normalize_url(url),
        "板块来源": section,
        "标签": "",
        "文章类型": _article_type_for_section(section),
        "原文内容": content,
    }
    if _is_blocked_article(result, html=html):
        if _html_has_paywall_limit(html):
            raise PaywallLimitError("详情页为阅读限额/订阅墙（无正文，需登录或订阅）")
        raise RuntimeError("详情页为封禁/占位页（无效标题或正文）")
    content = (result.get("原文内容") or "").strip()
    summary_txt = (result.get("摘要") or "").strip()
    if not _content_is_usable(content, title):
        raise RuntimeError("详情页未解析到有效正文")
    if not summary_txt and content:
        result["摘要"] = content if _full_abstract_enabled() else content[:800]
    return result


def _summary_from_rss_entry(entry):
    raw = entry.get("summary") or entry.get("description") or ""
    if not raw:
        return ""
    if "<" in raw and ">" in raw:
        return BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
    return str(raw).strip()


def _crawl_rss(
    do_get,
    existing_urls,
    new_rows,
    mysql_sink,
    start_date_str,
    end_date_str,
    existing_dedupe_keys=None,
    feeds=None,
):
    """RSS 直连采集。feeds 为空时走全部 RSS_FEEDS。"""
    try:
        import feedparser
    except ImportError:
        _log("RSS 跳过：pip install feedparser")
        return 0

    skip_detail = _skip_detail_enabled()
    total_new = 0

    for feed_cfg in (RSS_FEEDS if feeds is None else feeds):
        feed_url = feed_cfg["url"]
        section = feed_cfg.get("label") or "Science.org RSS"
        try:
            xml = _fetch_rss_direct(feed_url)
            feed = feedparser.parse(xml)
        except Exception as e:
            _log("RSS 拉取失败 %s: %s" % (feed_url, e))
            continue

        if not feed.entries:
            _log("RSS 无条目: %s" % feed_url)
            continue

        _log("RSS [%s] 条目数: %s" % (section, len(feed.entries)))
        for entry in feed.entries:
            link = _normalize_url((entry.get("link") or "").strip())
            if not link or link in existing_urls:
                continue
            if "science.org" not in link:
                continue
            if _is_journal_section(section) and "/content/article/" in link:
                _log("    期刊目录中的新闻稿，跳过: %s" % link[:70])
                continue

            rss_article = _article_dict_from_rss_entry(entry, section=section)
            row = com.build_excel_row(rss_article)
            pub_date = row.get("发布日期", "") or row.get("发布时间", "")
            if pub_date and not com.is_date_in_range(pub_date, start_date_str, end_date_str):
                continue

            if not skip_detail:
                try:
                    d = _parse_detail(do_get, link, section=section)
                    merged = _merge_article_fields(d, rss_article)
                    if _is_journal_section(section):
                        merged["文章类型"] = rss_article.get("文章类型") or _rss_type_from_entry(entry)
                    row = com.build_excel_row(merged)
                except PaywallLimitError:
                    _tag_paywall_fallback(row)
                    _log("    RSS 详情订阅墙，保留 RSS 摘要降级行: %s" % link[:70])
                    time.sleep(random.uniform(0.3, 0.8))
                except Exception as e:
                    _log("    RSS 详情失败，跳过本行: %s" % str(e).replace("\n", " ")[:80])
                    time.sleep(random.uniform(0.3, 0.8))
                    continue

            pub_date = row.get("发布日期", "") or row.get("发布时间", "")
            if pub_date and not com.is_date_in_range(pub_date, start_date_str, end_date_str):
                pub_d = com.parse_date(pub_date)
                _log(
                    "    详情日期不在范围内，跳过（读作 %s）: %s"
                    % (pub_d.isoformat() if pub_d else pub_date, link[:70])
                )
                continue
            if not _row_content_ok_for_store(row):
                _log("    正文无效，跳过: %s" % (row.get("标题") or link)[:70])
                continue

            if _try_store_article_row(
                row, link, existing_urls, new_rows, mysql_sink,
                existing_dedupe_keys=existing_dedupe_keys, source="RSS",
            ):
                total_new += 1
                _log("  + [RSS] %s" % (row.get("标题", "")[:60],))
            time.sleep(random.uniform(0.05, 0.2))

    return total_new


def _skip_detail_enabled():
    # 默认抓详情，否则发布时间/作者/摘要/正文多为空
    return (os.environ.get("SCIENCEORG_SKIP_DETAIL") or "0").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _process_list_page(
    do_get,
    links,
    existing_urls,
    new_rows,
    mysql_sink,
    start_date_str,
    end_date_str,
    section="Science.org",
    referer=None,
    refetch_existing=False,
    existing_dedupe_keys=None,
):
    """处理一页列表：仅跳过已有 URL，单条过旧 continue，不因本页全重复而停。"""
    skip_detail = _skip_detail_enabled()
    page_new = 0
    n_older = 0
    n_dated = 0
    start_d = _parse_date_yyyy_mm_dd(start_date_str)
    todo = []
    for it in links:
        u = _normalize_url((it.get("url") or "").strip())
        if not u:
            continue
        if not refetch_existing and u in existing_urls:
            continue
        todo.append((u, it))
    total = len(todo)
    n_skip = len(links) - total
    if n_skip:
        _log("  本页跳过已有 %s 条，待处理 %s 条" % (n_skip, total))
    if total:
        _log("  处理本页 %s 条新链接（跳过详情=%s）" % (total, "是" if skip_detail else "否"))

    for idx, (u, it) in enumerate(todo, 1):
        row = None
        # 列表行本身带日期时，先用它做粗筛，避免为了确认“旧文章”去下载整页详情。
        list_pub = (it or {}).get("published") or ""
        if list_pub and not com.is_date_in_range(list_pub, start_date_str, end_date_str):
            pub_d = _parse_date_yyyy_mm_dd(list_pub)
            if pub_d:
                n_dated += 1
                if start_d and pub_d < start_d:
                    n_older += 1
                    _log(
                        "      × 早于 %s 跳过（列表日期 %s）: %s"
                        % (start_date_str, pub_d.isoformat(), u[:70])
                    )
            continue
        if not skip_detail:
            _log("    [%s/%s] 详情 %s" % (idx, total, u[:70]))
            try:
                d = _merge_detail_with_list(
                    _parse_detail(do_get, u, referer=referer, section=section),
                    it,
                )
                row = com.build_excel_row(d)
                _log(
                    "      日期=%s（详情=%s，列表=%s）"
                    % (
                        row.get("发布日期") or "-",
                        str((d or {}).get("发布时间") or "")[:32] or "-",
                        str((it or {}).get("published") or "")[:32] or "-",
                    )
                )
            except PaywallLimitError:
                row = _row_from_list_item(it, section=section)
                if row is not None:
                    _tag_paywall_fallback(row)
                    _log("    详情订阅墙，落列表摘要降级行: %s" % u[:70])
            except Exception as e:
                _log("    详情失败，跳过本行（不再落列表占位）: %s" % str(e)[:50])
                row = None
        else:
            row = _row_from_list_item(it, section=section)

        if not row or not row.get("详情页URL"):
            continue

        pub_date = row.get("发布日期", "") or row.get("发布时间", "")
        if pub_date:
            n_dated += 1
        if pub_date and not com.is_date_in_range(pub_date, start_date_str, end_date_str):
            pub_d = _parse_date_yyyy_mm_dd(pub_date)
            if pub_d and start_d and pub_d < start_d:
                n_older += 1
                _log(
                    "      × 早于 %s 跳过（读作 %s）: %s"
                    % (start_date_str, pub_d.isoformat(), u[:70])
                )
            continue
        if not _row_content_ok_for_store(row):
            _log("      × 正文无效，跳过: %s" % (row.get("标题") or u)[:70])
            continue

        if _try_store_article_row(
            row, u, existing_urls, new_rows, mysql_sink,
            existing_dedupe_keys=existing_dedupe_keys, source="列表",
        ):
            page_new += 1
            _log("  + %s" % (row.get("标题", "")[:60],))
        if not skip_detail:
            _sleep()
        else:
            time.sleep(random.uniform(0.05, 0.15))

    return page_new, n_older, n_dated


_LIST_RETRY_WAITS = (5, 8, 10)
_LOGIN_REFRESH_ATTEMPTED = False


def _list_failure_kind(exc):
    """403 才考虑重新登录；520 只重试。其他错误不重试。"""
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None) if resp is not None else None
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = None
    if code == 520:
        return "520"
    if code == 403:
        return "403"
    msg = str(exc).lower()
    if "520" in msg:
        return "520"
    if "403" in msg or "forbidden" in msg:
        return "403"
    return ""


def _invalidate_cookie_cache():
    global _COOKIE_STRING_CACHE, _COOKIE_STRING_LOADED
    _COOKIE_STRING_CACHE = None
    _COOKIE_STRING_LOADED = False


def _reload_session_cookies_from_file():
    """登录脚本写完文件后，丢掉进程内旧 Cookie，让下一次请求读到新文件。"""
    _invalidate_cookie_cache()
    if (os.environ.get("SCIENCEORG_COOKIE") or os.environ.get("SCIENCEORG_BROWSER_COOKIE") or "").strip():
        _log("环境变量里有 Cookie，本次仍优先用环境变量，而不是刚写入的文件")
    cookie_str = _load_cookie_string()
    sess = _HTTP_SESSION
    if sess is not None:
        jar = getattr(sess, "cookies", None)
        if jar is not None and hasattr(jar, "clear"):
            try:
                jar.clear()
            except Exception:
                pass
        if cookie_str:
            n = _set_cookies_on_session(sess, cookie_str)
            _log("会话已换上新 Cookie（%s 项）" % n)
    return bool(cookie_str)


def _force_refresh_login_cookie_once():
    """首页也是 403 时，当次任务最多强制登录一次。失败不覆盖 Cookie 文件。"""
    global _LOGIN_REFRESH_ATTEMPTED
    if _LOGIN_REFRESH_ATTEMPTED:
        _log("本轮已经尝试过重新登录，不再打开浏览器")
        return False
    _LOGIN_REFRESH_ATTEMPTED = True
    _log("首页也是 403，强制重新登录并更换 Cookie")
    old_force = os.environ.get("SCIENCEORG_COOKIE_DAILY_FORCE")
    os.environ["SCIENCEORG_COOKIE_DAILY_FORCE"] = "1"
    try:
        import refresh_scienceorg_cookie_daily as daily_cookie

        rc = daily_cookie.main()
    except Exception as e:
        _log("重新登录失败: %s" % str(e)[:160])
        return False
    finally:
        if old_force is None:
            os.environ.pop("SCIENCEORG_COOKIE_DAILY_FORCE", None)
        else:
            os.environ["SCIENCEORG_COOKIE_DAILY_FORCE"] = old_force
    if rc != 0:
        _log("重新登录未成功，保留现有 Cookie 文件")
        return False
    _reload_session_cookies_from_file()
    _log("已装入新 Cookie，重试失败的列表页")
    return True


def _homepage_forbidden(do_get):
    try:
        html, code = _get_html(do_get, HOME_URL, referer=HOME_URL, label="首页探测")
    except Exception as e:
        return _list_failure_kind(e) == "403"
    try:
        code_i = int(code or 0)
    except (TypeError, ValueError):
        code_i = 0
    if code_i == 403:
        return True
    return _is_cloudflare_challenge(html, code_i)


def _fetch_list_page(do_get, url, referer, label):
    """列表页先请求 1 次。403/520 再试 3 次。仍 403 且首页也 403 时最多再登录一次。"""
    last_kind = ""
    last_err = None
    attempts = 1 + len(_LIST_RETRY_WAITS)
    for i in range(attempts):
        if i:
            wait = _LIST_RETRY_WAITS[i - 1]
            _log("列表 HTTP %s，%ss 后第 %s 次请求" % (last_kind, wait, i + 1))
            time.sleep(wait)
        try:
            return _get_html(do_get, url, referer=referer, label=label)
        except Exception as e:
            last_err = e
            last_kind = _list_failure_kind(e)
            _log("列表页失败: %s | %s" % (url[:90], str(e).replace("\n", " ")[:120]))
            if not last_kind or i >= attempts - 1:
                break
    if last_kind == "403":
        if _homepage_forbidden(do_get):
            if _force_refresh_login_cookie_once():
                try:
                    return _get_html(do_get, url, referer=referer, label="%s 换Cookie" % label)
                except Exception as e:
                    last_err = e
                    _log("换 Cookie 后列表仍失败: %s | %s" % (url[:90], str(e).replace("\n", " ")[:120]))
            else:
                _log("未能更换 Cookie，放弃该列表页")
        else:
            _log("首页不是 403，不重新登录，放弃该列表页")
    if last_err:
        raise last_err
    raise RuntimeError("列表页失败")


def _crawl_list_range(
    do_get,
    existing_urls,
    new_rows,
    mysql_sink,
    start_date_str,
    end_date_str,
    list_base,
    section_label="Science.org",
    use_earliest=True,
    chunk_start=None,
    chunk_end=None,
    debug=False,
    refetch_existing=False,
    existing_dedupe_keys=None,
):
    """翻页采集指定栏目；全量模式下本页全重复仍继续翻页，但无新增/过旧过多会提前停。"""
    list_referer = list_base or HOME_URL
    max_pages = _max_pages_per_chunk()
    empty_streak = 0
    no_new_streak = 0
    no_new_stop = _empty_new_page_stop_streak()
    total_new = 0

    for page in range(max_pages):
        url = _build_list_url(
            list_base, page, chunk_start, chunk_end, use_earliest=use_earliest,
        )
        try:
            html, status = _fetch_list_page(
                do_get, url, referer=list_referer,
                label="列表 p%s" % (page + 1),
            )
            list_referer = url
        except Exception:
            return total_new, True

        if debug:
            _log("列表 OK page=%s status=%s len=%s" % (page, status, len(html or "")))

        if _is_access_blocked_page(html, status):
            _log("列表页疑似 IP 封禁/反爬，停止本栏目翻页: %s" % url[:90])
            return total_new, True

        soup = BeautifulSoup(html, "html.parser")
        links = _parse_list(soup)
        if not links:
            empty_streak += 1
            _log("  本页 0 条链接（连续空页 %s）" % empty_streak)
            if empty_streak >= 2:
                break
            continue
        empty_streak = 0
        _log("  解析到 %s 条链接" % len(links))

        urls_on_page = [_normalize_url((it.get("url") or "").strip()) for it in links]
        urls_on_page = [u for u in urls_on_page if u]
        n_exist = sum(1 for u in urls_on_page if u in existing_urls)
        if urls_on_page and n_exist == len(urls_on_page):
            if _stop_when_page_all_exist():
                _log("本页链接均已存在，停止当前分段翻页")
                break
            _log("本页 %s 条均已存在，继续下一页（全量补录）" % len(urls_on_page))

        page_new, n_older, n_dated = _process_list_page(
            do_get, links, existing_urls, new_rows, mysql_sink,
            start_date_str, end_date_str,
            section=section_label, referer=list_referer,
            refetch_existing=refetch_existing,
            existing_dedupe_keys=existing_dedupe_keys,
        )
        total_new += page_new
        if n_dated and n_older == n_dated and page_new == 0:
            _log("本页文章都早于 %s，停止当前分段翻页" % start_date_str)
            break
        if page_new == 0 and n_dated and n_older * 2 >= n_dated:
            _log(
                "本页过旧 %s/%s 且无新增，停止当前分段翻页"
                % (n_older, n_dated)
            )
            break
        if page_new == 0:
            no_new_streak += 1
            if no_new_stop and no_new_streak >= no_new_stop:
                _log(
                    "连续 %s 页无新增，停止当前分段翻页"
                    % no_new_streak
                )
                break
        else:
            no_new_streak = 0

        time.sleep(random.uniform(0.5, 1.2))

    return total_new, False


def run():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    try:
        from common.env import load_env_file

        load_env_file()
    except Exception:
        pass

    if not _validate_deployment_auth():
        return

    _session, do_get, engine, cloud_sess = _session_and_getter()
    _bind_http_session(_session)
    _log("HTTP 后端: %s" % engine)
    _log("访问方式：纯 HTTP（curl_cffi），Win/Linux 共用 Cookie 文件即可，不必每次 Docker")
    mode = _list_mode()
    ck_path = _cookie_file_path()
    cookie_str = _load_cookie_string()
    require_html = (os.environ.get("SCIENCEORG_REQUIRE_HTML") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )
    if os.environ.get("SCIENCEORG_COOKIE") or os.environ.get("SCIENCEORG_BROWSER_COOKIE"):
        _log("已加载 Cookie（环境变量）")
    elif cookie_str:
        names = _cookie_names_preview(cookie_str)
        _log("已加载 Cookie 文件: %s（%s 项: %s）" % (
            ck_path, len(names), ", ".join(names[:8]) + ("…" if len(names) > 8 else ""),
        ))
        if not _cookie_looks_valid(cookie_str):
            _log("警告：未看到 cf_clearance/__cf_bm，可能仍会被验证码拦截")
        if "auto_signin" not in {n.lower() for n in names}:
            _log("警告：Cookie 中没有 AUTO_SIGNIN，本次按未登录额度，多篇文章会变成订阅墙")
    elif _flaresolverr_url():
        _log("未找到 Cookie 文件，将尝试 FlareSolverr: %s" % _flaresolverr_url()[:50])
    else:
        _log("未找到 Cookie 文件: %s" % ck_path)
        if mode == "html" or require_html:
            _log(_deploy_auth_hint())
            return
        _log("未配置 Cookie：HTML 全量将 403，auto 模式会退回 RSS 增量（约 10 条）")
    if _explicit_direct_proxy():
        _log("代理: 直连（SCIENCEORG_PROXY=direct）")
    elif _get_proxy():
        _log("使用代理: %s" % _get_proxy()[:40])

    _log("预热与预检…")
    _log("列表模式: %s（html=翻页全量 / rss=仅RSS / auto=HTML失败自动RSS）" % mode)
    _warmup_session(do_get, curl_sess=_session, cloud_sess=cloud_sess)
    html_ok = _preflight_http(do_get) if mode != "rss" else False
    rss_ok = _preflight_rss()
    use_rss_primary = mode == "rss" or (mode == "auto" and not html_ok and rss_ok)

    if use_rss_primary and mode == "auto" and not html_ok:
        _log(
            "HTML 列表不可用 → RSS 增量（约 10 条）。"
            "全量请配置 Cookie 或 FlareSolverr 后设 SCIENCEORG_LIST_MODE=html"
        )
    if _server_mode() and not html_ok and not use_rss_primary:
        if rss_ok:
            _log("HTML 不可用但 RSS 可用，切换 RSS 增量模式")
            use_rss_primary = True
        else:
            _log("预检未通过，退出。请配置 Cookie / FlareSolverr / ScrapingBee，或 SCIENCEORG_LIST_MODE=rss")
            return

    debug = (os.environ.get("INNOVATION_DEBUG") or "").strip().lower() in ("1", "true", "yes", "on")

    start_date_str, end_date_str = _cfg_date_range(START_DATE, END_DATE)
    _log("日期范围: %s 至 %s" % (start_date_str, end_date_str))
    if not (os.environ.get("SCIENCEORG_END_DATE") or END_DATE or "").strip():
        _log(
            "  （终止日=本次运行当天；END_DATE 为空且未设 SCIENCEORG_END_DATE，"
            "定时任务每次会自动采到最新，无需改代码）"
        )
    elif os.environ.get("SCIENCEORG_END_DATE"):
        _log("  （终止日来自环境变量 SCIENCEORG_END_DATE，仅本次/当前 shell 有效时可 unset）")
    _log(
        "抓取详情页(时间/作者/摘要/正文): %s（仅要标题+URL 可设 SCIENCEORG_SKIP_DETAIL=1）"
        % ("是" if not _skip_detail_enabled() else "否")
    )

    import pandas as _pd
    existing_df = _pd.DataFrame()
    if os.path.exists(OUTPUT_FILE):
        _log("加载已有 Excel…")
        try:
            existing_df = _pd.read_excel(OUTPUT_FILE, engine="openpyxl")
            existing_df = com.coalesce_legacy_columns(existing_df)
        except Exception as e:
            print("加载已有数据失败: %s" % e)
    refetch = _refetch_existing()
    existing_urls = _load_skip_urls(existing_df)
    existing_dedupe_keys = set() if refetch else _load_dedupe_keys_from_df(existing_df)
    if refetch:
        _log("SCIENCEORG_REFETCH_EXISTING=1：不跳过已有 URL，全部重采")
        existing_urls = set()
    elif existing_dedupe_keys:
        _log("内容去重指纹：已从 Excel 加载 %s 条" % len(existing_dedupe_keys))
    _log("全量补录模式: %s（不因本页 URL 全重复而停翻页）" % ("开" if FULL_BACKFILL_MODE else "关"))
    _log("采集栏目: %s 个" % len(NEWS_SOURCES))

    new_rows = []
    mysql_sink = com.InnovationBatchSink(
        WEBSITE_KEY,
        excel_progress=dict(existing_df=existing_df, output_path=OUTPUT_FILE, rows=new_rows),
    )

    use_rss_only = (os.environ.get("INNOVATION_USE_RSS") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )
    list_blocked = False
    html_total = 0

    if use_rss_only or use_rss_primary:
        label = "RSS 增量" if use_rss_primary and not use_rss_only else "INNOVATION_USE_RSS=1"
        _log("%s：跳过 HTML 四栏目翻页，走 RSS 直连" % label)
        n_rss = _crawl_rss(
            do_get, existing_urls, new_rows, mysql_sink,
            start_date_str, end_date_str, existing_dedupe_keys=existing_dedupe_keys,
        )
        mysql_sink.flush()
        excel_base = (
        _drop_existing_rows_for_refetch(existing_df, new_rows)
        if refetch
        else _drop_placeholder_rows_for_replace(existing_df, new_rows)
    )
        com.save_merged_excel(
            excel_base,
            new_rows,
            OUTPUT_FILE,
            website=WEBSITE_KEY,
            skip_mysql=mysql_sink.skip_mysql_on_excel_save,
        )
        _log("完成：RSS 新增 %s 条，输出 %s" % (n_rss, OUTPUT_FILE))
        return

    chunks = list(_month_chunks(start_date_str, end_date_str)) if _use_earliest_chunks() else []

    for src_i, src in enumerate(NEWS_SOURCES, 1):
        list_base = src["url"]
        section = src.get("label") or "Science.org"
        src_use_earliest = bool(src.get("use_earliest", True)) and bool(chunks)

        _log("\n===== 栏目 [%s/%s] %s =====" % (src_i, len(NEWS_SOURCES), section))
        _log("列表入口: %s" % list_base)

        if src_use_earliest:
            _log("按月分段（Earliest）：%s 个月，每段最多 %s 页" % (len(chunks), _max_pages_per_chunk()))
            for i, (c_start, c_end) in enumerate(chunks, 1):
                label = "%s ~ %s" % (c_start.isoformat(), c_end.isoformat())
                _log("\n--- [%s/%s] %s | %s ---" % (i, len(chunks), section, label))
                n, blocked = _crawl_list_range(
                    do_get, existing_urls, new_rows, mysql_sink,
                    start_date_str, end_date_str,
                    list_base=list_base,
                    section_label=section,
                    use_earliest=True,
                    chunk_start=c_start, chunk_end=c_end,
                    debug=debug,
                    refetch_existing=refetch,
                    existing_dedupe_keys=existing_dedupe_keys,
                )
                html_total += n
                mysql_sink.flush()
                if blocked:
                    list_blocked = True
                    _log("栏目 %s 列表失败，继续其余栏目" % section)
                    break
        else:
            _log("全量翻页（无 Earliest，适合 /news 汇总页）")
            n, blocked = _crawl_list_range(
                do_get, existing_urls, new_rows, mysql_sink,
                start_date_str, end_date_str,
                list_base=list_base,
                section_label=section,
                use_earliest=False,
                debug=debug,
                refetch_existing=refetch,
                existing_dedupe_keys=existing_dedupe_keys,
            )
            html_total += n
            if blocked:
                list_blocked = True
                _log("栏目 %s 列表失败，继续其余栏目" % section)
            mysql_sink.flush()

    print("HTML 列表累计新增: %s" % html_total)

    _log("期刊 RSS：Science / Science Advances / Science Translational Medicine")
    n_journal = _crawl_rss(
        do_get, existing_urls, new_rows, mysql_sink,
        start_date_str, end_date_str, existing_dedupe_keys=existing_dedupe_keys,
        feeds=_ALWAYS_JOURNAL_FEEDS,
    )
    if n_journal:
        print("期刊 RSS 新增: %s 条" % n_journal)

    if list_blocked and html_total == 0:
        print("\n--- HTML 列表不可用，尝试新闻 RSS 备用源 ---")
        print("提示：全量历史需列表翻页；RSS 仅近期。可设 SCIENCEORG_PROXY 或升级 curl-cffi")
        n_rss = _crawl_rss(
            do_get, existing_urls, new_rows, mysql_sink,
            start_date_str, end_date_str, existing_dedupe_keys=existing_dedupe_keys,
            feeds=RSS_FEEDS[:1],
        )
        if n_rss:
            print("新闻 RSS 新增: %s 条" % n_rss)

    mysql_sink.flush()
    excel_base = (
        _drop_existing_rows_for_refetch(existing_df, new_rows)
        if refetch
        else _drop_placeholder_rows_for_replace(existing_df, new_rows)
    )
    com.save_merged_excel(
        excel_base,
        new_rows,
        OUTPUT_FILE,
        website=WEBSITE_KEY,
        skip_mysql=mysql_sink.skip_mysql_on_excel_save,
    )
    print("完成：新增 %s 条，输出 %s" % (len(new_rows), OUTPUT_FILE))


if __name__ == "__main__":
    run()
