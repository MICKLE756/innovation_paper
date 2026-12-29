"""
TechNode 采集 v2

推荐采集路径（按稳定性）：
1. RSS 全量 feed（默认）：https://technode.com/feed/ 一次返回约 2000 篇，含正文，几乎不触发 429
2. Sitemap：静态 XML 枚举 URL，比 wp-json API 温和
3. HTML 列表页 / WordPress API：易被 429，仅作兜底

环境变量：
- TECHNODE_LIST_MODE：rss（默认）/ sitemap / api / html / auto
- TECHNODE_START_DATE / TECHNODE_END_DATE：采集日期范围
- TECHNODE_SKIP_DETAIL：1 跳过详情页（RSS 模式通常已有正文，默认不必抓详情）
- TECHNODE_WORKERS：详情页并发（默认 2，仅 sitemap/html 缺正文时用）
- TECHNODE_PROXY / TECHNODE_COOKIE：代理与浏览器 Cookie
- TECHNODE_RSS_URL：RSS 地址（默认 https://technode.com/feed/）
- TECHNODE_SITEMAP_SLEEP_MIN/MAX：sitemap 请求间隔（默认 0.3~0.8s）

MySQL：写入表 innovation_news，website=technode。
"""
from __future__ import annotations

import os
import random
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def _ensure_common_on_path() -> str:
    """查找含资讯公共包 common/ 的目录（Linux 常只部署 information/technode/）。"""
    candidates: list[str] = []
    env_root = (os.environ.get("INNOVATION_COMMON_ROOT") or "").strip()
    if env_root:
        candidates.append(os.path.normpath(env_root))
    candidates.extend(
        [
            os.path.normpath(os.path.join(_SCRIPT_DIR, "..")),
            os.path.normpath(os.path.join(_SCRIPT_DIR, "../..")),
            os.path.normpath(os.path.join(_SCRIPT_DIR, "..", "innovation_spider")),
            os.path.normpath(os.path.join(_SCRIPT_DIR, "../../innovation_spider")),
        ]
    )
    seen: set[str] = set()
    for root in candidates:
        if not root or root in seen:
            continue
        seen.add(root)
        if os.path.isfile(os.path.join(root, "common", "rows.py")):
            if root not in sys.path:
                sys.path.insert(0, root)
            return root
    fallback = os.path.normpath(os.path.join(_SCRIPT_DIR, ".."))
    if fallback not in sys.path:
        sys.path.insert(0, fallback)
    return fallback


_COMMON_ROOT = _ensure_common_on_path()

import pandas as pd

try:
    from common import rows as com
except ModuleNotFoundError as e:
    raise ModuleNotFoundError(
        "缺少资讯公共包 common/（含 rows.py 等），请复制 common 目录到: %s\n"
        "或设置: export INNOVATION_COMMON_ROOT=/path/to/spider/innovation_spider"
        % _COMMON_ROOT
    ) from e

try:
    from common import config as cfg
except ModuleNotFoundError:
    from datetime import datetime as _dt_class

    def _cfg_env_first(*keys: str) -> str:
        for k in keys:
            v = (os.environ.get(k) or "").strip()
            if v:
                return v
        return ""

    def _cfg_iso_date(date_str: str) -> str:
        s = (date_str or "").strip().split()[0].replace("/", "-")
        if not s:
            return ""
        parts = s.split("-")
        if len(parts) != 3:
            return s
        try:
            y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
            return _dt_class(y, m, d).strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            return s

    class _InlineCfg:
        @staticmethod
        def get_date_range(site_key: str, *, default_start: str = "2025-01-01", default_end: str = ""):
            raw_start = _cfg_env_first("TECHNODE_START_DATE", "INNOVATION_START_DATE") or default_start
            raw_end = _cfg_env_first("TECHNODE_END_DATE", "INNOVATION_END_DATE") or default_end
            start = _cfg_iso_date(raw_start) or "2025-01-01"
            end = _cfg_iso_date(raw_end) if raw_end else _dt_class.today().strftime("%Y-%m-%d")
            return start, end

        @staticmethod
        def get_output_file(site_key: str, *, default_name: str) -> str:
            name = _cfg_env_first("TECHNODE_OUTPUT_FILE") or default_name
            out_dir = _cfg_env_first("INNOVATION_OUTPUT_DIR") or os.path.normpath(
                os.path.join(_SCRIPT_DIR, "..", "..", "..", "output", "daily", "innovation")
            )
            path = name if os.path.isabs(name) else os.path.join(out_dir, name)
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            return path

    cfg = _InlineCfg()

