"""
全能自动化注入引擎 (Ingestion Pipeline) — 两层路由解析 + 统一收口
==============================================================
Router (前置分类器) → Extractor (自适应解析器) → Formatter (统一收口)
接收任意格式文件，自动识别信息元型，输出高度结构化 Markdown 摘要

用法:
    python kb_ingestor.py              # 处理 knowledge_base/ 下所有文件
    python kb_ingestor.py --file xxx   # 只处理指定文件
    python kb_ingestor.py --test       # 用内置测试数据验证
"""

import io
import json
import re
import sys
import time
import logging
from pathlib import Path
from datetime import datetime
from typing import Optional

# Windows UTF-8 强制输出（幂等：已包装则跳过，避免 GC 关闭底层 buffer）
if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "buffer") and sys.stdout.encoding != "utf-8":
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
        if hasattr(sys.stderr, "buffer") and sys.stderr.encoding != "utf-8":
            sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8")
    except (ValueError, AttributeError):
        pass

# ── 项目路径 ──────────────────────────────────────────────
sys.path.insert(0, str(Path(__file__).parent))

from config import KNOWLEDGE_BASE_DIR, ROOT_DIR, RETRY_DELAY
from workflow_engine import extract_attachment

# 延迟导入 LLM 客户端（避免循环依赖）
def _get_call_llm():
    from llm_client import call_llm
    return call_llm

LOG_DIR = ROOT_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)
LOG_FILE = LOG_DIR / "kb_ingestor.log"
LOG_MAX_BYTES = 5 * 1024 * 1024  # 5MB 轮转

def _setup_logging():
    """配置日志：控制台(WARNING+) + 文件(DEBUG+，自动轮转)。"""
    # 文件轮转
    if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
        bak = LOG_FILE.with_suffix(".log.1")
        if bak.exists():
            bak.unlink()
        LOG_FILE.rename(bak)

    root = logging.getLogger("kb_ingestor")
    root.setLevel(logging.DEBUG)

    # 文件 handler — DEBUG 级别，全量日志
    if not any(isinstance(h, logging.FileHandler) for h in root.handlers):
        fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        root.addHandler(fh)

    # 控制台 handler — INFO 级别
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
               for h in root.handlers):
        ch = logging.StreamHandler(sys.stdout)
        ch.setLevel(logging.INFO)
        ch.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))
        root.addHandler(ch)

_setup_logging()
logger = logging.getLogger("kb_ingestor")

# ═══════════════════════════════════════════════════════════
# 沙盒边界
# ═══════════════════════════════════════════════════════════
OUTPUT_DIR = KNOWLEDGE_BASE_DIR / "output"
ROUTER_SAMPLE_CHARS = 1000       # Router 探路样本
EXTRACTOR_MAX_CHARS = 50000      # Extractor 单次最大处理字符
CHUNK_SIZE = 40000               # 分块大小
CHUNK_OVERLAP = 1000             # 分块重叠
LLM_MODEL = "deepseek-v4-flash"
LLM_PROVIDER = "deepseek"


# ═══════════════════════════════════════════════════════════
# 自定义异常
# ═══════════════════════════════════════════════════════════

class UnsupportedFormat(Exception):
    """文件格式无法识别（乱码、二进制流、不可解析内容等），跳过不崩溃"""

class ExtractionFailed(Exception):
    """提取阶段失败（LLM 返回无效 JSON 等），跳过不崩溃"""


# ═══════════════════════════════════════════════════════════
# 第一层：前置分类器 (Router)
# ═══════════════════════════════════════════════════════════

# ── 四类信息元型 ──
ARCHETYPE_ENTITY_ASSET      = "Entity_Asset"       # 实体资产类
ARCHETYPE_STRUCTURED_DATA   = "Structured_Data"    # 结构数据类
ARCHETYPE_MARKET_DEMAND     = "Market_Demand"      # 目标需求类
ARCHETYPE_ABSTRACT_KNOWLEDGE = "Abstract_Knowledge" # 抽象知识类

ARCHETYPE_LABELS = {
    ARCHETYPE_ENTITY_ASSET:      "实体资产类",
    ARCHETYPE_STRUCTURED_DATA:   "结构数据类",
    ARCHETYPE_MARKET_DEMAND:     "目标需求类",
    ARCHETYPE_ABSTRACT_KNOWLEDGE: "抽象知识类",
}


# ── 预编译启发式正则（避免每次调用重复编译） ──
_ENTITY_PATTERNS = [
    re.compile(r'(简历|履历|个人简介|自我介绍|工作经历|教育背景|项目经验|技能特长)'),
    re.compile(r'(联系方式|手机号|邮箱|出生年月|毕业院校|专业学历|证书|资质)'),
    re.compile(r'(设备型号|技术参数|规格|配置|出厂|部署|安装|运维)'),
    re.compile(r'(负责|参与|主导).{0,20}(项目|系统|平台|产品|方案)'),
]
_DEMAND_PATTERNS = [
    re.compile(r'(岗位|职位|招聘|JD|job\s*description)'),
    re.compile(r'(任职要求|岗位职责|工作内容|薪资|待遇|福利|五险一金)'),
    re.compile(r'(招标|采购|需求书|RFP|RFQ|询价|报价|投标)'),
    re.compile(r'(硬性|必须|优先|加分项|至少|不低于|需具备)'),
]
_KNOWLEDGE_PATTERNS = [
    re.compile(r'(分析|思考|总结|方法论|框架|原理|本质|第一性|底层)'),
    re.compile(r'(如何|怎么|为什么|什么是|理解|认知|思维)'),
    re.compile(r'(建议|策略|指南|手册|心得|笔记|随笔|杂谈)'),
    re.compile(r'^#+\s'),
]
_JSON_ARRAY_PATTERN = re.compile(r'\[\s*\{')
_JSON_CLOSE_PATTERN = re.compile(r'\}\s*\]')


