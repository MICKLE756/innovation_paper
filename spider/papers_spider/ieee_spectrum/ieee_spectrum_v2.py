"""
IEEE Spectrum（v2）文章采集

采集 https://spectrum.ieee.org/ 的技术文章。

策略（参考 nature_v2 / phyorg_v2）：
1. 各 topic 列表 + RSS（优先抓最新，避免 Sitemap 全量跑不完时漏掉新文）
2. Sitemap 按 lastmod 倒序回补历史（默认关闭；IEEE_SKIP_SITEMAP=0 时启用）
3. 列表来源的文章按「栏目 topic」入库（赞助外链等会跳过）
4. 入库前默认校验详情页 topic（可用 IEEE_ENFORCE_TOPICS=0 关闭）；
   识别来源：标题区 topic 链接、article:section、JSON-LD articleSection

输出字段统一：使用 papers/common_paper_v2.py 的 OUTPUT_COLUMNS
增量：按「详情页URL」去重
可选 MySQL：写入表 aiot_spider_paper（website=ieee_spectrum）

环境变量：
- PAPER_START_DATE：起始日期（默认 2025-01-01）
- PAPER_MAX_PAGES：每个栏目最大翻页数（调试用）
- PAPER_OUTPUT_FILE：输出文件名
- IEEE_SLEEP_MIN / IEEE_SLEEP_MAX：请求间隔（默认 1.0~2.5）
- IEEE_SKIP_SITEMAP：设为 0 启用 Sitemap 历史回补（默认 1 跳过，日常仅列表+RSS 更快）
- IEEE_ENFORCE_TOPICS：设为 0 则不过滤 topic（默认 1，仅保留 TOPIC_SLUGS）
- IEEE_TOPIC_MAX_PAGES：topic 列表尝试翻页上限（默认 20；若与上页重复会自动停）
- IEEE_REFETCH_MIN_CONTENT：正文短于该字数视为旧版解析错误，自动重采（默认 800）
- IEEE_REFETCH_URLS：逗号分隔，强制重采指定 URL
"""

import json
import os
import random
import re
import sys
import time
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

import requests
from bs4 import BeautifulSoup

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_SCRIPT_DIR)  # papers
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import bootstrap

bootstrap.load_shared_env(_ROOT)

import common_paper_v2 as com
from common import html as com_html

WEBSITE_KEY = "ieee_spectrum"
BASE_URL = "https://spectrum.ieee.org"
OUTPUT_FILE = os.environ.get("PAPER_OUTPUT_FILE", "ieee_spectrum_papers_v2.xlsx")

# 主题栏目列表页（environment→climate-tech；sensors 已下线）
TOPIC_SLUGS = [
    "aerospace",
    "artificial-intelligence",  # AI
    "biomedical",
    "climate-tech",  # Climate Tech（原 environment）
    "consumer-electronics",  # Consumer Electronics
    "computing",
    "energy",
    "robotics",
    "tech-history",  # History of Technology
    "semiconductors",
    "telecommunications",
    "transportation",
]
LIST_SECTIONS = [f"{BASE_URL}/topic/{slug}/" for slug in TOPIC_SLUGS]

# 仅各 topic RSS（不含全站 feed.rss，避免 careers/diy 等非目标栏目）
RSS_FEEDS = [f"{BASE_URL}/feeds/topic/{slug}.rss" for slug in TOPIC_SLUGS]

TOPIC_SLUG_SET = frozenset(TOPIC_SLUGS)

# meta article:section 显示名 → slug
SECTION_NAME_TO_SLUG = {
    "AI": "artificial-intelligence",
    "Artificial Intelligence": "artificial-intelligence",
    "Aerospace": "aerospace",
    "Biomedical": "biomedical",
    "Climate Tech": "climate-tech",
    "Consumer Electronics": "consumer-electronics",
    "Computing": "computing",
    "Energy": "energy",
    "Robotics": "robotics",
    "History of Technology": "tech-history",
    "Semiconductors": "semiconductors",
    "Telecommunications": "telecommunications",
    "Transportation": "transportation",
}

