# Science.org Cloudflare 采集解决方案

> 目录：`innovation/scienceorg/`  
> 主脚本：`scienceorg_v2.py`  
> 本文记录如何过 Cloudflare、常见报错与对应处理，避免遗忘。

---

## 1. 问题是什么

Science.org 列表页在 **Cloudflare** 后面。脚本若被拦截，会出现：

| 现象 | 含义 |
|------|------|
| HTTP **403** | 被 Cloudflare 拒绝 |
| 页面标题 **Just a moment...** | 验证/拦截页，不是新闻列表 |
| 正文 **Your IP has been blocked**、`membership@aaas.org` | **AAAS 封 IP**（比 Cloudflare 更严重，换 Cookie 通常无效） |
| 入库标题 **Science \| AAAS**、作者/摘要为空 | 抓到的是封禁占位页（脚本已过滤，勿手工当正常数据） |
| 只跑 **RSS**、`RSS 新增 0` | 无 Cookie 时退回 RSS（约 10 条），且库中 URL 已存在 |
| `test.py` 打印内容与浏览器不一致 | 脚本拿到的是验证页，不是浏览器里的列表页 |
| 乱码 `d` | 在 headers 里手写 `accept-encoding` 后 `requests` 未解压（见第 6 节） |

**脚本不能代替人工点验证码**。必须在浏览器里先通过验证，再配合正确 HTTP 客户端使用 Cookie。

---

## 2. 能不能「完全绕过」？

不能一劳永逸地「破解」Cloudflare。可行做法是：

1. **人在浏览器过验证** → 导出 Cookie  
2. **Python 用与浏览器相近的 TLS 指纹**（`curl_cffi`）+ Cookie 访问  
3. Cookie 过期后 **重新导出** 或用 **FlareSolverr / ScrapingBee** 刷新  

无 Cookie 时只能 **RSS 增量**（约 10 条最新），**不能** HTML 四栏目翻页补 2025 年至今历史。

---

## 3. IP 被封时怎么办？（与 Cloudflare 区别）

**Cloudflare**：过验证码 + 导出 `cf_clearance` 往往可恢复。  
**AAAS IP 封禁**：站点明确拒绝你的出口 IP，同一 IP 上即使用 FlareSolverr 刷新 Cookie **也常无效**。

推荐顺序：

1. **联系解封**：`membership@aaas.org`，说明机构/研究用途与服务器 IP，申请解除封禁。  
2. **换出口 IP**（最有效之一）  
   - 住宅或干净代理：`export SCIENCEORG_PROXY=http://用户:密码@host:port`  
   - 或换一台未被禁的 Linux/办公网机器跑采集  
3. **在未封禁 IP 的机器上** 浏览器过验证 → 导出 Cookie → **在同一网络**跑 `scienceorg_v2.py`（Cookie 与 IP 绑定，勿把 Windows Cookie 拷到已封禁的服务器）。  
4. **ScrapingBee**（付费，走第三方 IP）：`export SCIENCEORG_SCRAPINGBEE_KEY=...`  
5. **临时 RSS**：`export SCIENCEORG_LIST_MODE=rss`（约 10 条，**不能**补 2025 至今 HTML 全量）

验证：

```bash
python check_scienceorg_cookie.py
# 若提示「AAAS IP 封禁」，按上面处理，不要反复全量 HTML（会加重封禁）
```

---

## 4. 方案对比（按推荐顺序）

| 方案 | 是否需要 Cookie | 能否全量 HTML | 适用场景 |
|------|-----------------|---------------|----------|
| **A. Chrome Cookie + curl_cffi** | 要（文件） | 能 | 未封 IP 时日常，**首选** |
| **B. FlareSolverr** | 自动生成 | 能 | 未封 IP 的服务器定时刷新 Cookie |
| **C. ScrapingBee** | 不需要自己维护 | 能 | **IP 已封**、有预算时 |
| **D. 代理 SCIENCEORG_PROXY** | 视代理 IP | 能 | 数据中心 IP 被封时换住宅代理 |
| **E. RSS** | 不要 | 不能（仅 ~10 条） | 封禁期间维持少量增量 |

---

## 5. 方案 A：浏览器 Cookie + curl_cffi（推荐）

### 4.1 依赖

```bash
# 阿里云 http 源可能没有 curl-cffi，请用官方源
pip install curl-cffi -i https://pypi.org/simple/
```

或安装创新资讯依赖：

```bash
pip install -r requirements.txt -i https://pypi.org/simple/
```

### 4.2 导出 Cookie（二选一）

**方式 1：Cookie-Editor 扩展（推荐）**

