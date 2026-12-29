"""快速测试：用 Cookie 拉取 all-news 并解析。"""
import os
import sys
import requests
from bs4 import BeautifulSoup
import scienceorg_v2 as so

URL = "https://www.science.org/news/all-news"
headers = {
    "authority": "www.science.org",
    "method": "GET",
    "path": "/news/all-news",
    "scheme": "https",
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    # 不要手写 accept-encoding，否则 requests 不会自动解压 gzip/br，.text 会乱码
    "accept-language": "zh-CN,zh;q=0.9",
    "cache-control": "max-age=0",
    "cookie":"MAID=Rwl8AH1ML3g4MYyiVyj//w==; osano_consentmanager_uuid=992f0979-5f5c-4336-8f8d-f114e6bdc252; _fbp=fb.1.1776669867857.955510614652110046; osano_consentmanager=GX3_5xM5BFWbaZOnf9XsqTggVrGjEObHVHcyCQgQ5wz31NC_S4rHFEc_PXS6qoolOJ2nFTvrAVwJIP0KSMJdE4c1ENZvy9CLjOrzzMZvPaNGvL9DYhPELMz8Wux5Ao8Upwn44w6r_5kaVlZqzfT4rmC94lPx2UM5EaHUTskC2YMEJQdVN7mGH7QK4Pju_BxDjcN6-N8OxZnPksUvRXtyb54V9tkQW8TC1dk7Fs_IkEnb7DzHaK7PkwmTbOw77ftq74TZa9JQDO43lSv3exoxpwH3O8wTC2uJs_dCV_Ay5Lm1Hk2wwwfpeEnY01lCOkAQaLwUM76xqQ0ffGm70LKYNUQ0yjhjQGYxKWjtrOeEhjYjFdJYqCvTImP75wDuvzVGU00gbYYealFYcpb2cK8SyGz-ks_GBzp8BIqOsEjIWACWn5TDIeEMJNET-iD_vKodMMNLgkxWzzsIm2C-edNr4VFa0Fl0oFoTp4PRSpE_0NBlq2WN1SPIJU72Q0nQSufDQ053Ja6rmf4Xb1ySqn06kbwnlgJelscvWWScegJ_RX57xMHkcHeTt6zWTT49N0oXkX1yIu0KoIr76_L8kgUh-lRcwhRAjv6YJaTwvxj_JdGPMh-b681PKBw66l7rFJPBhEko-xKK-KSuFjEKjx5v6ZS25L-tDYfH-QDR5SO-CuPaDCVQg4LTLg==; cookiePolicy=iaccept; MACHINE_LAST_SEEN=2026-05-25T23%3A11%3A44.",
    "priority": "u=0, i",
    "sec-ch-ua": '"Google Chrome";v="140", "Chromium";v="140", "Not_A Brand";v="24"',
    "sec-ch-ua-arch": "x86",
    "sec-ch-ua-bitness": "64",
    "sec-ch-ua-full-version": "140.0.7339.208",
    "sec-ch-ua-full-version-list": '"Chromium";v="140.0.7339.208", "Not=A?Brand";v="24.0.0.0", "Google Chrome";v="140.0.7339.208"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-model": "",
    "sec-ch-ua-platform": "Windows",
    "sec-ch-ua-platform-version": "10.0.0",
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
    "sec-fetch-user": "?1",
    "upgrade-insecure-requests": "1",
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
}
response = requests.get(URL, headers=headers, timeout=30)
response.encoding = response.apparent_encoding or "utf-8"
print(response.text)
# html = response.text
# soup = BeautifulSoup(html, "html5lib")
# print("标题:", soup.select('#search-facet'))