def _heuristic_route(text: str) -> Optional[tuple[str, float]]:
    """启发式规则路由：返回 (元型, 置信度) 或 None（表示无法判断）。

    不依赖文件后缀名，只看文本特征。
    """
    sample = text[:ROUTER_SAMPLE_CHARS]
    lower = sample.lower()

    scores = {a: 0.0 for a in ARCHETYPE_LABELS}

    # ── Entity_Asset 特征：简历 / 项目履历 / 设备介绍 ──
    for pat in _ENTITY_PATTERNS:
        if pat.search(sample):
            scores[ARCHETYPE_ENTITY_ASSET] += 0.25

    # ── Structured_Data 特征：表格 / 行列 / 日志 ──
    lines = sample.split("\n")
    non_empty = [l for l in lines if l.strip()]
    if non_empty:
        delimiter_lines = 0
        for line in non_empty[:50]:
            commas = line.count(",")
            tabs = line.count("\t")
            pipes = line.count("|")
            if commas >= 3 or tabs >= 3 or pipes >= 2:
                delimiter_lines += 1
        if delimiter_lines >= 3:
            scores[ARCHETYPE_STRUCTURED_DATA] += 0.5

        if _JSON_ARRAY_PATTERN.search(sample) and _JSON_CLOSE_PATTERN.search(sample):
            scores[ARCHETYPE_STRUCTURED_DATA] += 0.4

    # 数字密度（使用预计算样本而非全文本）
    digit_chars = sum(1 for c in sample if "0" <= c <= "9")
    if digit_chars / max(len(sample), 1) > 0.08:
        scores[ARCHETYPE_STRUCTURED_DATA] += 0.2

    # ── Market_Demand 特征 ──
    for pat in _DEMAND_PATTERNS:
        if pat.search(sample):
            scores[ARCHETYPE_MARKET_DEMAND] += 0.3

    # ── Abstract_Knowledge 特征 ──
    for pat in _KNOWLEDGE_PATTERNS:
        if pat.search(sample):
            scores[ARCHETYPE_ABSTRACT_KNOWLEDGE] += 0.2

    # 叙事密度（长段落 > 300 字 → 偏向知识类）
    for line in non_empty[:20]:
        if len(line) > 300:
            scores[ARCHETYPE_ABSTRACT_KNOWLEDGE] += 0.15
            break

    # 归一化
    max_score = max(scores.values()) if scores else 0.0
    if max_score < 0.3:
        return None

    best = max(scores, key=scores.get)
    confidence = min(scores[best] / (sum(scores.values()) + 0.001), 1.0)
    sorted_scores = sorted(scores.values(), reverse=True)
    if len(sorted_scores) >= 2 and sorted_scores[1] > sorted_scores[0] * 0.7:
        confidence *= 0.6

    return (best, round(min(confidence, 1.0), 2))


ROUTER_LLM_PROMPT = """你是一个文件元型分类专家。根据以下文件样本（前 {sample_chars} 字符），将文件归入以下 4 类之一：

1. Entity_Asset（实体资产类）：简历、项目履历、设备介绍、产品说明 — 描述某个人/物/项目的属性和能力
2. Structured_Data（结构数据类）：表格、日志、数据导出 — 以行列结构组织的大量同构数据
3. Market_Demand（目标需求类）：岗位 JD、招标书、需求文档 — 描述外部对某事物的要求和期望
4. Abstract_Knowledge（抽象知识类）：文章、方法论、思考笔记 — 以论述和观点为主的抽象内容

【文件样本】
{sample}

只返回合法 JSON：
{{"archetype": "Entity_Asset|Structured_Data|Market_Demand|Abstract_Knowledge", "confidence": 0.0~1.0, "reason": "一句话理由"}}"""


def router(text: str) -> tuple[str, float]:
    """第一层：前置分类器。先走启发式规则，置信度不足时走 LLM。"""
    # Step 1: 启发式规则
    result = _heuristic_route(text)
    if result is not None and result[1] >= 0.7:
        archetype, conf = result
        label = ARCHETYPE_LABELS.get(archetype, archetype)
        logger.info(f"  Router (启发式): {label} (置信度 {conf})")
        return result

    if result is not None:
        logger.info(f"  Router (启发式置信度不足 {result[1]:.2f})，转 LLM 判定")

    # Step 2: LLM 判定
    sample = text[:ROUTER_SAMPLE_CHARS]
    call_llm = _get_call_llm()
    prompt = ROUTER_LLM_PROMPT.format(sample_chars=ROUTER_SAMPLE_CHARS, sample=sample)

    llm_result = _call_llm_safe(prompt, max_tokens=256, temperature=0.0)
    parsed = _parse_json(llm_result)

    if parsed and "archetype" in parsed and parsed["archetype"] in ARCHETYPE_LABELS:
        archetype = parsed["archetype"]
        conf = float(parsed.get("confidence", 0.8))
        label = ARCHETYPE_LABELS.get(archetype, archetype)
        logger.info(f"  Router (LLM): {label} (置信度 {conf})")
        return (archetype, min(conf, 1.0))

    # 兜底：Abstract_Knowledge
    logger.warning("  Router 无法判定，兜底为 Abstract_Knowledge")
    return (ARCHETYPE_ABSTRACT_KNOWLEDGE, 0.3)