WEBSITE_KEY = "technode"
START_DATE = "2025-01-01"
END_DATE = ""
OUTPUT_FILE = cfg.get_output_file("technode", default_name="technode_articles_v2.xlsx")
INCREMENTAL_MODE = True

WP_PER_PAGE = int(os.environ.get("TECHNODE_WP_PER_PAGE", "50"))
WP_MAX_PAGES = int(os.environ.get("TECHNODE_WP_MAX_PAGES", "200"))
HTML_MAX_PAGES = int(os.environ.get("TECHNODE_HTML_MAX_PAGES", "80"))
WORKERS = int(os.environ.get("TECHNODE_WORKERS", "2"))
API_SLEEP_MIN = float(os.environ.get("TECHNODE_API_SLEEP_MIN", "1.5"))
API_SLEEP_MAX = float(os.environ.get("TECHNODE_API_SLEEP_MAX", "3.0"))
HTML_SLEEP_MIN = float(os.environ.get("TECHNODE_HTML_SLEEP_MIN", "1.0"))
HTML_SLEEP_MAX = float(os.environ.get("TECHNODE_HTML_SLEEP_MAX", "2.5"))
SITEMAP_SLEEP_MIN = float(os.environ.get("TECHNODE_SITEMAP_SLEEP_MIN", "0.3"))
SITEMAP_SLEEP_MAX = float(os.environ.get("TECHNODE_SITEMAP_SLEEP_MAX", "0.8"))
API_429_RETRIES = int(os.environ.get("TECHNODE_API_429_RETRIES", "10"))
API_PAGE_RETRIES = int(os.environ.get("TECHNODE_API_PAGE_RETRIES", "3"))
LIST_MODE = (os.environ.get("TECHNODE_LIST_MODE") or "rss").strip().lower()
DETAIL_SLEEP_MIN = float(os.environ.get("TECHNODE_DETAIL_SLEEP_MIN", "0.8"))
DETAIL_SLEEP_MAX = float(os.environ.get("TECHNODE_DETAIL_SLEEP_MAX", "2.0"))
SKIP_DETAIL = os.environ.get("TECHNODE_SKIP_DETAIL", "0").strip().lower() in ("1", "true", "yes")

RSS_FEEDS = [(os.environ.get("TECHNODE_RSS_URL") or "https://technode.com/feed/").strip()]
SITEMAP_INDEX_URL = (os.environ.get("TECHNODE_SITEMAP_INDEX") or "https://technode.com/sitemap.xml").strip()
_ARTICLE_URL_RE = re.compile(r"https?://(?:www\.)?technode\.com/\d{4}/\d{2}/\d{2}/[^/?#]+/?", re.I)

# 作者过滤仅保留非人名拦截（空值、URL、邮箱）；站点署名 TechNode Feed / Staff 与真实撰稿人均保留
_AUTHOR_USER_CACHE: dict[int, str] = {}


def _get_proxy():
    return (os.environ.get("TECHNODE_PROXY") or os.environ.get("HTTPS_PROXY") or "").strip()


def _create_session():
    sess = com.make_session({
        "Referer": "https://technode.com/",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
        ),
    })
    proxy = _get_proxy()
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    return sess


def _rendered_text(html_fragment: str) -> str:
    if not (html_fragment or "").strip():
        return ""
    soup = BeautifulSoup(html_fragment, "html.parser")
    for tag in soup.find_all(["script", "style", "iframe", "noscript"]):
        tag.decompose()
    return soup.get_text(separator="\n", strip=True)


def _clean_author_name(name: str) -> str:
    n = re.sub(r"\s+", " ", (name or "")).strip()
    low = n.lower()
    if low.startswith("by "):
        n = n[3:].strip()
    if low.startswith("more by "):
        n = n[8:].strip()
    return n


def _author_slug_from_href(href: str) -> str:
    path = (href or "").split("?")[0].rstrip("/")
    return path.split("/")[-1].lower() if path else ""


def _is_valid_technode_author(name: str, slug: str = "") -> bool:
    """作者校验：站点署名（technode feed / staff / global）与真实撰稿人均保留，
    仅过滤空值、URL/邮箱等非人名。"""
    n = _clean_author_name(name)
    if not n or len(n) < 2 or len(n) > 80:
        return False
    if n.lower() in ("unknown", "admin", "editor"):
        return False
    if re.search(r"https?://|@|\d{4}-\d{4}", n):
        return False
    return True


