# InfoPaper

科技资讯 + 学术论文的自动采集与清洗系统。纯 requests（Science.org 另用 Playwright 登录），适合无图形界面的服务器。

1. **采集**：12+ 海外站点 → Excel（人工核查）+ MySQL 源表
2. **清洗**：本地 TF-IDF 去重 → GPT 判定相关性、翻译标题 → 写入 middle 表
3. **交付**：`relevant=1` 镜像同步到 final 表，供下游读取
4. **通知**：采集完成后按源表新增行数发 SMTP 日报（服务器 crontab 用）


| 子系统    | 目录                          | 内容                                     |
| ------ | --------------------------- | -------------------------------------- |
| 创新资讯采集 | `spider/innovation_spider/` | 7 站爬虫（含两个至上）+ 资讯公共模块            |
| 论文采集   | `spider/papers_spider/`     | 5 站爬虫 + 预印本（arXiv / bioRxiv / medRxiv） |
| 清洗     | `clean_v1/`                 | 去重 + GPT 打分，资讯/论文对称                    |
| 每日流水线  | `scheduler/`                | 建库、并发爬取、清洗、final 同步、Windows 定时入口       |


本机工作库是 `aiot_agent_backup`（流水线只写这里）。`.env` 里的业务库 `aiot_agent_yjm_backup` **永不改写**。

---



## 目录结构

```text
inforpaper_20261019/
├── README.md                         # 本文档
├── requirements.txt
├── .env                              # GPT / MySQL / SMTP / 采集参数（全项目共用）
├── spider_crawl_report_email.py      # 采集统计日报（Linux crontab 用）
│
├── scheduler/                        # 每日定时流水线
│   ├── daily_scheduled_run.py        # 常驻值守：到点触发日常爬取
│   ├── daily_crawl_pipeline.py       # 生产并发管线：爬取 + 清洗 + final 同步
│   ├── daily_pipeline.py             # 爬虫清单 + 去重清洗编排
│   ├── daily_log.py                  # 按日追加 logs/YYYY-MM-DD.log
│   └── sync_final.py                 # middle relevant=1 → final 镜像同步
│
├── spider/
│   ├── innovation_spider/
│   │   ├── common/                   # env / config / rows / mysql
│   │   ├── arstechnica/ engadget/ techcrunch/ technode/ theverge/ 2firsts/
│   │   └── scienceorg/               # Cloudflare + Cookie，见该目录说明
│   └── papers_spider/
│       ├── common/                   # bootstrap / html
│       ├── common_paper_v2.py
│       ├── nature/ phyorg/ quantamagazine/ scientific_american/ ieee_spectrum/
│       └── preprint/                 # arXiv / bioRxiv / medRxiv 全文抓取
│
├── clean_v1/
│   ├── common_openai_env.py          # OpenAI 客户端工厂（AIMP 网关 / 代理 / gpt-5 参数）
│   ├── v2_score.py                   # 调用 clean_pipeline_v2，不按站点改道
│   ├── innovation_cleaning/          # dedup → v2 资讯规则 → middle
│   └── paper_cleaning/               # dedup → v2 论文规则（含预印本）→ middle
│
├── tests/                            # 只读探测，不写 Excel / MySQL
├── docs/work_log.md                  # 改动记录
├── output/                           # Excel；每日流水线写 output/daily/
└── logs/                             # 按日日志
```

---



## 数据流

```text
站点 *_v2.py / preprint/crawl.py
        │
        ▼
Excel（增量合并） + 源表
  aiot_spider_innovation / aiot_spider_paper
        │
        ▼
clean_v1/*_dedup.py          本地 TF-IDF，重复项打标，不送 GPT
        │
        ▼
innovation_clean               v2 资讯规则判定 relevant → 翻译标题
paper_clean                   v2 论文规则判定 relevant → 翻译标题
                              （含 arxiv / biorxiv / medrxiv）
        │
        ▼
middle_v1
  aiot_spider_innovation_middle_v1
  aiot_spider_paper_middle_v1
        │
        ▼
scheduler/sync_final.py  同步 relevant=1（新增 / 更新 / 删除）→ INSERT/UPDATE *_final
        │
        ▼
final（下游读取）
  aiot_spider_innovation_final
  aiot_spider_paper_final
```