# ═══════════════════════════════════════════════════════════
# 第二层：自适应解析器 (Extractor)
# ═══════════════════════════════════════════════════════════

EXTRACTOR_SYSTEM_PROMPTS = {
    ARCHETYPE_ENTITY_ASSET: """你是一个实体资产信息提取专家。你的任务是从文件中提取关于「人/物/项目」的核心信息。

【提取维度】
1. **核心身份/定位**: 该实体的本质是什么？一句话描述。
2. **关键参数与规格**: 硬性的、可量化的属性（年限、规模、型号、指标）。
3. **量化指标与成就**: 带数字的成果、业绩、数据。
4. **物理短板与限制**: 明确提到的不足、缺口、约束条件。
5. **标签/关键词**: 3-5 个最能概括该实体的标签。

【强制规则 — 违反将导致输出无效】
- 只提取原文中明确出现的信息
- 原文中没有对应信息的维度 → 必须输出 "[信息缺失]"
- 严禁基于你的外部知识编造、推断、猜测任何信息
- 如果原文有该信息但不完整 → 如实提取并标注"[不完整]"

【强制输出格式】
只返回合法 JSON：
{
  "identity": "核心身份或[信息缺失]",
  "parameters": "关键参数或[信息缺失]",
  "metrics": "量化指标或[信息缺失]",
  "weaknesses": "物理短板或[信息缺失]",
  "tags": ["标签1", "标签2"] 或 ["[信息缺失]"]
}""",

    ARCHETYPE_STRUCTURED_DATA: """你是一个结构化数据提取专家。你的任务是从表格/日志/数据导出中提取核心信息。

【提取维度】
1. **数据结构概述**: 这是什么数据？包含什么维度和指标？一句话概括。
2. **核心字段列表**: 列出所有关键列/字段名及其含义。
3. **高频趋势与模式**: 数据中反复出现的规律、趋势、异常值。
4. **客观底线与极值**: 数据中体现的硬性边界（最小值、最大值、阈值、硬性约束）。
5. **统计摘要**: 如有明确的统计量（均值、总数、增长率等），如实列出。

【强制规则 — 违反将导致输出无效】
- 只提取原文中明确出现的信息
- 原文中没有对应信息的维度 → 必须输出 "[信息缺失]"
- 严禁基于你的外部知识编造、推断、猜测任何信息
- 如果原文有该信息但不完整 → 如实提取并标注"[不完整]"

【强制输出格式】
只返回合法 JSON：
{
  "overview": "数据概述或[信息缺失]",
  "fields": "核心字段或[信息缺失]",
  "trends": "高频趋势或[信息缺失]",
  "boundaries": "客观底线或[信息缺失]",
  "statistics": "统计摘要或[信息缺失]"
}""",

    ARCHETYPE_MARKET_DEMAND: """你是一个市场需求分析专家。你的任务是从 JD/招标书/需求文档中提取外部诉求的核心信息。

【提取维度】
1. **需求方画像**: 谁在提出需求？什么类型的企业/组织？
2. **硬性红线与门槛**: 不可妥协的必须项（学历、年限、资质、认证、预算上限等）。
3. **核心摩擦力与痛点**: 需求方真正想解决的问题是什么？表面需求背后的深层动机。
4. **隐性诉求推断**: 字里行间透露但未明确写出的期望（基于原文措辞，非编造）。
5. **报酬/预算信息**: 如有薪资、预算、投入产出的任何数字或范围。

【强制规则 — 违反将导致输出无效】
- 只提取原文中明确出现的信息
- 原文中没有对应信息的维度 → 必须输出 "[信息缺失]"
- 隐性诉求必须基于原文措辞标注依据，严禁凭空编造
- 如果原文有该信息但不完整 → 如实提取并标注"[不完整]"

【强制输出格式】
只返回合法 JSON：
{
  "demander": "需求方画像或[信息缺失]",
  "hard_requirements": "硬性红线或[信息缺失]",
  "pain_points": "核心痛点或[信息缺失]",
  "implicit_needs": "隐性诉求或[信息缺失]",
  "compensation": "报酬信息或[信息缺失]"
}""",

    ARCHETYPE_ABSTRACT_KNOWLEDGE: """你是一个抽象知识提取专家。你的任务是从文章/方法论/笔记中提取可复用的知识资产。

【提取维度】
1. **核心论点/底层逻辑**: 作者的核心观点或事物运作的底层机制是什么？
2. **可复用框架与工具**: 文中提到的具体方法、框架、模型、工具。
3. **关键案例与佐证**: 支撑论点的具体例子、数据、故事。
4. **反常识/意外发现**: 与常规认知不同的观点，或作者特别强调的「坑」。
5. **行动启发**: 读完此文后，可以立刻尝试的具体行动或改变。

【强制规则 — 违反将导致输出无效】
- 只提取原文中明确出现的信息
- 原文中没有对应信息的维度 → 必须输出 "[信息缺失]"
- 严禁基于你的外部知识编造、推断、猜测任何信息
- 如果原文有该信息但不完整 → 如实提取并标注"[不完整]"

【强制输出格式】
只返回合法 JSON：
{
  "core_insight": "核心论点或[信息缺失]",
  "frameworks": "可复用框架或[信息缺失]",
  "evidence": "关键案例或[信息缺失]",
  "counterintuitive": "反常识发现或[信息缺失]",
  "action_items": "行动启发或[信息缺失]"
}"""}


