# -*- coding: utf-8 -*-
"""
一次性刷新 science.org Cookie（单文件独立版，无需资讯公共包 common/）。

服务器只需本文件 + requests，并配置 FlareSolverr：
  export SCIENCEORG_FLARESOLVERR_URL=http://127.0.0.1:8191
  python refresh_scienceorg_cookie.py

启动时应看到首行：「refresh_scienceorg_cookie 独立版 v3」
若仍提示缺少资讯公共包 common/，说明服务器上的文件未更新，请用本仓库版本覆盖。
"""
from __future__ import annotations

import json
import os
import sys

STANDALONE_VERSION = 4
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
HOME_URL = "https://www.science.org/"
DEFAULT_TEST_URL = "https://www.science.org/news/all-news?pageSize=5&startPage=0"


def _p(msg: str) -> None:
    print(msg, flush=True)


def _cookie_file_path() -> str:
    """
    Cookie 文件路径。SCIENCEORG_COOKIE_FILE 若误设为目录，自动补 scienceorg_cookies.txt。
    """
    env_file = (os.environ.get("SCIENCEORG_COOKIE_FILE") or "").strip()
    default = os.path.join(_SCRIPT_DIR, "scienceorg_cookies.txt")
    if not env_file:
        return default
    if os.path.isdir(env_file):
        _p(
            "提示: SCIENCEORG_COOKIE_FILE 是目录，将使用 %s/scienceorg_cookies.txt"
            % env_file.rstrip("/")
        )
        return os.path.join(env_file, "scienceorg_cookies.txt")
    return env_file


def _cookies_list_to_string(cookies_list) -> str:
    seen = {}
    for c in cookies_list or []:
        if not isinstance(c, dict):
            continue
        name = (c.get("name") or "").strip()
        val = c.get("value")
        if name and val is not None and name not in seen:
            seen[name] = str(val)
    return "; ".join("%s=%s" % (k, v) for k, v in seen.items())


def _cookie_names_preview(cookie_str: str) -> list[str]:
    names = []
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if "=" in part:
            names.append(part.partition("=")[0].strip())
    return names


def _cookie_file_write_candidates() -> list[str]:
    primary = _cookie_file_path()
    candidates: list[str] = []
    for p in (primary, os.path.join(_SCRIPT_DIR, "scienceorg_cookies.txt")):
        p = os.path.normpath(p)
        if os.path.isdir(p):
            continue
        if p not in candidates:
            candidates.append(p)
    return candidates


