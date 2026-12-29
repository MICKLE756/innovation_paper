# -*- coding: utf-8 -*-
"""
每天最多替换一次 scienceorg_cookies.txt，替换之后当天不再改这个文件。

爬虫 scienceorg_v2.py 默认不回写该文件。请在每天开爬之前跑本脚本。

来源（按顺序，用上一个就不再往后）：
  SCIENCEORG_EMAIL + SCIENCEORG_PASSWORD：本机 Chrome 登录后导出，保留 AUTO_SIGNIN。
    Windows 直接开有界面 Chrome；Linux 无 DISPLAY 时 login_scienceorg 会自动套
    xvfb-run（需先装 xvfb），没有 xvfb 则退回无界面模式。
    登录失败默认不改 scienceorg_cookies.txt；但若现有文件已不含 AUTO_SIGNIN
    （匿名或缺失），且配置了 SCIENCEORG_FLARESOLVERR_URL，会用 FlareSolverr
    匿名 Cookie 兜底保住列表/摘要抓取（SCIENCEORG_COOKIE_FALLBACK_FLARESOLVERR=0 可关）。
    含 AUTO_SIGNIN 的现有文件绝不会被匿名 Cookie 覆盖。
  SCIENCEORG_COOKIE_DAILY_SOURCE=浏览器导出的 Netscape 文件路径。
  都没有时，若配置了 SCIENCEORG_FLARESOLVERR_URL，才走 FlareSolverr。
    这种方式拿到的是匿名 Cookie，没有 AUTO_SIGNIN，全文仍会受免费篇数限制。

同一天重复执行会直接退出，不碰 scienceorg_cookies.txt。
强制当天再换一次：SCIENCEORG_COOKIE_DAILY_FORCE=1

现有 Cookie 还能用时跳过浏览器登录：
  文件含未过期 AUTO_SIGNIN，且 curl_cffi 实测列表页可读 → 不重新登录、不改文件。
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import time
from datetime import date

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import refresh_scienceorg_cookie as refresh  # noqa: E402


def _load_env_file() -> None:
    root = os.path.dirname(os.path.dirname(os.path.dirname(_SCRIPT_DIR)))
    env_path = os.path.join(root, ".env")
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


def _credentials_configured() -> bool:
    return bool((os.environ.get("SCIENCEORG_EMAIL") or "").strip()) and bool(
        (os.environ.get("SCIENCEORG_PASSWORD") or "").strip()
    )


def _stamp_path() -> str:
    return os.path.splitext(refresh._cookie_file_path())[0] + ".daily"


def _already_today() -> bool:
    path = _stamp_path()
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip() == date.today().isoformat()
    except Exception:
        return False


def _write_stamp() -> None:
    with open(_stamp_path(), "w", encoding="utf-8") as f:
        f.write(date.today().isoformat())


def _install_source_file(src: str, dest: str) -> None:
    if not os.path.isfile(src):
        raise FileNotFoundError(src)
    tmp = dest + ".tmp"
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)


def _current_cookie_has_login(dest: str) -> bool:
    """现有 Cookie 文件是否还带 AUTO_SIGNIN（登录态）。带就绝不拿匿名 Cookie 覆盖。"""
    try:
        with open(dest, "r", encoding="utf-8", errors="replace") as f:
            return "AUTO_SIGNIN" in f.read()
    except OSError:
        return False


def _flaresolverr_fallback_enabled() -> bool:
    return (
        (os.environ.get("SCIENCEORG_COOKIE_FALLBACK_FLARESOLVERR") or "1").strip().lower()
        in ("1", "true", "yes", "on")
    )


def _parse_cookie_file(path: str) -> list[dict]:
    """读取 Netscape Cookie 文件。"""
    cookies: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return cookies
    for line in lines:
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 7:
            continue
        cookies.append({
            "name": parts[5].strip(),
            "value": parts[6].strip(),
            "expires": parts[4].strip(),
        })
    return cookies


def _auto_signin_alive(cookies: list[dict]) -> bool:
    now = time.time()
    for c in cookies:
        if (c.get("name") or "").lower() != "auto_signin":
            continue
        try:
            expires = int(c.get("expires") or 0)
        except ValueError:
            expires = 0
        return expires <= 0 or expires > now
    return False


def _cookie_still_usable(dest: str) -> bool:
    """AUTO_SIGNIN 未过期，且用现有 Cookie 能读到列表页。"""
    if not os.path.isfile(dest):
        return False
    cookies = _parse_cookie_file(dest)
    if not _auto_signin_alive(cookies):
        return False
    if importlib.util.find_spec("curl_cffi") is None:
        return False
    import login_scienceorg

    ua = ""
    ua_path = os.path.join(_SCRIPT_DIR, "scienceorg_browser_ua.txt")
    if os.path.isfile(ua_path):
        with open(ua_path, "r", encoding="utf-8") as f:
            ua = f.read().strip()
    print("现有 Cookie 仍含 AUTO_SIGNIN，实测列表页是否可读…", flush=True)
    ok = login_scienceorg._http_can_read(
        "https://www.science.org/news/all-news?pageSize=5&startPage=0",
        cookies,
        login_scienceorg._proxy_url(),
        ua,
    )
    return bool(ok)


def main() -> int:
    _load_env_file()
    force = (os.environ.get("SCIENCEORG_COOKIE_DAILY_FORCE") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )
    dest = refresh._cookie_file_path()
    if _already_today() and not force:
        print("今日已更换过 Cookie，保持 %s 不变" % dest, flush=True)
        return 0

    if not force and _cookie_still_usable(dest):
        print("现有 Cookie 校验通过，跳过今日浏览器登录，不改 %s" % dest, flush=True)
        return 0

    if _credentials_configured():
        import login_scienceorg

        print("今日首次更换：浏览器登录并导出 Cookie", flush=True)
        rc = login_scienceorg.main()
        if rc != 0:
            print("登录失败，不改现有 %s" % dest, flush=True)
            if _flaresolverr_fallback_enabled() and refresh._flaresolverr_url():
                if _current_cookie_has_login(dest):
                    print(
                        "现有 Cookie 含 AUTO_SIGNIN，可能仍有效；跳过 FlareSolverr 兜底以免降级",
                        flush=True,
                    )
                else:
                    print(
                        "兜底：用 FlareSolverr 刷新匿名 Cookie（无 AUTO_SIGNIN，订阅全文不可用）",
                        flush=True,
                    )
                    frc = refresh.refresh_via_flaresolverr()
                    if frc == 0:
                        _write_stamp()
                        print(
                            "已写入匿名 Cookie 保底；恢复订阅全文请重跑本脚本"
                            "（SCIENCEORG_COOKIE_DAILY_FORCE=1）",
                            flush=True,
                        )
                    return frc
            return rc
        _install_source_file(login_scienceorg.staging_cookie_path(), dest)
        _write_stamp()
        print("已装入登录 Cookie，当天爬取请勿再改该文件", flush=True)
        return 0

    source = (os.environ.get("SCIENCEORG_COOKIE_DAILY_SOURCE") or "").strip()
    if source:
        print("从每日来源安装 Cookie → %s" % dest, flush=True)
        _install_source_file(source, dest)
        _write_stamp()
        print("已更换，当天爬取请勿再改该文件", flush=True)
        return 0

    if not refresh._flaresolverr_url():
        print("未设置 SCIENCEORG_COOKIE_DAILY_SOURCE，也未设置 SCIENCEORG_FLARESOLVERR_URL", flush=True)
        print("不改现有 %s" % dest, flush=True)
        return 1

    print("今日首次更换：通过 FlareSolverr 写入 %s" % dest, flush=True)
    rc = refresh.refresh_via_flaresolverr()
    if rc == 0:
        _write_stamp()
        print("已更换。FlareSolverr 的 Cookie 不含登录态，全文额度仍按未登录计算。", flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
