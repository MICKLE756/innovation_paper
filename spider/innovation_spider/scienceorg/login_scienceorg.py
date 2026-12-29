# -*- coding: utf-8 -*-
"""
用已订阅的 Science.org 账号在本机 Chrome 里登录一次，导出 Netscape Cookie。

不覆盖 scienceorg_cookies.txt。成功时写到 scienceorg_cookies.login.txt，
由 refresh_scienceorg_cookie_daily.py 每天最多装入一次。

Windows 直接开有界面 Chrome；Linux 无 DISPLAY 时自动套 xvfb-run 虚拟显示器
（需先 apt install xvfb），没有 xvfb 则退回无界面模式（被 Cloudflare 拦的概率高）。

环境变量（放在项目 .env，不要写进代码）：
  SCIENCEORG_EMAIL / SCIENCEORG_PASSWORD
  代理与爬虫相同：SCIENCEORG_PROXY，否则 HTTPS_PROXY / HTTP_PROXY
  SCIENCEORG_PROXY=direct 表示 scienceorg 登录与复用检测直连，不继承公司代理
  SCIENCEORG_LOGIN_HEADED=1   默认有界面。无界面容易被 Cloudflare 拦住
  SCIENCEORG_LOGIN_MANUAL_WAIT=120  验证页总等待秒数（先自动点击，超时不改 Cookie 文件）
  SCIENCEORG_CHROME_PATH      自定义 Chrome/Chromium 路径（Linux 自动找 google-chrome/chromium）
"""
from __future__ import annotations

import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_SCRIPT_DIR)))
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_LOGIN_URL = "https://www.science.org/action/showLogin?uri=%2Fnews%2Fall-news"
_LIST_URL = "https://www.science.org/news/all-news"
_PROFILE_DIR = os.path.join(_SCRIPT_DIR, "browser_profile")


def staging_cookie_path() -> str:
    return os.path.join(_SCRIPT_DIR, "scienceorg_cookies.login.txt")


def _p(msg: str) -> None:
    print(_redact(msg), flush=True)


def _redact(msg: str) -> str:
    text = str(msg)
    for key in ("SCIENCEORG_PASSWORD", "SCIENCEORG_EMAIL"):
        secret = os.environ.get(key) or ""
        if secret:
            text = text.replace(secret, "***")
    return text