def _resolve_wp_author(sess, author_id) -> str:
    """WordPress posts.author → users.name（带缓存）。"""
    try:
        aid = int(author_id)
    except (TypeError, ValueError):
        return ""
    if aid in _AUTHOR_USER_CACHE:
        return _AUTHOR_USER_CACHE[aid]
    data, _ = _fetch_api_page(
        sess,
        f"https://technode.com/wp-json/wp/v2/users/{aid}?_fields=id,name,slug",
    )
    name = ""
    slug = ""
    if isinstance(data, dict):
        name = _clean_author_name(data.get("name") or "")
        slug = (data.get("slug") or "").strip().lower()
    if _is_valid_technode_author(name, slug):
        _AUTHOR_USER_CACHE[aid] = name
        return name
    _AUTHOR_USER_CACHE[aid] = ""
    return ""


def _author_from_json_ld(soup) -> str:
    import json

    for script in soup.select('script[type="application/ld+json"]'):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue

        def walk(node):
            if isinstance(node, dict):
                if node.get("@type") == "Person" and (node.get("name") or "").strip():
                    yield _clean_author_name(node["name"])
                auth = node.get("author")
                if isinstance(auth, dict) and (auth.get("name") or "").strip():
                    yield _clean_author_name(auth["name"])
                elif isinstance(auth, list):
                    for a in auth:
                        if isinstance(a, dict) and (a.get("name") or "").strip():
                            yield _clean_author_name(a["name"])
                for v in node.values():
                    yield from walk(v)
            elif isinstance(node, list):
                for item in node:
                    yield from walk(item)

        for cand in walk(payload):
            if _is_valid_technode_author(cand):
                return cand
    return ""


def _extract_author_from_detail_soup(soup) -> str:
    """详情页作者：/author/ 链接 > meta > byline > JSON-LD（站点署名与真名均保留）。"""
    for a in soup.select('a[href*="/author/"]'):
        href = a.get("href") or ""
        slug = _author_slug_from_href(href)
        name = _clean_author_name(a.get_text(" ", strip=True))
        if _is_valid_technode_author(name, slug):
            return name

    for sel in ('meta[name="author"]', 'meta[property="article:author"]'):
        node = soup.select_one(sel)
        if node and (node.get("content") or "").strip():
            name = _clean_author_name(node.get("content"))
            if _is_valid_technode_author(name):
                return name

    for sel in ("span.author", ".td-post-author-name", ".tdb-author-name", ".author-name", ".byline"):
        node = soup.select_one(sel)
        if not node:
            continue
        name = _clean_author_name(node.get_text(" ", strip=True))
        if _is_valid_technode_author(name):
            return name

    name = _author_from_json_ld(soup)
    if _is_valid_technode_author(name):
        return name
    return ""


# ============================================================
# Phase 0: RSS 全量 / Sitemap（推荐，规避 wp-json 429）
# ============================================================

def _feed_request_headers() -> dict:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
        ),
        "Accept": "application/rss+xml, application/xml, text/xml, */*",
        "Referer": "https://technode.com/",
    }
    cookie = (os.environ.get("TECHNODE_COOKIE") or os.environ.get("TECHNODE_BROWSER_COOKIE") or "").strip()
    if cookie:
        headers["Cookie"] = cookie
    return headers


def _load_feedparser(feed_url: str, sess=None):
    try:
        import feedparser
    except ImportError:
        print("  未安装 feedparser（pip install feedparser）")
        return None

    headers = _feed_request_headers()
    proxy = _get_proxy()
    if sess is not None:
        try:
            r = sess.get(feed_url, headers=headers, timeout=180)
            if r.status_code == 429:
                wait = random.uniform(30, 60)
                print(f"  RSS [429] 等待 {wait:.0f}s …")
                time.sleep(wait)
                r = sess.get(feed_url, headers=headers, timeout=180)
            r.raise_for_status()
            return feedparser.parse(r.content)
        except Exception as e:
            print(f"  RSS 下载失败: {e}")

    if proxy:
        import urllib.request
        h = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        return feedparser.parse(feed_url, handlers=[h], request_headers=headers)
    return feedparser.parse(feed_url, request_headers=headers)