SITEMAP_INDEX_URL = f"{BASE_URL}/sitemap.xml"
# 默认跳过 Sitemap（日常增量）；补历史时设 IEEE_SKIP_SITEMAP=0
SKIP_SITEMAP = os.environ.get("IEEE_SKIP_SITEMAP", "1").strip().lower() not in ("0", "false", "no", "off")
ENFORCE_TOPICS = os.environ.get("IEEE_ENFORCE_TOPICS", "1").strip().lower() not in ("0", "false", "no")
TOPIC_MAX_PAGES = int(os.environ.get("IEEE_TOPIC_MAX_PAGES", "20"))
REFETCH_MIN_CONTENT = int(os.environ.get("IEEE_REFETCH_MIN_CONTENT", "800"))

# 非文章单段路径 slug（导航/专题页等）
_NON_ARTICLE_SLUGS = frozenset({
    "contact", "join", "about", "search", "sign-in", "newsletters",
    "special-reports", "the-institute", "engineering-resources",
    "top-programming-languages", "collections", "magazine",
    "privacy", "terms", "advertising", "reprints",
})

SLEEP_MIN = float(os.environ.get("IEEE_SLEEP_MIN", "1.0"))
SLEEP_MAX = float(os.environ.get("IEEE_SLEEP_MAX", "2.5"))


HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _sleep():
    com_html.sleep_jitter(SLEEP_MIN, SLEEP_MAX)


def _get_html(session, url):
    r = session.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.text


def _get_soup(session, url):
    return BeautifulSoup(_get_html(session, url), "html.parser")


def _pick_text(soup, selectors):
    return com_html.pick_text(soup, selectors)


def _meta_content(soup, *selectors):
    return com_html.meta_content(soup, *selectors)


def _json_ld_articles(soup):
    for script in soup.find_all("script", type=re.compile(r"ld\+json", re.I)):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if isinstance(node, dict) and node.get("@type") in ("NewsArticle", "Article"):
                yield node


def _extract_summary(soup):
    """副标题/导语优先；meta description 多为 SEO 长文案，放最后。"""
    summary = _pick_text(
        soup,
        [
            ".widget__subheadline",
            ".article-dek",
            ".article-subheadline",
            ".article-summary",
            "p.dek",
            ".subheadline",
        ],
    )
    if not summary:
        summary = _meta_content(soup, "meta[property='og:description']")
    if not summary:
        for node in _json_ld_articles(soup):
            summary = (node.get("description") or "").strip()
            if summary:
                break
    if not summary:
        lead = soup.select_one("div.body-description") or soup.select_one("div.body p")
        if lead:
            summary = lead.get_text(" ", strip=True)
    if not summary:
        summary = _meta_content(soup, "meta[name='description']")
    if summary and len(summary) > 1200:
        summary = summary[:1200]
    return summary


def _extract_title(soup):
    """页面可见 H1 为标题；og:title / JSON-LD 常与 H1、浏览器 title 不一致。"""
    title = _pick_text(
        soup,
        [
            "h1.widget__headline",
            "h1.headline",
            "h1.article-title",
            "article h1",
            "h1",
        ],
    )
    if title:
        return title
    for node in _json_ld_articles(soup):
        headline = (node.get("headline") or "").strip()
        if headline:
            return headline
    title = _meta_content(soup, "meta[property='og:title']", "meta[name='twitter:title']")
    if title:
        return title
    ttag = soup.select_one("title")
    if ttag:
        title = ttag.get_text(" ", strip=True)
        return re.sub(r"\s*[-|]\s*IEEE Spectrum\s*$", "", title).strip()
    return ""


def _extract_content(soup):
    """正文在 div.body；勿用 article（常为 image-article 图注块，仅几百字）。"""
    content_div = (
        soup.select_one("div.body")
        or soup.select_one(".widget__body")
        or soup.select_one("div.article-body")
        or soup.select_one("div.article-text")
        or soup.select_one("div.entry-content")
    )
    if not content_div:
        return ""
    for tag in content_div.select(
        "script, style, noscript, form, .ad, .newsletter, "
        ".related-articles, .related-content, .follow-us, .share, "
        ".article-footer, .tags-widget, .recommended, .popular, "
        ".around-the-web"
    ):
        tag.decompose()
    return content_div.get_text("\n", strip=True)

# ============================================================
# 列表页解析
# ============================================================

