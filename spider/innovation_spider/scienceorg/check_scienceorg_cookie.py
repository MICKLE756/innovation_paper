"""
验证 scienceorg_cookies.txt 是否能让列表页通过 Cloudflare。

用法（在 scienceorg 目录）:
  python check_scienceorg_cookie.py
"""
import importlib.util
import os
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from scienceorg_bootstrap import common_modules_missing_hint, ensure_innovation_common_on_path

ensure_innovation_common_on_path(_SCRIPT_DIR)

try:
    import scienceorg_v2 as so  # noqa: E402
except ModuleNotFoundError as e:
    if "common" in str(e):
        print(common_modules_missing_hint(_SCRIPT_DIR), flush=True)
        sys.exit(1)
    raise

TEST_URL = "https://www.science.org/news/all-news?pageSize=5&startPage=0"


def _has_curl_cffi():
    return bool(importlib.util.find_spec("curl_cffi"))


def _probe(do_get, curl_sess, label):
    so._warmup_session(do_get, curl_sess=curl_sess)
    for url in (so.HOME_URL, TEST_URL):
        r = do_get(url, so._headers_for_html(referer=so.HOME_URL, same_site=True))
        code = int(getattr(r, "status_code", 0) or 0)
        body = getattr(r, "text", "") or ""
        challenge = so._is_cloudflare_challenge(body, code)
        print("  [%s] %s → HTTP %s, %s 字节, 验证页=%s" % (
            label, url[:55], code, len(body), "是" if challenge else "否",
        ))
        if code == 200 and len(body) > 5000 and not challenge:
            return True, r
    return False, r


def main():
    path = so._cookie_file_path()
    cookie_str = so._load_cookie_string()
    print("Cookie 文件: %s" % path)
    print("文件存在: %s" % os.path.isfile(path))
    print("curl_cffi 已安装: %s（未安装则几乎必 403，请 pip install curl-cffi）" % _has_curl_cffi())

    if not cookie_str:
        print("\n未读取到 Cookie。")
        print(so._deploy_auth_hint())
        return 1

    names = so._cookie_names_preview(cookie_str)
    print("解析到 %s 个 Cookie: %s" % (len(names), ", ".join(names[:12])))
    if not so._cookie_looks_valid(cookie_str):
        print("警告：缺少 cf_clearance / __cf_bm。")
    else:
        print("格式检查: 含 Cloudflare 关键字段。")

    print("\n说明：仅有 Cookie 不够，cf_clearance 与「导出时的浏览器+TLS 指纹+出口 IP」绑定。")
    print("在 Windows 导出后复制到 Linux 服务器，若出口 IP 不同，几乎必 403（最常见）。")
    print("服务器上请用 FlareSolverr 在本机刷新 Cookie，或设 SCIENCEORG_LIST_MODE=rss 做增量。")
    print("本机浏览器导出：Chrome 过验证码后 1 分钟内导出；Edge 请设 SCIENCEORG_BROWSER_UA。\n")
    fs_url = so._flaresolverr_url()
    if fs_url:
        print("已配置 FlareSolverr: %s（Cookie 失败时可自动走此通道）" % fs_url[:60])
    else:
        print("未配置 FlareSolverr（服务器建议: export SCIENCEORG_FLARESOLVERR_URL=http://127.0.0.1:8191）")

    print("请求列表页…")
    _session, do_get, engine, _ = so._session_and_getter()
    so._bind_http_session(_session)
    print("HTTP 后端: %s" % engine)

    if not _has_curl_cffi():
        print("\n建议: pip install curl-cffi -i https://pypi.org/simple/")
        print("（阿里云 http 源可能没有 curl-cffi 包）\n")

    ok, last_r = _probe(do_get, _session, "默认")
    if ok:
        print("\n结果: 通过")
        so._save_session_cookies_to_file()
        return 0

    code = int(getattr(last_r, "status_code", 0) or 0)
    body = getattr(last_r, "text", "") or ""
    if so._html_has_block_markers(body) or (
        so._is_bad_page_title(so._page_title_from_html(body))
        and not so._html_looks_like_real_article(body)
    ):
        print("\n结果: 失败 — AAAS IP 封禁 / 访问拒绝（非 Cookie 格式问题）")
        print(so._ip_ban_recovery_hint())
        return 4
    if so._is_cloudflare_challenge(body, code):
        print("\n结果: 失败 — Cloudflare 仍拦截（HTTP %s）" % code)
        print("常见原因：")
        print("  1) 【服务器最常见】Cookie 在别的机器/网络导出，与本机出口 IP 不一致")
        print("     → 在 APP206 上运行: python refresh_scienceorg_cookie.py（需本机 FlareSolverr）")
        print("  2) Cookie 用 Edge 导出，脚本模拟 Chrome（改 Chrome 导出或设 SCIENCEORG_BROWSER_UA）")
        print("  3) 导出后隔太久（cf_clearance 很快过期，过验证后 1 分钟内导出并测试）")
        print("  4) 未安装 curl-cffi，仅有 Cookie 无法模拟浏览器 TLS")
        print("  5) 无 Cookie 时只能 RSS 增量，无法 HTML 全量翻页")
        if so._flaresolverr_url():
            print("\n尝试 FlareSolverr 拉取列表页（与 scienceorg_v2 生产路径一致）…")
            try:
                html, fs_code = so._fetch_html_flaresolverr(TEST_URL, referer=so.HOME_URL)
                if html and len(html) > 5000 and not so._is_cloudflare_challenge(html, fs_code):
                    print("FlareSolverr: 通过（%s 字节），Cookie 已尝试写回文件" % len(html))
                    so._save_session_cookies_to_file()
                    print("可再运行本脚本验证 HTTP+Cookie；或直接: export SCIENCEORG_LIST_MODE=html && python scienceorg_v2.py")
                    return 0
                print("FlareSolverr: 仍异常 status=%s len=%s" % (fs_code, len(html or "")))
            except Exception as e:
                print("FlareSolverr 失败: %s" % e)
        print("\n无 Cookie / Cookie 无效时的替代：")
        print("  · 仅增量: export SCIENCEORG_LIST_MODE=rss")
        print("  · Linux 本机: docker run -d -p 8191:8191 ghcr.io/flaresolverr/flaresolverr:latest")
        print("              export SCIENCEORG_FLARESOLVERR_URL=http://127.0.0.1:8191")
        print("              python refresh_scienceorg_cookie.py")
        print("  · 付费: export SCIENCEORG_SCRAPINGBEE_KEY=你的key")
        print(so._deploy_auth_hint())
        return 2

    print("\n结果: HTTP %s，%s 字节（可能格式或网络问题）" % (code, len(body)))
    return 3


if __name__ == "__main__":
    sys.exit(main() or 0)