def _rss_entry_to_meta(entry, start_d, end_d, existing_urls, seen_this_run):
    link = (entry.get("link") or "").strip()
    if not link or not _ARTICLE_URL_RE.match(link):
        return None
    if link in existing_urls or link in seen_this_run:
        return None

    title = (entry.get("title") or "").strip()
    if not title:
        return None

    publish_time = entry.get("published") or entry.get("updated") or ""
    pub_disp, pub_iso = com.normalize_publication_fields(publish_time, publish_time)
    pub_date = com.parse_date(pub_disp) if pub_disp else _parse_date_from_technode_url(link)
    if pub_date and (pub_date < start_d or pub_date > end_d):
        return None

    content = ""
    summary = ""
    if entry.get("content"):
        for c in entry["content"]:
            if c.get("value"):
                soup = BeautifulSoup(c["value"], "html.parser")
                for j in soup.find_all(["script", "style", "iframe"]):
                    j.decompose()
                content = soup.get_text(separator="\n", strip=True)
                break
    if entry.get("summary"):
        soup = BeautifulSoup(entry["summary"], "html.parser")
        summary = soup.get_text(separator=" ", strip=True)
    if not content and summary:
        content = summary
    if not summary and content:
        summary = content[:500]

    # RSS 作者：dc:creator（feedparser 映射为 author）；站点署名与真名均保留
    author = _clean_author_name(entry.get("author") or "")
    if not _is_valid_technode_author(author):
        author = ""

    date_raw = pub_iso or (pub_date.strftime("%Y-%m-%d") if pub_date else "")
    seen_this_run.add(link)
    return {
        "标题": title,
        "详情页URL": link,
        "摘要": summary,
        "原文内容": content,
        "date_raw": date_raw,
        "author": author,
        "has_content": bool(content),
    }


def _collect_from_full_rss(sess, start_s, end_s, existing_urls):
    """一次拉取 RSS 全量 archive（约 2000 篇，含正文），返回 (meta_list, success)。"""
    start_d = datetime.strptime(start_s, "%Y-%m-%d").date()
    end_d = datetime.strptime(end_s, "%Y-%m-%d").date()
    meta_list = []
    seen_this_run = set()

    for feed_url in RSS_FEEDS:
        if not feed_url:
            continue
        print(f"  下载 RSS: {feed_url}")
        feed = _load_feedparser(feed_url, sess=sess)
        if not feed or (feed.bozo and not feed.entries):
            print(f"  RSS 解析失败: {feed_url}")
            continue

        scanned = skipped = in_range = 0
        for entry in feed.entries:
            scanned += 1
            link = (entry.get("link") or "").strip()
            if link in existing_urls:
                skipped += 1
                continue
            meta = _rss_entry_to_meta(entry, start_d, end_d, existing_urls, seen_this_run)
            if meta:
                in_range += 1
                meta_list.append(meta)

        print(
            f"  RSS 共 {scanned} 条，日期范围内新文 {in_range}，"
            f"已在库跳过 {skipped}"
        )
        return meta_list, True

    return meta_list, False


def _xml_locs(content: bytes) -> list[str]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return []
    locs = []
    for node in root.iter():
        if node.tag.split("}")[-1] == "loc" and (node.text or "").strip():
            locs.append(node.text.strip())
    return locs


def _fetch_xml(sess, url: str) -> bytes | None:
    try:
        r = sess.get(url, headers=_feed_request_headers(), timeout=60)
        if r.status_code == 429:
            wait = random.uniform(15, 35)
            print(f"  [429] {url} 等待 {wait:.0f}s …")
            time.sleep(wait)
            r = sess.get(url, headers=_feed_request_headers(), timeout=60)
        if r.status_code != 200:
            print(f"  sitemap HTTP {r.status_code}: {url}")
            return None
        return r.content
    except Exception as e:
        print(f"  sitemap 失败 {url}: {e}")
        return None


def _collect_meta_from_sitemap(sess, start_s, end_s, existing_urls):
    """从 sitemap XML 枚举文章 URL（静态文件，比 wp-json 温和）。"""
    start_d = datetime.strptime(start_s, "%Y-%m-%d").date()
    end_d = datetime.strptime(end_s, "%Y-%m-%d").date()
    meta_list = []
    seen_this_run = set()

    queue = [SITEMAP_INDEX_URL]
    seen_maps: set[str] = set()
    leaf_locs: list[str] = []

    while queue:
        map_url = queue.pop(0)
        if map_url in seen_maps:
            continue
        seen_maps.add(map_url)
        xml = _fetch_xml(sess, map_url)
        if not xml:
            continue
        locs = _xml_locs(xml)
        if not locs:
            continue
        # sitemap 索引：子文件仍是 .xml；urlset：直接是文章链接
        child_xml = [u for u in locs if u.endswith(".xml") and "image-" not in u and "video-" not in u]
        article_locs = [u for u in locs if _ARTICLE_URL_RE.match(u)]
        if child_xml and len(child_xml) >= len(article_locs):
            queue.extend(child_xml)
            print(f"  sitemap 索引 +{len(child_xml)}: {map_url.split('/')[-1]}")
        else:
            leaf_locs.extend(article_locs)
        if queue:
            time.sleep(random.uniform(SITEMAP_SLEEP_MIN, SITEMAP_SLEEP_MAX))

    print(f"  sitemap 叶子 URL {len(leaf_locs)}")
    url_total = 0
    for link in leaf_locs:
        url_total += 1
        pub_date = _parse_date_from_technode_url(link)
        if pub_date is None:
            continue
        if pub_date > end_d or pub_date < start_d:
            continue
        if link in existing_urls or link in seen_this_run:
            continue
        seen_this_run.add(link)
        title = link.rstrip("/").split("/")[-1].replace("-", " ").strip()
        meta_list.append({
            "标题": title,
            "详情页URL": link,
            "摘要": "",
            "原文内容": "",
            "date_raw": pub_date.strftime("%Y-%m-%d"),
            "has_content": False,
        })

    print(f"  sitemap 扫描 URL {url_total}，待采 {len(meta_list)}")
    return meta_list


