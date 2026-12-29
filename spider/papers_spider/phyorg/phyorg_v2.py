# -*- coding: utf-8 -*-
"""
Phys.org (v2) - 按日归档列表采集（无浏览器）

策略：
- RSS 优先（breaking/earth-news 等；部分新文不出现在 archive 日列表）
- 再从 PAPER_START_DATE（或最近 N 天）至今天按日抓取 archive 列表（含日内 pageN.html 翻页）
- 不因「连续重复 URL / 本页全无新增」停止整日或全局爬取；仅跳过已在库的单条
- 已有 URL 来源：Excel + MySQL（website=phyorg）
- 列表页取 URL/标题；作者、摘要、正文从详情页解析（cloudscraper，RSS 仅作链接补充）

环境变量：
- PAPER_START_DATE：起始日期（默认 2024-01-01，见 common_paper_v2）
- PHYORG_PROXY：站点级 HTTP 代理（不回退全局 HTTP(S)_PROXY，会话 trust_env 已关；
  注意公司代理出口会被 phys.org 的 Cloudflare 403，本站一般应直连）
- PHYORG_SLEEP_MIN / PHYORG_SLEEP_MAX：归档页间隔（默认 1.5~3.0）
- PHYORG_ARCHIVE_MAX_PAGES：单日 archive 最多翻页数（默认不限制）
- PHYORG_FETCH_MAX_ATTEMPTS：单 URL 请求最大尝试次数（默认 5，含首次；断连/超时等会退避重试）
- PHYORG_FETCH_RETRY_BACKOFF：重试基础等待秒数（默认 1.5，指数退避：1.5、3、6…）
- PHYORG_429_MAX_ATTEMPTS：单 URL 遇到 429 的最大尝试次数（默认 5，含首次）
- PHYORG_429_WAIT：无 Retry-After 时的 429 等待秒数（默认 120；429 等待按分钟级）
- PHYORG_FETCH_DETAIL：是否请求详情页补全字段（默认 1）
- PHYORG_ENABLE_RSS：是否用 RSS 补充近期链接（默认 1；字段仍走详情页）
- PHYORG_ARCHIVE_RECENT_DAYS：归档仅扫最近 N 天（默认 90，日常增量）；设 0 则从 PAPER_START_DATE 全量扫
- PHYORG_DETAIL_SLEEP_MIN / PHYORG_DETAIL_SLEEP_MAX：详情页间隔（默认 0.8~1.6）
- 详情失败：先按列表/RSS 的标题+摘要薄入库，正文留空；空字段记录下一轮自动重采补详情
- 429 会按 Retry-After 等待后重试同一 URL；重试耗尽或 403/挑战页则本轮失败退出
- 归档页被拦截：记录该日期为未完成，本轮继续后续日期，结束前按慢速补扫一轮未完成日期
- RSS 与归档互补：RSS 被限流不挡归档；归档失败也不挡 RSS
- 服务器建议：pip install cloudscraper；可加大 PHYORG_FETCH_SINGLE_TIMEOUT=25

依赖：pip install feedparser cloudscraper beautifulsoup4 openpyxl python-dateutil
"""

import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, date

import requests
from bs4 import BeautifulSoup

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_SCRIPT_DIR)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import bootstrap

bootstrap.load_shared_env(_ROOT)

import common_paper_v2 as com
from common import html as com_html

WEBSITE_KEY = "phyorg"
BASE_URL = "https://phys.org"
OUTPUT_FILE = os.environ.get("PAPER_OUTPUT_FILE", "physorg_papers_v2.xlsx")

RSS_FEEDS = [
    "https://phys.org/rss-feed/",
    "https://phys.org/rss-feed/breaking/",
    "https://phys.org/rss-feed/earth-news/",
    "https://phys.org/rss-feed/space-news/",
]

_SKIP_DETAIL_PARA = re.compile(
    r"^(by\s|edited by|reviewed by|this article has been reviewed|science\s*x|the gist\b|add as preferred)",
    re.I,
)


def _env_flag(name: str, default: bool = True) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    return default


def _detail_sleep():
    com_html.sleep_env("PHYORG_DETAIL_SLEEP_MIN", "PHYORG_DETAIL_SLEEP_MAX", 0.8, 1.6)


def _get_proxy():
    # 只认站点级 PHYORG_PROXY，不回退全局 HTTP(S)_PROXY：
    # 实测公司代理出口会被 phys.org 的 Cloudflare 403，全局变量会误伤本站
    return (os.environ.get("PHYORG_PROXY") or "").strip()


def _create_session():
    try:
        import cloudscraper
        sess = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "desktop": True},
            delay=10,
        )
    except ImportError:
        import requests
        sess = requests.Session()
    # 无视环境变量里的全局代理（trust_env 会读 HTTP(S)_PROXY），代理只走 PHYORG_PROXY
    sess.trust_env = False
    proxy = _get_proxy()
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    return sess


def _sleep():
    com_html.sleep_env("PHYORG_SLEEP_MIN", "PHYORG_SLEEP_MAX", 1.5, 3.0)