def _is_article_url(url):
    """判断是否为文章详情页 URL（单段 slug）。"""
    if "spectrum.ieee.org" not in url:
        return False
    if any(x in url for x in ("/topic/", "/tag/", "/type/", "/collections/", "/magazine/", "/the-institute/")):
        return False
    if url.rstrip("/").endswith(".pdf"):
        return False
    path = url.replace(BASE_URL, "").strip("/").split("?")[0]
    if not path or "/" in path:
        return False
    if path in _NON_ARTICLE_SLUGS:
        return False
    return bool(re.match(r"^[a-z0-9][a-z0-9-]*$", path))


def _dedupe_items(items):
    seen = set()
    out = []
    for it in items:
        u = it["url"]
        if u not in seen:
            seen.add(u)
            out.append(it)
    return out


def _parse_list_from_data_js(html):
    """从页面内嵌的 bootstrap data.js 提取文章（比纯 HTML 卡片更全）。"""
    m = re.search(r"/res/bootstrap/data\.js\?[^\"']+", html)
    if not m:
        return []
    data_url = BASE_URL + m.group().replace("\\u0026", "&")
    try:
        r = requests.get(data_url, headers=HEADERS, timeout=60)
        r.raise_for_status()
        data = json.loads(r.text)
    except Exception:
        return []

    items = []
    for plist in data.get("posts_by_source", {}).values():
        if not isinstance(plist, list):
            continue
        for post in plist:
            if not isinstance(post, dict):
                continue
            url = (post.get("post_url") or "").strip()
            if not _is_article_url(url):
                continue
            title = (
                post.get("headline")
                or post.get("twitter_headline")
                or post.get("breadcrumb_title")
                or ""
            )
            title = (title or "").strip()
            if title and len(title) >= 6:
                items.append({"url": url, "title": title})
    return items


def _parse_list_page(soup):
    """从 IEEE Spectrum 列表页 HTML 解析文章链接。"""
    items = []
    selectors = [
        "article a[href]",
        "h2 a[href]",
        "h3 a[href]",
        "a[class*=headline]",
        "[class*=headline] a",
        ".card a[href]",
        "a.widget__headline",
    ]
    seen_href = set()
    for sel in selectors:
        for a in soup.select(sel):
            href = (a.get("href") or "").strip()
            if not href or href in seen_href:
                continue
            if href.startswith("#") or href.startswith("javascript"):
                continue
            url = urljoin(BASE_URL, href)
            if not _is_article_url(url):
                continue
            title = a.get_text(" ", strip=True)
            if not title or len(title) < 6:
                continue
            seen_href.add(href)
            items.append({"url": url, "title": title})
    return _dedupe_items(items)


def _topic_slug_from_section_url(section_url):
    m = re.search(r"/topic/([a-z0-9-]+)/?", section_url)
    return m.group(1) if m else ""


def _fetch_topic_list_pages(session, section_url, max_pages=None):
    """
    抓取 topic 列表多页。站点使用前端无限滚动，?page=N 往往与第 1 页相同；
    检测到重复即停止，历史文章依赖 Phase Sitemap。
    """
    page_limit = max_pages if max_pages is not None else TOPIC_MAX_PAGES
    all_items = []
    seen_urls = set()
    prev_page_urls = None

    for page in range(1, page_limit + 1):
        list_url = section_url if page == 1 else f"{section_url.rstrip('/')}?page={page}"
        html = _get_html(session, list_url)
        soup = BeautifulSoup(html, "html.parser")
        items = _dedupe_items(_parse_list_from_data_js(html) + _parse_list_page(soup))
        page_urls = {it["url"] for it in items}

        if not page_urls:
            print(f"  page={page}: 无链接，停止列表翻页")
            break
        if prev_page_urls is not None and page_urls == prev_page_urls:
            print(
                f"  page={page}: 与第 {page - 1} 页链接完全相同（IEEE 列表 ?page= 无效），"
                f"更早文章请靠 Sitemap 回补"
            )
            break

        new_count = 0
        for it in items:
            if it["url"] not in seen_urls:
                seen_urls.add(it["url"])
                all_items.append(it)
                new_count += 1
        print(f"  page={page}: 本页 {len(items)} 条，累计新增链接 {new_count} 条")
        prev_page_urls = page_urls

    return all_items


# ============================================================
# 详情页 topic 识别（仅文章所属 topic，不含全站导航）
# ============================================================

