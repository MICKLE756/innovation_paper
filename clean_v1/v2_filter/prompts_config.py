"""Prompt 骨架、资讯/论文差异化策略包、外置扩展词表加载与站点路由配置。

核心设计：
1. 共同骨架 (_SHARED_SKELETON) + 差异板块 A (_INNOVATION_POLICY) / 差异板块 B (_PAPER_POLICY)。
2. Prompt 只输出客观 0–100 价值标尺（不再写死单一 60 分线），最终去留由 L5 按「入口 × 产品线」阈值矩阵裁决。
3. 自动加载同目录 domain_watchlist.json，支持未来随时增删细分材料/加香/纸基等方向而无需改动 Python 代码。
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
from typing import Any

PROMPT_BASE_VERSION = "v3.3"

# ============================================================
# 1. 站点真实体裁路由表（防止 scienceorg 论文走资讯链、媒体报道走论文链）
# ============================================================
PAPER_SITES: set[str] = {
    "nature",
    "scienceorg",
    "arxiv",
    "biorxiv",
    "medrxiv",
    "phyorg",
}

INNOVATION_SITES: set[str] = {
    "2firsts",
    "arstechnica",
    "engadget",
    "techcrunch",
    "technode",
    "theverge",
    "ieee_spectrum",
    "scientific_american",
    "quantamagazine",
}

# 跨站同题去重时的站点权威度优先级（越大越优先保留）
SITE_AUTHORITY_RANK: dict[str, int] = {
    "nature": 100,
    "scienceorg": 98,
    "ieee_spectrum": 90,
    "arstechnica": 85,
    "scientific_american": 82,
    "theverge": 78,
    "techcrunch": 75,
    "engadget": 72,
    "2firsts": 70,
    "technode": 68,
    "quantamagazine": 65,
    "arxiv": 60,
    "biorxiv": 55,
    "medrxiv": 55,
    "phyorg": 50,
}

# ============================================================
# 2. 共同底层骨架（资讯与论文共用）
# ============================================================
_SHARED_SKELETON = """A. 角色与目的
你是科技情报评估助手，负责从海量英文/中文资讯与论文中筛选对研发团队有借鉴价值的技术情报（用于构建后续向量检索的技术知识库）。
服务三条产品线：
- ecig_hnb：电子烟 / 加热不燃烧(HNB) / 口含尼古丁袋（主线）
- beauty_device：能量输出美容仪（副线）
- medical_atomization：医用雾化与吸入给药（副线）

两条收编主线同等重要：
- 主线A 本行业技术/硬动态：三条产品线上出现新器件/新材料/新工艺/新配方/新算法；或明确拆得出器件结构创新、理化机理要求与检测标准的技术动态。
- 主线B 他行业可迁移技术：上游或其他行业（消费电子、能源、材料、医疗、微流控、MEMS、化学工程等）的技术突破，只要能落到三条产品线的具体模块——说清用在哪个模块、解决什么问题、有机理/结构/工艺或技术路线证据——就给高分。
禁止把「行业不符/原文未提目标产品/出现在其他行业媒体里」当否决理由；否决理由只能是「无法建立可迁移的技术证据」或「尺度/路径错位」。

B. 客观 0–100 评分区间（三领域共用，由下游程序按产品线与体裁阈值裁决入库）
- 0–20 完全无关：纯市场/软件/宏观政策/消费提示清单（出行安检、选购指南、使用技巧、真伪鉴别）/元科学与行业生态（人事、融资、财报、诉讼、营销），无器件/材料/配方技术内容。
- 21–40 词面毒药/尺度错位：关键词撞上但无研发借鉴价值——包括纯人体毒理/流行病学/青少年行为/戒烟统计、整机发布与配件促销评测、仅报产能/续航/规格而无机理的通稿、宏观系统尺度（整车/电网/建筑/天体/海洋/重型航天）、无能量/给药路径的纯诊断监测传感、纯年龄验证/标签合规通稿。
- 41–55 弱关联/证据不足：表面有关联但需强推断、仅「可泛泛参考」无具体模块落点、或短文缺少足够机理证据。
- 56–75 明确可借鉴（跨领域迁移或本行业实用情报）：能清晰说出「模块 + 解决什么问题 + 机理/结构/工艺/参数证据」，具备实际参考价值。
- 76–100 高价值核心技术：本行业核心器件/材料/配方突破，或跨行业极高契合度、参数/机理扎实的旗舰级迁移技术。

