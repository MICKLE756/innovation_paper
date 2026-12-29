import requests
from bs4 import BeautifulSoup
import csv
import json
import time
import random
from datetime import datetime, timedelta
from urllib.parse import urljoin
import re

try:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    OPENPYXL_AVAILABLE = True
except ImportError:
    OPENPYXL_AVAILABLE = False
    print("警告: openpyxl 未安装，将无法输出Excel文件")
    print("请运行: pip install openpyxl")

class QuantaMagazineMultiScraper:
    def __init__(self, start_date=None, end_date=None):
        """
        初始化爬虫
        :param start_date: 开始日期，格式 'YYYY-MM-DD' 或 datetime对象
        :param end_date: 结束日期，格式 'YYYY-MM-DD' 或 datetime对象
        """
        self.user_agents = [
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.1 Safari/605.1.15',
            'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        ]

        self.base_url = 'https://www.quantamagazine.org'
        self.articles_data = []

        # 日期范围设置
        self.start_date = self._parse_date(start_date) if start_date else None
        self.end_date = self._parse_date(end_date) if end_date else None

        # 支持的模块
        self.modules = {
            'physics': 'https://www.quantamagazine.org/physics/',
            'biology': 'https://www.quantamagazine.org/biology/',
            'mathematics': 'https://www.quantamagazine.org/mathematics/',
            'computer-science': 'https://www.quantamagazine.org/computer-science/'
        }

        # 增量保存设置
        self.auto_save_interval = 10  # 每10条自动保存一次
        self.auto_save_enabled = True  # 是否启用自动保存
        self.last_save_count = 0  # 上次保存时的文章数
        self.temp_filename = f'quanta_news_{datetime.now().strftime("%Y%m%d_%H%M")}_temp.json'

        print(f"日期过滤范围: {self.start_date if self.start_date else '不限'} 到 {self.end_date if self.end_date else '不限'}")
        print(f"增量保存: 每 {self.auto_save_interval} 条自动保存")

    def _parse_date(self, date_input):
        """解析日期输入"""
        if isinstance(date_input, datetime):
            return date_input
        elif isinstance(date_input, str):
            try:
                return datetime.strptime(date_input, '%Y-%m-%d')
            except ValueError:
                try:
                    return datetime.strptime(date_input, '%Y/%m/%d')
                except ValueError:
                    print(f"日期格式错误: {date_input}，应为 YYYY-MM-DD")
                    return None
        return None

    def _parse_article_date(self, date_str):
        """
        解析文章日期字符串
        示例: "November 25, 2024" 或 "2024年11月25日"
        """
        if not date_str:
            return None

        date_str = date_str.strip()

        # 尝试多种日期格式
        date_formats = [
            '%B %d, %Y',      # November 25, 2024
            '%b %d, %Y',      # Nov 25, 2024
            '%Y年%m月%d日',    # 2024年11月25日
            '%Y-%m-%d',       # 2024-11-25
            '%Y/%m/%d',       # 2024/11/25
        ]

        for fmt in date_formats:
            try:
                return datetime.strptime(date_str, fmt)
            except ValueError:
                continue

        # 如果都失败，尝试正则提取
        try:
            # 提取 "November 25, 2024" 类型
            match = re.search(r'([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})', date_str)
            if match:
                month_str, day_str, year_str = match.groups()
                date_obj = datetime.strptime(f"{month_str} {day_str}, {year_str}", '%B %d, %Y')
                return date_obj
        except:
            pass

        print(f"警告: 无法解析日期 '{date_str}'")
        return None

    def is_date_in_range(self, article_date):
        """检查文章日期是否在指定范围内"""
        if not article_date:
            return True  # 如果无法解析日期，默认包含

        if self.start_date and article_date < self.start_date:
            return False
        if self.end_date and article_date > self.end_date:
            return False

        return True

    def get_random_headers(self):
        """生成随机请求头"""
        return {
            'User-Agent': random.choice(self.user_agents),
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7',
            'Accept-Encoding': 'gzip, deflate, br',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'none',
            'Cache-Control': 'max-age=0',
        }

    def random_delay(self, min_delay=1, max_delay=3):
        """随机延迟"""
        time.sleep(random.uniform(min_delay, max_delay))

    def fetch_page(self, url, max_retries=3):
        """获取页面内容"""
        for attempt in range(max_retries):
            try:
                response = requests.get(
                    url,
                    headers=self.get_random_headers(),
                    timeout=15
                )
                response.raise_for_status()
                response.encoding = 'utf-8'
                return response.text
            except Exception as e:
                print(f"  请求失败 (尝试 {attempt + 1}/{max_retries}): {e}")
                if attempt < max_retries - 1:
                    self.random_delay(2, 5)
        return None

    def parse_list_page(self, html, module_name):
        """解析列表页，支持日期过滤"""
        soup = BeautifulSoup(html, 'lxml')
        articles = []
        filtered_count = 0
        should_continue = True  # 是否应该继续爬取下一页

        cards = soup.find_all('div', class_='card')

        for card in cards:
            article = {}

            # 标签
            tag_elem = card.find('a', class_='theme__text--underline')
            article['tag'] = tag_elem.get_text(strip=True) if tag_elem else ''

            # 标题和链接
            title_elem = card.find('h3', class_='card__title')
            if title_elem:
                link_elem = title_elem.find_parent('a')
                article['title'] = title_elem.get_text(strip=True)
                article['url'] = urljoin(self.base_url, link_elem['href']) if link_elem else ''
            else:
                continue

            # 作者
            author_elem = card.find('span', class_='byline__author')
            article['author'] = author_elem.get_text(strip=True) if author_elem else ''

            # 发布日期 - 关键：先提取日期用于过滤
            date_elem = card.find('div', class_='uppercase')
            date_str = ''
            if date_elem and 'gray9' in date_elem.get('class', []):
                date_str = date_elem.get_text(strip=True)

            article['publish_date_str'] = date_str
            article['publish_date_obj'] = self._parse_article_date(date_str)

            # 日期过滤 - 如果文章日期超出范围，标记并统计
            if not self.is_date_in_range(article['publish_date_obj']):
                filtered_count += 1
                # 如果有开始日期限制，且当前文章早于开始日期，说明后续文章都会更早，可以停止
                if self.start_date and article['publish_date_obj'] and article['publish_date_obj'] < self.start_date:
                    should_continue = False
                    print(f"    → 文章日期 {date_str} 早于起始日期，停止该模块爬取")
                continue

            # 摘要
            excerpt_elem = card.find('div', class_='card__excerpt')
            article['summary'] = excerpt_elem.get_text(strip=True) if excerpt_elem else ''

            # 模块名称
            article['module'] = module_name

            articles.append(article)

        # 查找下一页链接 - 优化版本，支持多种识别方式
        next_page = None
        if should_continue:
            # 方式1: 查找包含 'inline-block' 类的 <a> 标签
            pagination_links = soup.find_all('a', class_='inline-block')

            for link in pagination_links:
                # 检查是否包含 'Next' 或 '下一个' 文本
                link_text = link.get_text(strip=True)
                if 'Next' in link_text or 'next' in link_text.lower() or '下一个' in link_text or '下一页' in link_text:
                    href = link.get('href', '')
                    if href:
                        next_page = urljoin(self.base_url, href)
                        # 提取页码用于日志
                        page_match = re.search(r'/page/(\d+)/', next_page)
                        if page_match:
                            print(f"    → 发现下一页: page/{page_match.group(1)}/")
                        break

            # 方式2: 如果方式1失败，尝试直接查找包含 /page/ 的链接
            if not next_page:
                all_links = soup.find_all('a', href=re.compile(r'/page/\d+/'))
                if all_links:
                    # 找到页码最大的链接
                    max_page_num = 0
                    max_page_link = None
                    for link in all_links:
                        href = link.get('href', '')
                        page_match = re.search(r'/page/(\d+)/', href)
                        if page_match:
                            page_num = int(page_match.group(1))
                            if page_num > max_page_num:
                                max_page_num = page_num
                                max_page_link = href

                    if max_page_link:
                        next_page = urljoin(self.base_url, max_page_link)
                        print(f"    → 发现下一页: page/{max_page_num}/")

        if filtered_count > 0:
            print(f"    过滤了 {filtered_count} 篇不在日期范围内的文章")

        return articles, next_page, should_continue

    def parse_detail_page(self, html, url):
        """解析详情页"""
        soup = BeautifulSoup(html, 'lxml')
        detail = {}

        # 正文内容
        content_div = soup.find('div', class_='post__content')
        if content_div:
            paragraphs = content_div.find_all('p')
            detail['content'] = '\n\n'.join([p.get_text(strip=True) for p in paragraphs])
        else:
            detail['content'] = ''

        # 提取图片
        images = []
        if content_div:
            img_tags = content_div.find_all('img')
            for img in img_tags:
                img_url = img.get('src', '')
                img_alt = img.get('alt', '')
                if img_url:
                    images.append({
                        'url': urljoin(self.base_url, img_url),
                        'alt': img_alt
                    })
        detail['images'] = images

        # 文章头部图片
        hero_image = soup.find('div', class_='relative w-auto')
        if hero_image:
            hero_img = hero_image.find('img')
            if hero_img and hero_img.get('src'):
                detail['hero_image'] = urljoin(self.base_url, hero_img['src'])

        return detail

    def _auto_save(self, force=False):
        """
        自动保存功能 - 每N条保存一次
        :param force: 强制保存，忽略间隔检查
        """
        if not self.auto_save_enabled and not force:
            return

        current_count = len(self.articles_data)

        # 检查是否需要保存
        if force or (current_count > 0 and current_count % self.auto_save_interval == 0 and current_count != self.last_save_count):
            print(f"\n{'='*60}")
            print(f"📦 增量保存中... (已爬取 {current_count} 篇)")
            print(f"{'='*60}")

            # 保存为JSON（最快）
            data_to_save = []
            for article in self.articles_data:
                article_copy = article.copy()
                if 'publish_date_obj' in article_copy and article_copy['publish_date_obj']:
                    article_copy['publish_date_obj'] = article_copy['publish_date_obj'].strftime('%Y-%m-%d')
                data_to_save.append(article_copy)

            try:
                with open(self.temp_filename, 'w', encoding='utf-8') as f:
                    json.dump(data_to_save, f, ensure_ascii=False, indent=2)

                print(f"✓ 已保存至: {self.temp_filename}")
                print(f"{'='*60}\n")

                self.last_save_count = current_count
            except Exception as e:
                print(f"✗ 自动保存失败: {e}\n")

    def scrape_module(self, module_name, start_url, max_pages=5):
        """爬取单个模块"""
        print(f"\n{'='*60}")
        print(f"开始爬取模块: {module_name.upper()}")
        print(f"起始URL: {start_url}")
        print(f"{'='*60}\n")

        current_url = start_url
        page_count = 0
        module_articles = []

        while current_url and page_count < max_pages:
            page_count += 1
            print(f"[{module_name}] 第 {page_count} 页: {current_url}")

            html = self.fetch_page(current_url)
            if not html:
                print("  ✗ 无法获取页面")
                break

            articles, next_page, should_continue = self.parse_list_page(html, module_name)
            print(f"  ✓ 找到 {len(articles)} 篇符合条件的文章")

            # 爬取详情
            for idx, article in enumerate(articles, 1):
                print(f"    [{idx}/{len(articles)}] {article['title'][:45]}...")

                if article['url']:
                    self.random_delay(1, 2)
                    detail_html = self.fetch_page(article['url'])

                    if detail_html:
                        detail = self.parse_detail_page(detail_html, article['url'])
                        article.update(detail)
                        print(f"        ✓ 获取正文 ({len(article.get('content', ''))} 字符)")
                    else:
                        print(f"        ✗ 详情页失败")

                module_articles.append(article)
                self.articles_data.append(article)

                # 检查是否需要自动保存
                self._auto_save()

            # 判断是否继续
            if not should_continue:
                print(f"  → 已到达日期范围边界，停止爬取该模块")
                break

            current_url = next_page
            if current_url:
                print(f"  → 准备进入下一页...\n")
                self.random_delay(2, 4)
            else:
                print(f"  → 已到达最后一页")

        print(f"\n[{module_name}] 模块完成，共获取 {len(module_articles)} 篇文章\n")
        return module_articles

    def scrape_all_modules(self, modules_to_scrape=None, max_pages_per_module=5):
        """
        爬取多个模块
        :param modules_to_scrape: 要爬取的模块列表，如 ['physics', 'biology']，None表示全部
        :param max_pages_per_module: 每个模块最多爬取的页数
        """
        if modules_to_scrape is None:
            modules_to_scrape = list(self.modules.keys())

        print(f"\n{'#'*60}")
        print(f"开始多模块爬取任务")
        print(f"目标模块: {', '.join(modules_to_scrape)}")
        print(f"每模块最多 {max_pages_per_module} 页")
        print(f"{'#'*60}")

        for module_name in modules_to_scrape:
            if module_name not in self.modules:
                print(f"警告: 模块 '{module_name}' 不存在，跳过")
                continue

            module_url = self.modules[module_name]
            self.scrape_module(module_name, module_url, max_pages_per_module)

            # 模块间更长延迟
            if module_name != modules_to_scrape[-1]:
                print(f"休息 5-8 秒后继续下一模块...\n")
                self.random_delay(5, 8)

        # 最后强制保存一次
        self._auto_save(force=True)

        print(f"\n{'#'*60}")
        print(f"所有模块爬取完成!")
        print(f"总计获取 {len(self.articles_data)} 篇文章")

        # 按模块统计
        module_stats = {}
        for article in self.articles_data:
            module = article.get('module', 'unknown')
            module_stats[module] = module_stats.get(module, 0) + 1

        print(f"\n模块统计:")
        for module, count in module_stats.items():
            print(f"  - {module}: {count} 篇")
        print(f"{'#'*60}\n")

        return self.articles_data

    def save_to_csv(self, filename='quanta_articles_multi.csv'):
        """保存为CSV"""
        if not self.articles_data:
            print("没有数据可保存")
            return

        with open(filename, 'w', newline='', encoding='utf-8-sig') as f:
            fieldnames = ['module', 'tag', 'title', 'author', 'publish_date_str',
                         'url', 'summary', 'content', 'hero_image']
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction='ignore')

            writer.writeheader()
            for article in self.articles_data:
                article_copy = article.copy()
                # 移除不需要的字段
                article_copy.pop('images', None)
                article_copy.pop('publish_date_obj', None)
                writer.writerow(article_copy)

        print(f"✓ CSV已保存: {filename}")

    def save_to_json(self, filename='quanta_articles_multi.json'):
        """保存为JSON"""
        if not self.articles_data:
            print("没有数据可保存")
            return

        # 处理日期对象以便JSON序列化
        data_to_save = []
        for article in self.articles_data:
            article_copy = article.copy()
            if 'publish_date_obj' in article_copy and article_copy['publish_date_obj']:
                article_copy['publish_date_obj'] = article_copy['publish_date_obj'].strftime('%Y-%m-%d')
            data_to_save.append(article_copy)

        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(data_to_save, f, ensure_ascii=False, indent=2)

        print(f"✓ JSON已保存: {filename}")

    def save_to_excel(self, filename='quanta_articles_multi.xlsx'):
        """
        保存为Excel格式
        包含基本信息表和详情表
        """
        if not OPENPYXL_AVAILABLE:
            print("✗ 无法保存Excel: openpyxl 未安装")
            print("请运行: pip install openpyxl")
            return

        if not self.articles_data:
            print("没有数据可保存")
            return

        try:
            wb = Workbook()
            wb.remove(wb.active)  # 移除默认sheet

            # ========== Sheet 1: 文章摘要 ==========
            ws_summary = wb.create_sheet('文章摘要', 0)

            # 设置列宽
            ws_summary.column_dimensions['A'].width = 15
            ws_summary.column_dimensions['B'].width = 12
            ws_summary.column_dimensions['C'].width = 35
            ws_summary.column_dimensions['D'].width = 15
            ws_summary.column_dimensions['E'].width = 18
            ws_summary.column_dimensions['F'].width = 50

            # 定义样式
            header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
            header_font = Font(bold=True, color="FFFFFF", size=11)
            border = Border(
                left=Side(style='thin'),
                right=Side(style='thin'),
                top=Side(style='thin'),
                bottom=Side(style='thin')
            )
            center_alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            left_alignment = Alignment(horizontal='left', vertical='center', wrap_text=True)

            # 写入表头
            headers = ['模块', '标签', '标题', '作者', '发布日期', '摘要']
            for col_idx, header in enumerate(headers, start=1):
                cell = ws_summary.cell(row=1, column=col_idx, value=header)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = center_alignment
                cell.border = border

            # 写入数据
            for row_idx, article in enumerate(self.articles_data, start=2):
                ws_summary.cell(row=row_idx, column=1, value=article.get('module', ''))
                ws_summary.cell(row=row_idx, column=2, value=article.get('tag', ''))
                ws_summary.cell(row=row_idx, column=3, value=article.get('title', ''))
                ws_summary.cell(row=row_idx, column=4, value=article.get('author', ''))
                ws_summary.cell(row=row_idx, column=5, value=article.get('publish_date_str', ''))
                ws_summary.cell(row=row_idx, column=6, value=article.get('summary', ''))

                # 应用样式
                for col_idx in range(1, 7):
                    cell = ws_summary.cell(row=row_idx, column=col_idx)
                    cell.border = border
                    cell.alignment = left_alignment if col_idx >= 3 else center_alignment

            # 冻结表头
            ws_summary.freeze_panes = 'A2'

            # ========== Sheet 2: 文章详情 ==========
            ws_detail = wb.create_sheet('文章详情', 1)

            # 设置列宽
            ws_detail.column_dimensions['A'].width = 12
            ws_detail.column_dimensions['B'].width = 40
            ws_detail.column_dimensions['C'].width = 20
            ws_detail.column_dimensions['D'].width = 80

            # 写入表头
            detail_headers = ['序号', '标题', '发布日期', '正文内容']
            for col_idx, header in enumerate(detail_headers, start=1):
                cell = ws_detail.cell(row=1, column=col_idx, value=header)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = center_alignment
                cell.border = border

            # 写入数据
            for row_idx, article in enumerate(self.articles_data, start=2):
                ws_detail.cell(row=row_idx, column=1, value=row_idx - 1)
                ws_detail.cell(row=row_idx, column=2, value=article.get('title', ''))
                ws_detail.cell(row=row_idx, column=3, value=article.get('publish_date_str', ''))
                ws_detail.cell(row=row_idx, column=4, value=article.get('content', ''))

                # 应用样式
                for col_idx in range(1, 5):
                    cell = ws_detail.cell(row=row_idx, column=col_idx)
                    cell.border = border
                    if col_idx == 1 or col_idx == 3:
                        cell.alignment = center_alignment
                    else:
                        cell.alignment = left_alignment

                # 调整行高以显示完整内容
                ws_detail.row_dimensions[row_idx].height = 60

            # 冻结表头
            ws_detail.freeze_panes = 'A2'

            # ========== Sheet 3: 统计信息 ==========
            ws_stats = wb.create_sheet('统计信息', 2)

            # 模块统计
            module_stats = {}
            for article in self.articles_data:
                module = article.get('module', '未分类')
                module_stats[module] = module_stats.get(module, 0) + 1

            # 标签统计
            tag_stats = {}
            for article in self.articles_data:
                tag = article.get('tag', '未分类')
                if tag:
                    tag_stats[tag] = tag_stats.get(tag, 0) + 1

            # 设置列宽
            ws_stats.column_dimensions['A'].width = 20
            ws_stats.column_dimensions['B'].width = 15

            # 写入模块统计
            row = 1
            title_cell = ws_stats.cell(row=row, column=1, value='模块统计')
            title_cell.font = Font(bold=True, size=12, color="FFFFFF")
            title_cell.fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")

            row = 2
            ws_stats.cell(row=row, column=1, value='模块').font = Font(bold=True)
            ws_stats.cell(row=row, column=2, value='数量').font = Font(bold=True)

            row = 3
            for module, count in sorted(module_stats.items()):
                ws_stats.cell(row=row, column=1, value=module)
                ws_stats.cell(row=row, column=2, value=count)
                row += 1

            # 总数
            row += 1
            ws_stats.cell(row=row, column=1, value='总计').font = Font(bold=True)
            ws_stats.cell(row=row, column=2, value=len(self.articles_data)).font = Font(bold=True)

            # 写入标签统计
            row += 3
            title_cell = ws_stats.cell(row=row, column=1, value='标签统计 (TOP 10)')
            title_cell.font = Font(bold=True, size=12, color="FFFFFF")
            title_cell.fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")

            row = row + 1
            ws_stats.cell(row=row, column=1, value='标签').font = Font(bold=True)
            ws_stats.cell(row=row, column=2, value='频次').font = Font(bold=True)

            row = row + 1
            for tag, count in sorted(tag_stats.items(), key=lambda x: x[1], reverse=True)[:10]:
                ws_stats.cell(row=row, column=1, value=tag)
                ws_stats.cell(row=row, column=2, value=count)
                row += 1

            # 保存文件
            wb.save(filename)
            print(f"✓ Excel已保存: {filename}")
            print(f"  - 包含3个Sheet:")
            print(f"    1. 文章摘要 ({len(self.articles_data)} 篇)")
            print(f"    2. 文章详情 (含完整正文)")
            print(f"    3. 统计信息 (模块和标签分析)")

        except Exception as e:
            print(f"✗ 保存Excel失败: {e}")
            print(f"  请确保安装了openpyxl: pip install openpyxl")


