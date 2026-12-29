"""
Quanta Magazine（v2）论文/文章采集

- 输出字段统一：使用 papers/common_paper_v2.py 的 OUTPUT_COLUMNS
- 增量：按「详情页URL」去重
- 可选 MySQL：写入表 aiot_spider_paper（website=quantamagazine）

抓取范围：
- 默认抓 physics/biology/mathematics/computer-science 四个栏目最新文章
- 列表一直翻到「无链接」或「本页最早文章早于 PAPER_START_DATE」；不因连续无新增提前停（可选 QUANTA_LIST_EMPTY_PAGES>0）
- 增量跳过来源：PAPER_SKIP_SOURCE=excel|mysql|both（默认 both）；只删了 MySQL 时可设 mysql
- 正文仅取主栏 `section.outer--content`；多媒体系列页抓取 quantaseries iframe
- 调试：PAPER_MAX_PAGES 限制每个栏目最大列表页数
"""

import json
import os
import random
import re
import sys
import time
from urllib.parse import urljoin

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


WEBSITE_KEY = "quantamagazine"
BASE_URL = "https://www.quantamagazine.org"

MODULES = {
    "physics": "https://www.quantamagazine.org/physics/",
    "biology": "https://www.quantamagazine.org/biology/",
    "mathematics": "https://www.quantamagazine.org/mathematics/",
    "computer-science": "https://www.quantamagazine.org/computer-science/",
}

OUTPUT_FILE = os.environ.get("PAPER_OUTPUT_FILE", "quanta_papers_v2.xlsx")
# 0=关闭：即使多页都在库也继续翻，直到列表尽头或触及起始日（补历史必开）
LIST_EMPTY_PAGE_TOLERANCE = int(os.environ.get("QUANTA_LIST_EMPTY_PAGES", "0"))
SKIP_SOURCE = (os.environ.get("PAPER_SKIP_SOURCE") or "both").strip().lower()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _sleep():
    com_html.sleep_jitter(0.7, 1.6)


def _get_soup(session, url):
    r = session.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    return BeautifulSoup(r.text, "html.parser")


def _pick_text(soup, selectors):
    return com_html.pick_text(soup, selectors)


def _meta_content(soup, *selectors):
    return com_html.meta_content(soup, *selectors)


def _strip_quanta_site_suffix(title: str) -> str:
    t = re.sub(r"\s+", " ", (title or "")).strip()
    return re.sub(r"\s*[-|]\s*Quanta Magazine\s*$", "", t, flags=re.I).strip()


def _extract_title(soup):
    """普通文章用 H1；多媒体专题页常无 H1，用 og:title / <title>。"""
    title = _pick_text(soup, ["h1.entry-title", "h1.post__title", "h1"])
    if title:
        return _strip_quanta_site_suffix(title)
    for node in _iter_json_ld_nodes(soup):
        headline = (node.get("headline") or "").strip()
        if headline:
            return _strip_quanta_site_suffix(headline)
    title = _meta_content(soup, 'meta[property="og:title"]', 'meta[name="twitter:title"]')
    if title:
        return _strip_quanta_site_suffix(title)
    ttag = soup.select_one("title")
    if ttag:
        return _strip_quanta_site_suffix(ttag.get_text(" ", strip=True))
    return ""


def _extract_iframe_series_content(session, soup, page_url: str) -> str:
    """多媒体系列页正文在 quantaseries iframe 内（无 .post__content）。"""
    iframe = soup.select_one('iframe[src*="quantaseries"]')
    if not iframe:
        return ""
    src = (iframe.get("src") or "").strip()
    if not src:
        return ""
    if src.startswith("//"):
        src = "https:" + src
    try:
        headers = dict(HEADERS)
        headers["Referer"] = page_url
        r = session.get(src, headers=headers, timeout=35)
        r.raise_for_status()
        inner = BeautifulSoup(r.text, "html.parser")
    except Exception:
        return ""

    root = inner.select_one("main") or inner.select_one("article") or inner.body
    if not root:
        return ""
    for tag in root.select(
        "script, style, noscript, nav, header, footer, iframe, "
        "[class*='newsletter'], [class*='Newsletter']"
    ):
        tag.decompose()
    return _normalize_body_text(root.get_text("\n", strip=True))