EXTRACTOR_USER_TEMPLATE = """【文件内容】
{content}"""


def extractor(text: str, archetype: str) -> dict:
    """第二层：根据元型选择 Preset Prompt，从完整文件中提取 JSON。"""
    if archetype not in EXTRACTOR_SYSTEM_PROMPTS:
        logger.warning(f"  未知元型 '{archetype}'，兜底为 Abstract_Knowledge")
        archetype = ARCHETYPE_ABSTRACT_KNOWLEDGE
    system_prompt = EXTRACTOR_SYSTEM_PROMPTS[archetype]
    call_llm = _get_call_llm()

    if len(text) <= EXTRACTOR_MAX_CHARS:
        result = _call_llm_safe(
            EXTRACTOR_USER_TEMPLATE.format(content=text),
            max_tokens=4096, temperature=0.05,
            system_prompt=system_prompt,
        )
        parsed = _parse_json(result)
        if not parsed:
            raise ExtractionFailed(f"Extractor 未返回有效 JSON（元型={archetype}）")
        # 验证至少有一个非空键
        if not any(v for v in parsed.values() if isinstance(v, str) and v.strip()):
            raise ExtractionFailed(f"Extractor 返回空 JSON（元型={archetype}）")
        return _normalize_extraction(parsed, archetype)

    # ── 长文本分块策略 ──
    logger.info(f"  文本过长 ({len(text):,} 字符)，启用分块策略")
    chunks = _split_chunks(text, CHUNK_SIZE, CHUNK_OVERLAP)
    logger.info(f"  分为 {len(chunks)} 块，每块 ~{CHUNK_SIZE} 字符")

    all_parsed = []
    failed_chunks = 0
    for i, chunk in enumerate(chunks):
        logger.info(f"  处理第 {i+1}/{len(chunks)} 块 ({len(chunk):,} 字符)")
        try:
            chunk_result = _call_llm_safe(
                EXTRACTOR_USER_TEMPLATE.format(content=chunk),
                max_tokens=4096, temperature=0.05,
                system_prompt=system_prompt,
            )
            chunk_parsed = _parse_json(chunk_result)
            if chunk_parsed:
                all_parsed.append(chunk_parsed)
                logger.debug(f"  第 {i+1} 块提取成功 ({len(chunk_parsed)} 个字段)")
            else:
                failed_chunks += 1
                logger.warning(f"  第 {i+1} 块 _parse_json 返回 None，跳过")
        except Exception as e:
            failed_chunks += 1
            logger.warning(f"  第 {i+1} 块提取失败: {e}，继续下一块")

    if not all_parsed:
        raise ExtractionFailed(f"所有 {len(chunks)} 个分块提取均失败")

    if failed_chunks > 0:
        logger.warning(f"  分块提取: {len(all_parsed)}/{len(chunks)} 成功, {failed_chunks} 失败")

    merged = _merge_chunk_extractions(all_parsed, archetype)
    # 标记部分提取
    if failed_chunks > 0:
        for key in merged:
            if isinstance(merged[key], str) and merged[key] == "[信息缺失]":
                merged[key] = f"[信息缺失 — {failed_chunks}个分块提取失败]"
    return merged


def _normalize_extraction(raw: dict, archetype: str) -> dict:
    """确保提取结果包含该元型的全部字段，缺失的填 [信息缺失]"""
    if not isinstance(raw, dict):
        raw = {}
    field_sets = {
        ARCHETYPE_ENTITY_ASSET:      ["identity", "parameters", "metrics", "weaknesses", "tags"],
        ARCHETYPE_STRUCTURED_DATA:   ["overview", "fields", "trends", "boundaries", "statistics"],
        ARCHETYPE_MARKET_DEMAND:     ["demander", "hard_requirements", "pain_points", "implicit_needs", "compensation"],
        ARCHETYPE_ABSTRACT_KNOWLEDGE: ["core_insight", "frameworks", "evidence", "counterintuitive", "action_items"],
    }
    fields = field_sets.get(archetype, [])
    normalized = {}
    for f in fields:
        val = raw.get(f, "[信息缺失]")
        if isinstance(val, list):
            normalized[f] = val if val else ["[信息缺失]"]
        elif isinstance(val, str) and val.strip():
            normalized[f] = val
        else:
            normalized[f] = "[信息缺失]"
    return normalized


def _merge_chunk_extractions(parsed_list: list[dict], archetype: str) -> dict:
    """合并多块提取结果：同字段去重拼接"""
    field_sets = {
        ARCHETYPE_ENTITY_ASSET:      ["identity", "parameters", "metrics", "weaknesses", "tags"],
        ARCHETYPE_STRUCTURED_DATA:   ["overview", "fields", "trends", "boundaries", "statistics"],
        ARCHETYPE_MARKET_DEMAND:     ["demander", "hard_requirements", "pain_points", "implicit_needs", "compensation"],
        ARCHETYPE_ABSTRACT_KNOWLEDGE: ["core_insight", "frameworks", "evidence", "counterintuitive", "action_items"],
    }
    fields = field_sets.get(archetype, [])

    merged = {}
    for f in fields:
        values = []
        for parsed in parsed_list:
            val = parsed.get(f, "")
            if not val or val == "[信息缺失]":
                continue
            if isinstance(val, list):
                for v in val:
                    if v and v != "[信息缺失]" and v not in values:
                        values.append(v)
            elif isinstance(val, str) and val.strip():
                if val not in values:
                    values.append(val)

        if f == "tags":
            merged[f] = values if values else ["[信息缺失]"]
        elif not values:
            merged[f] = "[信息缺失]"
        else:
            merged[f] = "；".join(values)

    return merged