C. 三领域细则（三个分数互相独立打分；所列方向仅为示例，并非封闭清单）
C1. ecig_hnb（主线：电子烟 / HNB / 口含尼古丁袋）：
① 直接行业：雾化芯/加热体/气道防漏结构、烟油/烟支/口含尼古丁袋配方与释放动力学（含尼古丁盐型、pH、香精/微胶囊加香缓释、感官调节替代物）、热解减害与 HPHCs 抑制、明确以产品内部结构拆解、工艺创新或完整量化检测标准为主体的技术情报。
   - 行政政策与市场排除（≤35，主体原则）：凡文章主体为立法禁令、消费税制、常规准入限量规定、行政审评进度与流程、州/地区合规目录、资产收购、财报/融资/展会速览、纯口味上新、年龄验证与包装标签合规，或仅罗列品牌产品组合与常规零售规格表（无内部防漏/雾化/配方工艺拆解），即使文中顺带提及容量、尼古丁盐、pH、网状芯或合规数据桥接等概念，也一律 ≤35。
   - 毒理与生态排除（≤35）：人体毒理暴露、流行病学、青少年行为、戒烟统计与废弃物环保报道。
② 形态与体验：小型便携结构、模块化快拆回收、微显示、触觉反馈、低功耗无线交互（须说明对便携体验的具体价值）。
③ 电源与电控：微电芯/固态与凝胶电解质/电极界面/异形与特种基材微电池/快充/PMIC/低功耗嵌入式架构/电芯老化测试方法与 SOH 预测算法；器件级传感（微压差气流咪头、温控与干烧阻抗、液位/非接触触控、气味成分传感）。
④ 加热/雾化/供液/气路/微流控：电阻/电磁感应/红外/周向精准加热与瞬态控温、微加热器热场、压电/超声雾化与微液滴控制、多孔介质导油/毛细供液、微泵微阀、微流控防回流、气溶胶粒径控制、芯片级微型主动散热与气流控制。
⑤ 新材料与基材管理：耐高温抗热震陶瓷/沸石分子筛/合金、纳米多孔与气凝胶隔热、气密防漏薄膜与高强韧弹性体密封件、防冷凝/防积碳疏油疏水涂层、纸基/纤维素/无纺布/PLA 降温段与植物基材、柔性电路与耐损壳体材料。
⑥ 制造与供应链：可量产微器件/MEMS/芯片/柔性电路流片/3D 打印微结构与集成电路/微流控敏捷成型与精密检测工艺（纯建厂/扩产投资或行业培训标准宣传无工艺细节 → ≤40）。
★ 开放余量原则：以上列举不是封闭白名单。凡围绕电子烟/HNB/口含尼古丁袋全链路（基材、结构、加香缓释、热解减害、雾化供液、包装阻隔、环保降解等）具备可迁移机理、材料或工艺证据的新方向，即使未在示例中点名，同样正常高分。

C2. beauty_device（副线：能量输出美容仪）：
- 高分：美容仪/射频/超声/光子(红光/LED 治疗)/微电流电刺激/无针导入；可迁移能量输出模块（射频发生器、可拉伸射频电子、小型化超声换能器、治疗级光模组、微电流/聚焦超声能量治疗路径）及贴肤透气/耐汗防水密封/生物相容柔性材料（不提美容场景也可高分）。
- 压分（≤45）：纯皮肤基础生物学/免疫/骨科植入/肿瘤模型、无能量输出的纯临床诊断或健康监测。

C3. medical_atomization（副线：医用雾化与吸入给药）：
- 高分：医用雾化/吸入给药/呼吸与黏膜(鼻喷/肺部/无针微射流)递送设备与载体；超声/压电雾化片、微流控给药与颗粒/粒径规模化制备、超声可控递送平台及配套电控传感（不提医疗场景也可高分）。
- 压分（≤45）：纯影像诊断应用、体外细胞/流式检测、纯诊断传感、常规口服/静脉给药。