def _iter_json_ld_nodes(soup):
    for script in soup.find_all("script", type="application/ld+json"):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if isinstance(node, dict) and isinstance(node.get("@graph"), list):
                for sub in node["@graph"]:
                    if isinstance(sub, dict):
                        yield sub
            elif isinstance(node, dict):
                yield node


def _normalize_author_names(author_val):
    names = []
    if isinstance(author_val, str):
        n = author_val.strip()
        if n:
            names.append(n)
    elif isinstance(author_val, dict):
        n = (author_val.get("name") or "").strip()
        if n:
            names.append(n)
    elif isinstance(author_val, list):
        for item in author_val:
            names.extend(_normalize_author_names(item))
    return names


def _clean_quanta_author_name(name: str) -> str:
    n = re.sub(r"\s+", " ", (name or "")).strip()
    if n.lower().startswith("by "):
        n = n[3:].strip()
    # 合著提示如 "Steven Strogatz +1 author"，剥掉尾巴
    n = re.sub(r"\s*\+\d+\s*author\s*$", "", n, flags=re.I).strip()
    n = re.sub(r"\s+Staff Writer$", "", n, flags=re.I).strip()
    n = re.sub(r"\s+Contributing Writer$", "", n, flags=re.I).strip()
    n = re.sub(r"\s+Senior Writer$", "", n, flags=re.I).strip()
    return n


def _extract_authors(soup):
    """Quanta 作者：JSON-LD Person > 侧栏 .sidebar__author > 文首 .byline。"""
    names = []
    seen = set()

    def _add(raw_name):
        n = _clean_quanta_author_name(raw_name)
        if not n or len(n) < 2 or len(n) > 80:
            return
        key = n.lower()
        if key in seen:
            return
        seen.add(key)
        names.append(n)

    for node in _iter_json_ld_nodes(soup):
        atype = node.get("@type")
        if isinstance(atype, list):
            types = {str(t).lower() for t in atype}
        else:
            types = {str(atype or "").lower()}
        if types & {"newsarticle", "article", "webpage", "blogposting"}:
            for n in _normalize_author_names(node.get("author")):
                _add(n)
            if names:
                return "; ".join(names)

    for a in soup.select(".sidebar__author a[href*='/authors/']"):
        _add(a.get_text(" ", strip=True))
    if names:
        return "; ".join(names)

    header = soup.select_one("h1.post__title, h1.entry-title, h1")
    scope = header.find_parent("article") if header else None
    scope = scope or soup.select_one("article.post, .post") or soup
    for a in scope.select(".byline a[href*='/authors/']"):
        _add(a.get_text(" ", strip=True))
        if len(names) >= 5:
            break
    if names:
        return "; ".join(names)

    for a in soup.select("a[href*='/authors/']")[:5]:
        _add(a.get_text(" ", strip=True))
    return "; ".join(names)


def _load_skip_urls(existing_df):
    """合并 Excel / MySQL 跳过列表（PAPER_SKIP_SOURCE 控制）。"""
    excel_urls = com.existing_detail_urls(existing_df)
    mysql_urls = set()
    try:
        import paper_mysql as paper_db

        mysql_urls = paper_db.fetch_existing_detail_urls(WEBSITE_KEY) or set()
    except Exception as e:
        print("  MySQL URL 加载失败: %s" % e)

    if SKIP_SOURCE == "mysql":
        urls = set(mysql_urls)
    elif SKIP_SOURCE == "excel":
        urls = set(excel_urls)
    else:
        urls = set(excel_urls) | set(mysql_urls)

    print(
        "  跳过 URL %d（Excel %d + MySQL %d，模式=%s）"
        % (len(urls), len(excel_urls), len(mysql_urls), SKIP_SOURCE)
    )
    return urls