def _extract_article_topic_slugs(soup):
    """从标题区 / meta 提取文章所属 topic slug，不含页脚导航栏。"""
    slugs = set()

    h1 = soup.select_one("article h1") or soup.select_one("h1")
    if h1:
        node = h1
        for _ in range(10):
            if not node:
                break
            for a in node.select('a[href*="/topic/"]'):
                m = re.search(r"/topic/([a-z0-9-]+)", a.get("href") or "")
                if m:
                    slugs.add(m.group(1))
            if getattr(node, "name", None) == "article":
                break
            node = node.parent

    sec = soup.select_one('meta[property="article:section"]')
    if sec and (sec.get("content") or "").strip():
        mapped = SECTION_NAME_TO_SLUG.get(sec["content"].strip())
        if mapped:
            slugs.add(mapped)

    parsely = soup.select_one('meta[name="parsely-section"]')
    if parsely and (parsely.get("content") or "").strip():
        mapped = SECTION_NAME_TO_SLUG.get(parsely["content"].strip())
        if mapped:
            slugs.add(mapped)

    for script in soup.find_all("script", type=re.compile(r"ld\+json", re.I)):
        raw = (script.string or script.get_text() or "").strip()
        if not raw or "articleSection" not in raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            sec = (node.get("articleSection") or "").strip()
            if sec:
                mapped = SECTION_NAME_TO_SLUG.get(sec)
                if mapped:
                    slugs.add(mapped)

    return slugs


def _raw_section_names(soup):
    """未映射的原始栏目名（article:section / parsely-section / JSON-LD articleSection），
    供跳过日志排查 SECTION_NAME_TO_SLUG 映射过期用。"""
    names = set()
    for sel, attr in (
        ('meta[property="article:section"]', "content"),
        ('meta[name="parsely-section"]', "content"),
    ):
        tag = soup.select_one(sel)
        if tag and (tag.get(attr) or "").strip():
            names.add(tag[attr].strip())
    for script in soup.find_all("script", type=re.compile(r"ld\+json", re.I)):
        raw = (script.string or script.get_text() or "").strip()
        if not raw or "articleSection" not in raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        for node in (data if isinstance(data, list) else [data]):
            if isinstance(node, dict) and (node.get("articleSection") or "").strip():
                names.add(node["articleSection"].strip())
    return sorted(names)


def _article_in_allowed_topics(soup):
    return bool(_extract_article_topic_slugs(soup) & TOPIC_SLUG_SET)


# ============================================================
# 详情页解析
# ============================================================

def _parse_detail(session, url):
    """抓取 IEEE Spectrum 详情页。"""
    return _parse_detail_from_soup(_get_soup(session, url), url)


def _parse_detail_from_soup(soup, url):
    """从已加载的详情页 soup 提取字段。"""

    # 标题：以页面 H1 为准（og:title 常为另一套 SEO 标题）
    title = _extract_title(soup)

    # 发布时间
    publish_time = ""
    t = soup.select_one("meta[property='article:published_time']")
    if t and t.get("content"):
        publish_time = t.get("content").strip()
    if not publish_time:
        t = soup.select_one("time[datetime]")
        if t and t.get("datetime"):
            publish_time = t.get("datetime").strip()
    if not publish_time:
        publish_time = _pick_text(soup, ["time", ".article-date", ".publish-date"])

    # 作者
    authors = ""
    # IEEE Spectrum 作者通常在 .article-author 或 a[rel=author]
    auth_nodes = soup.select("a[rel='author']") or soup.select(".article-author a")
    if auth_nodes:
        authors = "; ".join([n.get_text(" ", strip=True) for n in auth_nodes if n.get_text(strip=True)])
    if not authors:
        authors = _pick_text(soup, [".article-author", ".byline", "[data-author]"])
    if not authors:
        for node in _json_ld_articles(soup):
            auth = node.get("author")
            if isinstance(auth, list):
                names = [a.get("name", "") for a in auth if isinstance(a, dict)]
                authors = "; ".join([n for n in names if n])
            elif isinstance(auth, dict):
                authors = auth.get("name", "")
            if authors:
                break

    summary = _extract_summary(soup)
    content = _extract_content(soup)
    if not content and summary:
        content = summary

    # 标签：仅文章所属 topic（不用全页导航链接）
    topic_slugs = _extract_article_topic_slugs(soup)
    tag_labels = []
    if h1 := soup.select_one("article h1") or soup.select_one("h1"):
        node = h1
        for _ in range(10):
            if not node:
                break
            for a in node.select('a[href*="/topic/"]'):
                m = re.search(r"/topic/([a-z0-9-]+)", a.get("href") or "")
                if m and m.group(1) in topic_slugs:
                    label = a.get_text(" ", strip=True)
                    if label and label not in tag_labels:
                        tag_labels.append(label)
            if getattr(node, "name", None) == "article":
                break
            node = node.parent
    if not tag_labels and topic_slugs:
        tag_labels = sorted(topic_slugs)
    tags = "; ".join(tag_labels)

    # 文章类型
    article_type = "Article"
    ogt_type = soup.select_one("meta[property='og:type']")
    if ogt_type and ogt_type.get("content"):
        article_type = ogt_type.get("content").strip()

    return {
        "url": url,
        "title": title,
        "publish_time": publish_time,
        "authors": authors,
        "summary": summary,
        "content": content,
        "source": "IEEE Spectrum",
        "tags": tags,
        "topic_slugs": sorted(topic_slugs),
        "article_type": article_type,
    }