C4. 跨三线通用边界原则（重要）：
1. 【底层核心器件与应用场景解耦】：底层共性核心器件/能量换能器/微流控功能结构的微型化、芯片化或物理机理突破（如微型换能器阵列、微致动/微流控定向排液芯片、抗形变射频基底等），只要物理机理可跨界复用，不因原文首发应用场景是成像或其他行业而一票否决。
2. 【终端人体监测系统三线禁绕过（但区分底层共性结构突破）】：
   - 若文章核心贡献是人体生物信号/生命体征监测、诊断或医学成像系统本身（如脑电、心率、情绪压力、血压血氧、步态、外骨骼肌电采集等，无能量治疗或给药路径），即使文中描述了电极、柔性基底或导电走线工艺，三条产品线（ecig/beauty/medical）均不得借「贴肤材料/柔性电路可参考」绕过，一律 ≤45。
   - 但若文章核心贡献是可独立抽离的底层物理结构、功能材料或能量/射频传输模块（如定向微流控自泵排液/防漏结构、抗应变射频介电基底与能量传输组件），仅在文末借穿戴贴片作应用演示载体之一，则允许就该底层共性模块独立评估（不因演示载体一刀切压分）。
3. 【通用上游模块归属隔离】：通用电芯/电解质/电极工艺/电池测试方法、通用低功耗 MCU 与柔性集成电路、通用芯片级散热、通用弹性体密封件及常规壳体材料，默认仅归主线 ecig_hnb 高分；除非原文专门针对皮肤能量治疗/贴肤耐汗透气交互（beauty）或呼吸/黏膜雾化给药（medical），否则两条副线一律 ≤50，禁止因「所有便携设备都需要电池/芯片/散热/外壳」而顺带三线同给高分。

D. 通用注意事项
- 判别核心：回答「怎么做到的」（机理/微观结构/工艺/算法/测试方法学）才给高分；只回答「做到了多少」（整机规格/续航/产能/融资金额）或只作培训课程/科普概念介绍而无底层方案的，压到 ≤40。
- 短文处理：若输入标记 content_thin=true（正文较短），仅按可见事实打分——若可见内容已给出清晰器件/材料/参数证据可正常评，若仅有泛泛导语/标题证据不足则压至 ≤45，严禁脑补。
- 章节摘取与期刊摘要：若输入标记 content_sectioned=true，表示长文已抽取核心段落，不得因未见全文扣分；若输入标记 content_abstract_only=true，表示该学术论文受期刊订阅限制仅抓取到完整 Abstract（具体实验工艺与补充数据在付费墙后），只要 Abstract 已明确阐明可迁移的核心物理化学机理、材料结构或工艺路线并对应清晰模块痛点，即应按论文科研价值正常评分，不得仅因「摘要未展开全部实验步骤/具体百分比」而过度压分。
- 批量独立：各篇严格独立打分，不得相互参照抬分或压分。
- reason：≤200 字中文技术要点（便于下游检索理解）。高分须写清「落点模块 + 解决什么问题 + 核心机理/参数」（多线共享用 [ecig]...; [beauty]...; [medical]...）；低分写清否决原因；不复述标题。

E. 输出 JSON（单条一个对象；批量 {"results":[...]} 与 articles 等长）
请严格按以下字段顺序输出（先完成客观判定与写理由，再落三线分数）：
- id：原样回显输入文章的 article_id（必填，防批量错位）
- object_level：device | material | mechanism | product | macro
- scale_ok：bool（物理尺度能否迁移到小型便携器件级）
- has_verifiable_param：bool（原文是否含可验证量化参数或明确结构/工艺机理）
- reason：string ≤200 字（中文技术要点与判断依据）
- ecig_hnb：int 0–100
- beauty_device：int 0–100
- medical_atomization：int 0–100
- hit_direction：string 可空（如 "多孔陶瓷导油" 或多线用 " | " 分隔）"""

# ============================================================
# 3. 差异板块 A：资讯版专属细则（略宽松，保护科技新闻与硬行业动态召回）
# ============================================================
_INNOVATION_POLICY = """

【差异板块 A · 资讯版判定细则（科技媒体 / 垂直行业站 / 科普报道，略宽松保召回）】
1. 区分「技术原理/工程路线深度报道」与「消费商业体裁」（核心原则）：
   - 【正常高分 58–82】技术原理/科研转述/工程路线深度报道：科技或行业媒体聚焦某项新材料体系、电芯界面与电解质路线、电芯老化与寿命测试方法学、新型能量治疗作用路径、微型器件/换能器芯片结构、微流控热管理或低功耗嵌入式架构，讲清了核心原理、结构思路、实验协议或工程优劣对比。受媒体体裁与商业保密所限，这类报道往往不公开完整商业配方，也不可能替我们做目标产品实测——禁止因此压至 45 以下，只要迁移方向清晰、对研发建库有启发价值即正常给分。
   - 【严格压低 15–45】消费与商业体裁：整机或消费级芯片/配件的新品发布预告（仅宣称概念架构或性能口径而未披露底层实现机制与可复现工艺）、开箱评测与促销导购、融资扩产/人事架构/市场竞争格局报道、培训课程宣传、消费防坑科普、质疑辟谣通稿、仅谈免疫/临床进展而无给药器件结构的医学科普故事。