# ============================================================
# Phase 1: 轻量 API 列表（易 429，不推荐）
# ============================================================

def _fetch_api_page(sess, url):
    """单次 GET JSON；429 时指数退避重试，返回 (data, rate_limited)。"""
    headers = {
        "Accept": "application/json",
        "Referer": "https://technode.com/",
    }
    cookie = (os.environ.get("TECHNODE_COOKIE") or os.environ.get("TECHNODE_BROWSER_COOKIE") or "").strip()
    if cookie:
        headers["Cookie"] = cookie

    rate_limited = False
    for attempt in range(max(API_429_RETRIES, 3)):
        try:
            r = sess.get(url, headers=headers, timeout=30)
            if r.status_code == 429:
                rate_limited = True
                retry_after = (r.headers.get("Retry-After") or "").strip()
                try:
                    wait = float(retry_after)
                except ValueError:
                    wait = min(180.0, 15.0 * (2 ** min(attempt, 4)) + random.uniform(5, 15))
                print(f"  [429] 等待 {wait:.0f}s 后重试 ({attempt + 1}/{API_429_RETRIES}) …")
                time.sleep(wait)
                continue
            if r.status_code == 400:
                return None, False
            r.raise_for_status()
            return r.json(), False
        except Exception as e:
            if attempt >= max(API_429_RETRIES, 3) - 1:
                print(f"  API 失败: {e}")
            time.sleep(2 + attempt)
    return None, rate_limited


def _parse_date_from_technode_url(url: str):
    m = re.search(r"/(\d{4})/(\d{2})/(\d{2})/", url or "")
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    except ValueError:
        return None


def _collect_meta_from_html(sess, start_s, end_s, existing_urls):
    """HTML 列表页翻页（/page/N/），API 429 时的备用方案。"""
    start_d = datetime.strptime(start_s, "%Y-%m-%d").date()
    end_d = datetime.strptime(end_s, "%Y-%m-%d").date()
    meta_list = []
    seen_this_run = set()
    title_selectors = "h3.entry-title a, h2.entry-title a, .td-module-title a, .entry-title a"

    for page in range(1, HTML_MAX_PAGES + 1):
        list_url = "https://technode.com/" if page == 1 else f"https://technode.com/page/{page}/"
        print(f"  [HTML] page={page}", end="")

        try:
            r = sess.get(list_url, timeout=30)
            if r.status_code == 429:
                wait = random.uniform(20, 45)
                print(f"  [429] {wait:.0f}s …")
                time.sleep(wait)
                r = sess.get(list_url, timeout=30)
            if r.status_code != 200:
                print(f"  HTTP {r.status_code}")
                break
        except Exception as e:
            print(f"  失败: {e}")
            break

        soup = BeautifulSoup(r.text, "html.parser")
        entries = []
        for a in soup.select(title_selectors):
            link = (a.get("href") or "").strip()
            title = (a.get_text(" ", strip=True) or "").strip()
            if link and title and "/technode.com/" in link:
                entries.append((link, title))

        if not entries:
            print("  无链接")
            break

        page_new = 0
        oldest_on_page = None
        for link, title in entries:
            pub_date = _parse_date_from_technode_url(link)
            if pub_date is None:
                continue
            if oldest_on_page is None or pub_date < oldest_on_page:
                oldest_on_page = pub_date
            if pub_date > end_d or pub_date < start_d:
                continue
            if link in existing_urls or link in seen_this_run:
                continue
            seen_this_run.add(link)
            meta_list.append({
                "标题": title,
                "详情页URL": link,
                "摘要": "",
                "原文内容": "",
                "date_raw": pub_date.strftime("%Y-%m-%d"),
                "has_content": False,
            })
            page_new += 1

        dup_hint = "（本页已在库）" if page_new == 0 and entries else ""
        print(f"  +{page_new}{dup_hint}")

        if oldest_on_page and oldest_on_page < start_d:
            print(f"  已早于 {start_s}，停止 HTML 翻页")
            break
        if page < HTML_MAX_PAGES:
            time.sleep(random.uniform(HTML_SLEEP_MIN, HTML_SLEEP_MAX))

    return meta_list


