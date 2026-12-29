import requests
from bs4 import BeautifulSoup
import time
import random
import datetime
import re
import os  # 新增: 用于检查文件是否存在
from urllib.parse import urljoin
import openpyxl  # 新增: 用于操作Excel，请确保安装了此库 (pip install openpyxl)

# ================= 配置区域 =================

# 设置爬取的时间范围 (年, 月, 日)
# 脚本只爬取位于 [起始日期, 结束日期] 之间的文章
# 注意: 如果文章日期早于 START_DATE，脚本会自动停止翻页，因为列表通常是倒序的。
START_DATE = datetime.datetime(2025, 1, 1)  # 起始日期 (最早)
END_DATE = datetime.datetime(2025, 12, 31)  # 结束日期 (最晚)

# 目标基础URL
BASE_URL = "https://www.quantamagazine.org"
TOPICS_URL = "https://www.quantamagazine.org/topics/"

# 输出文件名 (改为 .xlsx 后缀)
OUTPUT_FILE = "quanta_articles.xlsx"

# 模拟浏览器的 Headers
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.quantamagazine.org/"
}


# ===========================================

def parse_quanta_date(date_str):
    """
    解析 Quanta Magazine 的日期格式。
    原始网站通常是英文格式: 'September 15, 2025'
    """
    try:
        # 清理多余空格和换行
        clean_date = date_str.strip()
        # 英文格式解析: Month Day, Year
        return datetime.datetime.strptime(clean_date, "%B %d, %Y")
    except ValueError:
        try:
            return datetime.datetime.strptime(clean_date, "%Y年%m月%d日")
        except:
            return None


def extract_date_from_url(url):
    """
    从URL中尝试提取日期，针对格式: ...-YYYYMMDD/
    例如: https://.../a-grand-vision-for-the-impossible-20140812/
    """
    # 匹配URL结尾或结尾斜杠前的8位数字
    match = re.search(r'(\d{8})/?$', url)
    if match:
        date_str = match.group(1)
        try:
            return datetime.datetime.strptime(date_str, "%Y%m%d")
        except ValueError:
            return None
    return None


def get_soup(url, session):
    """发送请求并返回 BeautifulSoup 对象，包含简单的重试和延时"""
    retries = 3
    for i in range(retries):
        try:
            # 随机延时，反爬关键
            sleep_time = random.uniform(1.5, 4.0)
            time.sleep(sleep_time)

            response = session.get(url, headers=HEADERS, timeout=15)
            response.raise_for_status()
            return BeautifulSoup(response.text, 'html.parser')
        except requests.exceptions.RequestException as e:
            print(f"请求失败 ({i + 1}/{retries}): {e}")
            time.sleep(5)
    return None


def scrape_article_detail(article_url, session):
    """爬取文章详情页的内容"""
    soup = get_soup(article_url, session)
    if not soup:
        return "", "", None

    # 1. 获取正文
    content_parts = []

    # 尝试匹配普通文章
    article_body = soup.find('div', class_='post__content')
    if not article_body:
        # 尝试匹配系列(Series)页面结构
        article_body = soup.find('div', class_='home-overview_contain')

    if article_body:
        # 获取所有段落文本
        paras = article_body.find_all(['p', 'h2', 'h3'])
        for p in paras:
            text = p.get_text(strip=True)
            if text:
                content_parts.append(text)

    full_text = "\n".join(content_parts)

    # 2. 获取图片
    image_url = ""
    hero_img = soup.find('figure', class_='post__hero')
    if hero_img:
        img_tag = hero_img.find('img')
        if img_tag and img_tag.get('src'):
            image_url = img_tag.get('src')

    # 如果没找到，尝试找og:image meta标签
    if not image_url:
        meta_img = soup.find('meta', property='og:image')
        if meta_img:
            image_url = meta_img.get('content')

    # 3. 获取作者 (针对列表页缺失的情况)
    detail_author = None
    # 查找 class="h3t mv05 mbold" (根据提供的HTML片段)
    author_div = soup.find('div', class_='h3t mv05 mbold')
    if author_div:
        # 移除 <span class="screen-reader-text"> (例如 "By" 或 "经过")
        sr_text = author_div.find('span', class_='screen-reader-text')
        if sr_text:
            sr_text.decompose()
        detail_author = author_div.get_text(strip=True)

    # 备用方案: 查找 meta author
    if not detail_author:
        meta_author = soup.find('meta', attrs={'name': 'author'})
        if meta_author:
            detail_author = meta_author.get('content')

    return full_text, image_url, detail_author