def _fetch_retry_config():
    """单 URL 最大尝试次数（至少 1，上限 20）。"""
    try:
        n = int((os.environ.get("PHYORG_FETCH_MAX_ATTEMPTS") or "5").strip())
        return max(1, min(n, 20))
    except ValueError:
        return 5


def _fetch_retry_backoff_base():
    try:
        return max(0.3, float((os.environ.get("PHYORG_FETCH_RETRY_BACKOFF") or "1.5").strip()))
    except ValueError:
        return 1.5


def _fetch_single_timeout_env():
    """
    单次请求超时时间（秒）。
    - 默认 10s
    - 失败后仍可按重试策略继续尝试
    """
    raw = (os.environ.get("PHYORG_FETCH_SINGLE_TIMEOUT") or "").strip()
    if not raw:
        return 10
    try:
        n = float(raw)
        # 给个下限，避免设置成 0 或负数导致无意义错误
        return n if n > 0 else 10
    except ValueError:
        return 10


def _rate_limit_retry_config():
    """429 最大尝试次数（至少 1，上限 8）。"""
    try:
        n = int((os.environ.get("PHYORG_429_MAX_ATTEMPTS") or "5").strip())
        return max(1, min(n, 8))
    except ValueError:
        return 5


def _rate_limit_wait_default():
    try:
        n = float((os.environ.get("PHYORG_429_WAIT") or "120").strip())
        return min(max(5.0, n), 3600.0)
    except ValueError:
        return 120.0


def _retry_after_seconds(response) -> int:
    raw = ((response.headers.get("Retry-After") if response is not None else "") or "").strip()
    if raw.isdigit():
        return min(int(raw), 3600)
    return 0


def _rate_limit_wait_seconds(response) -> float:
    hinted = _retry_after_seconds(response)
    if hinted:
        _LAST_RETRY_AFTER[0] = hinted
        return float(hinted)
    wait_s = float(_LAST_RETRY_AFTER[0] or _rate_limit_wait_default())
    _LAST_RETRY_AFTER[0] = int(wait_s)
    return wait_s


# ============================================================
# Archive list page parsing
# ============================================================

def _archive_url(d, page_num=1):
    """https://phys.org/archive/dd-mm-yyyy/ or .../page2.html"""
    base = "https://phys.org/archive/%02d-%02d-%04d/" % (d.day, d.month, d.year)
    if page_num <= 1:
        return base
    return base + "page%d.html" % page_num


_LAST_RETRY_AFTER = [0]  # 429 时站点建议的冷却秒数（Retry-After 头）


def _request_headers(accept):
    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://phys.org/",
    }


def _fetch_with_retry(sess, url, accept, blocked_checker=None):
    """
    共用请求层。
    - 404：返回 ""
    - 403 / 挑战页：立即返回 None
    - 429：按 Retry-After 等待后重试同一 URL，耗尽后返回 None
    - 连接类短暂失败：指数退避重试，耗尽后返回 ""
    """
    headers = _request_headers(accept)
    max_attempts = _fetch_retry_config()
    rate_attempts = _rate_limit_retry_config()
    backoff_base = _fetch_retry_backoff_base()
    single_timeout = _fetch_single_timeout_env()
    transient_errors = (
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        requests.exceptions.ChunkedEncodingError,
    )
    attempt = 0
    rate_hits = 0

    while attempt < max_attempts:
        try:
            r = sess.get(url, headers=headers, timeout=single_timeout)
            if r.status_code == 404:
                return ""
            if r.status_code == 403:
                print("    拦截 403: %s" % url[:70])
                return None
            if r.status_code == 429:
                rate_hits += 1
                wait_s = _rate_limit_wait_seconds(r)
                if rate_hits >= rate_attempts:
                    print("    限流 429 (%d/%d)，停止重试: %s" % (rate_hits, rate_attempts, url[:70]))
                    return None
                print(
                    "    限流 429 (%d/%d)，%.0fs 后重试: %s"
                    % (rate_hits, rate_attempts, wait_s, url[:70])
                )
                time.sleep(wait_s)
                continue
            r.raise_for_status()
            text = r.text or ""
            if blocked_checker and blocked_checker(text):
                print("    挑战页/空壳页: %s" % url[:70])
                return None
            return text
        except transient_errors as e:
            attempt += 1
            if attempt < max_attempts:
                wait_s = backoff_base * (2 ** (attempt - 1)) + random.uniform(0, 0.5)
                wait_s = min(wait_s, 45.0)
                print(
                    "    Fetch 短暂失败 (%d/%d)，%.1fs 后重试: %s | %s"
                    % (attempt, max_attempts, wait_s, url[:60], e)
                )
                time.sleep(wait_s)
            else:
                print("    Fetch error: %s | %s" % (url[:60], e))
                return ""
        except Exception as e:
            print("    Fetch error: %s | %s" % (url[:60], e))
            return ""

    return ""