REFETCH_MIN_CONTENT = 200


def _urls_needing_refetch(existing_df):
    """标题/正文/作者缺失的旧记录（含多媒体页解析失败）。

    重采不删库：只从本次跳过集合排除、从 Excel 合并中拿掉，
    MySQL 里已有行靠写入时的长度校验覆盖，不再 DELETE。
    """
    refetch = set()
    if existing_df is None or getattr(existing_df, "empty", True):
        return refetch
    url_col = "详情页URL" if "详情页URL" in existing_df.columns else "url"
    if url_col not in existing_df.columns:
        return refetch
    for _, row in existing_df.iterrows():
        u = str(row.get(url_col) or "").strip()
        if not u:
            continue
        title = str(row.get("标题") or row.get("title") or "").strip()
        author = str(row.get("作者") or row.get("authors") or "").strip()
        content = str(row.get("原文内容") or row.get("content") or "").strip()
        if not title or not author or len(content) < REFETCH_MIN_CONTENT:
            refetch.add(u)
    return refetch


def _drop_rows_from_existing(existing_df, urls):
    return com_html.drop_rows_from_existing(existing_df, urls)


def _date_from_url(url):
    """文章 URL 常见后缀：...-20260515/"""
    m = re.search(r"-(\d{8})/?$", (url or "").rstrip("/"))
    if not m:
        return ""
    s = m.group(1)
    return "%s-%s-%s" % (s[:4], s[4:6], s[6:8])


def _parse_list_date(list_date_str, url=""):
    """列表卡片日期或 URL 后缀 YYYYMMDD。"""
    raw = (list_date_str or "").strip()
    if raw:
        try:
            from dateutil import parser as dp

            return dp.parse(raw, fuzzy=True).date()
        except Exception:
            pass
    m = re.search(r"-(\d{8})/?$", (url or "").rstrip("/"))
    if m:
        s = m.group(1)
        try:
            from datetime import date as date_cls

            return date_cls(int(s[:4]), int(s[4:6]), int(s[6:8]))
        except ValueError:
            pass
    return None