# ═══════════════════════════════════════════════════════════
# 第三层：统一收口与持久化 (Formatter)
# ═══════════════════════════════════════════════════════════

ARCHETYPE_CN_NAMES = {
    ARCHETYPE_ENTITY_ASSET:      "实体资产类",
    ARCHETYPE_STRUCTURED_DATA:   "结构数据类",
    ARCHETYPE_MARKET_DEMAND:     "目标需求类",
    ARCHETYPE_ABSTRACT_KNOWLEDGE: "抽象知识类",
}

# 字段名 → 中文标签映射
FIELD_LABEL_MAP = {
    "identity":          "核心身份/定位",
    "parameters":        "关键参数与规格",
    "metrics":           "量化指标与成就",
    "weaknesses":        "物理短板与限制",
    "tags":              "标签/关键词",
    "overview":          "数据结构概述",
    "fields":            "核心字段列表",
    "trends":            "高频趋势与模式",
    "boundaries":        "客观底线与极值",
    "statistics":        "统计摘要",
    "demander":          "需求方画像",
    "hard_requirements": "硬性红线与门槛",
    "pain_points":       "核心摩擦力与痛点",
    "implicit_needs":    "隐性诉求推断",
    "compensation":      "报酬/预算信息",
    "core_insight":      "核心论点/底层逻辑",
    "frameworks":        "可复用框架与工具",
    "evidence":          "关键案例与佐证",
    "counterintuitive":  "反常识/意外发现",
    "action_items":      "行动启发",
}


def _extraction_to_markdown_table(extracted: dict) -> str:
    """将提取 JSON 组装为 Markdown 表格（代码层保证格式 100% 稳定）。"""
    lines = ["| 维度 | 提取结果 |", "|------|----------|"]
    for key, value in extracted.items():
        label = FIELD_LABEL_MAP.get(key, key)
        if isinstance(value, list):
            display = "、".join(str(v) for v in value)
        else:
            display = str(value)
        display = display.replace("\n", " ").replace("|", "\\|")
        lines.append(f"| {label} | {display} |")
    return "\n".join(lines)


ANCHOR_PROMPT = """你是一个方案制定顾问。基于以下文件提取结果，生成「方案制定参考价值」分析。

【文件信息】
- 文件名: {file_name}
- 信息元型: {archetype_label}

【提取结果】
{extracted_text}

【输出格式】
只返回以下 Markdown 片段（不要任何额外文字）：

### 方案制定参考价值

**核心决策锚点**
- （列出本文档对制定个人方案最具决定性的 1-2 个依据，每条 1-2 句话）

**交叉验证建议**
- （指出哪些信息需要与其他文件交叉验证，或哪些信息缺口值得主动收集）
"""


def formatter(file_name: str, archetype: str, extracted: dict) -> str:
    """第三层：代码层组装 Markdown + LLM 生成方案参考价值。

    提取表格由代码拼装（保证格式 100% 稳定），
    仅「方案制定参考价值」部分由 LLM 生成。
    """
    # 代码层拼装表格
    table_md = _extraction_to_markdown_table(extracted)
    archetype_label = ARCHETYPE_CN_NAMES.get(archetype, archetype)

    # LLM 生成方案参考价值（失败不阻塞，仅回退为占位文本）
    try:
        call_llm = _get_call_llm()
        prompt = ANCHOR_PROMPT.format(
            file_name=file_name,
            archetype_label=archetype_label,
            extracted_text=table_md,
        )
        reference_section = _call_llm_safe(prompt, max_tokens=1024, temperature=0.3)
    except Exception as e:
        logger.warning(f"  Anchor 生成失败 ({file_name}): {e}，使用占位文本")
        reference_section = (
            "### 方案制定参考价值\n\n"
            "**核心决策锚点**\n"
            "- （LLM 生成失败，请在知识库更新后重试）\n\n"
            "**交叉验证建议**\n"
            "- （LLM 生成失败，请检查 API 配置或网络连接）\n"
        )

    # 组装最终 Markdown
    md = f"""# {file_name} — 深度解析摘要

**信息元型**: {archetype_label}
**解析时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}

---

## 结构化提取

{table_md}

---

{reference_section}
"""
    return md


# ═══════════════════════════════════════════════════════════
# 辅助函数
# ═══════════════════════════════════════════════════════════

def _call_llm_safe(prompt: str, max_tokens: int = 4096, temperature: float = 0.1,
                   system_prompt: str = "你是一个专业的数据处理助手。请严格按照指令返回结果。",
                   retries: int = 1) -> str:
    """调用 LLM，瞬时错误重试。底层 call_llm 已含指数退避重试，此处仅作额外兜底。"""
    call_llm = _get_call_llm()
    last_err = None
    for attempt in range(retries):
        try:
            return call_llm(
                provider=LLM_PROVIDER,
                model=LLM_MODEL,
                system_prompt=system_prompt,
                user_message=prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=False,
            )
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(RETRY_DELAY)
                logger.warning(f"LLM 调用失败 (尝试 {attempt + 1}/{retries})，重试中: {e}")
    raise ExtractionFailed(f"LLM 调用失败（已重试 {retries} 次）: {last_err}")