| 表                                              | 作用                                                           | 写入方                                            |
| ---------------------------------------------- | ------------------------------------------------------------ | ---------------------------------------------- |
| `aiot_spider_innovation` / `aiot_spider_paper` | 源表，未清洗                                                       | 各站爬虫（`INSERT IGNORE`，键 = website + detail_url） |
| `*_middle_v1`                                  | 去重标记 + relevant 判定；结构与旧版 `*_middle` 一致（17 列），GPT 分数/note 不落库 | dedup / clean                                  |
| `*_final`                                      | relevant=1 镜像，结构与 `*_middle` 一致                              | `sync_final.py`                                |


连接走 `INNOVATION_MYSQL_*`（论文侧 `PAPER_MYSQL_*` 未设则回落资讯侧）。界面展示字段：标题、外链、来源、摘要（如有）。不爬图片。

---



## 环境配置

Python 建议用 conda 环境 `infopaper`（本机：`C:\Software\miniconda3\envs\infopaper\python.exe`）。

```bash
pip install -r requirements.txt -i https://pypi.org/simple/
```

在**项目根** `.env` 配置（不要把 Key 提交进 git）：

```bash
# GPT（公司 AIMP 网关时 OPENAI_BASE_URL 不要加 /v1，并设 OPENAI_SKIP_PROXY=1）
OPENAI_API_KEY=your-api-key
OPENAI_BASE_URL=https://your-gateway
INNOVATION_GPT_MODEL_FILTER=gpt-5.6-terra
INNOVATION_GPT_MODEL_TRANSLATE=gpt-5.6-terra
PAPER_GPT_MODEL_FILTER=gpt-5.6-terra
PAPER_GPT_MODEL_TRANSLATE=gpt-5.6-terra

# MySQL（.env 填业务库；每日流水线会覆盖成工作库 aiot_agent_backup）
INNOVATION_MYSQL_HOST=127.0.0.1
INNOVATION_MYSQL_PORT=3306
INNOVATION_MYSQL_USER=root
INNOVATION_MYSQL_PASSWORD=
INNOVATION_MYSQL_DATABASE=aiot_agent_yjm_backup

# 采集窗口（END_DATE 留空=当天）
INNOVATION_START_DATE=2025-01-01
INNOVATION_SKIP_SOURCE=mysql          # excel / mysql / both
INNOVATION_FULL_BACKFILL=0

# 邮件（Linux 日报用）
REPORT_EMAIL_TO=your@email.com
REPORT_EMAIL_FROM=your@email.com
SMTP_HOST=smtp.qq.com
SMTP_PORT=465
SMTP_USER=your@email.com
SMTP_PASSWORD=your-smtp-auth-code     # QQ 邮箱是授权码，不是登录密码
```

站点级覆盖（`站点覆盖 > INNOVATION_ 全局 > 脚本默认`）：


| 站点           | 前缀             |
| ------------ | -------------- |
| Ars Technica | `ARSTECH_*`    |
| Engadget     | `ENGADGET_*`   |
| TechCrunch   | `TC_*`         |
| TechNode     | `TECHNODE_*`   |
| The Verge    | `VERGE_*`      |
| Science.org  | `SCIENCEORG_*` |


示例：`ARSTECH_START_DATE=2025-06-01`。

证书：Windows 可装 `truststore`；企业代理报错时设 `INNOVATION_SSL_CA_BUNDLE=企业根证书.pem`。仅内网调试才可临时 `INNOVATION_SSL_VERIFY=0`。

---



## 运行方式

工作目录一律是**项目根**。

### 本机每日流水线（常驻进程）

开一个终端，保持不关。进程自己睡到每天 **22:00**，先准备 Science.org Cookie，再爬昨天和今天。今天已经过了 22:00 就等到明天，不会立刻再爬一轮。已入库 URL 靠 `INSERT IGNORE` 跳过。

```powershell
python scheduler\daily_scheduled_run.py --at 22:00 --days 2 --workers 4
```

关掉窗口、重启或休眠后循环停止，需要再执行一次。电脑要保持开机且不睡眠。

```bash
# 立刻按日期窗口回爬（不等待；生产管线手动跑）
python scheduler/daily_crawl_pipeline.py --init-only
python scheduler/daily_crawl_pipeline.py --days 2 --workers 5
python scheduler/daily_crawl_pipeline.py --skip-spider --only paper

# 只同步 final
python scheduler/sync_final.py --database aiot_agent_backup
```

本机有透明加密：Cursor 写出的 `.bat` / `.ps1` 落盘即密文，cmd / PowerShell 跑不了。Python 是授信进程，流水线本身不受影响。

### 手动跑单站