# ============================================================
# 增量重采（修复旧版 title/summary/content 解析错误）
# ============================================================

def _normalize_article_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _urls_needing_refetch(existing_df):
    """
    识别需重采 URL：正文过短（旧版误抓 image-article）、摘要空、或 IEEE_REFETCH_URLS。
  已有 URL 默认跳过，不重跑则不会自动更新。
    """
    refetch = set()
    raw = (os.environ.get("IEEE_REFETCH_URLS") or "").strip()
    for part in raw.split(","):
        u = _normalize_article_url(part)
        if u:
            refetch.add(u)

    if existing_df is None or getattr(existing_df, "empty", True):
        return refetch

    url_col = "详情页URL" if "详情页URL" in existing_df.columns else "url"
    if url_col not in existing_df.columns:
        return refetch

    for _, row in existing_df.iterrows():
        u = _normalize_article_url(str(row.get(url_col) or ""))
        if not u:
            continue
        summary = str(row.get("摘要") or row.get("summary") or "").strip()
        content = str(row.get("原文内容") or row.get("content") or "").strip()
        if u in refetch:
            continue
        # 正文过短，或摘要缺失且正文不到两倍阈值（摘要兜底不了）→ 重采
        too_short = len(content) < REFETCH_MIN_CONTENT
        thin_without_summary = not summary and len(content) < REFETCH_MIN_CONTENT * 2
        if too_short or thin_without_summary:
            refetch.add(u)
    return refetch


def _drop_rows_from_existing(existing_df, urls):
    """重采前从 Excel 去掉旧行，merge 时以新数据为准。"""
    return com_html.drop_rows_from_existing(existing_df, urls, normalize=_normalize_article_url)


def _prepare_refetch(existing_df, existing_urls):
    """从跳过列表与 Excel 中剔除待重采 URL。不删 MySQL——
    重采合格才删旧行，避免详情失败/日期过老时把已有数据清掉又补不回来。"""
    refetch = _urls_needing_refetch(existing_df)
    if not refetch:
        return existing_df, existing_urls, refetch

    existing_df = _drop_rows_from_existing(existing_df, refetch)
    norm_refetch = {_normalize_article_url(u) for u in refetch}
    existing_urls = {
        u for u in existing_urls if _normalize_article_url(u) not in norm_refetch
    }
    print(f"  待重采: {len(norm_refetch)} 条（正文<{REFETCH_MIN_CONTENT} 或 IEEE_REFETCH_URLS；重采合格才删库内旧行）")
    return existing_df, existing_urls, norm_refetch


def _refetch_urls(session, urls, existing_urls, new_rows, mysql_sink, start_date):
    if not urls:
        return 0
    print("\n=== Phase 0: 质量重采 ===")
    total = 0
    for url in sorted(urls):
        try:
            added, _ = _collect_article(
                session,
                url,
                existing_urls,
                new_rows,
                mysql_sink,
                start_date,
                enforce_topics=ENFORCE_TOPICS,
                refetch_mode=True,
            )
            if added:
                total += 1
        except Exception as e:
            print(f"  重采失败: {url[:60]} | {e}")
        _sleep()
    print(f"  重采完成: +{total}")
    return total