def _fetch_page(sess, url):
    """
    Fetch HTML, return text or None.
    - 403 / Cloudflare challenge: 返回 None
    - 429：等待后重试，仍失败则返回 None
    - 404：返回空字符串 ""
    - 连接类/断连类短暂失败：重试仍失败后返回空字符串 ""（跳过该页继续）
    """
    return _fetch_with_retry(
        sess,
        url,
        "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        blocked_checker=_is_phys_blocked_html,
    )


def _rss_looks_blocked(text):
    body = text or ""
    if not body.strip():
        return True
    low = body[:8000].lower()
    return "just a moment" in low or "cf-challenge" in low or "enable javascript" in low


def _fetch_rss_xml(sess, url):
    return _fetch_with_retry(
        sess,
        url,
        "application/rss+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
        blocked_checker=_rss_looks_blocked,
    )


def _is_phys_blocked_html(html):
    """Cloudflare / 空壳页，无法解析正文。"""
    body = html or ""
    if not body.strip():
        return True
    low = body[:8000].lower()
    if "just a moment" in low or "cf-challenge" in low or "enable javascript" in low:
        return True
    if len(body) < 25000 and "news-article" not in low and "article-main" not in low:
        return True
    return False


def _merged_has_article_body(merged: dict) -> bool:
    """详情合并后是否具备可入库的正文/摘要。"""
    content = (merged.get("content") or "").strip()
    summary = (merged.get("summary") or "").strip()
    if len(content) >= 40:
        return True
    if len(summary) >= 25:
        return True
    return False


def _urls_with_empty_fields(existing_df):
    """Excel 中作者/摘要/正文均为空的 URL，允许重新采集。"""
    empty = set()
    if existing_df is None or getattr(existing_df, "empty", True):
        return empty
    url_col = "详情页URL" if "详情页URL" in existing_df.columns else "url"
    if url_col not in existing_df.columns:
        return empty
    for _, row in existing_df.iterrows():
        u = str(row.get(url_col) or "").strip()
        if not u:
            continue
        author = str(row.get("作者") or row.get("authors") or "").strip()
        summary = str(row.get("摘要") or row.get("summary") or "").strip()
        content = str(row.get("原文内容") or row.get("content") or "").strip()
        if not author and not summary and not content:
            empty.add(u)
    return empty


def _drop_empty_rows_from_existing(existing_df, urls):
    """重采前从已有 Excel 去掉空记录，避免 merge 时 keep=first 留下空行。"""
    if existing_df is None or getattr(existing_df, "empty", True) or not urls:
        return existing_df
    url_col = "详情页URL" if "详情页URL" in existing_df.columns else "url"
    if url_col not in existing_df.columns:
        return existing_df
    mask = ~existing_df[url_col].astype(str).str.strip().isin(urls)
    dropped = int((~mask).sum())
    if dropped:
        print("  从 Excel 移除 %d 条空字段记录，将重新采集详情" % dropped)
    return existing_df.loc[mask].copy()


def _parse_archive_list(html, archive_date_str):
    """
    Parse an archive list page HTML.
    Extract: url, title, summary, category from each article card.
    """
    soup = BeautifulSoup(html, "html.parser")
    articles = []

    # phys.org archive pages: each article is in a <article> or div with news-link
    for article_el in soup.find_all("article"):
        try:
            link_tag = article_el.find("a", class_=re.compile(r"news-link"))
            if not link_tag:
                link_tag = article_el.find("a", href=re.compile(r"/news/"))
            if not link_tag:
                continue

            href = (link_tag.get("href") or "").strip()
            if not href:
                continue
            url = href if href.startswith("http") else BASE_URL + href
            if "/news/" not in url:
                continue

            title = link_tag.get_text(" ", strip=True)
            if not title or len(title) < 6:
                continue

            # Summary text from the card
            summary = ""
            for p in article_el.find_all("p"):
                txt = p.get_text(" ", strip=True)
                if len(txt) > 40 and "news-link" not in (p.get("class") or []):
                    summary = txt
                    break

            # Category
            category = ""
            cat_tag = article_el.find("span", class_=re.compile(r"text-info"))
            if not cat_tag:
                cat_tag = article_el.find("a", class_=re.compile(r"text-info"))
            if cat_tag:
                category = cat_tag.get_text(" ", strip=True)

            articles.append({
                "url": url,
                "title": title,
                "summary": summary,
                "category": category,
                "date": archive_date_str,
            })
        except Exception:
            continue

    # Fallback if <article> tags didn't work
    if not articles:
        for a in soup.find_all("a", class_=re.compile(r"news-link")):
            href = (a.get("href") or "").strip()
            if not href or "/news/" not in href:
                continue
            url = href if href.startswith("http") else BASE_URL + href
            title = a.get_text(" ", strip=True)
            if title and len(title) >= 6:
                articles.append({
                    "url": url, "title": title,
                    "summary": "", "category": "", "date": archive_date_str,
                })

    # Dedupe
    seen = set()
    out = []
    for a in articles:
        if a["url"] not in seen:
            seen.add(a["url"])
            out.append(a)
    return out


# ============================================================
# Article detail page
# ============================================================