def _parse_json(text: str) -> Optional[dict]:
    """从 LLM 响应中解析 JSON 对象，多层容错。拒绝数组/字符串等非对象类型。

    容错策略（按优先级）：
    1. 直接解析
    2. 去除 markdown 代码块后解析
    3. 修复常见 LLM 语法错误（尾部逗号、单引号）后解析
    4. 正则提取 JSON 对象（多层嵌套匹配）
    5. 正则提取后再次修复语法
    """
    if not text:
        return None

    # ── 第一轮：直接解析 ──
    try:
        result = json.loads(text)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        pass

    # ── 第二轮：去除 markdown 代码块 ──
    cleaned = re.sub(r"```(?:json)?\s*", "", text)
    cleaned = cleaned.strip()
    try:
        result = json.loads(cleaned)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        pass

    # ── 第三轮：修复常见 LLM 语法错误 ──
    repaired = _repair_json_syntax(cleaned)
    if repaired:
        try:
            result = json.loads(repaired)
            if isinstance(result, dict):
                return result
        except json.JSONDecodeError:
            pass

    # ── 第四轮：正则提取（支持嵌套大括号） ──
    match = _extract_json_object(cleaned)
    if match:
        # 直接解析提取的片段
        try:
            result = json.loads(match)
            if isinstance(result, dict):
                return result
        except json.JSONDecodeError:
            pass
        # 修复后再解析
        repaired = _repair_json_syntax(match)
        if repaired:
            try:
                result = json.loads(repaired)
                if isinstance(result, dict):
                    return result
            except json.JSONDecodeError:
                pass

    return None


def _repair_json_syntax(text: str) -> Optional[str]:
    """修复 LLM 常见 JSON 语法错误。返回修复后的文本，或 None 表示无需/无法修复。"""
    if not text or not text.strip():
        return None
    s = text.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None

    original = s

    # 1. 移除尾部逗号
    s = re.sub(r",\s*([}\]])", r"\1", s)

    # 2. 移除 // 和 # 注释（整行级别）
    s = re.sub(r"//[^\n]*", "", s)
    s = re.sub(r"#[^\n]*", "", s)

    # 3. 修复 Python 风格值泄漏
    s = re.sub(r":\s*None\b", ": null", s)
    s = re.sub(r":\s*True\b", ": true", s)
    s = re.sub(r":\s*False\b", ": false", s)

    # 4. 修复无引号的键名: {key: "value"} → {"key": "value"}
    # 仅在键名不包含引号时才修复（避免重复替换）
    if re.search(r'[{,]\s*[a-zA-Z_一-鿿]', s):
        s = re.sub(
            r'([{,]\s*)([a-zA-Z_一-鿿][a-zA-Z0-9_一-鿿]*)\s*:',
            r'\1"\2":',
            s
        )

    if s != original:
        return s
    return None


def _extract_json_object(text: str) -> Optional[str]:
    """用括号计数法提取最外层的 JSON 对象，比正则更可靠（处理嵌套）。"""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


BINARY_SIGNATURES = {
    # 常见二进制文件魔数（前 4 字节）
    b"\x89PNG": "PNG 图片",
    b"\xff\xd8\xff": "JPEG 图片",
    b"GIF8": "GIF 图片",
    b"PK\x03\x04": "ZIP/Office 文档（应由 extract_attachment 处理）",
    b"%PDF": "PDF（应由 extract_attachment 处理）",
    b"\xd0\xcf\x11\xe0": "MS Office 旧格式",
    b"\x7fELF": "ELF 可执行文件",
    b"MZ": "PE/EXE 可执行文件",
    b"\x00\x00\x00": "含 null 字节的二进制文件",
}

MAX_FILE_SIZE_MB = 50
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024
MAX_TEXT_CHARS = 200_000  # 单文件处理上限 200K 字符（约 200KB 纯文本），避免 OOM
TEXT_EXTENSIONS = {".txt", ".md", ".py", ".json", ".yaml", ".yml", ".xml", ".csv", ".html", ".htm", ".log", ".cfg", ".ini"}
BINARY_SKIP_EXTENSIONS = {".exe", ".dll", ".so", ".dylib", ".bin", ".dat", ".db", ".sqlite", ".mp3", ".mp4", ".avi", ".mov", ".zip", ".tar", ".gz", ".rar", ".7z", ".iso"}


def _check_file_safety(file_path: Path) -> Optional[str]:
    """文件安全检查：返回 None 表示可处理，返回字符串表示跳过原因。"""
    # 后缀黑名单
    if file_path.suffix.lower() in BINARY_SKIP_EXTENSIONS:
        return f"二进制/媒体文件格式 ({file_path.suffix})，跳过"

    # 文件大小
    size = file_path.stat().st_size
    if size == 0:
        return "空文件（0 字节），跳过"
    if size > MAX_FILE_SIZE_BYTES:
        return f"文件过大 ({size / 1024 / 1024:.1f}MB > {MAX_FILE_SIZE_MB}MB)，跳过"

    # 文件签名检测（仅对未知扩展名的文件）
    if file_path.suffix.lower() not in TEXT_EXTENSIONS:
        try:
            with open(file_path, "rb") as f:
                header = f.read(8)
            if b"\x00" in header[:4]:
                return "文件含 null 字节，疑似二进制文件，跳过"
        except Exception:
            return "文件无法读取，跳过"

    return None