```bash
python spider/innovation_spider/arstechnica/arstechnica_v2.py
python spider/papers_spider/nature/nature_v2.py
```



### 只跑清洗

```bash
cd clean_v1/innovation_cleaning && python run.py all
cd clean_v1/paper_cleaning && python run_paper.py all
```

`run.py` / `run_paper.py` 子命令：`check` / `init` / `test` / `all` / `dedup` / `clean`。正确顺序永远是先 dedup 再 clean。

### Linux 服务器（crontab + 总脚本）

`start_all.sh` 是要执行的脚本，`crontab` 是定时规则，不要写混。

`/root/start_all.sh` 示例（按实际改 `PY` / `BASE_*`）：

```bash
#!/bin/bash
set -euo pipefail
PY="/root/anaconda3/envs/spider/bin/python3"
LOG="/var/log/spider_cron.log"
BASE_INFO="/home/appusr/smoore/information"
BASE_PAPER="/home/appusr/smoore/paper"

run() {
  local dir="$1"
  local script="$2"
  echo "[$(date '+%F %T')] START ${dir}/${script}" >> "${LOG}"
  (cd "${dir}" && "${PY}" "${script}" >> "${LOG}" 2>&1) &
}

run "${BASE_INFO}/arstechnica" "arstechnica_v2.py"
run "${BASE_INFO}/engadget" "engadget_v2.py"
run "${BASE_INFO}/techcrunch" "techcrunch_v2.py"
run "${BASE_INFO}/technode" "technode_v2.py"
run "${BASE_INFO}/theverge" "verge_v2.py"

run "${BASE_PAPER}/nature" "nature_v2.py"
run "${BASE_PAPER}/phyorg" "phyorg_v2.py"
run "${BASE_PAPER}/quantamagazine" "quantamagazine_v2.py"
run "${BASE_PAPER}/scientific_american" "scientific_american_v2.py"

MARKER="/var/log/spider_run_started.txt"
date '+%F %T' > "${MARKER}"
wait
echo "[$(date '+%F %T')] ALL DONE" >> "${LOG}"

REPORT_PY="/home/appusr/smoore/spider_crawl_report_email.py"
if [ -f "${REPORT_PY}" ]; then
  echo "[$(date '+%F %T')] SEND crawl report email" >> "${LOG}"
  "${PY}" "${REPORT_PY}" --marker-file "${MARKER}" >> "${LOG}" 2>&1 || true
fi
```

```bash
chmod +x /root/start_all.sh
/root/start_all.sh
tail -n 50 /var/log/spider_cron.log

crontab -e
# 每天 22:00
0 22 * * * /root/start_all.sh
```

临时调试单个站点：

```bash
cd /home/appusr/smoore/information/engadget
nohup /root/anaconda3/envs/spider/bin/python3 engadget_v2.py >> app.log 2>&1 &
ps aux | grep python | grep -v grep
```

服务器上的部署路径可能仍是 `information/` + `paper/`（Science.org 爬虫在资讯目录）。`ieee_spectrum` 已实现，未列入上述定时清单，按需启用。

---



## 采集子系统

资讯公共代码在 `spider/innovation_spider/common/`，站点用 `from common import rows as com / config as cfg / mysql as inno_db`。


| 模块                 | 职责                                                     |
| ------------------ | ------------------------------------------------------ |
| `common/env.py`    | 自实现 .env 解析，不覆盖已有环境变量                                  |
| `common/config.py` | 日期、输出文件、去重来源、历史补采；`END_DATE` 空则取当天                     |
| `common/rows.py`   | 统一 Excel 列、发布时间（北京时间）、增量合并、`fetch_html`（429 / 证书）、批量落盘 |
| `common/mysql.py`  | 源表 `INSERT IGNORE`，中文列名映射为英文                           |


各站 `*_v2.py` 结构一致：加入 `sys.path` → 读配置 → 翻页直到窗口内文章收齐（带页数上限）→ Excel + MySQL。差异：

- **techcrunch / technode / nature / phyorg / ieee_spectrum / scienceorg**：RSS 或站点 XML
- **phyorg / scienceorg**：Cloudflare（`cloudscraper` / `curl-cffi`）
- **theverge / quantamagazine**：站点 JSON API
- **preprint**：arXiv HTML、bioRxiv `.full`、medRxiv `.full-text`

论文侧同构：`common/bootstrap.py` 启动时加载项目根 `.env`；`common_paper_v2.py` 统一列含期刊；批量落盘默认每 10 条。

