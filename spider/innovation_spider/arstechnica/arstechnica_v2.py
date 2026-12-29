"""
Ars Technica 采集脚本 v2（无 Selenium，适合 CentOS 7 等无图形环境）

与 arstechnica.py 的差异：
- 使用 requests 拉取列表页与详情页 HTML，不依赖浏览器
- 每次运行从列表第 1 页起向后翻，直到「日期范围内」的文章在 Excel 里都已存在（增量去重），
  即抓全当前可见的「最新未收录」稿件；不再按固定页数截断、不写分页状态文件。

环境变量 ARSTECH_MAX_LIST_PAGES_SAFETY：单轮最多翻多少列表页，防止异常死循环（默认 8000，一般足够）。
采集起止日期在下方代码里 START_DATE / END_DATE 配置即可；可选通过 ARSTECH_START_DATE、ARSTECH_END_DATE 覆盖（一般不必设）。

网络：若本机执行 `curl -I https://arstechnica.com/` 也出现「Connection reset by peer」，与 ping 通无关（ICMP 与 HTTPS 走不同策略），
说明当前网络无法建立到该站的 TLS，多为防火墙/跨境线路限制，非脚本逻辑错误。请在本机配置可出海的 HTTPS 代理后设置环境变量
`HTTPS_PROXY` / `ALL_PROXY`（requests 会自动使用），或换到可直连该域名的机器上跑。
若浏览器能打开列表页但脚本拿到 401/403/405，多为 WAF 按出口 IP 或 TLS 指纹拦截；本脚本会优先用 curl_cffi 的 Chrome 指纹，
仍失败再回退 requests；第 1 页被拦时再试首页，最后启用 RSS 兜底（ARSTECH_RSS_FALLBACK=0 可关）。
RSS/详情被拦时会再试 Jina Reader 文本镜像补正文（ARSTECH_CONTENT_MIRROR=0 可关，ARSTECH_MIRROR_BASE 可改镜像前缀）。

可选：`ARSTECH_LIST_RETRIES`（列表/详情 GET 重试次数，默认 5）、`ARSTECH_REQUEST_TIMEOUT`（秒，默认 45）。

依赖：python-dateutil（与 engadget / theverge 等脚本相同，pip install python-dateutil）。
MySQL：与 innovation_mysql 同步写入表 innovation_news，website=arstechnica；需 pip install pymysql。
"""

import os
import random
import re
import time
from datetime import datetime
from urllib.parse import urljoin

import sys

_ARS_ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if _ARS_ROOT not in sys.path:
    sys.path.insert(0, _ARS_ROOT)

from common import rows as _com_export
from common import config as cfg

import pandas as pd
from dateutil import parser as date_parser
import requests
from bs4 import BeautifulSoup

# ==================== 配置参数 ====================
BASE_URL = "https://arstechnica.com"
START_URL = "https://arstechnica.com/page/"
RSS_FEED_URL = (os.environ.get("ARSTECH_RSS_URL") or "https://feeds.arstechnica.com/arstechnica/index").strip()
MIRROR_BASE_URL = (os.environ.get("ARSTECH_MIRROR_BASE") or "https://r.jina.ai/").strip()
SITE_BLOCKED_STATUS = {401, 403, 405}

# 单轮列表页安全上限（防止站点异常导致无限翻页）；正常会在「已全部收录」时提前结束
MAX_LIST_PAGES_SAFETY = int(os.environ.get("ARSTECH_MAX_LIST_PAGES_SAFETY", "8000"))

# 默认日期/输出（最终以 common_innovation_config 的“全局默认 + 站点覆盖”为准）
START_DATE = "2025-01-01"
END_DATE = ""
OUTPUT_FILE = cfg.get_output_file("arstechnica", default_name="arstechnica_articles_v2.xlsx")
WEBSITE_KEY = "arstechnica"

INCREMENTAL_MODE = True

# 导出列与 common_innovation_v2 / MySQL 一致；不采集图片
OUTPUT_COLUMNS = list(_com_export.OUTPUT_COLUMNS)