def _parse_byline_author(text: str) -> str:
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if not t:
        return ""
    m = re.match(r"^by\s+(.+)$", t, re.I)
    return (m.group(1) if m else t).strip()


def _ld_iter_objects(data):
    if isinstance(data, list):
        for x in data:
            yield from _ld_iter_objects(x)
    elif isinstance(data, dict):
        if "@graph" in data:
            yield from _ld_iter_objects(data["@graph"])
        else:
            yield data


_SKIP_AUTHOR_NAMES = frozenset(
    ("science x", "phys.org", "physorg", "sciencex", "editors", "phys.org staff")
)


def _is_skip_author(name: str, url: str = "") -> bool:
    """过滤编辑团队、站点自身等非正文作者。"""
    n = re.sub(r"\s+", " ", (name or "")).strip().lower()
    if not n or n in _SKIP_AUTHOR_NAMES:
        return True
    if n.startswith("edited by") or n.startswith("reviewed by"):
        return True
    u = (url or "").lower()
    if "sciencex.com" in u or "editorial-team" in u or "editorial-process" in u:
        return True
    return False


def _append_author(found: list, name: str, url: str = "") -> None:
    name = re.sub(r"\s+", " ", (name or "")).strip()
    if not name or _is_skip_author(name, url):
        return
    found.append(name)


def _parse_edited_byline(byline) -> str:
    """页眉 byline 为 edited by 时取编辑姓名（与站点展示一致，非 © AFP 版权方）。"""
    if not byline:
        return ""
    link = byline.find("a", href=True)
    if link:
        name = link.get_text(" ", strip=True)
        href = (link.get("href") or "").strip()
        if name and not _is_skip_author(name, href):
            return name
    raw = byline.get_text(" ", strip=True)
    m = re.match(r"^edited\s+by\s+(.+?)(?:\s*,\s*reviewed\s+by\b.*)?$", raw, re.I)
    if m:
        name = re.sub(r"\s+", " ", m.group(1)).strip()
        if name and not _is_skip_author(name):
            return name
    return ""


def _jsonld_collect_author(auth, found: list) -> None:
    if isinstance(auth, dict):
        name = (auth.get("name") or "").strip()
        url = (auth.get("url") or "").strip()
        if name:
            _append_author(found, name, url)
    elif isinstance(auth, list):
        for a in auth:
            _jsonld_collect_author(a, found)
    elif isinstance(auth, str) and auth.strip():
        _append_author(found, auth.strip())


def _extract_jsonld_fields(soup: BeautifulSoup) -> tuple[str, list[str]]:
    """从 JSON-LD 取作者与面包屑分类。"""
    authors = []
    breadcrumbs = []
    for script in soup.find_all("script", type="application/ld+json"):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for obj in _ld_iter_objects(payload):
            if not isinstance(obj, dict):
                continue
            typ = obj.get("@type")
            types = typ if isinstance(typ, list) else ([typ] if typ else [])
            if "NewsArticle" in types or "Article" in types:
                _jsonld_collect_author(obj.get("author"), authors)
            bc = obj.get("breadcrumb")
            if bc:
                items = bc if isinstance(bc, list) else [bc]
                for b in items:
                    if not isinstance(b, dict):
                        continue
                    elems = b.get("itemListElement") or []
                    if not isinstance(elems, list):
                        elems = [elems]
                    for el in elems:
                        if isinstance(el, dict) and el.get("name"):
                            name = str(el["name"]).strip()
                            if name.lower() not in ("home", "") and len(name) < 120:
                                breadcrumbs.append(name)
    return ("; ".join(dict.fromkeys(authors)), list(dict.fromkeys(breadcrumbs)))


def _extract_concept_tags(soup: BeautifulSoup) -> list[str]:
    tags = []
    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if "/concepts/" not in href:
            continue
        t = a.get_text(" ", strip=True)
        if t and 2 < len(t) < 80 and t not in tags:
            tags.append(t)
    return tags


def _extract_detail_authors(soup: BeautifulSoup, art) -> str:
    found = []

    ld_author, _ = _extract_jsonld_fields(soup)
    if ld_author:
        for x in ld_author.split(";"):
            _append_author(found, x.strip())

    if art:
        bylines = art.find_all("p", class_=re.compile(r"article-byline"))
        for byline in bylines:
            raw = byline.get_text(" ", strip=True)
            if re.match(r"^by\s+", raw, re.I):
                _append_author(found, _parse_byline_author(raw))
        if not found:
            for byline in bylines:
                raw = byline.get_text(" ", strip=True)
                if re.match(r"^edited\s+by\s+", raw, re.I):
                    editor = _parse_edited_byline(byline)
                    if editor:
                        _append_author(found, editor)
                    break

        for p in art.find_all("p"):
            txt = p.get_text(" ", strip=True)
            if re.match(r"^Provided by\s+", txt, re.I):
                m = re.match(r"^Provided by\s+(.+)$", txt, re.I)
                if m:
                    _append_author(found, m.group(1).strip())

    main = soup.select_one("div.article-main") or (art if art else soup)
    if main:
        blob = main.get_text(" ", strip=True)
        m = re.search(
            r"Author(?:s)?\s+on\s+the\s+paper[^,]{0,240}?,?\s*Dr\.\s+"
            r"([A-Za-z][A-Za-z\u00C0-\u024F\-']+(?:\s+[A-Za-z][A-Za-z\u00C0-\u024F\-']+)*)"
            r"(?:\s+and\s+|\s*,|\s+says\b)",
            blob,
            re.I,
        )
        if m:
            _append_author(found, m.group(1).strip())

    out = []
    seen = set()
    for a in found:
        key = a.lower()
        if key and key not in seen:
            seen.add(key)
            out.append(a)
    # 去掉机构后缀重复项：「John Boccacino, Syracuse」与「John Boccacino」同源，保留纯名字
    plain = {n.lower() for n in out if "," not in n}
    out = [n for n in out if "," not in n or n.split(",")[0].strip().lower() not in plain]
    return "; ".join(out)