def _load_env_file() -> None:
    env_path = os.path.join(_ROOT, ".env")
    if not os.path.isfile(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


def _explicit_direct_proxy() -> bool:
    """SCIENCEORG_PROXY=direct/none/off/0：本站直连，不回落到公司 HTTPS_PROXY。"""
    return (os.environ.get("SCIENCEORG_PROXY") or "").strip().lower() in (
        "direct",
        "none",
        "off",
        "0",
    )


def _proxy_url() -> str:
    if _explicit_direct_proxy():
        return ""
    return (
        os.environ.get("SCIENCEORG_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("HTTP_PROXY")
        or ""
    ).strip()


def _playwright_proxy(url: str) -> dict:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if not parsed.hostname:
        return {"server": url}
    server = "%s://%s" % (parsed.scheme or "http", parsed.hostname)
    if parsed.port:
        server += ":%s" % parsed.port
    out = {"server": server}
    if parsed.username:
        out["username"] = parsed.username
    if parsed.password:
        out["password"] = parsed.password
    return out


def _user_agent() -> str:
    return (os.environ.get("SCIENCEORG_BROWSER_UA") or _DEFAULT_UA).strip()


def _headed() -> bool:
    return (os.environ.get("SCIENCEORG_LOGIN_HEADED") or "1").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _manual_wait_s() -> int:
    raw = (os.environ.get("SCIENCEORG_LOGIN_MANUAL_WAIT") or "120").strip()
    try:
        return max(15, int(raw))
    except ValueError:
        return 120


_AUTO_RUN_GRACE_S = 8
_RECLICK_INTERVAL_S = 10


def _cookie_names(cookies: list) -> list[str]:
    names = []
    for c in cookies or []:
        name = (c.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def _has_name(cookies: list, expected: str) -> bool:
    expected = expected.lower()
    return any((c.get("name") or "").lower() == expected for c in cookies or [])


def _relevant_cookies(cookies: list) -> list:
    kept = []
    for c in cookies or []:
        domain = (c.get("domain") or "").lower()
        if "science.org" in domain or "aaas.org" in domain:
            kept.append(c)
    return kept


def _write_netscape(cookies: list, path: str) -> None:
    lines = ["# Netscape HTTP Cookie File", ""]
    for c in cookies:
        name = (c.get("name") or "").strip()
        value = c.get("value")
        if not name or value is None:
            continue
        domain = (c.get("domain") or ".science.org").strip()
        flag = "TRUE" if domain.startswith(".") else "FALSE"
        cookie_path = c.get("path") or "/"
        secure = "TRUE" if c.get("secure") else "FALSE"
        try:
            expires = int(c.get("expires") or 0)
        except (TypeError, ValueError):
            expires = 0
        if expires < 0:
            expires = 0
        lines.append(
            "\t".join([domain, flag, cookie_path, secure, str(expires), name, str(value)])
        )
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def _html_has_paywall(html: str) -> bool:
    low = " ".join((html or "").lower().split())
    if "reached your limit" in low and "free news" in low:
        return True
    if "thank you for reading news from" in low and "subscribe" in low:
        return True
    if "free news stories in the past 30 days" in low:
        return True
    return False


class _BrowserGone(RuntimeError):
    """Chrome 窗口或 Playwright 连接已经断开。"""


def _is_gone_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return (
        "has been closed" in text
        or "target closed" in text
        or "browser has been closed" in text
        or "connection closed" in text
    )


def _raise_if_gone(exc: BaseException) -> None:
    if isinstance(exc, _BrowserGone) or _is_gone_error(exc):
        raise _BrowserGone("页面或浏览器已关闭") from exc


def _debug_port() -> int:
    raw = (os.environ.get("SCIENCEORG_DEBUG_PORT") or "9333").strip() or "9333"
    try:
        return int(raw)
    except ValueError:
        return 9333


def _cdp_endpoint(port: int) -> str:
    return "http://127.0.0.1:%s" % port


def _cdp_ready(port: int) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(_cdp_endpoint(port) + "/json/version", timeout=2) as resp:
            resp.read(64)
        return True
    except Exception:
        return False


def _cloudflare_pending(page) -> bool:
    try:
        if page is None or page.is_closed():
            raise _BrowserGone("页面已关闭")
        title = (page.title() or "").lower()
    except _BrowserGone:
        raise
    except Exception as e:
        _raise_if_gone(e)
        title = ""
    if "just a moment" in title or "请稍候" in title or "attention required" in title:
        return True
    try:
        html = (page.content() or "")[:6000].lower()
    except _BrowserGone:
        raise
    except Exception as e:
        _raise_if_gone(e)
        html = ""
    markers = (
        "cf-challenge",
        "just a moment",
        "enable javascript and cookies",
        "checking your browser",
        "cf-turnstile",
        "verifying you are human",
        "正在进行安全验证",
        "请验证您是真人",
    )
    return any(m in html for m in markers)


def _human_click(page, box, left_bias: bool = False) -> None:
    """分段移动后再按下。验证框点左侧勾选位置，普通按钮点中心。"""
    if left_bias:
        x = box["x"] + min(28, box["width"] / 2)
    else:
        x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2
    page.mouse.move(
        x + random.uniform(-60, -15),
        y + random.uniform(-50, -10),
        steps=random.randint(8, 16),
    )
    page.wait_for_timeout(random.randint(80, 220))
    page.mouse.move(x, y, steps=random.randint(6, 14))
    page.wait_for_timeout(random.randint(60, 200))
    page.mouse.down()
    page.wait_for_timeout(random.randint(40, 90))
    page.mouse.up()


def _click_cf_checkbox(page) -> bool:
    for sel in ("text=请验证您是真人", "text=Verify you are human", "text=确认您是真人"):
        try:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible():
                box = loc.first.bounding_box()
                if box and box["width"] >= 20 and box["height"] >= 10:
                    _human_click(page, box, left_bias=True)
                    return True
        except Exception as e:
            _raise_if_gone(e)
            continue
    selectors = (
        "#XWAst9",
        "[id^='cf-chl-widget']",
        "iframe[src*='challenges.cloudflare.com']",
        "iframe[src*='turnstile']",
        "iframe[title*='Cloudflare']",
        "iframe[title*='Widget']",
    )
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if not loc.count() or not loc.first.is_visible():
                continue
            box = loc.first.bounding_box()
            if not box or box["width"] < 20 or box["height"] < 20:
                continue
            _human_click(page, box, left_bias=True)
            return True
        except Exception as e:
            _raise_if_gone(e)
            continue
    for frame in _frames(page):
        url = ""
        try:
            url = (frame.url or "").lower()
        except Exception as e:
            _raise_if_gone(e)
            url = ""
        if "challenges.cloudflare.com" not in url and "turnstile" not in url:
            continue
        for sel in ("input[type='checkbox']", "label"):
            try:
                loc = frame.locator(sel)
                if loc.count():
                    loc.first.click(timeout=3000)
                    return True
            except Exception as e:
                _raise_if_gone(e)
                continue
    return False


def _save_login_snapshot(page, stem: str) -> None:
    os.makedirs(_PROFILE_DIR, exist_ok=True)
    try:
        page.screenshot(path=os.path.join(_PROFILE_DIR, stem + ".png"), full_page=True)
    except Exception:
        pass
    try:
        with open(os.path.join(_PROFILE_DIR, stem + ".html"), "w", encoding="utf-8") as f:
            f.write(page.content())
    except Exception:
        pass


def _wait_past_cloudflare(page, timeout_s: int) -> None:
    deadline = time.time() + timeout_s
    start = time.time()
    next_click_at = start + _AUTO_RUN_GRACE_S
    refreshed = False
    while time.time() < deadline:
        if not _cloudflare_pending(page):
            return
        now = time.time()
        if now >= next_click_at:
            if _click_cf_checkbox(page):
                _p("已自动点击人机验证框")
            next_click_at = now + _RECLICK_INTERVAL_S
        if not refreshed and now - start > timeout_s / 2:
            try:
                link = page.locator("text=刷新此页面")
                if link.count() and link.first.is_visible():
                    link.first.click(timeout=3000)
                    refreshed = True
                    next_click_at = time.time() + _AUTO_RUN_GRACE_S
                    _p("验证耗时过长，已刷新页面")
            except _BrowserGone:
                raise
            except Exception:
                pass
        try:
            page.wait_for_timeout(2000)
        except Exception as e:
            _raise_if_gone(e)
            raise
    _save_login_snapshot(page, "last_login_page")
    raise TimeoutError("Cloudflare 验证页未结束")


def _dismiss_consent(page) -> None:
    selectors = (
        "#onetrust-accept-btn-handler",
        "button:has-text('Accept All')",
        "button:has-text('Accept all')",
        "button:has-text('Accept')",
    )
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible():
                loc.first.click(timeout=3000)
                page.wait_for_timeout(500)
                return
        except Exception:
            continue


_EMAIL_SEL = (
    "input[name='username'], input#username, input[name='login'], "
    "input[name='email'], input[type='email'], #login"
)
_PASSWORD_SEL = "input[name='password'], input[type='password']"


def _frames(page):
    try:
        return list(page.frames)
    except Exception:
        return [page.main_frame]


def _first_visible(page, selector: str):
    for frame in _frames(page):
        try:
            loc = frame.locator(selector)
            count = min(loc.count(), 8)
        except Exception:
            continue
        for i in range(count):
            item = loc.nth(i)
            try:
                if not item.is_visible():
                    continue
                box = item.bounding_box()
                if not box or box["width"] < 2 or box["height"] < 2:
                    continue
                return frame, item
            except Exception:
                continue
    return None, None


def _password_visible(page) -> bool:
    _frame, box = _first_visible(page, _PASSWORD_SEL)
    return box is not None


def _email_visible(page) -> bool:
    _frame, box = _first_visible(page, _EMAIL_SEL)
    return box is not None


def _click_first(page, selectors) -> bool:
    for sel in selectors:
        frame, box = _first_visible(page, sel)
        if box is None:
            continue
        try:
            box.click(timeout=5000)
            return True
        except Exception:
            continue
    return False


def _describe_login_page(page) -> None:
    try:
        title = page.title() or ""
    except Exception:
        title = ""
    try:
        url = page.url or ""
    except Exception:
        url = ""
    _p("登录页标题: %s" % title[:120])
    _p("登录页地址: %s" % url[:180])
    try:
        names = page.eval_on_selector_all(
            "input, button",
            """els => els.slice(0, 30).map(e => (e.tagName||'') + '|' + (e.name||'') + '|' + (e.type||'') + '|' + (e.id||''))""",
        )
    except Exception:
        names = []
    if names:
        _p("页面控件: %s" % "; ".join(str(x)[:80] for x in names[:12]))
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        html_path = os.path.join(_PROFILE_DIR, "last_login_page.html")
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(page.content())
        _p("已保存登录页 HTML 供排查（不含密码）")
    except Exception as e:
        _p("保存登录页失败: %s" % _redact(e)[:120])


def _fill_login(page, email: str, password: str) -> None:
    _frame, email_box = _first_visible(page, _EMAIL_SEL)
    if email_box is None:
        email_box = page.locator(_EMAIL_SEL).first
        email_box.wait_for(state="visible", timeout=20000)
    email_box.fill(email)
    if not _password_visible(page):
        _click_first(
            page,
            (
                "button[name='action']",
                "button:has-text('Continue')",
                "button:has-text('Next')",
                "button:has-text('Sign in')",
                "button[type='submit']",
            ),
        )
        deadline = time.time() + 20
        while time.time() < deadline and not _password_visible(page):
            page.wait_for_timeout(500)
    _frame, password_box = _first_visible(page, _PASSWORD_SEL)
    if password_box is None:
        raise RuntimeError("填入邮箱后没有出现密码框")
    password_box.fill(password)
    try:
        remember_frame, remember = _first_visible(page, "input[name='remember'], input#remember")
        if remember is not None and not remember.is_checked():
            remember.check(timeout=3000)
    except Exception:
        pass
    submitted = _click_first(
        page,
        (
            "button[name='action']",
            "button:has-text('Continue')",
            "button:has-text('Log in')",
            "button:has-text('Log In')",
            "button:has-text('Sign in')",
            "button:has-text('Sign In')",
            "button[type='submit']",
        ),
    )
    if not submitted:
        try:
            password_box.press("Enter", timeout=5000)
        except Exception:
            page.keyboard.press("Enter")
    try:
        page.wait_for_load_state("domcontentloaded", timeout=60000)
    except Exception:
        pass
    page.wait_for_timeout(2000)


def _article_links(page) -> list[str]:
    try:
        hrefs = page.eval_on_selector_all(
            "a[href]",
            """els => els.map(e => e.href || '')""",
        )
    except Exception:
        return []
    out = []
    for href in hrefs or []:
        if not isinstance(href, str) or "science.org" not in href:
            continue
        clean = href.split("#")[0].split("?")[0]
        low = clean.lower()
        if any(part in low for part in (
            "/news/all-news", "/news/scienceinsider", "/news/features", "/news/donate",
            "/action/", "/subscribe", "/account",
        )):
            continue
        if "/content/article/" in low or "/news/" in low:
            if clean not in out:
                out.append(clean)
        if len(out) >= 5:
            break
    return out


def _probe_fulltext(page) -> str:
    page.goto(_LIST_URL, wait_until="domcontentloaded", timeout=120000)
    _wait_past_cloudflare(page, 90)
    _dismiss_consent(page)
    try:
        page.wait_for_selector("a[href*='/content/article/']", timeout=15000)
    except Exception:
        pass
    links = _article_links(page)
    if not links:
        try:
            _p("列表页标题: %s" % (page.title() or "")[:120])
            _p("列表页地址: %s" % (page.url or "")[:180])
        except Exception:
            pass
        _save_login_snapshot(page, "last_list_page")
        _p("新闻列表里没有可探测的文章链接")
        return ""
    for url in links[:3]:
        _p("探测正文: %s" % url[:90])
        page.goto(url, wait_until="domcontentloaded", timeout=120000)
        _wait_past_cloudflare(page, 90)
        try:
            html = page.content()
        except Exception:
            html = ""
        if _html_has_paywall(html):
            _p("这篇仍是免费额度墙，换下一篇")
            continue
        try:
            text = page.inner_text("article, main")
        except Exception:
            text = ""
        text = " ".join((text or "").split())
        if len(text) >= 800:
            _p("正文探测通过（约 %s 字符）" % len(text))
            return url
        _p("这篇正文偏短（%s 字符），换下一篇" % len(text))
    return ""


def _chrome_path() -> str:
    env_path = (os.environ.get("SCIENCEORG_CHROME_PATH") or "").strip()
    if env_path and os.path.isfile(env_path):
        return env_path
    if os.name == "nt":
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.join(
                os.environ.get("LOCALAPPDATA") or "",
                r"Google\Chrome\Application\chrome.exe",
            ),
        ]
        for path in candidates:
            if path and os.path.isfile(path):
                return path
        return ""
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        path = shutil.which(name)
        if path:
            return path
    mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if os.path.isfile(mac):
        return mac
    return ""


def _kill_profile_chrome() -> None:
    """杀掉占用 browser_profile 的 Chrome。Windows 用 PowerShell，Linux/macOS 用 pkill。"""
    if os.name == "nt":
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                "Where-Object { $_.CommandLine -like '*browser_profile*' } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }",
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        try:
            subprocess.run(
                ["pkill", "-f", "user-data-dir=%s" % _PROFILE_DIR],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            pass
    time.sleep(0.5)


def _maybe_reset_profile() -> None:
    flag = (os.environ.get("SCIENCEORG_LOGIN_RESET_PROFILE") or "").strip().lower()
    if flag not in ("1", "true", "yes", "on"):
        return
    _kill_profile_chrome()
    if os.path.isdir(_PROFILE_DIR):
        shutil.rmtree(_PROFILE_DIR, ignore_errors=True)


def _mark_profile_exited_cleanly() -> None:
    """上次若是被强制结束，Chrome 会停在「要恢复页面吗」。启动前改成正常退出。"""
    path = os.path.join(_PROFILE_DIR, "Default", "Preferences")
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return
    new = text.replace('"exit_type":"Crashed"', '"exit_type":"Normal"', 1)
    if '"exited_cleanly":false' in new:
        new = new.replace('"exited_cleanly":false', '"exited_cleanly":true', 1)
    elif '"exit_type":"Normal"' in new and '"exited_cleanly"' not in new:
        new = new.replace(
            '"exit_type":"Normal"',
            '"exit_type":"Normal","exited_cleanly":true',
            1,
        )
    if new == text:
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new)
    os.replace(tmp, path)


def _launch(playwright, proxy: str, headed: bool):
    """启动本机 Chrome，再让 Playwright 连上。不走 Playwright 自带的自动化启动，否则 Cloudflare 会停在验证页。"""
    _maybe_reset_profile()
    _kill_profile_chrome()
    _mark_profile_exited_cleanly()
    if os.name != "nt":
        # Linux 下 Chrome 异常退出会留 Singleton* 锁文件，导致下次启动即退出
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            try:
                os.remove(os.path.join(_PROFILE_DIR, name))
            except OSError:
                pass
    chrome = _chrome_path()
    if not chrome:
        raise RuntimeError(
            "未找到本机 Chrome/Chromium，请安装或设 SCIENCEORG_CHROME_PATH 指定路径"
        )
    port = _debug_port()
    os.makedirs(_PROFILE_DIR, exist_ok=True)
    # 不加 --disable-blink-features=AutomationControlled：
    # 本函数是自启动真实 Chrome（非 Playwright launch），navigator.webdriver 本来就是 false，
    # 该开关只会触发"不受支持的命令行标记"黄条，反成一个可见异常信号。
    args = [
        chrome,
        "--user-data-dir=%s" % _PROFILE_DIR,
        "--remote-debugging-port=%s" % port,
        "--no-first-run",
        "--no-default-browser-check",
        "--hide-crash-restore-bubble",
        "--window-size=1366,900",
    ]
    if os.name != "nt":
        # 服务器/root 容器下不加 --no-sandbox 会启动即崩；/dev/shm 太小也会崩
        args += ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
    if not headed:
        args.append("--headless=new")
    if proxy:
        args.append("--proxy-server=%s" % proxy)
    elif _explicit_direct_proxy():
        # 独立 profile 的 Chrome 会继承系统代理；直连标记必须显式关掉
        args.append("--no-proxy-server")
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 30
    last_err = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("Chrome 启动后立即退出，调试端口 %s" % port)
        if _cdp_ready(port):
            break
        last_err = "调试端口未响应"
        time.sleep(0.4)
    else:
        proc.terminate()
        raise RuntimeError("Chrome 调试端口未就绪: %s" % _redact(last_err)[:160])
    try:
        context = _attach_cdp(playwright, port)
    except Exception:
        proc.terminate()
        raise
    return context, proc


def _without_local_proxy(fn):
    """连本机调试端口时不走公司代理。"""
    saved_proxy = {}
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        if key in os.environ:
            saved_proxy[key] = os.environ.pop(key)
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    os.environ["no_proxy"] = "127.0.0.1,localhost"
    try:
        return fn()
    finally:
        os.environ.update(saved_proxy)


def _attach_cdp(playwright, port: int):
    endpoint = _cdp_endpoint(port)

    def connect():
        return playwright.chromium.connect_over_cdp(endpoint)

    browser = _without_local_proxy(connect)
    return browser.contexts[0] if browser.contexts else browser.new_context()


def _pick_page(context):
    try:
        pages = list(context.pages)
    except Exception as e:
        _raise_if_gone(e)
        raise
    for page in pages:
        try:
            if not page.is_closed():
                return page
        except Exception as e:
            _raise_if_gone(e)
            continue
    try:
        return context.new_page()
    except Exception as e:
        _raise_if_gone(e)
        raise


def _read_cookies(context) -> list:
    try:
        return _relevant_cookies(context.cookies())
    except Exception as e:
        _raise_if_gone(e)
        raise


def _close_browser(context, proc) -> None:
    browser = None
    try:
        if context is not None:
            browser = context.browser
    except Exception:
        browser = None
    try:
        if browser is not None:
            browser.close()
        elif context is not None:
            context.close()
    except Exception:
        pass
    if proc is None:
        return
    try:
        proc.wait(timeout=8)
        return
    except Exception:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _remember_http_profile(user_agent: str, impersonate: str) -> None:
    if user_agent:
        with open(os.path.join(_SCRIPT_DIR, "scienceorg_browser_ua.txt"), "w", encoding="utf-8") as f:
            f.write(user_agent.strip() + "\n")
    if impersonate:
        with open(os.path.join(_SCRIPT_DIR, "scienceorg_impersonate.txt"), "w", encoding="utf-8") as f:
            f.write(impersonate.strip() + "\n")


def _http_can_read(url: str, cookies: list, proxy: str, user_agent: str) -> str:
    """返回爬虫能复用的 impersonate 名称。失败返回空字符串。"""
    try:
        from curl_cffi import requests as creq
    except ImportError:
        _p("未安装 curl_cffi，跳过 HTTP 复用检查")
        return "chrome146"
    header = "; ".join(
        "%s=%s" % (c.get("name"), c.get("value"))
        for c in cookies
        if c.get("name") and c.get("value") is not None
    )
    proxies = {"http": proxy, "https": proxy} if proxy else None
    major = ""
    match = re.search(r"Chrome/(\d+)", user_agent or "")
    if match:
        major = match.group(1)
    sec_ch = ""
    if major:
        sec_ch = '"Google Chrome";v="%s", "Chromium";v="%s", "Not_A Brand";v="24"' % (major, major)
    ua_low = (user_agent or "").lower()
    if "windows" in ua_low:
        sec_platform = '"Windows"'
    elif "mac os" in ua_low or "macintosh" in ua_low:
        sec_platform = '"macOS"'
    elif "linux" in ua_low:
        sec_platform = '"Linux"'
    else:
        sec_platform = '"Windows"'
    for impersonate in ("chrome146", "chrome150", "chrome142", "chrome136"):
        headers = {"Cookie": header, "Accept": "text/html"}
        if user_agent:
            headers["User-Agent"] = user_agent
        if sec_ch:
            headers["Sec-Ch-Ua"] = sec_ch
            headers["Sec-Ch-Ua-Mobile"] = "?0"
            headers["Sec-Ch-Ua-Platform"] = sec_platform
        try:
            resp = creq.get(
                url,
                headers=headers,
                impersonate=impersonate,
                proxies=proxies,
                timeout=40,
            )
        except Exception as e:
            _p("HTTP 复用检查 %s 失败: %s" % (impersonate, _redact(e)[:120]))
            continue
        html = resp.text or ""
        low = html.lower()
        if _html_has_paywall(html) or "verifying you are human" in low or "正在进行安全验证" in html:
            _p("HTTP 复用检查 %s 仍是验证页或额度墙，状态 %s" % (impersonate, resp.status_code))
            continue
        text = re.sub(r"(?is)<script[\s\S]*?</script>", " ", html)
        text = re.sub(r"(?is)<style[\s\S]*?</style>", " ", text)
        text = re.sub(r"(?is)<[^>]+>", " ", text)
        text = " ".join(text.split())
        if resp.status_code == 200 and len(text) >= 800:
            _p("HTTP 复用检查通过：%s，正文约 %s 字符" % (impersonate, len(text)))
            return impersonate
        _p("HTTP 复用检查 %s 未通过，状态 %s，正文约 %s 字符" % (impersonate, resp.status_code, len(text)))
    return ""


def _export_login_cookies(context, page, proxy: str, dest: str) -> int:
    """读到 AUTO_SIGNIN 和 cf_clearance，并且正文探测通过，才写入登录 Cookie 文件。"""
    cookies = _read_cookies(context)
    names = _cookie_names(cookies)
    _p("当前 Cookie 名字: %s" % ", ".join(names))
    low_page = ""
    try:
        low_page = " ".join(page.inner_text("body").lower().split())[:1500]
    except Exception as e:
        _raise_if_gone(e)
    if "invalid email or password" in low_page or "password you entered" in low_page:
        _p("登录被站点拒绝")
        return 1
    if not _has_name(cookies, "AUTO_SIGNIN"):
        _p("提交后仍没有 AUTO_SIGNIN，登录未完成")
        return 1
    article_url = _probe_fulltext(page)
    if not article_url:
        _p("登录 Cookie 已拿到，但正文探测未通过，不写入新文件")
        return 1
    cookies = _read_cookies(context)
    if not any(n.lower() in ("cf_clearance", "__cf_bm") for n in _cookie_names(cookies)):
        _p("缺少 cf_clearance/__cf_bm，不写入新文件")
        return 1
    browser_ua = ""
    try:
        browser_ua = page.evaluate("() => navigator.userAgent") or ""
    except Exception as e:
        _raise_if_gone(e)
        browser_ua = ""
    impersonate = _http_can_read(article_url, cookies, proxy, browser_ua)
    if not impersonate:
        _p("浏览器能看全文，但爬虫复用 Cookie 失败，不写入新文件")
        return 1
    _remember_http_profile(browser_ua, impersonate)
    _write_netscape(cookies, dest)
    _p("已导出登录 Cookie → %s（%s 项，含 AUTO_SIGNIN）" % (dest, len(cookies)))
    return 0


def _run_login(context, proxy: str, dest: str, email: str, password: str) -> int:
    page = _pick_page(context)
    try:
        page.keyboard.press("Escape")
    except Exception as e:
        _raise_if_gone(e)
    page.goto(_LOGIN_URL, wait_until="domcontentloaded", timeout=120000)
    _wait_past_cloudflare(page, _manual_wait_s())
    _dismiss_consent(page)

    deadline = time.time() + _manual_wait_s()
    while time.time() < deadline:
        cookies = _read_cookies(context)
        if _has_name(cookies, "AUTO_SIGNIN"):
            _p("浏览器里已有登录 Cookie")
            break
        if _password_visible(page) or _email_visible(page):
            _p("提交登录表单")
            _fill_login(page, email, password)
            _wait_past_cloudflare(page, 60)
            back = time.time() + 40
            while time.time() < back:
                if _has_name(_read_cookies(context), "AUTO_SIGNIN"):
                    break
                page_url = ""
                try:
                    page_url = page.url or ""
                except Exception as e:
                    _raise_if_gone(e)
                if "science.org" in page_url and "identity.aaas.org" not in page_url:
                    break
                try:
                    page.wait_for_timeout(1000)
                except Exception as e:
                    _raise_if_gone(e)
                    raise
            break
        _click_first(
            page,
            (
                "a:has-text('Sign in')",
                "a:has-text('Sign In')",
                "button:has-text('Sign in')",
                "button:has-text('Log in')",
            ),
        )
        try:
            page.wait_for_timeout(2000)
        except Exception as e:
            _raise_if_gone(e)
            raise
    else:
        _describe_login_page(page)
        _p("等待登录框超时。请确认验证码已完成，或稍后重试")
        return 1

    return _export_login_cookies(context, page, proxy, dest)


def _chrome_still_running(proc) -> bool:
    return proc is not None and proc.poll() is None and _cdp_ready(_debug_port())


def _login_with_browser(proxy: str, headed: bool, dest: str) -> int:
    from playwright.sync_api import sync_playwright

    email = (os.environ.get("SCIENCEORG_EMAIL") or "").strip()
    password = (os.environ.get("SCIENCEORG_PASSWORD") or "").strip()
    with sync_playwright() as playwright:
        context, proc = None, None
        reconnect_left = 1
        relaunch_left = 1
        try:
            while True:
                if context is None:
                    context, proc = _launch(playwright, proxy, headed)
                try:
                    return _run_login(context, proxy, dest, email, password)
                except Exception as e:
                    if not isinstance(e, _BrowserGone) and not _is_gone_error(e):
                        raise
                    _p("浏览器连接中断: %s" % _redact(e)[:160])
                    if _chrome_still_running(proc) and reconnect_left > 0:
                        reconnect_left -= 1
                        _p("浏览器已断开，正在重新连接")
                        try:
                            context = _attach_cdp(playwright, _debug_port())
                            continue
                        except Exception as reconnect_err:
                            _p("重新连接失败: %s" % _redact(reconnect_err)[:160])
                    if relaunch_left > 0:
                        relaunch_left -= 1
                        _p("Chrome 已退出，保留 browser_profile 后重新启动一次")
                        _close_browser(context, proc)
                        context, proc = None, None
                        continue
                    _p("无法恢复浏览器，不改 Cookie 文件")
                    return 1
        finally:
            _close_browser(context, proc)


def _maybe_reexec_under_xvfb() -> int | None:
    """Linux 无 DISPLAY 时，若有 xvfb-run 就在虚拟显示器下重跑本脚本。

    有界面 Chrome 比无界面更不容易被 Cloudflare 拦，所以 Linux 服务器上优先套 xvfb。
    返回 None 表示不需要包装；否则返回包装子进程的退出码。
    """
    if os.name == "nt":
        return None
    if (os.environ.get("DISPLAY") or "").strip():
        return None
    if os.environ.get("_SCIENCEORG_XVFB_WRAP") == "1":
        return None
    if not _headed():
        return None
    xvfb = shutil.which("xvfb-run")
    if not xvfb:
        return None
    _p("无 DISPLAY，改用 xvfb-run 虚拟显示器运行有界面 Chrome…")
    env = os.environ.copy()
    env["_SCIENCEORG_XVFB_WRAP"] = "1"
    return subprocess.call(
        [xvfb, "-a", sys.executable, os.path.abspath(__file__)], env=env
    )


def login_and_export() -> int:
    email = (os.environ.get("SCIENCEORG_EMAIL") or "").strip()
    password = (os.environ.get("SCIENCEORG_PASSWORD") or "").strip()
    if not email or not password:
        _p("未配置 SCIENCEORG_EMAIL / SCIENCEORG_PASSWORD，不改 Cookie 文件")
        return 1
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        _p("未安装 playwright。请执行: pip install playwright")
        return 1

    proxy = _proxy_url()
    headed = _headed()
    if headed and os.name != "nt" and not (os.environ.get("DISPLAY") or "").strip():
        _p("无图形环境且未找到 xvfb-run，自动改用无界面模式")
        _p("  无界面被 Cloudflare 拦的概率高，建议: sudo apt install xvfb")
        headed = False
    if _explicit_direct_proxy():
        proxy_label = "直连"
    elif proxy:
        proxy_label = "已配置"
    else:
        proxy_label = "未配置"
    _p("开始登录 Science.org（有界面=%s，代理=%s）" % ("是" if headed else "否", proxy_label))
    if headed:
        _p("如弹出验证码，脚本会先自动点击；超时后不改现有 Cookie")

    saved_proxy = {}
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        if key in os.environ:
            saved_proxy[key] = os.environ.pop(key)
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    os.environ["no_proxy"] = "127.0.0.1,localhost"
    try:
        return _login_with_browser(proxy, headed, staging_cookie_path())
    finally:
        os.environ.update(saved_proxy)


def main() -> int:
    _load_env_file()
    wrapped = _maybe_reexec_under_xvfb()
    if wrapped is not None:
        return wrapped
    try:
        return login_and_export()
    except Exception as e:
        _p("登录过程失败: %s" % _redact(e)[:300])
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