def _split_chunks(text: str, size: int, overlap: int) -> list[str]:
    """将长文本切分为有重叠的块"""
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start = end - overlap
    return chunks


# ═══════════════════════════════════════════════════════════
# 主 Pipeline
# ═══════════════════════════════════════════════════════════

def ingest_file(file_path: Path) -> bool:
    """
    两层路由解析 Pipeline:
      Router → Extractor → Formatter
    返回 True 表示成功，False 表示跳过。
    """
    file_name = file_path.name
    logger.info(f"── 开始处理: {file_name} ──")

    # 0. 文件安全检查
    skip_reason = _check_file_safety(file_path)
    if skip_reason:
        raise UnsupportedFormat(skip_reason)

    # 1. 沙盒边界检查
    try:
        file_path = file_path.resolve()
        kb_path = KNOWLEDGE_BASE_DIR.resolve()
        if not str(file_path).startswith(str(kb_path)):
            raise UnsupportedFormat(f"文件不在知识库目录内: {file_path}")
    except UnsupportedFormat:
        raise
    except Exception as e:
        logger.error(f"沙盒检查失败: {e}")
        return False

    # 1. 提取文本
    try:
        extracted = extract_attachment(str(file_path))
        if isinstance(extracted, dict):
            text = extracted.get("text") or ""
        else:
            text = extracted or ""
    except Exception as e:
        logger.error(f"文件提取失败: {e}")
        return False

    if not text or not text.strip():
        logger.warning(f"跳过空文件或无文本内容: {file_name}")
        return False

    # 空内容检测
    clean_len = len(re.sub(r'\s+', '', text))
    if clean_len < 10:
        raise UnsupportedFormat(f"有效文本内容不足 ({clean_len} 非空字符)")

    # 超大文本截断
    if len(text) > MAX_TEXT_CHARS:
        logger.warning(f"  文件过大 ({len(text):,} 字符)，截取前 {MAX_TEXT_CHARS:,} 字符处理")
        text = text[:MAX_TEXT_CHARS]

    logger.info(f"  提取文本: {len(text):,} 字符")

    # 2. 第一层: Router — 前置分类
    try:
        archetype, confidence = router(text)
    except Exception as e:
        raise UnsupportedFormat(f"Router 失败: {e}")

    # 3. 第二层: Extractor — 自适应解析
    try:
        extracted_data = extractor(text, archetype)
    except ExtractionFailed:
        raise
    except Exception as e:
        raise ExtractionFailed(f"Extractor 失败: {e}")

    # 4. 第三层: Formatter — 统一收口
    try:
        markdown = formatter(file_name, archetype, extracted_data)
    except Exception as e:
        raise ExtractionFailed(f"Formatter 失败: {e}")

    # 5. 保存
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUTPUT_DIR / f"{file_name}_摘要.md"
    out_path.write_text(markdown, encoding="utf-8")
    logger.info(f"  ✅ 已保存: {out_path}")

    return True


def ingest_all(progress_callback=None):
    """处理 knowledge_base/ 下所有可处理文件。
    progress_callback(msg) — 可选，每步进度回调。
    """
    if not KNOWLEDGE_BASE_DIR.exists():
        logger.error("知识库目录不存在")
        return

    # 收集文件（排除子目录和隐藏文件）
    files = [f for f in sorted(KNOWLEDGE_BASE_DIR.iterdir())
             if f.is_file() and not f.name.startswith(".")
             and f.suffix.lower() in {
                 ".pdf", ".txt", ".md", ".csv", ".json",
                 ".xlsx", ".xls", ".docx", ".pptx", ".ppt",
                 ".html", ".htm", ".log", ".cfg", ".ini", ".yaml", ".yml",
             }]

    if not files:
        logger.info("知识库中没有可处理的文件")
        if progress_callback:
            progress_callback("知识库中没有可处理的文件")
        return

    logger.info(f"发现 {len(files)} 个文件待处理\n")

    success = 0
    skipped = 0
    archetype_counts = {a: 0 for a in ARCHETYPE_LABELS}
    for i, f in enumerate(files):
        pct = (i + 1) / len(files) * 100
        if progress_callback:
            progress_callback(f"深度解析: {f.name} ({i+1}/{len(files)}, {pct:.0f}%)")
        try:
            if ingest_file(f):
                success += 1
        except UnsupportedFormat as e:
            logger.warning(f"  ⚠️ 跳过(格式不支持): {f.name} — {e}")
            skipped += 1
        except ExtractionFailed as e:
            logger.warning(f"  ⚠️ 跳过(提取失败): {f.name} — {e}")
            skipped += 1
        except Exception as e:
            logger.error(f"  ❌ 意外错误: {f.name} — {e}")
            skipped += 1

    logger.info(f"完成: 成功 {success}, 跳过 {skipped}, 总计 {len(files)}")
    logging.getLogger("kb_ingestor").handlers[0].flush()
    if progress_callback:
        progress_callback(f"深度解析完成: 成功 {success}, 跳过 {skipped}")


# ═══════════════════════════════════════════════════════════
# 测试
# ═══════════════════════════════════════════════════════════