# HTTP（可用环境变量覆盖，见文件头说明）
REQUEST_TIMEOUT = int(os.environ.get("ARSTECH_REQUEST_TIMEOUT", "45"))
LIST_RETRIES = int(os.environ.get("ARSTECH_LIST_RETRIES", "5"))
DETAIL_RETRIES = int(os.environ.get("ARSTECH_DETAIL_RETRIES", "3"))
REQUEST_SLEEP_MIN = 1.0
REQUEST_SLEEP_MAX = 2.5

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _coerce_to_iso_date(date_str):
    """将日期统一为 YYYY-MM-DD，兼容 2025-1-1、2025/01/01 等写法。"""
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


def get_effective_date_range():
    """
    返回 (起始日, 终止日)，均为 YYYY-MM-DD。
    统一读取 common_innovation_config（站点覆盖优先，其次全局 INNOVATION_*）。
    """
    return cfg.get_date_range(WEBSITE_KEY, default_start=START_DATE, default_end=END_DATE)


def _session():
    s = requests.Session()
    s.headers.update(DEFAULT_HEADERS)
    # trust_env=True 为默认：会读取 HTTP_PROXY / HTTPS_PROXY / NO_PROXY
    return s


def _http_status(exc):
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    if code:
        try:
            return int(code)
        except Exception:
            pass
    m = re.search(r"\b(401|403|405|429)\b", str(exc or ""))
    return int(m.group(1)) if m else None


def _proxy_url():
    """Ars 代理：优先读环境变量，默认走 http://10.99.9.137:3128。"""
    for key in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    return "http://10.99.9.137:3128"