# ============================================================
# 通用：抓取单篇并写入
# ============================================================

def _collect_article(
    session,
    url,
    existing_urls,
    new_rows,
    mysql_sink,
    start_date,
    *,
    enforce_topics=True,
    source_topic_slug=None,
    refetch_mode=False,
):
    """
    抓取详情页并入库。返回 (是否新增, 是否因过旧跳过)。
    source_topic_slug：来自 /topic/{slug}/ 列表时，允许该栏目文章入库（即使详情页无 topic 标记）。
    """
    store_url = _normalize_article_url(url)
    if store_url in existing_urls:
        return False, False

    r = session.get(url, headers=HEADERS, timeout=30, allow_redirects=True)
    if r.status_code in (403, 429):
        retry_after = r.headers.get("Retry-After", "")
        print(
            f"  ⚠️ 详情被拦 HTTP {r.status_code}: {url[:55]}"
            + (f" | Retry-After={retry_after}" if retry_after else "")
            + "（限流/风控，本轮跳过，下次补）"
        )
        return False, False
    r.raise_for_status()
    final_url = (r.url or "").strip()
    if "spectrum.ieee.org" not in final_url or not _is_article_url(final_url):
        print(f"  跳过(外链/非文章): {url[:45]} -> {final_url[:55]}")
        return False, False

    soup = BeautifulSoup(r.text, "html.parser")
    detail_slugs = _extract_article_topic_slugs(soup)
    if enforce_topics:
        allowed = bool(detail_slugs & TOPIC_SLUG_SET)
        if not allowed and source_topic_slug and source_topic_slug in TOPIC_SLUG_SET:
            allowed = True
        if not allowed:
            found = sorted(detail_slugs - TOPIC_SLUG_SET)
            raw_names = _raw_section_names(soup)
            hint = ""
            if raw_names:
                hint = f" | 原始栏目名={raw_names}（未在 SECTION_NAME_TO_SLUG 中，需补映射）"
            print(
                f"  跳过(非目标topic): {url[:55]} | {found or '无topic'}{hint}"
            )
            return False, False

    if not _is_article_url(store_url):
        store_url = _normalize_article_url(final_url)
    d = _parse_detail_from_soup(soup, store_url)
    row = com.build_excel_row(d)
    if not row.get("详情页URL"):
        return False, False
    if com.is_publish_date_too_old(row.get("发布日期", ""), start_date):
        return False, True
    # 重采时：新行正文合格（≥REFETCH_MIN_CONTENT）才在 push 前删库内短旧行；
    # 新行仍短说明解析没修好，保留旧行（MySQL INSERT IGNORE 会忽略新行）
    if refetch_mode and len(row.get("原文内容", "") or "") >= REFETCH_MIN_CONTENT:
        try:
            import paper_mysql as paper_db

            paper_db.delete_paper_rows_by_urls(WEBSITE_KEY, [_normalize_article_url(store_url)])
        except Exception as e:
            print(f"  重采删旧行失败（新行仍会写入 Excel）: {e}")
    new_rows.append(row)
    mysql_sink.push(row)
    existing_urls.add(_normalize_article_url(row.get("详情页URL") or store_url))
    print(f"  + {row.get('标题', '')[:60]}")
    return True, False


# ============================================================
# Phase 1: 栏目列表页采集
# ============================================================

def _crawl_section(session, section_url, existing_urls, new_rows, mysql_sink, start_date, max_pages):
    section_name = _topic_slug_from_section_url(section_url) or section_url.rstrip("/").rsplit("/", 1)[-1]
    print(f"\n  --- 栏目: {section_name} ---")
    total_new = 0

    page_cap = max_pages if max_pages is not None else TOPIC_MAX_PAGES
    if page_cap < 1:
        return 0

    try:
        links = _fetch_topic_list_pages(session, section_url, max_pages=page_cap)
    except Exception as e:
        print(f"  列表页失败: {e}")
        return 0

    if not links:
        print("  列表为空")
        return 0

    print(f"  列表去重后: {len(links)} 条（已尝试翻页至多 {page_cap} 页）")
    for it in links:
        url = it["url"]
        if url in existing_urls:
            continue
        try:
            added, skipped_old = _collect_article(
                session,
                url,
                existing_urls,
                new_rows,
                mysql_sink,
                start_date,
                enforce_topics=ENFORCE_TOPICS,
                source_topic_slug=section_name if section_name in TOPIC_SLUG_SET else None,
            )
            if added:
                total_new += 1
            # 注意：不再使用“连续旧文章停止”策略。
            # 只要在起始日期范围内且不在库里，就会尝试入库，避免历史遗漏难以补录。
        except Exception as e:
            print(f"  详情页失败: {url[:60]} | {e}")
        _sleep()

    return total_new