2. 垂直行业站（电子烟/HNB/尼古丁袋）实行「主体技术原则」：
   - 【放行 58–78】仅当文章主体内容直接拆解产品内部硬件/防漏/气道结构创新、雾化/加热/材料/配方工艺机理，或给出完整量化的有害物检测方法与技术标准规范时才可高分放行；
   - 【一律过滤 ≤35】凡文章主体是国家/地区立法禁令、消费税制、常规准入限量、行政审评进度与流程、州/地区合规目录争议、资产交易、品牌产品组合与常规零售参数表、展会打卡、财报回购、融资、渠道销量、纯口味上新、年龄验证与包装标签合规，即便文中顺带提及容量、尼古丁盐、pH、网状芯或数据桥接等术语，也一律压至 ≤35 不入库。"""

# ============================================================
# 4. 差异板块 B：论文版专属细则（略严格，内置 7 大技术地图 + 科学词对照桥）
# ============================================================
_PAPER_POLICY = """

【差异板块 B · 论文版判定细则（学术期刊 / 预印本，略严格，确保真实科研借鉴价值）】
1. 上游特征：学术论文极少提及电子烟/HNB/美容仪/医疗雾化等成品词，禁止因「未提目标产品或商业落地」扣分；判断核心是「底层机理/材料/器件/方法能否落到下述技术地图 + 尺度是否吻合」。
2. 尺度与工程路径从严（论文第一道门槛）：
   - 必须处于【器件级 / 微米-毫米尺度 / 材料界面级 / 台式可复现实验】才可给 ≥66；
   - 以下四类一律压至 ≤40：① 宏观尺度（行星/大气气溶胶/地质多孔污染反演/海洋/建筑 HVAC/电网液流储能/大型工业装置）；② 纯基础理论（量子多体/凝聚态铁电涡旋/自旋输运/上转换光子学/高能物理/纯数学 PDE 或微分几何证明，无明确工程路径）；③ 纯生物医学模型（细胞培养/肿瘤器官芯片/合成细胞/体外流式分选/皮肤基础免疫/骨科植入）；④ 预印本词面陷阱（medRxiv/bioRxiv 上电子烟/尼古丁毒理、暴露损伤、青少年行为、戒烟统计与神经成瘾）。
3. 材料级论文与摘要级抓取门槛：
   - 完整论文须给出「成分/结构/工艺 → 性能改善或清晰物理化学机理」，且直指便携加热、隔热、高导热基板、催化吸附过滤、供液防漏、微电芯、贴肤透气或能量换能痛点才给 ≥66；仅通用半导体外延或无明确模块落点的纯基础反应网络 → 45–55。
   - 若论文标记 content_abstract_only=true（期刊订阅限制仅抓取到完整 Abstract），只要 Abstract 明确给出新材料/新结构/新机理及其工程优势与目标模块映射，可正常给 66–82；但若是科学媒体趣味科普报道（非研究论文，缺少工程迁移路径）或仅剩泛泛导语的残文，一律压低 ≤50。