_SKIP_TAG_WORDS = frozenset(
    ("published", "home", "the gist", "editors", "editorial process", "policies", "doi")
)


def _extract_detail_tags(soup: BeautifulSoup, art, title: str = "") -> str:
    tags = []
    _, breadcrumbs = _extract_jsonld_fields(soup)
    title_low = (title or "").strip().lower()

    for name in breadcrumbs:
        if name.lower() == "home":
            continue
        if title_low and name.lower() == title_low:
            continue
        if len(name) > 100:
            continue
        if name.lower() in _SKIP_TAG_WORDS:
            continue
        if name not in tags:
            tags.append(name)

    for t in _extract_concept_tags(soup):
        if t.lower() in _SKIP_TAG_WORDS:
            continue
        if t not in tags:
            tags.append(t)

    if art:
        for a in art.find_all("a", href=True):
            href = (a.get("href") or "").strip()
            if "/journals/" in href:
                t = a.get_text(" ", strip=True)
                if (
                    t
                    and 3 < len(t) < 120
                    and t.lower() not in _SKIP_TAG_WORDS
                    and not t.lower().startswith("doi")
                    and t not in tags
                ):
                    tags.append(t)
            if "/partners/" in href:
                t = a.get_text(" ", strip=True)
                if t and 3 < len(t) < 120 and t.lower() not in _SKIP_TAG_WORDS and t not in tags:
                    tags.append(t)

    return "; ".join(tags)


def _is_boilerplate_paragraph(text: str) -> bool:
    t = (text or "").strip()
    if len(t) < 25:
        return True
    if _SKIP_DETAIL_PARA.search(t):
        return True
    if re.match(r"^provided by\s", t, re.I):
        return True
    if "full profile" in t.lower() or "who's behind this story" in t.lower():
        return True
    if re.match(r"^[A-Z][a-z]+\s+\d{1,2},\s+\d{4}$", t):
        return True
    return False


def _parse_article_detail(html: str, url: str = "") -> dict:
    """从 /news/...html 详情页解析作者、摘要、正文。"""
    soup = BeautifulSoup(html or "", "html.parser")
    art = soup.find("article", class_=re.compile(r"news-article")) or soup.find("article")

    title = ""
    if art:
        h1 = art.find("h1")
        if h1:
            title = h1.get_text(" ", strip=True)
    if not title:
        og = soup.find("meta", attrs={"property": "og:title"})
        if og and og.get("content"):
            title = og["content"].strip()

    authors = _extract_detail_authors(soup, art)

    main = soup.select_one("div.article-main")
    if not main and art:
        main = art

    paragraphs = []
    if main:
        for p in main.find_all("p"):
            t = p.get_text(" ", strip=True)
            if not _is_boilerplate_paragraph(t):
                paragraphs.append(t)

    summary = paragraphs[0][:800] if paragraphs else ""
    content = "\n\n".join(paragraphs) if paragraphs else ""

    if not summary:
        for meta in soup.find_all("meta"):
            prop = (meta.get("property") or meta.get("name") or "").lower()
            if prop in ("og:description", "description") and meta.get("content"):
                summary = meta["content"].strip()[:800]
                break
    if not content and summary:
        content = summary

    publish_time = ""
    if art:
        info = art.find(class_=re.compile(r"article__info"))
        if info:
            m = re.search(r"([A-Z][a-z]+\s+\d{1,2},\s+\d{4})", info.get_text(" ", strip=True))
            if m:
                publish_time = m.group(1)
    if not publish_time and url:
        m = re.search(r"/news/(\d{4})-(\d{2})-", url)
        if m:
            publish_time = "%s-%s-01" % (m.group(1), m.group(2))

    tags = _extract_detail_tags(soup, art, title=title)

    return {
        "title": title,
        "authors": authors,
        "summary": summary,
        "content": content,
        "publish_time": publish_time,
        "tags": tags,
    }


