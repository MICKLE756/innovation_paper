# -*- coding: utf-8 -*-
"""
Science.org Cookie / FlareSolverr 独立工具（不依赖资讯公共包 common/）。

供 refresh_scienceorg_cookie.py 在仅部署 scienceorg 目录的服务器上使用。
"""
from __future__ import annotations

import json
import os

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
HOME_URL = "https://www.science.org/"
DEFAULT_TEST_URL = "https://www.science.org/news/all-news?pageSize=5&startPage=0"


def log(msg: str) -> None:
    print(msg, flush=True)


def cookie_file_path() -> str:
    env_file = (os.environ.get("SCIENCEORG_COOKIE_FILE") or "").strip()
    return env_file or os.path.join(_SCRIPT_DIR, "scienceorg_cookies.txt")


def cookies_list_to_string(cookies_list) -> str:
    seen = {}
    for c in cookies_list or []:
        if not isinstance(c, dict):
            continue
        name = (c.get("name") or "").strip()
        val = c.get("value")
        if name and val is not None and name not in seen:
            seen[name] = str(val)
    return "; ".join("%s=%s" % (k, v) for k, v in seen.items())


def cookie_names_preview(cookie_str: str) -> list[str]:
    names = []
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if "=" in part:
            names.append(part.partition("=")[0].strip())
    return names


def cookie_file_write_candidates() -> list[str]:
    primary = cookie_file_path()
    candidates = [primary]
    alt = os.path.join(_SCRIPT_DIR, "scienceorg_cookies.txt")
    if os.path.normpath(alt) != os.path.normpath(primary):
        candidates.append(alt)
    return candidates


def write_cookie_string_to_file(cookie_str: str) -> tuple[bool, str]:
    if len((cookie_str or "").strip()) < 30:
        return False, "Cookie 字符串过短"
    last_err = None
    for path in cookie_file_write_candidates():
        try:
            dirpath = os.path.dirname(os.path.abspath(path))
            if dirpath:
                os.makedirs(dirpath, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(cookie_str)
            n = len(cookie_names_preview(cookie_str))
            log("已保存 Cookie → %s（%s 项）" % (path, n))
            return True, path
        except Exception as e:
            last_err = "%s: %s" % (path, e)
            log("写入 Cookie 失败 %s" % last_err)
    return False, last_err or "未知错误"


def save_cookies_from_flaresolverr(cookies_list) -> bool:
    cookie_str = cookies_list_to_string(cookies_list)
    if len(cookie_str) < 30:
        log("保存失败：FlareSolverr 返回的 Cookie 为空或过短")
        return False
    ok, detail = write_cookie_string_to_file(cookie_str)
    if not ok:
        log("保存 Cookie 文件失败: %s" % detail)
        log("可尝试: export SCIENCEORG_COOKIE_FILE=/tmp/scienceorg_cookies.txt")
    return ok


def flaresolverr_url() -> str:
    return (
        os.environ.get("SCIENCEORG_FLARESOLVERR_URL")
        or os.environ.get("FLARESOLVERR_URL")
        or ""
    ).strip().rstrip("/")


def flaresolverr_api_v1() -> str:
    api = flaresolverr_url()
    if not api:
        return ""
    return api if api.endswith("/v1") else (api.rstrip("/") + "/v1")


def flaresolverr_timeouts() -> tuple[int, int, int]:
    timeout_ms = int((os.environ.get("SCIENCEORG_FLARESOLVERR_TIMEOUT_MS") or "120000").strip())
    connect_timeout = int((os.environ.get("SCIENCEORG_FLARESOLVERR_CONNECT_TIMEOUT") or "5").strip() or "5")
    read_timeout = max(10, (timeout_ms // 1000) + 45)
    return timeout_ms, connect_timeout, read_timeout


def probe_flaresolverr() -> tuple[bool, str]:
    import requests as rq

    api = flaresolverr_api_v1()
    if not api:
        return False, "未配置 SCIENCEORG_FLARESOLVERR_URL"
    _, connect_timeout, _ = flaresolverr_timeouts()
    try:
        r = rq.post(
            api,
            json={"cmd": "sessions.list"},
            timeout=(connect_timeout, connect_timeout),
        )
        data = r.json()
        if data.get("status") == "ok":
            return True, "FlareSolverr 就绪 (%s)" % api
        return False, "FlareSolverr 异常: %s" % (data.get("message") or str(data)[:200])
    except rq.exceptions.ConnectTimeout:
        return False, "连接超时：%s（容器未启动或 8191 未映射？）" % api
    except Exception as e:
        return False, "无法连接 %s: %s" % (api, e)


def fetch_via_flaresolverr(url: str, referer: str | None = None) -> tuple[str, int, list]:
    """
    通过 FlareSolverr 拉取页面。
    返回 (html, http_status, cookies_list)。
    """
    import requests as rq

    api = flaresolverr_api_v1()
    if not api:
        raise RuntimeError("未配置 SCIENCEORG_FLARESOLVERR_URL")
    timeout_ms, connect_timeout, read_timeout = flaresolverr_timeouts()
    payload: dict = {
        "cmd": "request.get",
        "url": url,
        "maxTimeout": timeout_ms,
    }
    hdrs = {}
    if referer:
        hdrs["Referer"] = referer
    if hdrs:
        payload["headers"] = hdrs
    session_id = (os.environ.get("SCIENCEORG_FLARESOLVERR_SESSION") or "scienceorg").strip()
    if session_id:
        payload["session"] = session_id
    log(
        "FlareSolverr 请求中: %s（过验证码约 1～3 分钟，read 超时 %ss）…"
        % (url[:70], read_timeout)
    )
    try:
        r = rq.post(api, json=payload, timeout=(connect_timeout, read_timeout))
    except rq.exceptions.ConnectTimeout as e:
        raise RuntimeError("FlareSolverr 连接超时：%s（检查 8191 端口/容器/防火墙）" % e)
    except rq.exceptions.ReadTimeout as e:
        raise RuntimeError("FlareSolverr 响应超时：%s（容器忙/卡住，可重启容器或调大 TIMEOUT_MS）" % e)
    data = r.json()
    if data.get("status") != "ok":
        raise RuntimeError("FlareSolverr: %s" % (data.get("message") or json.dumps(data)[:200]))
    sol = data.get("solution") or {}
    html = sol.get("response") or ""
    status = int(sol.get("status") or 0)
    fs_cookies = sol.get("cookies") or []
    if fs_cookies:
        log("FlareSolverr 返回 %s 个 Cookie" % len(fs_cookies))
    if status != 200 or len(html or "") < 3000:
        raise RuntimeError(
            "FlareSolverr 页面异常 status=%s len=%s" % (status, len(html or ""))
        )
    return html, status, fs_cookies


def deploy_auth_hint() -> str:
    return (
        "Science.org Cookie 刷新说明：\n"
        "  1) docker run -d --name flaresolverr -p 8191:8191 ghcr.io/flaresolverr/flaresolverr:latest\n"
        "  2) export SCIENCEORG_FLARESOLVERR_URL=http://127.0.0.1:8191\n"
        "  3) python refresh_scienceorg_cookie.py\n"
        "  4) 采集需资讯公共包 common/，见 scienceorg_bootstrap 提示；仅刷新 Cookie 不必复制公共模块\n"
        "  Cookie 文件默认: %s"
    ) % cookie_file_path()