# ================== 使用示例 ==================

if __name__ == '__main__':
    # ======== 配置区域 ========
    # 在这里设置您的爬取参数

    START_DATE = '2025-01-01'  # 起始日期（格式: YYYY-MM-DD）
    END_DATE = '2025-12-01'    # 结束日期（格式: YYYY-MM-DD）

    # 如果不需要日期限制，可以设置为 None
    # START_DATE = None
    # END_DATE = None

    MODULES = ['physics', 'biology', 'mathematics', 'computer-science']
    MAX_PAGES = 100  # 最大页数（实际由日期范围控制）

    # ==========================

    print("\n" + "="*60)
    print("Quanta Magazine 多模块爬虫")
    print("="*60)

    # 创建爬虫实例
    scraper = QuantaMagazineMultiScraper(
        start_date=START_DATE,
        end_date=END_DATE
    )

    # 开始爬取
    scraper.scrape_all_modules(
        modules_to_scrape=MODULES,
        max_pages_per_module=MAX_PAGES
    )

    # 保存数据
    timestamp = datetime.now().strftime('%Y%m%d_%H%M')
    scraper.save_to_csv(f'quanta_news_{timestamp}.csv')
    scraper.save_to_json(f'quanta_news_{timestamp}.json')
    scraper.save_to_excel(f'quanta_news_{timestamp}.xlsx')

    # 完成提示
    print("\n" + "="*60)
    print("✅ 爬取任务完成!")
    print("="*60)
    date_info = f"{START_DATE} 至 {END_DATE}" if START_DATE and END_DATE else "不限日期"
    print(f"- 日期范围: {date_info}")
    print(f"- 每爬取10篇文章自动保存一次")
    print(f"- 临时文件: {scraper.temp_filename}")
    print(f"- 最终生成3种格式: CSV、JSON、Excel")
    print(f"- Excel包含3个Sheet: 摘要、详情、统计")
    print(f"- 自动翻页直到日期超出范围或无更多页面")
    print("="*60)