def _fetch_article_detail(sess, url: str) -> dict | None:
    html = _fetch_page(sess, url)
    if not html or not html.strip():
        return None
    if _is_phys_blocked_html(html):
        return None
    try:
        detail = _parse_article_detail(html, url)
        if not _merged_has_article_body(detail):
            return None
        return detail
    except Exception:
        return None


def _merge_list_and_detail(list_art: dict, detail: dict | None) -> dict:
    """列表元数据 + 详情页字段合并。"""
    out = dict(list_art)
    if not detail:
        return out
    if detail.get("title"):
        out["title"] = detail["title"]
    if detail.get("authors"):
        out["authors"] = detail["authors"]
    if detail.get("summary"):
        out["summary"] = detail["summary"]
    if detail.get("content"):
        out["content"] = detail["content"]
    if detail.get("publish_time"):
        out["date"] = detail["publish_time"]
    if detail.get("tags") and not out.get("category"):
        out["category"] = detail["tags"]
    return out


def _art_to_row(art: dict, article_type: str = "Archive") -> dict:
    content = art.get("content") or art.get("summary") or ""
    summary = art.get("summary") or content[:800]
    return com.build_excel_row({
        "url": art["url"],
        "title": art.get("title", ""),
        "publish_time": art.get("date", ""),
        "authors": art.get("authors", ""),
        "summary": summary,
        "content": content,
        "source": "Phys.org",
        "tags": art.get("category", ""),
        "article_type": article_type,
    })


# ============================================================
# Archive crawl: iterate each day
# ============================================================

def _parse_archive_recent_days_env():
    """
    归档扫描起始日 = max(PAPER_START_DATE, today - N)。
    0 表示不限制，从 PAPER_START_DATE 全量扫（补历史用，耗时长）。
    """
    raw = (os.environ.get("PHYORG_ARCHIVE_RECENT_DAYS") or "90").strip()
    if not raw:
        return 90
    try:
        n = int(raw)
        return None if n <= 0 else n
    except ValueError:
        return 90


def _parse_archive_max_pages_env():
    raw = (os.environ.get("PHYORG_ARCHIVE_MAX_PAGES") or "").strip()
    if not raw:
        return None
    try:
        n = int(raw)
        return n if n > 0 else None
    except ValueError:
        return None