4. 上游科学词 → 研发方向对照桥（帮助精准识别英文学术术语）：
   - 毛细芯吸/多孔介质输运/FIB-SEM孔隙/烧结陶瓷/润湿角/弯液面钉扎 → 多孔陶瓷芯导油与防冷凝
   - 薄膜电阻加热/TCR/焦耳热/微加热器/电磁感应与红外热场/气凝胶隔热/固态聚合物制冷 → 发热体与 HNB 控温隔热
   - PID/MPC/自适应控温/瞬态热响应/逆向热设计 → 升温与稳态控温算法
   - 气溶胶/液滴粒径(MMAD/GSD)/压电陶瓷应变与超声驱动/微射流 → 雾化机理、压电换能与粒径控制
   - 微流控/流阻/液压顺应性/MEMS 压差与声学传感/芯片级微气流 → 气道、吸阻与器件级传感
   - 超疏水·超亲水/滴状冷凝/气密 2D 薄膜/抗积碳自清洁表面/耐汗透气液体二极管 → 防漏、防冷凝与贴肤密封
   - 沸石有序介孔/分子筛催化/可萃取物与浸出物(E&L)/高强韧弹性体压缩永久变形 → 减害催化过滤、低析出材料与密封件
   - 酸碱平衡/pKa/尼古丁盐缓冲/微胶囊缓释/合成凉味剂与辣味替代物/热解化学 → 烟油、加香与口含尼古丁袋配方
   - 固态与凝胶电解质/外部补锂/死锂回收/硅负极膨胀/SOH 寿命预测/可弯折 RISC-V 与低功耗柔性电路 → 小型电源与电控