---



## 清洗流水线

两侧对称，以资讯为例。生产走每日流水线即可；下面是单独调试入口。

```bash
python run.py check    # 依赖、.env、库连接、待处理条数
python run.py init     # 建 middle 表
python run.py test     # 小批：dedup 不写库 + clean 前 30 条
python run.py all      # 全量去重（写库）再打分
python run.py dedup    # 只去重（默认 dry-run，--write 才写库）
python run.py clean    # 只打分（--max-total 30 可小批）
```

**去重**（零 token）：title+summary 的 TF-IDF（1-2 gram）余弦相似度 ≥ 0.85 并查集聚类；每组留正文最长者，其余 `is_duplicate=1` 不送 GPT。`INNOVATION_DEDUP_ANCHOR_DAYS=N` 把最近 N 天代表当锚点，识别跨天重复。

**打分**：只处理「源表有、middle 没有」的代表。资讯走 `clean_pipeline_v2` 的资讯规则，论文（含 arxiv / biorxiv / medrxiv）走同一套论文规则，都不按站点名改道。相关行翻译标题。GPT 失败立即停，不写假数据。当天采集、去重、清洗写在同一份 `logs/YYYY-MM-DD.log`。

`preview_to_excel.py`：只读源表小批打分，导出 `preview_score_*.xlsx`，不写库。

---



## 公共模块



### `clean_v1/common_openai_env.py`

GPT 客户端唯一入口 `create_openai_client()`：

- AIMP 网关：识别 `aimp-gateway`，URL **不拼** `/v1`（拼了 404），且不走本地代理
- 代理：`OPENAI_PROXY` / `OPENAI_HTTP(S)_PROXY` → `HTTP_PROXY`；`OPENAI_SKIP_PROXY=1` 或网关场景清空代理
- gpt-5.x / o1 / o3：用 `max_completion_tokens`，不显式传 `temperature`



### `scheduler/sync_final.py`

按 `website + detail_url` 把 middle 的 `relevant=1` 镜像到 final：新行 INSERT、已有 UPDATE、不再 relevant 则 DELETE。流水线清洗后自动调用；失败只警告，不阻断。

### `spider_crawl_report_email.py`

统计两张源表的 `updated_at`（首次 INSERT 时间）。无数据站点标红，主题带 `⚠N站无数据`。

```bash
python spider_crawl_report_email.py --dry-run
python spider_crawl_report_email.py --hours 24
python spider_crawl_report_email.py --marker-file /var/log/spider_run_started.txt
```

QQ 邮箱：设置 → 账户 → 开启 SMTP，用授权码。

---



## [Science.org](http://Science.org)

完整排查见 `spider/innovation_spider/scienceorg/scienceorg_cloudflare_solution.md`。

最短路径：

1. Chrome 过验证码，导出 `scienceorg/scienceorg_cookies.txt`
2. `python check_scienceorg_cookie.py`
3. `SCIENCEORG_LIST_MODE=html python scienceorg_v2.py`

本机每日流水线会先跑 `refresh_scienceorg_cookie_daily.py`（有验证码时在弹出的浏览器里完成）。撞订阅墙时落摘要并打标 `订阅墙:摘要代正文`，不再整行丢弃。

Linux 可用包装脚本（需 FlareSolverr 在 22:00 前已启动）：

```bash
chmod +x /home/appusr/smoore/information/scienceorg/scienceorg_cron.sh
# crontab 中 scienceorg 一行改为：
0 22 * * * /home/appusr/smoore/information/scienceorg/scienceorg_cron.sh
```

脚本内设置 `SCIENCEORG_FLARESOLVERR_URL`、`SCIENCEORG_COOKIE_FILE`、`SCIENCEORG_LIST_MODE=html`，先刷新 Cookie 再跑爬虫。

---



## 注意事项

1. 爬虫对站点结构敏感。单站失败通常是改版或网络（企业代理 / 跨境），可参考 Science.org 排查思路。
2. docstring 若与代码不一致，以代码常量为准。
3. 精简单站部署最少只需 `requests` + 爬虫本体；全量依赖见根目录 `requirements.txt`。
4. `quantamagazine/` 下 `tab_pages.py`、`topics_page.py` 是旧单页脚本，已被 `quantamagazine_v2.py` 取代。
5. 过滤规则（提示词 / 分数门槛）仍可继续调优；改完用 `preview_to_excel.py` 或 `--skip-spider` 小批验证。