def _write_cookie_string_to_file(cookie_str: str) -> tuple[bool, str]:
    if len((cookie_str or "").strip()) < 30:
        return False, "Cookie 字符串过短"
    last_err = None
    for path in _cookie_file_write_candidates():
        try:
            dirpath = os.path.dirname(os.path.abspath(path))
            if dirpath:
                os.makedirs(dirpath, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(cookie_str)
            n = len(_cookie_names_preview(cookie_str))
            _p("已保存 Cookie → %s（%s 项）" % (path, n))
            return True, path
        except Exception as e:
            last_err = "%s: %s" % (path, e)
            _p("写入 Cookie 失败 %s" % last_err)
    return False, last_err or "未知错误"


def _save_cookies_from_flaresolverr(cookies_list) -> tuple[bool, str]:
    cookie_str = _cookies_list_to_string(cookies_list)
    if len(cookie_str) < 30:
        _p("保存失败：FlareSolverr 返回的 Cookie 为空或过短")
        return False, ""
    ok, detail = _write_cookie_string_to_file(cookie_str)
    if not ok:
        _p("保存 Cookie 文件失败: %s" % detail)
        _p("可尝试: export SCIENCEORG_COOKIE_FILE=/tmp/scienceorg_cookies.txt")
        return False, ""
    return True, detail


def _flaresolverr_url() -> str:
    return (
        os.environ.get("SCIENCEORG_FLARESOLVERR_URL")
        or os.environ.get("FLARESOLVERR_URL")
        or ""
    ).strip().rstrip("/")


def _flaresolverr_api_v1() -> str:
    api = _flaresolverr_url()
    if not api:
        return ""
    return api if api.endswith("/v1") else (api.rstrip("/") + "/v1")


def _flaresolverr_timeouts() -> tuple[int, int, int]:
    timeout_ms = int((os.environ.get("SCIENCEORG_FLARESOLVERR_TIMEOUT_MS") or "120000").strip())
    connect_timeout = int((os.environ.get("SCIENCEORG_FLARESOLVERR_CONNECT_TIMEOUT") or "5").strip() or "5")
    read_timeout = max(10, (timeout_ms // 1000) + 45)
    return timeout_ms, connect_timeout, read_timeout


def _probe_flaresolverr() -> tuple[bool, str]:
    import requests as rq

    api = _flaresolverr_api_v1()
    if not api:
        return False, "未配置 SCIENCEORG_FLARESOLVERR_URL"
    _, connect_timeout, _ = _flaresolverr_timeouts()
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


def _fetch_via_flaresolverr(url: str, referer: str | None = None) -> tuple[str, int, list]:
    import requests as rq

    api = _flaresolverr_api_v1()
    if not api:
        raise RuntimeError("未配置 SCIENCEORG_FLARESOLVERR_URL")
    timeout_ms, connect_timeout, read_timeout = _flaresolverr_timeouts()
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
    _p(
        "FlareSolverr 请求中: %s（过验证码约 1～3 分钟，read 超时 %ss）…"
        % (url[:70], read_timeout)
    )
    try:
        r = rq.post(api, json=payload, timeout=(connect_timeout, read_timeout))
    except rq.exceptions.ConnectTimeout as e:
        raise RuntimeError("FlareSolverr 连接超时：%s" % e)
    except rq.exceptions.ReadTimeout as e:
        raise RuntimeError("FlareSolverr 响应超时：%s" % e)
    data = r.json()
    if data.get("status") != "ok":
        raise RuntimeError("FlareSolverr: %s" % (data.get("message") or json.dumps(data)[:200]))
    sol = data.get("solution") or {}
    html = sol.get("response") or ""
    status = int(sol.get("status") or 0)
    fs_cookies = sol.get("cookies") or []
    if fs_cookies:
        _p("FlareSolverr 返回 %s 个 Cookie" % len(fs_cookies))
    if status != 200 or len(html or "") < 3000:
        raise RuntimeError(
            "FlareSolverr 页面异常 status=%s len=%s" % (status, len(html or ""))
        )
    return html, status, fs_cookies


def refresh_via_flaresolverr() -> int:
    url = _flaresolverr_url()
    if not url:
        _p("未设置 SCIENCEORG_FLARESOLVERR_URL")
        _p("  export SCIENCEORG_FLARESOLVERR_URL=http://127.0.0.1:8191")
        return 1

    test = DEFAULT_TEST_URL
    _p("Cookie 将写入: %s" % _cookie_file_path())
    _p("FlareSolverr: %s" % url)

    ok, probe_msg = _probe_flaresolverr()
    _p("探活: %s" % probe_msg)
    if not ok:
        _p("请先: docker ps | grep flaresolverr")
        return 1

    timeout_ms, _, read_timeout = _flaresolverr_timeouts()
    _p("测试 URL: %s" % test)
    _p("maxTimeout=%sms，read 超时约 %ss\n" % (timeout_ms, read_timeout))

    try:
        html, code, fs_ck = _fetch_via_flaresolverr(test, referer=HOME_URL)
        _p("FlareSolverr OK, status=%s, len=%s" % (code, len(html or "")))
        ok, written = _save_cookies_from_flaresolverr(fs_ck)
        if ok:
            _p("完成。采集时请执行:")
            _p("  export SCIENCEORG_COOKIE_FILE=%s" % written)
            _p("  export SCIENCEORG_LIST_MODE=html")
            _p("  python scienceorg_v2.py")
            return 0
        if fs_ck:
            manual = "/tmp/scienceorg_cookies.txt"
            try:
                with open(manual, "w", encoding="utf-8") as f:
                    f.write(_cookies_list_to_string(fs_ck))
                _p("已应急写入 %s" % manual)
                return 0
            except Exception as e2:
                _p("应急写入失败: %s" % e2)
        return 2
    except KeyboardInterrupt:
        _p("已中断")
        return 130
    except Exception as e:
        _p("失败: %s" % e)
        return 1


def main() -> int:
    _p("refresh_scienceorg_cookie 独立版 v%s（无需资讯公共包 common/）" % STANDALONE_VERSION)
    _p("脚本路径: %s" % os.path.abspath(__file__))
    if (os.environ.get("SCIENCEORG_REFRESH_MANUAL") or "").strip() in ("1", "true", "yes"):
        _p("Cookie 默认路径: %s" % _cookie_file_path())
        return 0
    return refresh_via_flaresolverr()


if __name__ == "__main__":
    sys.exit(main())
