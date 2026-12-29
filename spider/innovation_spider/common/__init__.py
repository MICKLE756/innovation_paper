# -*- coding: utf-8 -*-
"""资讯爬虫公共包。

- config：统一配置（全局默认 + 站点覆盖）
- rows：统一 Excel 列、日期规范化、增量合并、HTTP 底座（make_session/fetch_html）
- mysql：源表 aiot_spider_innovation 写入

顶层旧文件（common_innovation_v2.py / common_innovation_config.py /
innovation_mysql.py / env_loader.py）保留为转接，导入路径不变。
"""