# ============================================================
# Phase 2: RSS feed 补充
# ============================================================

def _crawl_rss(session, existing_urls, new_rows, mysql_sink, start_date_str):
    try:
        import feedparser
    except ImportError:
        print("  RSS 跳过：未安装 feedparser（pip install feedparser）")
        return 0

    from dateutil import parser as dp
    start_d = dp.parse(start_date_str).date()
    total_new = 0

    for feed_url in RSS_FEEDS:
        # feed URL 形如 /feeds/topic/{slug}.rss，slug 作为详情页无 topic 标记时的兜底
        m_feed = re.search(r"/feeds/topic/([a-z0-9-]+)\.rss", feed_url)
        feed_slug = m_feed.group(1) if m_feed else None
        try:
            feed = feedparser.parse(feed_url)
            if feed.bozo and not feed.entries:
                continue
            feed_new = 0
            for entry in feed.entries:
                link = (entry.get("link") or "").strip()
                if not link or link in existing_urls:
                    continue
                if "spectrum.ieee.org" not in link:
                    continue

                # 日期过滤
                pub_raw = entry.get("published") or entry.get("updated") or ""
                if pub_raw:
                    try:
                        pub_d = dp.parse(pub_raw, fuzzy=True).date()
                        if pub_d < start_d:
                            continue
                    except Exception:
                        pass

                try:
                    added, _ = _collect_article(
                        session,
                        link,
                        existing_urls,
                        new_rows,
                        mysql_sink,
                        start_date_str,
                        enforce_topics=ENFORCE_TOPICS,
                        source_topic_slug=feed_slug,
                    )
                    if added:
                        feed_new += 1
                        total_new += 1
                except Exception as e:
                    print(f"  详情页失败: {link[:60]} | {e}")
                _sleep()

            if feed_new > 0:
                print(f"  RSS: +{feed_new}")
            time.sleep(random.uniform(0.5, 1.5))
        except Exception as e:
            print(f"  RSS 异常: {feed_url} | {e}")

    return total_new


# ============================================================
# Phase 3: Sitemap 回补（按 lastmod 过滤，覆盖列表/RSS 遗漏）
# ============================================================

def _crawl_sitemap(session, existing_urls, new_rows, mysql_sink, start_date_str):
    from dateutil import parser as dp

    start_d = dp.parse(start_date_str).date()
    total_new = 0
    candidates = []

    try:
        idx_xml = _get_html(session, SITEMAP_INDEX_URL)
        idx_root = ET.fromstring(idx_xml)
    except Exception as e:
        print(f"  Sitemap 索引失败: {e}")
        return 0

    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    submap_nodes = idx_root.findall(".//sm:sitemap", ns)
    submaps = []
    skipped = 0
    for sm in submap_nodes:
        loc = sm.find("sm:loc", ns)
        if loc is None or not (loc.text or "").strip():
            continue
        sm_lastmod = sm.find("sm:lastmod", ns)
        sm_lm_text = (sm_lastmod.text or "").strip() if sm_lastmod is not None else ""
        if sm_lm_text:
            try:
                if dp.parse(sm_lm_text).date() < start_d:
                    skipped += 1
                    continue
            except Exception:
                pass
        submaps.append((loc.text.strip(), sm_lm_text))
    if not submaps:
        submaps = [
            (n.text.strip(), "")
            for n in idx_root.findall(".//sm:loc", ns)
            if (n.text or "").strip()
        ]
    # 子 sitemap 按索引 lastmod 倒序，优先处理较新分片（如 sitemap_9）
    submaps.sort(key=lambda x: x[1] or "", reverse=True)
    print(f"  子 sitemap 数量: {len(submaps)}（按索引 lastmod 跳过 {skipped} 个）")

    for sm_url, _sm_lm in submaps:
        try:
            sm_xml = _get_html(session, sm_url)
            sm_root = ET.fromstring(sm_xml)
        except Exception as e:
            print(f"  跳过 {sm_url}: {e}")
            continue

        for u_node in sm_root.findall(".//sm:url", ns):
            loc = u_node.find("sm:loc", ns)
            if loc is None or not (loc.text or "").strip():
                continue
            url = loc.text.strip()
            if not _is_article_url(url) or url in existing_urls:
                continue
            lm_text = ""
            lastmod = u_node.find("sm:lastmod", ns)
            if lastmod is not None and (lastmod.text or "").strip():
                lm_text = lastmod.text.strip()
                try:
                    if dp.parse(lm_text).date() < start_d:
                        continue
                except Exception:
                    pass
            candidates.append((url, lm_text))

        time.sleep(random.uniform(0.2, 0.5))

    candidates.sort(key=lambda x: x[1] or "", reverse=True)
    print(f"  Sitemap 待抓详情: {len(candidates)} 条（按 lastmod 从新到旧，再按 topic 过滤）")
    for url, _lm in candidates:
        if url in existing_urls:
            continue
        try:
            added, _ = _collect_article(
                session,
                url,
                existing_urls,
                new_rows,
                mysql_sink,
                start_date_str,
                enforce_topics=ENFORCE_TOPICS,
            )
            if added:
                total_new += 1
        except Exception as e:
            print(f"  详情页失败: {url[:60]} | {e}")
        _sleep()

    return total_new