def _collect_meta_from_api(sess, start_s, end_s, existing_urls):
    """用轻量 API 快速拉取文章元数据列表（不含全文）。返回 (meta_list, hit_429)。"""
    start_d = datetime.strptime(start_s, "%Y-%m-%d").date()
    end_d = datetime.strptime(end_s, "%Y-%m-%d").date()
    after_dt = f"{start_s}T00:00:00"
    before_dt = f"{end_s}T23:59:59"
    meta_list = []
    seen_this_run = set()
    hit_429 = False

    page = 1
    page_fail = 0
    while page <= WP_MAX_PAGES:
        api_url = (
            f"https://technode.com/wp-json/wp/v2/posts"
            f"?per_page={WP_PER_PAGE}&page={page}"
            f"&orderby=date&order=desc"
            f"&after={after_dt}&before={before_dt}"
            f"&_fields=id,date,link,title,excerpt"
        )
        print(f"  [API] page={page}", end="")

        data, rate_limited = _fetch_api_page(sess, api_url)
        if rate_limited:
            hit_429 = True
            page_fail += 1
            if page_fail <= API_PAGE_RETRIES:
                print(f"  本页 429，整页重试 {page_fail}/{API_PAGE_RETRIES}")
                time.sleep(random.uniform(30, 60))
                continue
            print("  API 429 过多，停止 API 翻页")
            break
        page_fail = 0

        if not data or not isinstance(data, list):
            print()
            break

        page_new = 0
        for post in data:
            if not isinstance(post, dict):
                continue
            link = (post.get("link") or "").strip()
            if not link or link in existing_urls or link in seen_this_run:
                continue
            raw_date = (post.get("date") or "")[:10]
            try:
                pub_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
            except ValueError:
                continue
            if pub_date > end_d or pub_date < start_d:
                continue

            title_html = (post.get("title") or {}).get("rendered", "")
            title = _rendered_text(title_html)
            if not title:
                continue

            excerpt_html = (post.get("excerpt") or {}).get("rendered", "")
            summary = _rendered_text(excerpt_html)

            seen_this_run.add(link)
            meta_list.append({
                "标题": title,
                "详情页URL": link,
                "摘要": summary,
                "原文内容": summary,
                "date_raw": post.get("date") or raw_date,
                "has_content": bool(summary),
            })
            page_new += 1

        dup_hint = "（本页已在库）" if page_new == 0 and data else ""
        print(f"  +{page_new}{dup_hint}")

        if len(data) < WP_PER_PAGE:
            break
        page += 1
        time.sleep(random.uniform(API_SLEEP_MIN, API_SLEEP_MAX))

    return meta_list, hit_429


# ============================================================
# Phase 2: 并发抓详情页
# ============================================================

def _fetch_one_detail(sess, url):
    """抓单篇详情页，返回 (url, author, content) 或 (url, None, None)。"""
    try:
        time.sleep(random.uniform(DETAIL_SLEEP_MIN, DETAIL_SLEEP_MAX))
        r = sess.get(url, timeout=30)
        if r.status_code == 429:
            # 一次短等重试
            time.sleep(random.uniform(10, 20))
            r = sess.get(url, timeout=30)
        if r.status_code != 200:
            return url, None, None
        html = r.text
        soup = BeautifulSoup(html, "html.parser")

        author = _extract_author_from_detail_soup(soup)

        # 正文
        content = ""
        content_div = soup.find("div", class_="entry-content")
        if content_div:
            for tag in content_div(["script", "style", "aside", "iframe", "noscript",
                                     "div.jp-relatedposts", "div.wp-block-newspack-blocks-donate"]):
                tag.decompose()
            content = content_div.get_text(separator="\n", strip=True)

        # 发布时间（详情页更精确）
        time_tag = soup.select_one("time.entry-date[datetime]") or soup.select_one("time[datetime]")
        dt_attr = (time_tag.get("datetime") or "").strip() if time_tag else ""

        return url, author, content, dt_attr
    except Exception:
        return url, None, None, ""