def _crawl_archive(sess, start_date_str, existing_urls, new_rows, mysql_sink):
    from dateutil import parser as date_parser
    try:
        start_d = date_parser.parse(start_date_str).date()
    except Exception:
        start_d = date(2024, 1, 1)

    recent_days = _parse_archive_recent_days_env()
    today = date.today()
    if recent_days is not None:
        recent_start = today - timedelta(days=recent_days)
        if recent_start > start_d:
            start_d = recent_start

    max_pages = _parse_archive_max_pages_env()
    total_days = (today - start_d).days + 1
    total_new = 0
    failed_dates = []

    print("  日期范围: %s ~ %s（共 %d 天）" % (start_d, today, total_days))
    if recent_days is not None:
        print("  归档仅扫最近 %d 天（全量请设 PHYORG_ARCHIVE_RECENT_DAYS=0）" % recent_days)
    if max_pages:
        print("  单日最多翻页: %d" % max_pages)

    current_d = today
    day_index = 0

    while current_d >= start_d:
        day_index += 1
        date_str = current_d.strftime("%Y-%m-%d")
        day_new = 0
        day_blocked = False

        page_num = 1
        prev_page_urls = None
        while True:
            if max_pages and page_num > max_pages:
                break

            url = _archive_url(current_d, page_num)
            html = _fetch_page(sess, url)

            if html is None:
                print(
                    "  归档页被拦截/限流，记为未完成日期并继续后续日期: %s" % url[:70]
                )
                day_blocked = True
                break

            if not html.strip():
                break

            articles = _parse_archive_list(html, date_str)

            if not articles:
                break

            page_urls = {a["url"] for a in articles}
            if prev_page_urls is not None and page_urls == prev_page_urls:
                break
            prev_page_urls = page_urls

            fetch_detail = _env_flag("PHYORG_FETCH_DETAIL", True)
            for art in articles:
                u = art["url"]
                if u in existing_urls:
                    continue

                merged = dict(art)
                detail_failed = False
                if fetch_detail:
                    detail = _fetch_article_detail(sess, u)
                    merged = _merge_list_and_detail(art, detail)
                    _detail_sleep()
                    if not _merged_has_article_body(merged):
                        detail_failed = True
                        print("    ~ 详情失败，按列表标题+摘要薄入库（正文待补）: %s" % u[:70])

                row = _art_to_row(merged, article_type="Archive")
                if not row.get("详情页URL"):
                    continue
                if com.is_publish_date_too_old(row.get("发布日期", ""), start_date_str):
                    continue

                new_rows.append(row)
                mysql_sink.push(row)
                existing_urls.add(u)
                day_new += 1
                total_new += 1
                title_preview = (row.get("标题") or "")[:50]
                author_preview = (row.get("作者") or "")[:30] or "(无作者)"
                suffix = "（薄入库）" if detail_failed else ""
                print("    + %s | %s%s" % (title_preview, author_preview, suffix))

            page_num += 1
            _sleep()

        if day_blocked:
            failed_dates.append(date_str)
        elif day_new > 0:
            print("  %s: +%d" % (date_str, day_new))

        current_d -= timedelta(days=1)

        # Progress every 30 days
        if day_index % 30 == 0:
            print("  [Progress] %d/%d days, +%d total" % (day_index, total_days, total_new))

        _sleep()

    # 结束前对未完成日期慢速补扫一轮
    if failed_dates:
        print("  未完成日期 %d 天，慢速补扫一轮: %s" % (len(failed_dates), ",".join(failed_dates[:8])))
        retry_dates = list(failed_dates)
        failed_dates = []
        for date_str in retry_dates:
            try:
                d = date_parser.parse(date_str).date()
            except Exception:
                continue
            day_new = 0
            day_blocked = False
            page_num = 1
            prev_page_urls = None
            while True:
                if max_pages and page_num > max_pages:
                    break
                url = _archive_url(d, page_num)
                html = _fetch_page(sess, url)
                if html is None:
                    day_blocked = True
                    break
                if not html.strip():
                    break
                articles = _parse_archive_list(html, date_str)
                if not articles:
                    break
                page_urls = {a["url"] for a in articles}
                if prev_page_urls is not None and page_urls == prev_page_urls:
                    break
                prev_page_urls = page_urls
                fetch_detail = _env_flag("PHYORG_FETCH_DETAIL", True)
                for art in articles:
                    u = art["url"]
                    if u in existing_urls:
                        continue
                    merged = dict(art)
                    detail_failed = False
                    if fetch_detail:
                        detail = _fetch_article_detail(sess, u)
                        merged = _merge_list_and_detail(art, detail)
                        _detail_sleep()
                        if not _merged_has_article_body(merged):
                            detail_failed = True
                            print("    ~ 详情失败，按列表标题+摘要薄入库（正文待补）: %s" % u[:70])
                    row = _art_to_row(merged, article_type="Archive")
                    if not row.get("详情页URL"):
                        continue
                    if com.is_publish_date_too_old(row.get("发布日期", ""), start_date_str):
                        continue
                    new_rows.append(row)
                    mysql_sink.push(row)
                    existing_urls.add(u)
                    day_new += 1
                    total_new += 1
                    suffix = "（薄入库）" if detail_failed else ""
                    print("    + %s | %s%s" % ((row.get("标题") or "")[:50],
                                                (row.get("作者") or "")[:30] or "(无作者)", suffix))
                page_num += 1
                _sleep()
            if day_blocked:
                failed_dates.append(date_str)
            elif day_new > 0:
                print("  补扫 %s: +%d" % (date_str, day_new))
            # 补扫轮次用更长间隔，避免再次触发限流
            time.sleep(max(6.0, _rate_limit_wait_default() / 10.0))

    if failed_dates:
        print("  仍未完成日期（下轮优先补采）: %s" % ",".join(failed_dates))
    return total_new, bool(failed_dates)


# ============================================================
# RSS：仅发现链接，字段仍从详情页抓取
# ============================================================

def _rss_plain_summary(entry) -> str:
    raw = (entry.get("summary") or entry.get("description") or "").strip()
    if not raw:
        return ""
    if "<" in raw and ">" in raw:
        soup = BeautifulSoup(raw, "html.parser")
        return soup.get_text(" ", strip=True)[:800]
    return raw[:800]


def _crawl_rss(sess, existing_urls, new_rows, mysql_sink, start_date_str):
    if not _env_flag("PHYORG_ENABLE_RSS", True):
        return 0, False, False
    import feedparser

    fetch_detail = _env_flag("PHYORG_FETCH_DETAIL", True)
    count = 0
    failed_feeds = 0

    rss_blocked = False
    for feed_url in RSS_FEEDS:
        try:
            xml = _fetch_rss_xml(sess, feed_url)
            if xml is None:
                rss_blocked = True
                failed_feeds += 1
                print("  RSS feed 被拦截/限流: %s" % feed_url)
                continue
            if not xml.strip():
                failed_feeds += 1
                print("  RSS feed 为空或请求失败: %s" % feed_url)
                continue

            feed = feedparser.parse(xml)
            if feed.bozo and not feed.entries:
                failed_feeds += 1
                print("  RSS feed 解析失败: %s | %s" % (feed_url, getattr(feed, "bozo_exception", "")))
                continue

            print("  RSS feed OK %s | 条目 %d" % (feed_url, len(feed.entries)))
            for entry in feed.entries:
                link = (entry.get("link") or "").strip()
                if not link or link in existing_urls or "/news/" not in link:
                    continue

                list_art = {
                    "url": link,
                    "title": (entry.get("title") or "").strip(),
                    "summary": _rss_plain_summary(entry),
                    "category": "",
                    "date": entry.get("published") or entry.get("updated") or "",
                }
                merged = dict(list_art)
                detail_failed = False
                if fetch_detail:
                    detail = _fetch_article_detail(sess, link)
                    merged = _merge_list_and_detail(list_art, detail)
                    _detail_sleep()
                    if not _merged_has_article_body(merged):
                        detail_failed = True
                        print("    ~ RSS 详情失败，按标题+摘要薄入库（正文待补）: %s" % link[:70])

                row = _art_to_row(merged, article_type="RSS")
                if not row.get("详情页URL"):
                    continue
                if com.is_publish_date_too_old(row.get("发布日期", ""), start_date_str):
                    continue

                new_rows.append(row)
                mysql_sink.push(row)
                existing_urls.add(link)
                count += 1
                print("  RSS + %s | %s%s" % (
                    (row.get("标题") or "")[:50],
                    (row.get("作者") or "")[:30] or "(无作者)",
                    "（薄入库）" if detail_failed else "",
                ))

            time.sleep(random.uniform(0.5, 1.2))
        except Exception as e:
            failed_feeds += 1
            print("  RSS feed 跳过 %s: %s" % (feed_url[:40], str(e)[:60]))
            continue

    rss_all_failed = failed_feeds >= len(RSS_FEEDS)
    if rss_all_failed:
        print("  RSS 全部失败（%d/%d），继续走归档" % (failed_feeds, len(RSS_FEEDS)))
    elif failed_feeds:
        print("  RSS 部分失败（%d/%d），继续走归档" % (failed_feeds, len(RSS_FEEDS)))
    return count, rss_blocked, rss_all_failed