# ============================================================
# Main
# ============================================================

def run():
    session = requests.Session()
    existing_df = com.load_existing_excel(OUTPUT_FILE)
    existing_urls = com.load_existing_urls(WEBSITE_KEY, existing_df)
    existing_df, existing_urls, refetch_urls = _prepare_refetch(existing_df, existing_urls)
    existing_urls = {_normalize_article_url(u) for u in existing_urls}
    new_rows = []
    mysql_sink = com.MysqlBatchSink(
        WEBSITE_KEY,
        excel_progress=dict(existing_df=existing_df, output_path=OUTPUT_FILE, rows=new_rows),
    )
    max_pages = com.parse_optional_max_pages_env()
    start_date = com.parse_paper_start_date_env()

    print("IEEE Spectrum 采集 v2")
    print(f"起始日期: {start_date}")
    print(f"已有: {len(existing_urls)} 条（重采待处理 {len(refetch_urls)}）")
    print("=" * 50)

    total = 0
    total += _refetch_urls(
        session, refetch_urls, existing_urls, new_rows, mysql_sink, start_date
    )

    # Phase 1: topic 列表（首屏，含 data.js；新文如 taiwan-drone-supply-chain 在 aerospace 首屏）
    print("\n=== Phase 1: 栏目列表页（topic 首屏/尝试翻页）===")
    for section_url in LIST_SECTIONS:
        n = _crawl_section(session, section_url, existing_urls, new_rows, mysql_sink, start_date, max_pages)
        total += n
        print(f"  栏目小计: +{n}")

    # Phase 2: RSS（各 topic 约 30 条，补最新）
    print("\n=== Phase 2: RSS Feed ===")
    n = _crawl_rss(session, existing_urls, new_rows, mysql_sink, start_date)
    total += n
    print(f"  RSS 小计: +{n}")

    # Phase 3: Sitemap 历史回补（耗时长，放最后；避免全量未跑完时漏掉新文）
    if SKIP_SITEMAP:
        print("\n=== Phase 3: Sitemap 已跳过（默认日常模式；补历史请设 IEEE_SKIP_SITEMAP=0）===")
    else:
        print("\n=== Phase 3: Sitemap 回补（按 lastmod 从新到旧）===")
        n = _crawl_sitemap(session, existing_urls, new_rows, mysql_sink, start_date)
        total += n
        print(f"  Sitemap 小计: +{n}")

    mysql_sink.flush()
    com.save_merged_excel(
        existing_df,
        new_rows,
        OUTPUT_FILE,
        website=WEBSITE_KEY,
        skip_mysql=mysql_sink.skip_mysql_on_excel_save,
    )
    print(f"\n完成：新增 {total} 条，输出 {OUTPUT_FILE}")


if __name__ == "__main__":
    run()