1. Chrome 安装扩展 **Cookie-Editor**
2. 打开 https://www.science.org/news/all-news
3. 若有验证码 /「请稍候」，**在浏览器里手动完成**，直到能看到文章列表
4. 扩展 → **Export** → **Netscape** → 保存为：

   ```
   scienceorg/scienceorg_cookies.txt
   ```

**方式 2：F12 手动复制**

1. 同上，先过验证码
2. F12 → **Application** → **Cookies** → `https://www.science.org`
3. 复制为一行（分号分隔），**必须包含**：
   - `cf_clearance`
   - `__cf_bm`

   示例格式（值为示意）：

   ```
   cf_clearance=xxx; __cf_bm=yyy; ...
   ```

> 不要只从 Network 里复制部分 Cookie（常会漏 `cf_clearance`）。

### 4.3 验证 Cookie 是否有效

```bash
cd scienceorg
python check_scienceorg_cookie.py
```

- **通过**：显示 HTTP 200、非验证页  
- **失败**：仍 403 / Cloudflare 验证页 → 见第 7 节排错  

### 4.4 全量采集

**Windows：**

```cmd
cd scienceorg
set SCIENCEORG_LIST_MODE=html
python scienceorg_v2.py
```

**Linux：**

```bash
export SCIENCEORG_LIST_MODE=html
python3 scienceorg_v2.py
```

### 4.5 多机共用

把 `scienceorg_cookies.txt` 拷到各机器 **相同相对路径**（与 `scienceorg_v2.py` 同目录）。  
定时任务 **不必每次开 Docker**，只需在 Cookie 过期时重新导出或刷新。

### 4.6 环境变量（可选）

| 变量 | 说明 |
|------|------|
| `SCIENCEORG_COOKIE_FILE` | Cookie 文件路径（默认 `scienceorg_cookies.txt`） |
| `SCIENCEORG_COOKIE` | 一行 Cookie 字符串（覆盖文件） |
| `SCIENCEORG_LIST_MODE` | `html` / `rss` / `auto`（全量用 `html`） |
| `SCIENCEORG_BROWSER_UA` | 若只能用 Edge 过验证，粘贴 Edge 的 User-Agent |
| `INNOVATION_CURL_IMPERSONATE` | TLS 指纹，默认 `chrome131` |

---

## 5A. 每日自动登录 Cookie（定时任务用，Windows/Linux 通用）

每天开爬前由 `refresh_scienceorg_cookie_daily.py` 自动拿带登录态的 Cookie（`AUTO_SIGNIN`），
当天只换一次，重复执行直接跳过；`SCIENCEORG_COOKIE_DAILY_FORCE=1` 可强制再换。

链路：`.env` 配 `SCIENCEORG_EMAIL` / `SCIENCEORG_PASSWORD` → `login_scienceorg.py`
开本机 Chrome 登录 → 导出 `scienceorg_cookies.login.txt` → 装入 `scienceorg_cookies.txt`。

- **Windows**：直接开有界面 Chrome；弹验证码时在窗口里手动完成（默认等 120s）。
- **Linux**：自动找 `google-chrome`/`chromium`（可用 `SCIENCEORG_CHROME_PATH` 指定）；
  无 DISPLAY 时自动套 `xvfb-run` 虚拟显示器跑有界面 Chrome（先 `apt install xvfb` 和 Chrome），
  没有 xvfb 则退回无界面（被 Cloudflare 拦的概率高）。
- **登录失败兜底**：现有 `scienceorg_cookies.txt` 已不含 `AUTO_SIGNIN` 且配了
  `SCIENCEORG_FLARESOLVERR_URL` 时，自动用 FlareSolverr 匿名 Cookie 保底（仅保列表/摘要，
  订阅全文不可用；含登录态的文件绝不会被匿名覆盖，`SCIENCEORG_COOKIE_FALLBACK_FLARESOLVERR=0` 可关）。

手动跑一次验证：

```bash
cd spider/innovation_spider/scienceorg
python login_scienceorg.py            # 只导出到 .login.txt，不动爬虫用的文件
python refresh_scienceorg_cookie_daily.py  # 登录 + 装入 scienceorg_cookies.txt
python check_scienceorg_cookie.py     # 确认「结论：通过」
```

---

## 6. 方案 B：FlareSolverr（Linux 偶尔刷新）

适合服务器定时任务，**不是每次采集都要开 Docker**。

```bash
docker run -d --name flaresolverr -p 8191:8191 ghcr.io/flaresolverr/flaresolverr:latest

# Linux 必须用 export，不要用 Windows 的 set（set 在 Linux 里不会生效）
export SCIENCEORG_FLARESOLVERR_URL=http://127.0.0.1:8191
cd /home/appusr/smoore/information/scienceorg   # 按实际路径
python3 refresh_scienceorg_cookie.py
```