# ============================================================
# Main
# ============================================================

def _load_existing_urls_merged(website_key, existing_df):
    """
    合并 Excel + MySQL 已有详情 URL。
    优先用 common_paper_v2.load_existing_urls（与 Windows 新版一致）。
    Linux 服务器若未同步新版 common_paper_v2.py，则在此回退，避免 AttributeError。
    """
    merger = getattr(com, "load_existing_urls", None)
    if callable(merger):
        return merger(website_key, existing_df)

    urls = com.existing_detail_urls(existing_df)
    w = (website_key or "").strip()
    if not w:
        return urls
    try:
        import paper_mysql as _paper_db

        fetcher = getattr(_paper_db, "fetch_existing_detail_urls", None)
        if callable(fetcher):
            db_urls = fetcher(w)
            if db_urls:
                urls |= db_urls
    except Exception as e:
        print("  合并 MySQL 已有 URL 失败（仅使用 Excel）: %s" % (e,))
    return urls


def run():
    start_date = com.parse_paper_start_date_env()

    print("Phys.org 归档采集（起始=%s，不在库即入库）" % start_date)
    print("=" * 50)

    existing_df = com.load_existing_excel(OUTPUT_FILE)
    excel_urls = com.existing_detail_urls(existing_df)
    empty_refetch = _urls_with_empty_fields(existing_df)
    if empty_refetch:
        existing_df = _drop_empty_rows_from_existing(existing_df, empty_refetch)
    existing_urls = _load_existing_urls_merged(WEBSITE_KEY, existing_df)
    if empty_refetch:
        existing_urls -= empty_refetch
        print("  空字段待重采: %d 条（已从跳过列表排除）" % len(empty_refetch))
    print(
        "已有 URL: %d（Excel %d + MySQL 合并）"
        % (len(existing_urls), len(excel_urls))
    )

    new_rows = []
    mysql_sink = com.MysqlBatchSink(
        WEBSITE_KEY,
        excel_progress=dict(existing_df=existing_df, output_path=OUTPUT_FILE, rows=new_rows),
    )

    sess = _create_session()
    n_archive = 0
    n_rss = 0
    rss_blocked = False
    rss_all_failed = False
    archive_failed = False
    try:
        if _env_flag("PHYORG_ENABLE_RSS", True):
            print("\n--- RSS 链接补充（优先；部分文章不在 archive 列表）---")
            n_rss, rss_blocked, rss_all_failed = _crawl_rss(
                sess, existing_urls, new_rows, mysql_sink, start_date
            )
            print("RSS: +%d new" % n_rss)

        if rss_blocked:
            print("RSS 被限流/拦截；归档通道继续采集（两通道互补）")
        print("\n--- Archive 列表采集（详情页补全=%s）---" % (
            "开" if _env_flag("PHYORG_FETCH_DETAIL", True) else "关",
        ))
        n_archive, archive_failed = _crawl_archive(
            sess, start_date, existing_urls, new_rows, mysql_sink
        )
        print("Archive: +%d new" % n_archive)

    finally:
        try:
            sess.close()
        except Exception:
            pass

    mysql_sink.flush()
    com.save_merged_excel(
        existing_df, new_rows, OUTPUT_FILE,
        website=WEBSITE_KEY, skip_mysql=mysql_sink.skip_mysql_on_excel_save,
    )
    print("\nDone: %d total new (archive %d + rss %d), output: %s" % (
        n_archive + n_rss, n_archive, n_rss, OUTPUT_FILE,
    ))
    if rss_blocked or archive_failed or rss_all_failed:
        print("Phys.org 本轮采集未完成（限流/拦截/RSS 失败）")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