def _batch_fetch_details(sess, meta_list):
    """并发抓详情页，返回 {url: (author, content, dt_attr)}。"""
    results = {}
    total = len(meta_list)
    urls = [m["详情页URL"] for m in meta_list]

    print(f"  并发抓详情: {total} 篇, {WORKERS} 线程")

    done_count = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(_fetch_one_detail, sess, u): u for u in urls}
        for future in as_completed(futures):
            done_count += 1
            try:
                result = future.result()
                url = result[0]
                if len(result) == 4:
                    _, author, content, dt_attr = result
                else:
                    _, author, content = result
                    dt_attr = ""
                if content is not None:
                    results[url] = (author or "", content, dt_attr)
            except Exception:
                pass
            if done_count % 20 == 0 or done_count == total:
                print(f"    [{done_count}/{total}]")

    return results


# ============================================================
# Phase 3: RSS 补充（LIST_MODE 非 rss 时补最新）
# ============================================================

def _crawl_rss(existing_urls, new_rows, mysql_sink, start_s, end_s, sess=None):
    start_d = datetime.strptime(start_s, "%Y-%m-%d").date()
    end_d = datetime.strptime(end_s, "%Y-%m-%d").date()
    count = 0
    scanned = 0
    skipped = 0
    seen = set()

    for feed_url in RSS_FEEDS:
        if not feed_url:
            continue
        try:
            feed = _load_feedparser(feed_url, sess=sess)
            if not feed or (feed.bozo and not feed.entries):
                print(f"  RSS 解析失败: {feed_url}")
                continue

            for entry in feed.entries:
                scanned += 1
                link = (entry.get("link") or "").strip()
                if not link or link in existing_urls:
                    if link:
                        skipped += 1
                    continue

                meta = _rss_entry_to_meta(entry, start_d, end_d, existing_urls, seen)
                if not meta:
                    continue

                pub_disp, pub_iso = com.normalize_publication_fields(
                    meta.get("date_raw", ""), meta.get("date_raw", "")
                )
                updated = False
                for row in new_rows:
                    if row.get("详情页URL") == link:
                        if meta.get("原文内容") and not (row.get("原文内容") or "").strip():
                            row["原文内容"] = meta["原文内容"]
                        if meta.get("摘要") and not (row.get("摘要") or "").strip():
                            row["摘要"] = meta["摘要"]
                        updated = True
                        break

                if not updated:
                    article = {
                        "标题": meta["标题"],
                        "发布时间": pub_disp,
                        "发布时间ISO": pub_iso,
                        "作者": meta.get("author", ""),
                        "摘要": meta.get("摘要", ""),
                        "详情页URL": link,
                        "原文内容": meta.get("原文内容", ""),
                    }
                    row = com.build_excel_row(article)
                    new_rows.append(row)
                    mysql_sink.push(row)
                    existing_urls.add(link)
                    count += 1

        except Exception as e:
            print(f"  RSS 异常: {e}")
    if scanned:
        print(f"  RSS 扫描 {scanned} 条，已在库跳过 {skipped}，新增 {count}")
    return count


# ============================================================
# Main
# ============================================================

def _merge_meta_lists(*lists):
    merged = []
    seen = set()
    for items in lists:
        for item in items:
            url = item.get("详情页URL") or ""
            if not url or url in seen:
                continue
            seen.add(url)
            merged.append(item)
    return merged