def _fetch_with_curl_cffi(url):
    """优先用 Chrome TLS 指纹；未安装/被禁用/非 200 时交给 requests 兜底。

    Ars WAF 对基础 chrome 指纹也返回 405 时，尝试 chrome120（HTTP/2 指纹）+ 完整浏览器头。
    """
    flag = (os.environ.get("ARSTECH_USE_CURL_CFFI") or "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return None
    try:
        from curl_cffi import requests as curl_requests
    except Exception:
        return None
    headers = dict(DEFAULT_HEADERS)
    headers.setdefault("Referer", BASE_URL + "/")
    headers.setdefault("Accept-Language", "en-US,en;q=0.9")
    headers.setdefault("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8")
    headers.setdefault("Sec-Fetch-Dest", "document")
    headers.setdefault("Sec-Fetch-Mode", "navigate")
    headers.setdefault("Sec-Fetch-Site", "none")
    headers.setdefault("Sec-Fetch-User", "?1")
    headers.setdefault("Upgrade-Insecure-Requests", "1")
    proxy = _proxy_url()
    # 先试 chrome120（HTTP/2），失败再退到基础 chrome
    for impersonate in ("chrome120", "chrome"):
        try:
            r = curl_requests.get(
                url,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
                impersonate=impersonate,
                proxy=proxy or None,
            )
            status = int(getattr(r, "status_code", 0) or 0)
            if status == 200:
                return r.text
            if status in SITE_BLOCKED_STATUS and impersonate == "chrome120":
                continue  # 405/403 时退到基础 chrome 再试
            raise requests.exceptions.HTTPError(f"{status} Client Error for url: {url}")
        except requests.exceptions.HTTPError:
            if impersonate == "chrome120":
                continue
            raise
    raise requests.exceptions.HTTPError("405 Client Error for url: %s" % url)


def _list_page_url(page):
    return f"{START_URL}{page}/"


def _fetch_list_html(session, page):
    """返回 (html, 实际URL)。第 1 页被 WAF 拦截时，先试首页作为第 1 页。"""
    url = _list_page_url(page)
    try:
        return fetch_html(session, url, retries=LIST_RETRIES), url
    except Exception as e:
        status = _http_status(e)
        if page == 1 and status in SITE_BLOCKED_STATUS:
            home_url = BASE_URL + "/"
            print(f"  列表页返回 {status}，改试首页作为第 1 页: {home_url}")
            return fetch_html(session, home_url, retries=LIST_RETRIES), home_url
        raise


def _looks_like_connection_reset(exc):
    """连接被对端或中间设备重置（与站点返回 4xx/5xx 不同）。"""
    parts = []
    e = exc
    for _ in range(10):
        if e is None:
            break
        parts.append(str(e).lower())
        e = getattr(e, "__cause__", None) or getattr(e, "__context__", None)
    blob = " ".join(parts)
    return (
        "connection reset" in blob
        or "connection aborted" in blob
        or "broken pipe" in blob
        or "errno 104" in blob
    )


def fetch_html(session, url, retries=3):
    """GET 网页：优先 curl_cffi 浏览器指纹，失败回退 requests；拦截状态单独打日志。"""
    last_err = None
    for attempt in range(retries):
        try:
            time.sleep(random.uniform(REQUEST_SLEEP_MIN, REQUEST_SLEEP_MAX))
            try:
                text = _fetch_with_curl_cffi(url)
                if text:
                    return text
            except Exception as e:
                last_err = e
                status = _http_status(e)
                if status in SITE_BLOCKED_STATUS:
                    print(f"  [站点拦截 {status}] curl_cffi 未通过，回退 requests: {url}")

            proxy = _proxy_url()
            proxies = {"http": proxy, "https": proxy} if proxy else None
            r = session.get(url, timeout=REQUEST_TIMEOUT, proxies=proxies)
            r.raise_for_status()
            r.encoding = r.apparent_encoding or "utf-8"
            return r.text
        except Exception as e:
            last_err = e
            status = _http_status(e)
            if status in SITE_BLOCKED_STATUS:
                print(f"  [站点拦截 {status}] {url}")
                break
            if attempt < retries - 1:
                time.sleep(3 + attempt * 2)
    raise last_err


def load_existing_data():
    if INCREMENTAL_MODE and os.path.exists(OUTPUT_FILE):
        try:
            existing_df = pd.read_excel(OUTPUT_FILE, engine="openpyxl")
            print(f"✓ 加载已有数据: {len(existing_df)} 条")
            return existing_df
        except Exception as e:
            print(f"加载已有数据失败: {e}")
            return pd.DataFrame()
    return pd.DataFrame()


def strip_updated_prefix(s):
    """去掉 'Updated ' 等前缀（不区分大小写）。"""
    return re.sub(r"(?i)^updated\s+", "", (s or "").strip()).strip()


def _dt_to_naive(dt):
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


def parse_pub_datetime(raw):
    """
    解析多种发布时间写法：2025/11/24、2025-11-26 06:44、Updated 2025/10/9、ISO datetime 等。
    失败返回 None。
    """
    s = strip_updated_prefix((raw or "").strip())
    if not s:
        return None
    today = datetime.today()
    # 仅“06:44 / 06:44:30 / 6:44 PM”这类纯时间，才沿用旧逻辑拼当天日期；
    # 不能误判 RFC 2822（如 Sun, 18 Oct 2026 16:25:19 +0000）。
    if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?", s, flags=re.I):
        s = f"{today.strftime('%Y-%m-%d')} {s}"
    try:
        dt = date_parser.parse(s, dayfirst=False, yearfirst=True)
        return _dt_to_naive(dt)
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def format_pub_display(dt):
    """统一存盘格式：YYYY-MM-DD HH:MM:SS（无时区）。"""
    if not dt:
        return ""
    d = _dt_to_naive(dt)
    return d.strftime("%Y-%m-%d %H:%M:%S")


def normalize_publication_fields(dt_attr, text_raw):
    """
    优先用 <time datetime=\"...\">，否则用可见文本。
    返回 (发布时间显示串, 发布时间ISO串)。
    """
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
    """从发布时间字符串取 date，用于区间过滤。"""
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
    """
    从「发布时间」或「发布时间ISO」得到标准日期 YYYY-MM-DD，便于按日筛选、查找。
    """
    disp = "" if pub_display is None or (isinstance(pub_display, float) and pd.isna(pub_display)) else str(pub_display).strip()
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
    """旧表若含 原文链接/正文内容/正文，合并进 详情页URL、原文内容。"""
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

    return out


def build_excel_row(article):
    """导出单行：统一列名，无重复字段。"""
    url = (article.get("详情页URL") or "").strip()
    content = (article.get("原文内容") or "").strip()
    pub_disp = article.get("发布时间", "") or ""
    pub_iso = article.get("发布时间ISO", "") or ""
    return {
        "标题": article.get("标题", "") or "",
        "发布时间": pub_disp,
        "发布日期": derive_publish_date(pub_disp, pub_iso),
        "作者": article.get("作者", "") or "",
        "摘要": article.get("摘要", "") or "",
        "详情页URL": url,
        "板块来源": "",
        "标签": "",
        "文章类型": "",
        "原文内容": content,
    }


def align_dataframe_for_export(df):
    """输出前：合并旧版重复列，列顺序固定，缺列补空。"""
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


def _mirror_url(article_url):
    base = MIRROR_BASE_URL.rstrip("/") + "/"
    return base + (article_url or "").strip()


_MIRROR_SKIP_PREFIXES = ("title:", "url source:", "published time:", "warning:", "markdown content:")


def _fetch_mirror_content(session, article_url):
    """Ars 详情被 WAF 拦截时，走 Jina Reader 文本镜像补正文。ARSTECH_CONTENT_MIRROR=0 可关。

    Jina 的 r.jina.ai 对 GET 有时被 CDN 拦（403），改走 POST + X-Return-Format 头。
    """
    flag = (os.environ.get("ARSTECH_CONTENT_MIRROR") or "1").strip().lower()
    if flag in ("0", "false", "no", "off") or not article_url:
        return ""
    url = _mirror_url(article_url)
    try:
        # POST r.jina.ai，body 里传目标 URL；比 GET 更不容易被 CDN 拦
        resp = session.post(
            url,
            data={"url": article_url},
            headers={
                "X-Return-Format": "text",
                "X-With-Generated-Alt": "1",
                "Accept": "text/plain, */*",
            },
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        text = resp.text
        lines = [ln for ln in (text or "").splitlines() if ln.strip()]
        # Jina Reader 返回 Markdown；去掉开头的元信息行，只留正文段落
        lines = [ln for ln in lines if not ln.strip().lower().startswith(_MIRROR_SKIP_PREFIXES)]
        content = "\n".join(lines).strip()
        if len(content) > 200:
            print(f"    镜像补正文成功（{len(content)} 字符）: {url[:80]}")
            return content
        print(f"    镜像内容过短（{len(content)} 字符），放弃: {url[:80]}")
        return ""
    except Exception as e:
        print(f"    镜像补正文失败: {str(e)[:80]}")
        return ""


def parse_article_detail(session, article_url, max_retries=DETAIL_RETRIES):
    content = ""
    author = ""
    time_datetime_attr = ""
    blocked = False

    for attempt in range(max_retries):
        try:
            html = fetch_html(session, article_url, retries=max_retries)
            soup = BeautifulSoup(html, "html.parser")

            author_tag = (
                soup.select_one('a[href*="/author/"]')
                or soup.select_one('a.text-orange-400[href*="/author/"]')
                or soup.select_one('[rel="author"]')
            )
            if author_tag:
                author = author_tag.get_text(strip=True)

            time_elem = soup.select_one("time[datetime]")
            if time_elem:
                time_datetime_attr = (time_elem.get("datetime") or "").strip()

            content_section = soup.select_one("div.post-content")
            if content_section:
                for unwanted in content_section.select(
                    "script, style, .ad, .teads-inread, iframe, .ars-interlude-container, "
                    ".teads-ui-components-adchoices, .teads-ui-components-label, "
                    ".teads-player, .cne-interlude-container"
                ):
                    unwanted.decompose()
                content = content_section.get_text(separator="\n", strip=True)
            break
        except Exception as e:
            error_msg = str(e)[:80]
            print(f"    尝试 {attempt + 1}/{max_retries} 失败: {error_msg}")
            status = _http_status(e)
            if status in SITE_BLOCKED_STATUS:
                print(f"    [站点拦截 {status}] 详情页停止重试")
                blocked = True
                break
            if attempt < max_retries - 1:
                time.sleep(5)
            else:
                print(f"    最终失败，使用空内容")

    if blocked and not content:
        content = _fetch_mirror_content(session, article_url)
    return author, content, time_datetime_attr


def parse_list_page(html, start_date_str, end_date_str):
    articles = []
    found_older = False
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select("article") or soup.select("div.article")
    print(f"  找到 {len(cards)} 个文章卡片")

    start_cmp = parse_date(start_date_str) if start_date_str else None

    for idx, card in enumerate(cards):
        try:
            link_tag = card.select_one("h2 a") or card.select_one("a")
            if not link_tag:
                continue
            title = link_tag.get_text(strip=True)
            article_url = urljoin(BASE_URL, link_tag.get("href", ""))

            summary_tag = card.select_one("p")
            summary = summary_tag.get_text(strip=True) if summary_tag else ""

            author_tag = card.select_one('[rel="author"]') or card.select_one(".byline")
            author_backup = author_tag.get_text(strip=True) if author_tag else ""

            time_tag = card.select_one("time")
            dt_attr = (time_tag.get("datetime") or "").strip() if time_tag else ""
            text_raw = time_tag.get_text(strip=True) if time_tag else ""
            pub_time, pub_iso = normalize_publication_fields(dt_attr, text_raw)

            if not is_date_in_range(pub_time, start_date_str, end_date_str):
                if start_cmp and parse_date(pub_time):
                    if parse_date(pub_time) < start_cmp:
                        found_older = True
                continue

            articles.append(
                {
                    "标题": title,
                    "摘要": summary,
                    "作者备用": author_backup,
                    "发布时间": pub_time,
                    "发布时间ISO": pub_iso,
                    "详情页URL": article_url,
                }
            )
        except Exception as e:
            print(f"    解析卡片 {idx + 1} 错误: {e}")
            continue

    return articles, found_older


def _article_from_rss_entry(entry):
    raw = entry.get("published") or entry.get("updated") or ""
    pub_time, pub_iso = normalize_publication_fields(raw, raw)
    return {
        "标题": (entry.get("title") or "").strip(),
        "摘要": (entry.get("summary") or "").strip(),
        "作者备用": (entry.get("author") or "").strip(),
        "发布时间": pub_time,
        "发布时间ISO": pub_iso,
        "详情页URL": (entry.get("link") or "").strip(),
    }


def _crawl_rss_fallback(session, start_date_str, end_date_str, existing_urls, new_data, mysql_sink):
    """HTML 列表被拦截时的增量兜底；仍优先补详情页正文/作者。"""
    flag = (os.environ.get("ARSTECH_RSS_FALLBACK") or "1").strip().lower()
    if flag in ("0", "false", "no", "off") or not RSS_FEED_URL:
        return 0
    try:
        import feedparser
    except ImportError:
        print("  RSS 兜底跳过：未安装 feedparser")
        return 0

    print(f"  HTML 列表不可用，启用 RSS 兜底: {RSS_FEED_URL}")
    xml = fetch_html(session, RSS_FEED_URL, retries=LIST_RETRIES)
    feed = feedparser.parse(xml)
    entries = list(getattr(feed, "entries", []) or [])
    print(f"  RSS 条目: {len(entries)} | bozo={getattr(feed, 'bozo', '')}")

    total = 0
    for entry in entries:
        article = _article_from_rss_entry(entry)
        url = article.get("详情页URL") or ""
        if not url or url in existing_urls:
            continue
        if not is_date_in_range(article.get("发布时间", ""), start_date_str, end_date_str):
            continue

        author, content, detail_time_attr = parse_article_detail(session, url)
        article["作者"] = author or article.get("作者备用", "")
        article.pop("作者备用", None)
        article["原文内容"] = (content or "").strip()
        if detail_time_attr:
            dt_d = parse_pub_datetime(detail_time_attr)
            if dt_d:
                article["发布时间"] = format_pub_display(dt_d)
                article["发布时间ISO"] = detail_time_attr.strip()

        # 正文未抓到或太短时（如被 405 拦截、镜像也失败），不入库也不标记已收录，
        # 让下一轮还能重试。RSS 只起「发现新文章」的作用。
        if len(article["原文内容"]) < 200:
            print(f"  - [RSS] 跳过（正文未抓到，{len(article['原文内容'])} 字符）: {article.get('标题', '')[:50]}")
            continue

        row = build_excel_row(article)
        new_data.append(row)
        mysql_sink.push(row)
        existing_urls.add(url)
        total += 1
        print(f"  + [RSS] {row.get('标题', '')[:50]}")
    return total


def crawl_arstechnica():
    existing_df = pd.DataFrame()
    new_data = []
    mysql_sink = None
    session = _session()

    try:
        start_date_str, end_date_str = get_effective_date_range()

        print("开始爬取 Ars Technica 新闻（v2 / requests）...")
        print(f"日期范围: {start_date_str} 至 {end_date_str}")
        if not (os.environ.get("ARSTECH_END_DATE") or END_DATE or "").strip():
            print("  （终止日为运行当天：因代码中 END_DATE 为空且未设置 ARSTECH_END_DATE）")
        print("列表策略: 自第 1 页起向后翻，跳过 Excel 中已有 URL，直至本页「范围内」文章均已收录或到末页")
        print(f"列表页安全上限: {MAX_LIST_PAGES_SAFETY}（环境变量 ARSTECH_MAX_LIST_PAGES_SAFETY 可改）")
        print(f"模式: {'增量累加' if INCREMENTAL_MODE else '覆盖'}")
        print("=" * 60)

        existing_df = load_existing_data()
        if not existing_df.empty:
            existing_df = coalesce_legacy_columns(existing_df)
        existing_urls = (
            set(existing_df["详情页URL"].dropna().astype(str).tolist())
            if not existing_df.empty and "详情页URL" in existing_df.columns
            else set()
        )
        if existing_urls:
            print(f"已有 {len(existing_urls)} 条 URL，将跳过重复文章\n")

        mysql_sink = _com_export.InnovationBatchSink(
            WEBSITE_KEY,
            excel_progress=dict(existing_df=existing_df, output_path=OUTPUT_FILE, rows=new_data),
        )

        hit_safety_cap = False
        consecutive_list_failures = 0
        rss_tried = False

        for page in range(1, MAX_LIST_PAGES_SAFETY + 1):
            list_url = _list_page_url(page)
            print(f"正在爬取第 {page} 页...")
            print(f"  URL: {list_url}")

            try:
                html, actual_url = _fetch_list_html(session, page)
                if actual_url != list_url:
                    print(f"  实际使用: {actual_url}")
                consecutive_list_failures = 0
            except Exception as e:
                consecutive_list_failures += 1
                status = _http_status(e)
                print(f"  ✗ 列表页请求失败: {e}")
                if status in SITE_BLOCKED_STATUS:
                    print(f"  列表页返回 {status}，按站点拦截处理，停止 HTML 翻页")
                    if not rss_tried:
                        rss_tried = True
                        try:
                            _crawl_rss_fallback(
                                session, start_date_str, end_date_str, existing_urls, new_data, mysql_sink
                            )
                        except Exception as rss_e:
                            print(f"  RSS 兜底失败: {rss_e}")
                    break
                if consecutive_list_failures >= 2 and _looks_like_connection_reset(e):
                    print(
                        "\n  已连续多页出现「连接被重置」类错误。若本机 `curl -I https://arstechnica.com/` 同样失败，"
                        "说明当前网络无法访问该站 HTTPS，请配置 HTTPS_PROXY（或换机/换线路），而非增加重试次数。"
                    )
                    break
                continue

            if "article" not in html.lower() and "post-content" not in html.lower():
                # 可能被拦截或空页
                if len(html) < 500:
                    print("  ✗ 页面过短，可能异常，跳过本页")
                    continue

            articles, found_older = parse_list_page(html, start_date_str, end_date_str)

            if not articles:
                if found_older:
                    print("已超出日期范围，停止爬取")
                else:
                    print("本页在日期范围内无文章，停止爬取（已到列表末尾或结构变化）")
                break

            new_articles = [a for a in articles if a["详情页URL"] not in existing_urls]
            skipped = len(articles) - len(new_articles)
            print(f"  找到 {len(articles)} 篇（范围内），其中 {len(new_articles)} 篇未在 Excel 中")
            if skipped > 0:
                print(f"  跳过 {skipped} 篇已存在")

            # 本页范围内文章已全部在 Excel（或本轮已写入），说明最新列表已同步完
            if not new_articles:
                print("本页日期范围内文章均已收录，最新列表已同步完毕")
                break

            for idx, article in enumerate(new_articles, 1):
                print(f"  [{idx}/{len(new_articles)}] {article['标题'][:40]}...")

                author, content, detail_time_attr = parse_article_detail(session, article["详情页URL"])
                article["作者"] = author if author else article.get("作者备用", "")
                article["原文内容"] = content if content else "采集失败"
                article.pop("作者备用", None)

                if detail_time_attr:
                    dt_d = parse_pub_datetime(detail_time_attr)
                    if dt_d:
                        article["发布时间"] = format_pub_display(dt_d)
                        article["发布时间ISO"] = detail_time_attr.strip()

                row = build_excel_row(article)
                new_data.append(row)
                mysql_sink.push(row)
                existing_urls.add(article["详情页URL"])

            if found_older:
                print("\n已超出日期范围，停止爬取")
                break

        else:
            hit_safety_cap = True

        if hit_safety_cap:
            print(f"\n⚠ 已翻满列表页安全上限 {MAX_LIST_PAGES_SAFETY}，若仍未同步完可提高 ARSTECH_MAX_LIST_PAGES_SAFETY")

        if mysql_sink is not None:
            mysql_sink.flush()
        if new_data:
            _com_export.save_merged_excel(
                existing_df,
                new_data,
                OUTPUT_FILE,
                website=WEBSITE_KEY,
                skip_mysql=mysql_sink.skip_mysql_on_excel_save,
            )
            all_data = align_dataframe_for_export(
                pd.concat([existing_df, pd.DataFrame(new_data)], ignore_index=True).drop_duplicates(
                    subset=["详情页URL"], keep="first"
                )
            )
            print("\n" + "=" * 60)
            print("✓ 爬取完成")
            print(f"  总数据: {len(all_data)} 条")
            print(f"  本次新增: {len(new_data)} 条")
            print(f"  已有数据: {len(existing_df)} 条")
            print(f"✓ Excel: {OUTPUT_FILE}")
        elif existing_df.empty:
            print("\n未获取到任何数据")
        else:
            print(f"\n本次无新增，保持 {len(existing_df)} 条（列表前沿已与 Excel 对齐或日期/末页终止）")

    except Exception as e:
        print(f"\n程序错误: {e}")
        import traceback

        traceback.print_exc()
        if new_data and mysql_sink is not None:
            try:
                mysql_sink.flush()
                _com_export.save_merged_excel(
                    existing_df,
                    new_data,
                    OUTPUT_FILE,
                    website=WEBSITE_KEY,
                    skip_mysql=mysql_sink.skip_mysql_on_excel_save,
                )
                print(f"已保存 {len(new_data)} 条新数据到 Excel")
            except Exception:
                pass


if __name__ == "__main__":
    crawl_arstechnica()