def main():
    session = requests.Session()

    existing_urls = set()

    # --- Excel 初始化 (增量逻辑) ---
    if os.path.exists(OUTPUT_FILE):
        print(f"发现已存在的文件: {OUTPUT_FILE}，正在加载以进行增量爬取...")
        try:
            wb = openpyxl.load_workbook(OUTPUT_FILE)
            ws = wb.active
            # 读取已存在的URL (假设URL在第5列, 索引4)
            # 我们从第二行开始读取（跳过表头）
            for row in ws.iter_rows(min_row=2, values_only=True):
                # 确保行不为空且有足够的列
                if row and len(row) > 4 and row[4]:
                    existing_urls.add(row[4])
            print(f"已加载 {len(existing_urls)} 条历史记录，这些文章将被跳过。")
        except Exception as e:
            print(f"加载文件失败: {e}，将重新创建文件。")
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Quanta Articles"
            ws.append(['Topic', 'Title', 'Author', 'Publish_Date', 'URL', 'Abstract', 'Image_URL', 'Content'])
    else:
        print(f"初始化新 Excel 文件... 输出路径: {OUTPUT_FILE}")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Quanta Articles"
        ws.append(['Topic', 'Title', 'Author', 'Publish_Date', 'URL', 'Abstract', 'Image_URL', 'Content'])

    print(f"开始爬取... 目标日期范围: {START_DATE.strftime('%Y-%m-%d')} 至 {END_DATE.strftime('%Y-%m-%d')}")

    # 1. 获取话题列表
    print("正在获取话题列表...")
    soup = get_soup(TOPICS_URL, session)
    if not soup:
        print("无法访问话题页面，程序结束。")
        return

    topics = []
    topic_containers = soup.find_all('div', class_='alpha-numeric-card')

    for container in topic_containers:
        links = container.find_all('a')
        for link in links:
            topic_name = link.get_text(strip=True)
            topic_href = link.get('href')
            if topic_href:
                full_topic_url = urljoin(BASE_URL, topic_href)
                topics.append({'name': topic_name, 'url': full_topic_url})

    print(f"共找到 {len(topics)} 个话题。")

    # 新增计数器，用于控制保存频率
    items_saved_count = 0

    # 2. 遍历每一个话题
    for topic in topics:
        print(f"\n>>> 进入话题: {topic['name']}")
        current_list_url = topic['url']

        stop_topic_scraping = False

        while current_list_url and not stop_topic_scraping:
            print(f"    正在抓取列表页: {current_list_url}")
            list_soup = get_soup(current_list_url, session)
            if not list_soup:
                break

            # 定位文章卡片
            cards = list_soup.find_all('div', class_='card')

            if not cards:
                print("    未在此页面找到文章卡片。")
                break

            for card in cards:
                try:
                    # --- 提取列表页信息 ---
                    title_tag = card.find(['h2', 'h3'], class_='card__title')
                    if not title_tag:
                        continue

                    link_tag = title_tag.find_parent('a') or title_tag.find('a')
                    if not link_tag:
                        continue

                    article_url = urljoin(BASE_URL, link_tag.get('href'))

                    # --- 增量检查: 如果URL已存在，直接跳过 ---
                    if article_url in existing_urls:
                        # print(f"    [跳过] 已存在: {article_url}")
                        continue

                    title = title_tag.get_text(strip=True)

                    # --- 日期处理 ---
                    date_tag = card.find(class_='card__date')
                    if not date_tag:
                        date_tag = card.find('span', class_='t-small-caps')

                    pub_date_obj = None
                    if date_tag:
                        date_str = date_tag.get_text(strip=True)
                        pub_date_obj = parse_quanta_date(date_str)

                    # --- 日期补救: 如果页面没找到日期，尝试从URL提取 ---
                    if not pub_date_obj:
                        pub_date_obj = extract_date_from_url(article_url)
                        if pub_date_obj:
                            # print(f"    [URL解析日期] 成功从链接提取日期: {pub_date_obj.date()}")
                            pass

                    # --- 日期范围检查逻辑 ---
                    if pub_date_obj:
                        # 1. 如果文章日期晚于结束日期 (太新了)，跳过
                        if pub_date_obj > END_DATE:
                            continue

                        # 2. 如果文章日期早于起始日期 (太旧了)，停止该话题
                        #    [关键]: 如果这里触发停止，脚本就不会去寻找下一页了。
                        if pub_date_obj < START_DATE:
                            print(f"    [停止] 文章日期 {pub_date_obj.date()} 早于起始日期，不再翻页。")
                            stop_topic_scraping = True
                            break
                    else:
                        print(f"    [警告] 无法解析日期 (页面和URL均失败)，URL: {article_url}")
                        # 如果没有日期，可以选择跳过或者作为未知日期存入。
                        # 这里选择继续抓取，因为可能是重要文章，只是格式特殊。

                    # 作者 (列表页)
                    author_tag = card.find(class_='card__byline')
                    author = author_tag.get_text(strip=True) if author_tag else "Unknown"

                    # 摘要
                    excerpt_tag = card.find(class_='card__excerpt')
                    abstract = excerpt_tag.get_text(strip=True) if excerpt_tag else ""

                    # --- 进入详情页 ---
                    date_display = pub_date_obj.date() if pub_date_obj else 'Unknown Date'
                    print(f"      -> 抓取详情: {title[:20]}... ({date_display})")
                    content, image_url, detail_author = scrape_article_detail(article_url, session)

                    # 如果列表页作者未知，且详情页找到了作者，则替换
                    if author == "Unknown" and detail_author:
                        author = detail_author
                        print(f"         [补充信息] 已从详情页获取作者: {author}")

                    # --- 写入 Excel 行 ---
                    ws.append([
                        topic['name'],
                        title,
                        author,
                        pub_date_obj.strftime('%Y-%m-%d') if pub_date_obj else 'Unknown',
                        article_url,
                        abstract,
                        image_url,
                        content[:20000]  # 保留前20000字符
                    ])

                    # 增加计数
                    items_saved_count += 1

                    # 实时保存: 每10条保存一次
                    if items_saved_count % 10 == 0:
                        print(f"      [系统自动保存] 已新抓取 {items_saved_count} 条数据，正在写入文件...")
                        wb.save(OUTPUT_FILE)

                except Exception as e:
                    print(f"      处理文章出错: {e}")
                    continue

            # --- 翻页逻辑 ---
            if stop_topic_scraping:
                # 再次强调：如果是因为日期停止，这里直接跳出，不会执行下面的翻页查找
                break

            next_url = None

            # 策略 1: 查找 rel="next"
            next_btn = list_soup.find('a', attrs={"rel": "next"})
            if next_btn:
                next_url = next_btn.get('href')

            # 策略 2: 查找特定的 class 结构 (适配用户提供的HTML)
            if not next_url:
                # 查找 class="inline-block pv05" 并且 href 包含 'page'
                potential_btns = list_soup.find_all('a', class_='inline-block pv05')
                for btn in potential_btns:
                    href = btn.get('href')
                    if href and 'page' in href:
                        next_url = href
                        break

            # 策略 3: 强制构造 (如果按钮都找不到，尝试修改 URL 数字部分)
            if not next_url and current_list_url:
                # 提取当前页码
                page_match = re.search(r'/page/(\d+)/?$', current_list_url)
                if page_match:
                    current_page = int(page_match.group(1))
                    next_page = current_page + 1
                    # 替换页码: .../page/2/ -> .../page/3/
                    next_url = re.sub(r'/page/\d+/?$', f'/page/{next_page}/', current_list_url)
                else:
                    # 假设是第1页 (URL没有 /page/X)，构造第2页
                    clean_url = current_list_url.rstrip('/')
                    next_url = f"{clean_url}/page/2/"

                # 只有当前页确实有内容时，才值得尝试这个推断
                # (代码走到这里说明当前页刚抓完，还没被日期截断，说明值得试下一页)
                # print(f"    [翻页保底] 未找到按钮，尝试推断下一页 URL: {next_url}")

            if next_url:
                # 确保是绝对路径
                current_list_url = urljoin(BASE_URL, next_url)
            else:
                print("    没有下一页了 (无法构造)。")
                current_list_url = None

    # 循环结束后保存 Excel
    print("正在保存最终 Excel 文件...")
    try:
        wb.save(OUTPUT_FILE)
        print(f"任务完成！文件已保存为: {OUTPUT_FILE}")
    except Exception as e:
        print(f"保存 Excel 失败: {e}")


if __name__ == "__main__":
    main()