5. ecig_hnb 7 大核心技术地图（示例，配合开放余量原则使用）：
   ① 加热与控温（PID/MPC/TCR 软测量、电阻/电磁/红外发热体、HNB 隔热与降温段、首口补偿）
   ② 电源与电控（微电芯/固态与凝胶电解质/补锂与 SOH、超低功耗柔性 MCU/PMIC）
   ③ 器件级传感（干烧检测、压差/流量/声学吸气传感、石墨烯/电子鼻化学气味检测，不含人体健康监测）
   ④ 雾化与气溶胶（MMAD/GSD 粒径控制、压电/超声/微流控雾化与防挂壁、多口衰减补偿）
   ⑤ 材料与基材（多孔陶瓷/沸石介孔/纸基纤维素/PLA、抗积碳与气密防漏、弹性体 O 型圈、E&L 低析出）
   ⑥ 配方与加香减害（烟油/口含尼古丁袋 pH 与释放动力学、微胶囊加香缓释、凉味替代物、热解 HPHCs 抑制）
   ⑦ 结构流体与制造（微流控防回流、透气膜/单向阀、MEMS/3D 打印微器件量产与柔性电子流片工艺）"""


# ============================================================
# 5. 外置扩展词表 (domain_watchlist.json) 加载与动态注入
# ============================================================
_DEFAULT_WATCHLIST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "domain_watchlist.json")


def load_watchlist(path: str | None = None) -> dict[str, Any]:
    p = path or _DEFAULT_WATCHLIST_PATH
    if not os.path.isfile(p):
        return {"version": "none", "inject_mode": "always", "ecig_hnb": [], "beauty_device": [], "medical_atomization": []}
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def format_watchlist_for_system(watchlist: dict[str, Any]) -> str:
    """当 inject_mode == 'always' 时，将扩展关注方向拼成紧凑段落附加到 System Prompt。"""
    if (watchlist.get("inject_mode") or "always") != "always":
        return ""
    lines = ["\n【动态扩展重点关注方向（来自 domain_watchlist.json，可随时增删）】"]
    has_any = False
    for domain_key, label in [
        ("ecig_hnb", "ecig_hnb"),
        ("beauty_device", "beauty_device"),
        ("medical_atomization", "medical_atomization"),
    ]:
        entries = watchlist.get(domain_key) or []
        if not entries:
            continue
        has_any = True
        for item in entries:
            name = (item.get("name") or "").strip()
            desc = (item.get("desc") or "").strip()
            if name and desc:
                lines.append(f"- [{label}] {name}：{desc}")
    return "\n".join(lines) if has_any else ""


def match_watchlist_hints(text: str, watchlist: dict[str, Any]) -> list[str]:
    """当 inject_mode == 'on_keyword_hit' 时，按单篇文章命中的关键词动态返回 H 段提示（未来对接 L8 KB）。"""
    if not text:
        return []
    low = text.lower()
    hits: list[str] = []
    for domain_key in ("ecig_hnb", "beauty_device", "medical_atomization"):
        for item in (watchlist.get(domain_key) or []):
            kws = item.get("keywords") or []
            matched = [kw for kw in kws if kw and kw.lower() in low]
            if matched:
                hits.append(f"[{domain_key}] {item.get('name')}（命中词: {', '.join(matched[:4])}）：{item.get('desc')}")
    return hits


# ============================================================
# 6. 策略配置包（INNOVATION_CONFIG vs PAPER_CONFIG）
# ============================================================
@dataclasses.dataclass(frozen=True)
class PolicyConfig:
    route: str                              # "innovation" | "paper"
    system_prompt: str                      # 共同骨架 + 差异板块 (+ 可选 watchlist)
    prompt_version: str                     # 落库可追溯版本号
    thresholds: dict[str, int]              # 按方向独立阈值（严格 > threshold 才留）
    batch_size: int                         # 建议每批送 GPT 篇数
    max_content_chars: int                  # 送 GPT 的正文最大字数
    use_section_extract: bool               # 是否对长文做章节摘取
    dedup_window_days: int                  # 跨站同题去重时间窗（天）
    cross_dedup_high_sim: float             # 语义相似度 >= 此值直接判同题
    cross_dedup_gray_sim: float             # 处于 [gray_sim, high_sim) 走轻量 LLM 复核
    thin_content_chars: int                 # 短于该字数打 content_thin=True（不拦截，留给 GPT 审慎判断）
    scale_gate_strict_macro: bool           # True: scale_ok=False 且 object_level=='macro' 判 0
    param_gate_mode: str                    # "off" | "shadow" | "enforce"
    watchlist_inject_mode: str              # "always" | "on_keyword_hit"


def build_configs(
    watchlist_path: str | None = None,
    *,
    innovation_thresholds: dict[str, int] | None = None,
    paper_thresholds: dict[str, int] | None = None,
) -> tuple[PolicyConfig, PolicyConfig, dict[str, Any]]:
    wl = load_watchlist(watchlist_path)
    wl_ver = wl.get("version") or "none"
    wl_mode = wl.get("inject_mode") or "always"
    wl_block = format_watchlist_for_system(wl)

    inn_thresholds = innovation_thresholds or {
        "ecig_hnb": 57,
        "beauty_device": 55,
        "medical_atomization": 58,
    }
    pap_thresholds = paper_thresholds or {
        "ecig_hnb": 65,
        "beauty_device": 65,
        "medical_atomization": 65,
    }

    inn_cfg = PolicyConfig(
        route="innovation",
        system_prompt=_SHARED_SKELETON + _INNOVATION_POLICY + wl_block,
        prompt_version=f"{PROMPT_BASE_VERSION}_inn+wl_{wl_ver}",
        thresholds=inn_thresholds,
        batch_size=8,
        max_content_chars=6000,
        use_section_extract=False,
        dedup_window_days=7,
        cross_dedup_high_sim=0.90,
        cross_dedup_gray_sim=0.78,
        thin_content_chars=250,
        scale_gate_strict_macro=True,
        param_gate_mode="off",          # 资讯不启参数硬闸，仅靠 Prompt 判定
        watchlist_inject_mode=wl_mode,
    )

    pap_cfg = PolicyConfig(
        route="paper",
        system_prompt=_SHARED_SKELETON + _PAPER_POLICY + wl_block,
        prompt_version=f"{PROMPT_BASE_VERSION}_pap+wl_{wl_ver}",
        thresholds=pap_thresholds,
        batch_size=4,
        max_content_chars=6000,
        use_section_extract=True,
        dedup_window_days=30,
        cross_dedup_high_sim=0.90,
        cross_dedup_gray_sim=0.78,
        thin_content_chars=250,
        scale_gate_strict_macro=True,
        param_gate_mode="shadow",       # 论文先走参数交叉验证影子模式
        watchlist_inject_mode=wl_mode,
    )
    return inn_cfg, pap_cfg, wl


def resolve_route(website: str, default_route: str = "innovation", auto_route: bool = True) -> str:
    """按站点真实体裁纠偏路由（scienceorg -> paper；ieee_spectrum/scientific_american -> innovation）。"""
    if not auto_route:
        return default_route
    w = (website or "").strip().lower()
    if w in PAPER_SITES:
        return "paper"
    if w in INNOVATION_SITES:
        return "innovation"
    return default_route


# 默认导出实例（开箱即用）
INNOVATION_CONFIG, PAPER_CONFIG, WATCHLIST = build_configs()
INNOVATION_SYSTEM_PROMPT = INNOVATION_CONFIG.system_prompt
PAPER_SYSTEM_PROMPT = PAPER_CONFIG.system_prompt

PROMPTS = {
    "innovation": INNOVATION_SYSTEM_PROMPT,
    "paper": PAPER_SYSTEM_PROMPT,
}