def _list_page_before_start(links, start_date_str):
    """列表倒序时：本页最早一篇已早于起始日，后续页更旧，可停止。

    无日期卡片占多数时本页日期不可靠，不停翻页（避免被低估）。
    """
    dates = []
    no_date = 0
    for it in links:
        d = _parse_list_date(it.get("list_date") or "", it.get("url") or "")
        if d is not None:
            dates.append(d)
        else:
            no_date += 1
    if not dates:
        return False
    if no_date >= max(1, len(links) // 2):
        # 一半以上卡片没日期，本页最早日期可能被低估，继续翻
        print(
            "  本页 %d/%d 条无日期，不停翻页（日期不可靠）" % (no_date, len(links))
        )
        return False
    oldest = min(dates)
    return com.is_publish_date_too_old(oldest.strftime("%Y-%m-%d"), start_date_str)


def _extract_publish_time(soup, url=""):
    """
    Quanta 详情页通常无 <time datetime>，日期在 meta / JSON-LD / URL 后缀。
    """
    for sel in (
        'meta[property="article:published_time"]',
        'meta[name="article:published_time"]',
        'meta[property="og:article:published_time"]',
    ):
        node = soup.select_one(sel)
        if node and node.get("content"):
            return node.get("content").strip()

    for node in _iter_json_ld_nodes(soup):
        dp = node.get("datePublished") or node.get("dateCreated")
        if dp:
            return str(dp).strip()

    title_h = soup.select_one("h1.post__title, h1.entry-title, h1")
    if title_h:
        container = title_h.find_parent("header") or title_h.find_parent("article") or title_h.parent
        if container:
            date_elem = container.select_one("div.card-date, div.gray9.uppercase")
            if date_elem:
                txt = date_elem.get_text(" ", strip=True)
                if txt and re.search(r"\d{4}", txt):
                    return txt

    return _date_from_url(url)


def _main_article_body_sections(soup):
    """Quanta 文章正文被切成多个 section.outer--content（首段 + 各小节），
    之间穿插 aside 推荐 / 评论 / 页脚。只取带 js-router-anchors 的正文段：
    首段在 .post__wrapper 内，小节在 .acf-content 内；标题区 / Also in / 评论 / 页脚都不带。
    返回 section 列表（保持文档顺序）。
    """
    sections = []
    for sc in soup.select("section.outer--content.js-router-anchors"):
        # 必须在正文容器内，排除页脚等
        if sc.find_parent(class_=re.compile(r"post__wrapper|acf-content|post__content")):
            sections.append(sc)
    if sections:
        return sections
    # 兜底：单个正文根（旧版结构）
    pc = soup.select_one(".post__content")
    if pc:
        sec = pc.select_one("section.outer.outer--content") or pc.select_one(
            "section[class*='outer--content']"
        )
        if sec:
            return [sec]
    for sel in (".entry-content", "[data-testid='article-body-content']", "article .post__body"):
        node = soup.select_one(sel)
        if node:
            return [node]
    single = soup.select_one(".post__content") or soup.select_one("article")
    return [single] if single else []


def _normalize_body_text(text):
    """修复首字下沉等版式导致的「单字母 + 换行 + 正文」断裂。"""
    if not text:
        return ""
    t = text.strip()
    t = re.sub(r"^([A-Za-z])\n([a-z\u2019'])", r"\1\2", t)
    return t


def _list_article_links(soup):
    """从栏目列表 div.card 提取链接与列表页日期。"""
    items = []
    for card in soup.select("div.card"):
        title_elem = card.select_one("h3.card__title")
        if not title_elem:
            continue
        link_elem = title_elem.find_parent("a")
        if not link_elem:
            link_elem = card.select_one("a[href]")
        if not link_elem:
            continue
        href = (link_elem.get("href") or "").strip()
        if not href:
            continue
        url = urljoin(BASE_URL, href)
        if "quantamagazine.org/" not in url:
            continue
        if any(x in url for x in ("/topics/", "/tag/", "/page/")):
            continue

        title = title_elem.get_text(" ", strip=True)
        if not title or len(title) < 6:
            continue

        list_date = ""
        date_elem = card.select_one("div.card-date")
        if not date_elem:
            date_elem = card.find(
                "div",
                class_=lambda c: c and "uppercase" in c and "gray9" in c,
            )
        if date_elem:
            list_date = date_elem.get_text(" ", strip=True)

        items.append({"url": url, "title": title, "list_date": list_date})

    seen = set()
    out = []
    for it in items:
        u = it.get("url")
        if u and u not in seen:
            seen.add(u)
            out.append(it)
    return out


def _parse_detail(session, url, list_date=""):
    soup = _get_soup(session, url)

    title = _extract_title(soup)

    publish_time = _extract_publish_time(soup, url)
    if not publish_time and list_date:
        publish_time = list_date
    if not publish_time:
        publish_time = _date_from_url(url)

    # 作者（旧选择器 .post__meta a[rel=author] 已失效）
    authors = _extract_authors(soup)

    # 摘要：优先 meta description 或导语
    summary = ""
    meta_desc = soup.select_one("meta[name='description']")
    if meta_desc and meta_desc.get("content"):
        summary = meta_desc.get("content").strip()
    if not summary:
        summary = _pick_text(soup, [".post__dek", ".entry-content p"])
    if summary and len(summary) > 1200:
        summary = summary[:1200]

    # 正文：Quanta 文章切成多个 section.outer--content（首段+各小节），
    # 逐段剔除侧栏 / 分享 / 图注 / 推广 / 评论后按空行拼接
    content_parts = []
    for content_div in _main_article_body_sections(soup):
        for tag in content_div.select(
            "script, style, figure, figcaption, noscript, form, iframe, "
            ".sharedaddy, .post__share, aside, nav"
        ):
            tag.decompose()
        for tag in content_div.select(
            '[class*="promo"], [class*="Promo"], [class*="newsletter"], '
            '[class*="Newsletter"], .ad, [class*="subscribe"], '
            '[class*="comment"], [class*="Comment"], '
            '[id*="comment"], [id*="Comment"]'
        ):
            tag.decompose()
        part = _normalize_body_text(content_div.get_text("\n", strip=True))
        part = re.sub(
            r"\nQuanta Magazine moderates comments[\s\S]*$", "", part, flags=re.I
        ).strip()
        if part:
            content_parts.append(part)
    content = "\n\n".join(content_parts)

    if not content:
        content = _extract_iframe_series_content(session, soup, url)

    if not summary and content:
        summary = content[:500]

    # 标签/栏目：JSON-LD keywords/articleSection → 页面 /tag/ 话题链接
    # Quanta 话题链接是 /tag/xxx（单数），/topics/ 是导航聚合页，不是文章标签
    tags = ""
    for node in _iter_json_ld_nodes(soup):
        kw = node.get("keywords") or node.get("articleSection") or []
        if isinstance(kw, str):
            parts = [p.strip() for p in re.split(r"[;,]", kw) if p.strip()]
        elif isinstance(kw, list):
            parts = [str(p).strip() for p in kw if str(p).strip()]
        else:
            continue
        if parts:
            tags = "; ".join(dict.fromkeys(parts))
            break
    if not tags:
        # 站点导航里也有 /tag/ 链接，过滤掉导航项、专题聚合与站外链接
        _NAV_TAG_SLUGS = frozenset(
            ("special-issues", "qualia", "qa", "explainers", "the-joy-of-why",
             "features", "quanta-podcast", "the-quanta-podcast", "podcast")
        )
        tag_links = []
        for a in soup.select("a[href*='/tag/']"):
            href = (a.get("href") or "").strip()
            if not href.startswith("/") and "quantamagazine.org" not in href:
                continue
            slug = href.rstrip("/").rsplit("/tag/", 1)[-1].strip("/").lower()
            if not slug or slug in _NAV_TAG_SLUGS:
                continue
            t = a.get_text(" ", strip=True)
            if t and 2 < len(t) < 60 and t not in tag_links:
                tag_links.append(t)
        if tag_links:
            tags = "; ".join(tag_links[:8])

    article_type = "Article"
    if soup.select_one('iframe[src*="quantaseries"]'):
        article_type = "Multimedia Series"

    return {
        "url": url,
        "title": title,
        "publish_time": publish_time,
        "authors": authors,
        "summary": summary,
        "content": content,
        "source": "Quanta Magazine",
        "tags": tags,
        "article_type": article_type,
    }


def run():
    session = requests.Session()
    existing_df = com.load_existing_excel(OUTPUT_FILE)
    refetch_urls = _urls_needing_refetch(existing_df)
    if refetch_urls:
        existing_df = _drop_rows_from_existing(existing_df, refetch_urls)
    existing_urls = _load_skip_urls(existing_df)
    if refetch_urls:
        # 重采成功才删旧行：先校验新行正文够长，再 DELETE 库里的短行，
        # 避免详情请求失败/解析仍空时把已有数据清掉又补不回来
        existing_urls -= refetch_urls
        print("  待重采（缺标题/作者/正文）: %d 条" % len(refetch_urls))

    new_rows = []
    mysql_sink = com.MysqlBatchSink(
        WEBSITE_KEY,
        excel_progress=dict(existing_df=existing_df, output_path=OUTPUT_FILE, rows=new_rows),
    )
    max_pages = com.parse_optional_max_pages_env()
    start_date = com.parse_paper_start_date_env()

    if refetch_urls:
        print("\n== 重采缺字段文章 ==")
        try:
            import paper_mysql as paper_db
        except Exception:
            paper_db = None
        for u in sorted(refetch_urls):
            try:
                d = _parse_detail(session, u)
                row = com.build_excel_row(d)
                if not row.get("详情页URL"):
                    print("  重采跳过（无 URL）: %s" % u[:60])
                    continue
                content = (row.get("原文内容") or "").strip()
                if len(content) < REFETCH_MIN_CONTENT:
                    # 解析仍失败：不写库也不写 Excel，保留下次重采
                    print("  重采跳过（正文仍 < %d 字）: %s" % (REFETCH_MIN_CONTENT, u[:60]))
                    continue
                if com.is_publish_date_too_old(row.get("发布日期", ""), start_date):
                    # 日期过老的合法文章：不入库，但也不删已有行
                    print("  重采跳过（早于起始日）: %s" % (row.get("标题", "")[:50],))
                    continue
                # 新行合格才删库里的短行，再写入（INSERT IGNORE 不覆盖已有行）
                if paper_db is not None:
                    try:
                        paper_db.delete_paper_rows_by_urls(WEBSITE_KEY, [u])
                    except Exception as e:
                        print("  重采删除旧行失败（仍写入）: %s" % e)
                new_rows.append(row)
                mysql_sink.push(row)
                existing_urls.add(u)
                print("  重采 + %s | %s" % (row.get("作者", "")[:30], row.get("标题", "")[:50]))
            except Exception as e:
                print("  重采失败: %s | %s" % (u, e))
            _sleep()

    for module_key, base in MODULES.items():
        print("\n== 栏目: %s ==" % module_key)
        page = 1
        consecutive_empty_pages = 0
        while True:
            if max_pages is not None and page > max_pages:
                break
            url = base if page == 1 else (base.rstrip("/") + "/page/%s/" % page)
            try:
                soup = _get_soup(session, url)
            except Exception as e:
                print("列表页失败: %s | %s" % (url, e))
                break
            links = _list_article_links(soup)
            if not links:
                print("  page=%s: 无链接，停止" % page)
                break

            page_new = 0
            for it in links:
                u = (it.get("url") or "").strip()
                if not u or u in existing_urls:
                    continue
                try:
                    d = _parse_detail(session, u, list_date=(it.get("list_date") or "").strip())
                    row = com.build_excel_row(d)
                    if row.get("详情页URL"):
                        if com.is_publish_date_too_old(row.get("发布日期", ""), start_date):
                            # 列表非严格倒序，单篇过旧只跳过本篇；
                            # 整页最早一篇早于起始日才由 _list_page_before_start 停翻页
                            print("  × 早于起始日，跳过: %s" % (row.get("标题")[:50],))
                            continue
                        new_rows.append(row)
                        mysql_sink.push(row)
                        existing_urls.add(u)
                        page_new += 1
                        print("  + %s" % (row.get("标题")[:60],))
                except Exception as e:
                    print("详情页失败: %s | %s" % (u, e))
                _sleep()

            skipped = sum(
                1 for it in links if (it.get("url") or "").strip() in existing_urls
            )
            if page_new == 0:
                if LIST_EMPTY_PAGE_TOLERANCE > 0:
                    consecutive_empty_pages += 1
                    print(
                        "  page=%s: 本页无新增 (%s/%s)，已在库 %s 条"
                        % (page, consecutive_empty_pages, LIST_EMPTY_PAGE_TOLERANCE, skipped)
                    )
                    if consecutive_empty_pages >= LIST_EMPTY_PAGE_TOLERANCE:
                        print("  连续多页无新增，停止该栏目")
                        break
                else:
                    print(
                        "  page=%s: 本页无新增（已在库 %s 条），继续翻页补历史"
                        % (page, skipped)
                    )
            else:
                consecutive_empty_pages = 0
                print("  page=%s: +%s" % (page, page_new))

            if _list_page_before_start(links, start_date):
                print("  page=%s: 本页最早文章已早于 %s，停止该栏目" % (page, start_date))
                break

            page += 1

    mysql_sink.flush()
    com.save_merged_excel(
        existing_df,
        new_rows,
        OUTPUT_FILE,
        website=WEBSITE_KEY,
        skip_mysql=mysql_sink.skip_mysql_on_excel_save,
    )
    print("完成：新增 %s 条，输出 %s" % (len(new_rows), OUTPUT_FILE))


if __name__ == "__main__":
    run()