def run():
    start_s, end_s = cfg.get_date_range(WEBSITE_KEY, default_start=START_DATE, default_end=END_DATE)
    print("TechNode 采集 v2")
    print(f"日期范围: {start_s} ~ {end_s}")
    print(f"列表模式: {LIST_MODE}（推荐 rss，一次 feed ~2000 篇）")
    print(f"详情并发: {WORKERS}")
    print("=" * 50)

    sess = _create_session()

    existing_df = pd.DataFrame()
    existing_urls = set()
    if INCREMENTAL_MODE and os.path.exists(OUTPUT_FILE):
        try:
            existing_df = pd.read_excel(OUTPUT_FILE, engine="openpyxl")
            existing_df = com.coalesce_legacy_columns(existing_df)
            if "详情页URL" in existing_df.columns:
                existing_urls = set(existing_df["详情页URL"].dropna().astype(str).str.strip())
                existing_urls.discard("")
            print(f"✓ 历史 Excel {len(existing_df)} 条")
        except Exception as e:
            print(f"加载失败: {e}")

    try:
        from common import mysql as inno_db

        db_urls = inno_db.fetch_detail_urls(WEBSITE_KEY)
        before = len(existing_urls)
        existing_urls |= db_urls
        n_db = len(existing_urls) - before
        if n_db:
            print(f"✓ MySQL 已有 URL +{n_db}，合并跳过共 {len(existing_urls)}")
    except Exception as e:
        print(f"读取 MySQL 已有 URL 失败（仅 Excel 增量）: {e}")

    new_rows = []
    mysql_sink = com.InnovationBatchSink(
        WEBSITE_KEY,
        excel_progress=dict(existing_df=existing_df, output_path=OUTPUT_FILE, rows=new_rows),
    )

    # Phase 1: 列表来源（默认 RSS，避开 wp-json 429）
    meta_list = []
    rss_ok = False

    if LIST_MODE in ("rss", "auto"):
        print("\n--- Phase 1: RSS 全量 feed ---")
        meta_list, rss_ok = _collect_from_full_rss(sess, start_s, end_s, existing_urls)

    if LIST_MODE == "sitemap" or (LIST_MODE == "auto" and not rss_ok):
        print("\n--- Phase 1: Sitemap ---")
        sm_meta = _collect_meta_from_sitemap(sess, start_s, end_s, existing_urls)
        meta_list = _merge_meta_lists(meta_list, sm_meta)

    if LIST_MODE == "api" or (LIST_MODE == "auto" and not rss_ok and not meta_list):
        print("\n--- Phase 1: API 列表（易 429，不推荐）---")
        api_meta, api_hit_429 = _collect_meta_from_api(sess, start_s, end_s, existing_urls)
        if api_hit_429:
            print("  ⚠ WordPress API 429，建议 TECHNODE_LIST_MODE=rss")
        meta_list = _merge_meta_lists(meta_list, api_meta)

    if LIST_MODE == "html" or (LIST_MODE == "auto" and not rss_ok and not meta_list):
        print("\n--- Phase 1: HTML 列表页 ---")
        html_meta = _collect_meta_from_html(sess, start_s, end_s, existing_urls)
        meta_list = _merge_meta_lists(meta_list, html_meta)

    print(f"待采集: {len(meta_list)} 篇")

    # Phase 2: 对缺正文或缺作者的条目抓详情（RSS 通常已有正文，但常无作者）
    need_detail = [
        m for m in meta_list
        if not SKIP_DETAIL and (not (m.get("原文内容") or "").strip() or not (m.get("author") or "").strip())
    ]
    if need_detail:
        print(f"\n--- Phase 2: 详情页（缺正文/作者 {len(need_detail)} 篇）---")
        detail_map = _batch_fetch_details(sess, need_detail)
        print(f"成功: {len(detail_map)} 篇")
    else:
        detail_map = {}
        if meta_list and not SKIP_DETAIL:
            print("\n--- Phase 2: 跳过（RSS 已有正文与作者）---")

    # 合并元数据 + 详情
    for meta in meta_list:
        url = meta["详情页URL"]
        date_raw = meta.get("date_raw", "")
        pub_disp, pub_iso = com.normalize_publication_fields(date_raw, date_raw)

        author = (meta.get("author") or "").strip()
        content = (meta.get("原文内容") or "").strip()
        if url in detail_map:
            d_author, d_content, d_dt = detail_map[url]
            if d_author:
                author = d_author
            if d_content:
                content = d_content
            if d_dt:
                pub_disp, pub_iso = com.normalize_publication_fields(d_dt, d_dt)
        elif not content:
            content = meta.get("摘要", "") or ""

        article = {
            "标题": meta["标题"],
            "发布时间": pub_disp,
            "发布时间ISO": pub_iso,
            "作者": author,
            "摘要": meta.get("摘要", ""),
            "详情页URL": url,
            "原文内容": content,
        }
        row = com.build_excel_row(article)
        new_rows.append(row)
        mysql_sink.push(row)
        existing_urls.add(url)

    # Phase 3: 非 rss 模式时再跑 RSS 补最新
    if LIST_MODE != "rss":
        print("\n--- Phase 3: RSS 补充 ---")
        n_rss = _crawl_rss(existing_urls, new_rows, mysql_sink, start_s, end_s, sess=sess)
        print(f"RSS: +{n_rss}")

    mysql_sink.flush()
    com.save_merged_excel(
        existing_df,
        new_rows,
        OUTPUT_FILE,
        website=WEBSITE_KEY,
        skip_mysql=mysql_sink.skip_mysql_on_excel_save,
    )
    print(f"\n完成，新增 {len(new_rows)} 条 -> {OUTPUT_FILE}")


if __name__ == "__main__":
    run()