**常见错误**：在 Linux 上写了 `set SCIENCEORG_FLARESOLVERR_URL=...`，Python 读不到，会提示「未设置 SCIENCEORG_FLARESOLVERR_URL」。

**持久配置**（cron 也生效）：在 `innovation/.env` 增加一行：

```ini
SCIENCEORG_FLARESOLVERR_URL=http://127.0.0.1:8191
```

**检查 Docker 是否在跑**：

```bash
docker ps | grep flaresolverr
curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8191/
# 能连上一般不是 000
```

成功后使用生成的 `scienceorg_cookies.txt`，再：

```bash
export SCIENCEORG_LIST_MODE=html
python3 scienceorg_v2.py
```

主脚本在 HTTP 403 时也会尝试 FlareSolverr（若已配置 `SCIENCEORG_FLARESOLVERR_URL`）。

---

## 7. 方案 C：ScrapingBee（付费）

```bash
export SCIENCEORG_SCRAPINGBEE_KEY=你的API密钥
export SCIENCEORG_LIST_MODE=html
python3 scienceorg_v2.py
```

---

## 8. 方案 D：RSS（无 Cookie）

```bash
export SCIENCEORG_LIST_MODE=rss
python3 scienceorg_v2.py
```

- 无需 Cookie，RSS 直连约 **10 条**  
- **不能**补历史全量  

---

## 9. 日期范围说明（补录 vs 日常）

`scienceorg_v2.py` 中：

- `START_DATE = "2025-01-01"`：最早发稿日  
- `END_DATE = ""`（空）：**每次运行自动用当天**，不会锁死在某一天  

日志里「日期范围: 2025-01-01 至 2026-xx-xx」中的结束日是 **运行当天**，不是写死的截止日。  
日常定时任务 **不要** 长期设置 `SCIENCEORG_END_DATE`。

---

## 10. test.py 注意事项

1. **不要用 `requests.get` 测 Science.org 列表**  
   - TLS 指纹不像浏览器，易 403  
   - 应使用 `scienceorg_v2` 的 `do_get`（`curl_cffi`）或 `check_scienceorg_cookie.py`

2. **不要手写 `accept-encoding: gzip, br, ...`**  
   - 会导致 `requests` 不解压，`.text` 出现乱码  
   - 删掉该行，让库自动处理编码

3. **不要把 Cookie 硬编码进 test.py**  
   - 使用 `scienceorg_cookies.txt`，且须含 `cf_clearance`

4. 若打印 `<title>Just a moment...</title>`  
   - 说明仍是 Cloudflare 页，与浏览器看到的新闻列表不是同一页

---

## 11. 常见问题排错

| 情况 | 处理 |
|------|------|
| Cookie 文件有 16 项仍 403 | 用 **Chrome** 重新过验证并 **1 分钟内** 导出；勿用 Edge（或设 `SCIENCEORG_BROWSER_UA`） |
| 只有 RSS、无 HTML | 设 `SCIENCEORG_LIST_MODE=html` 且 Cookie 有效 |
| `curl_cffi` 未安装 | `pip install curl-cffi -i https://pypi.org/simple/` |
| 复制格式对吗仍失败 | 格式多半没问题，是 **指纹/过期** 问题，不是复制错 |
| Cookie 过期 | 浏览器重新过验证 → 再导出，或跑 `refresh_scienceorg_cookie.py` |
| 本页全重复、RSS 新增 0 | MySQL 已有大量 URL，属正常；全量补录看 HTML 模式是否真正 200 |

---

## 12. 相关文件

| 文件 | 作用 |
|------|------|
| `scienceorg_v2.py` | 主爬虫 |
| `scienceorg_cookies.txt` | Cookie（勿提交 Git） |
| `scienceorg_cookies.txt.example` | 示例说明 |
| `check_scienceorg_cookie.py` | 验证 Cookie |
| `refresh_scienceorg_cookie.py` | FlareSolverr 刷新 Cookie |
| `test.py` | 本地调试（建议配合 curl_cffi） |

---

## 13. 快速命令备忘

```bash
# 1. 验证 Cookie
python check_scienceorg_cookie.py

# 2. 全量 HTML 采集
set SCIENCEORG_LIST_MODE=html          # Windows
export SCIENCEORG_LIST_MODE=html       # Linux
python scienceorg_v2.py

# 3. 仅 RSS 增量（无 Cookie）
set SCIENCEORG_LIST_MODE=rss
python scienceorg_v2.py

# 4. FlareSolverr 刷新 Cookie
set SCIENCEORG_FLARESOLVERR_URL=http://127.0.0.1:8191
python refresh_scienceorg_cookie.py
```

---

*最后更新：与 `scienceorg_v2.py` 当前实现一致（curl_cffi + Cookie 文件 + FlareSolverr/ScrapingBee/RSS）。*