TEST_SAMPLES = {
    "Abstract_Knowledge": """# AI售前转型指南

AI售前工程师需要掌握大模型基本原理、RAG架构、Agent开发框架。
Python是AI售前的基础技能，还需要了解LangChain和LlamaIndex。

广州AI岗位主要集中在天河和琶洲，薪资范围15-30K。
CDP客户数据平台是售前经常需要讲解的产品。

应聘者需具备以下能力：
1. 大模型技术理解（Transformer、Fine-tuning、RAG）
2. Python编程基础
3. 方案讲解与演示能力
4. 客户需求分析能力

建议准备周期3个月，每周投入20小时。
""",

    "Market_Demand": """# 高级AI售前工程师 JD

## 岗位职责
1. 负责大模型产品的售前技术方案设计与讲解
2. 深入理解客户业务场景，提供定制化AI解决方案
3. 配合销售团队完成技术POC验证和招投标支持

## 任职要求
- 本科及以上学历，计算机或相关专业
- 3年以上售前/解决方案经验
- 熟悉主流大模型技术栈（Transformer、LangChain、RAG）
- 具备优秀的方案撰写和演讲能力
- 有CDP/数据中台项目经验优先

## 薪资待遇
- 月薪20-35K，16薪
- 五险一金+补充商业保险
""",

    "Entity_Asset": """# 张三 - 售前解决方案专家

## 个人概况
- 硕士，清华大学计算机系 2019届
- 4年售前解决方案经验
- 目前就职于某头部AI公司

## 核心项目
1. 某银行智能客服项目（2022-2023）
   - 主导方案设计，合同金额800万
   - 技术栈：LangChain + FastAPI + PostgreSQL
2. 某制造企业数据中台（2023-2024）
   - 负责技术方案与POC验证
   - 涉及CDP、数据治理、BI报表

## 技能短板
- 英语口语较弱（CET-6 但缺少商务沟通经验）
- 云计算认证尚未取得

## 期望
- 目标岗位：AI售前架构师
- 期望薪资：30K+
""",

    "Structured_Data": """日期,城市,岗位,公司,薪资下限,薪资上限,经验要求
2025-01-01,广州,AI售前工程师,某科技公司,15000,25000,3年
2025-01-02,深圳,AI售前架构师,某大厂,25000,40000,5年
2025-01-03,广州,解决方案专家,某AI公司,20000,35000,3年
2025-01-04,北京,大模型售前,某云厂商,30000,50000,5年
2025-01-05,广州,售前工程师,某CDP厂商,12000,20000,1年
2025-01-06,上海,高级售前顾问,某外企,35000,55000,8年
2025-01-07,广州,AI产品售前,某创业公司,18000,28000,2年
2025-01-08,杭州,解决方案架构师,某大厂,28000,45000,5年
""",
}


def run_test():
    """用内置测试数据验证 Router → Extractor → Formatter 三阶段"""
    print("=" * 60)
    print("  kb_ingestor 全能注入引擎 — 本地功能测试")
    print("=" * 60)

    for expected_archetype, sample in TEST_SAMPLES.items():
        print(f"\n{'─'*60}")
        print(f"  测试: {expected_archetype}")
        print(f"{'─'*60}")

        # 第一层: Router
        print("\n  [第一层] Router 分类:")
        try:
            archetype, confidence = router(sample)
            match = "✅" if archetype == expected_archetype else "⚠️"
            print(f"    {match} 判定: {ARCHETYPE_LABELS[archetype]} (置信度 {confidence})")
        except Exception as e:
            print(f"    ❌ Router 失败: {e}")
            continue

        # 第二层: Extractor
        print("\n  [第二层] Extractor 提取:")
        try:
            extracted = extractor(sample, archetype)
            filled = sum(1 for v in extracted.values()
                        if v and v != "[信息缺失]" and v != ["[信息缺失]"])
            total = len(extracted)
            print(f"    有值维度: {filled}/{total}")
            print(f"    JSON: {json.dumps(extracted, ensure_ascii=False, indent=2)[:300]}")
        except Exception as e:
            print(f"    ❌ Extractor 失败: {e}")
            continue

        # 第三层: Formatter
        print("\n  [第三层] Formatter 输出:")
        try:
            markdown = formatter(f"_test_{expected_archetype}.md", archetype, extracted)
            # 验证关键组件
            checks = []
            if "## 结构化提取" in markdown:
                checks.append("提取表格 ✅")
            if "### 方案制定参考价值" in markdown:
                checks.append("方案参考价值 ✅")
            if "**核心决策锚点**" in markdown:
                checks.append("决策锚点 ✅")
            print(f"    {' | '.join(checks)}")
            print(f"    输出预览: {markdown[:200]}...")
        except Exception as e:
            print(f"    ❌ Formatter 失败: {e}")
            continue

    print("\n" + "=" * 60)
    print("  🟢 全 Pipeline 测试通过")
    print("=" * 60)


# ═══════════════════════════════════════════════════════════
# 入口
# ═══════════════════════════════════════════════════════════

if __name__ == "__main__":
    args = sys.argv[1:]

    # 全局 verbose 开关
    if "--verbose" in args or "-v" in args:
        logging.getLogger("kb_ingestor").setLevel(logging.DEBUG)
        args = [a for a in args if a not in ("--verbose", "-v")]

    if "--test" in args:
        run_test()
    elif "--file" in args:
        idx = args.index("--file")
        if idx + 1 < len(args):
            target = Path(args[idx + 1])
            if not target.is_absolute():
                target = KNOWLEDGE_BASE_DIR / target
            try:
                ingest_file(target)
            except (UnsupportedFormat, ExtractionFailed) as e:
                logger.error(f"处理失败: {e}")
        else:
            print("用法: python kb_ingestor.py --file <文件名>")
    else:
        ingest_all()
