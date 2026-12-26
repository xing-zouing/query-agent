"""意图识别：规则快路径 + 大模型混合。

接口设计为可替换：未来接入微调分类器时，只需实现
`BaseIntentClassifier.classify` 并在工厂中切换，无需改动编排层。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from app.llm.types import Usage


class Intent(str, Enum):
    DATA_QUERY = "data_query"
    KNOWLEDGE_QA = "knowledge_qa"
    DATA_UPDATE = "data_update"
    CHITCHAT = "chitchat"
    CLARIFY = "clarify"


@dataclass
class IntentResult:
    intent: Intent
    category: str = "general"
    confidence: float = 0.5
    reason: str = ""
    method: str = "rule"
    usage: Usage | None = None

    def to_dict(self) -> dict:
        return {
            "intent": self.intent.value,
            "category": self.category,
            "confidence": round(self.confidence, 3),
            "reason": self.reason,
            "method": self.method,
        }


class BaseIntentClassifier(Protocol):
    async def classify(
        self, question: str, history: list[dict[str, str]] | None = None
    ) -> IntentResult: ...


_CATEGORY_RULES: list[tuple[tuple[str, ...], str]] = [
    (("库存", "商品", "产品", "品类", "售价", "单价"), "product"),
    (("员工", "部门", "薪资", "工资", "招聘", "离职", "人力"), "hr"),
    (("回款", "支付", "成本", "利润", "毛利", "应收", "预算", "发票"), "finance"),
    (("客户", "用户", "会员", "行业", "客单价"), "customer"),
    (("订单", "销售", "营收", "收入", "gmv", "渠道", "退款"), "sales"),
]

_KNOWLEDGE_STRONG = (
    "什么是", "是什么", "是指", "定义", "政策", "制度", "规定", "流程",
    "怎么申请", "如何申请", "手册", "文档", "公司简介", "介绍公司", "介绍下公司",
    "产品优势", "售后服务", "退款政策", "保修", "合同", "企业文化", "联系方式",
    "怎么使用", "如何使用", "使用说明", "客户案例", "发展历程", "服务范围",
    "有哪些部门", "公司有哪些", "业务范围", "核心优势",
)
_DATA_STRONG = (
    "多少", "几个", "几笔", "统计", "查询", "排行", "排名", "趋势", "同比",
    "环比", "销售额", "营收", "收入", "利润", "毛利", "客单价", "订单数",
    "客户数", "客户总数", "客户分布", "库存", "占比", "平均", "最大", "最小", "列出", "找出", "明细",
    "按月", "按地区", "按区域", "按品类", "top", "前10", "前五", "前十",
    "最近", "今年", "去年", "本月", "上月", "去年同期", "增长率",
)
_CHITCHAT_PATTERNS = (
    "你好", "您好", "hello", "hi", "嗨", "谢谢", "感谢", "再见", "你是谁",
    "你能做什么", "你可以做什么", "介绍一下你", "早上好", "晚上好",
)
_DATA_VERBS = ("统计", "查询", "计算", "列出", "找出", "画出", "对比", "排名")

_KNOWLEDGE_DOMAIN = (
    "公司", "企业", "产品", "服务", "售后", "合同", "发票", "政策", "制度",
    "流程", "团队", "文化", "业务", "方案", "手册", "指南", "条款", "定义",
)


def detect_category(question: str) -> str:
    q = question.lower()
    # “客单价”包含“单价”，需先于产品规则判断
    if "客单价" in q:
        return "customer" if "客户" in q else "sales"
    for keywords, category in _CATEGORY_RULES:
        if any(k in q for k in keywords):
            return category
    return "general"


_FOLLOWUP_PREFIXES = (
    "那", "那么", "这个", "那个", "其中", "换成", "再看", "同样",
    "分别", "它的", "他的", "她的", "他们", "她们", "这些", "那些",
)


def _last_explicit_query(history: list[dict[str, str]] | None) -> IntentResult | None:
    """从历史中找到最近一条能独立判断意图的用户问题。"""
    if not history:
        return None
    for item in reversed(history):
        if item.get("role") != "user":
            continue
        content = (item.get("content") or "").strip()
        if not content:
            continue
        result = classify_intent_rules(content)
        if result.intent in (Intent.DATA_QUERY, Intent.KNOWLEDGE_QA):
            return result
    return None


def _inherit_followup(
    question: str, history: list[dict[str, str]] | None
) -> IntentResult | None:
    previous = _last_explicit_query(history)
    if previous is None:
        return None
    category = detect_category(question)
    if category == "general":
        category = previous.category
    return IntentResult(
        previous.intent,
        category,
        0.86,
        f"承接上一轮 {previous.intent.value}",
        "rule",
    )


def _is_followup_shape(question: str) -> bool:
    q = (question or "").strip()
    return len(q) <= 30 and (
        q.startswith(_FOLLOWUP_PREFIXES)
        or q in ("呢", "为什么", "怎么呢", "还有呢", "然后呢")
    )


def is_contextual_question(question: str) -> bool:
    return _is_followup_shape(question) or any(
        marker in question for marker in ("刚才", "上一轮", "上一步", "上述", "上面的结果")
    )


def classify_intent_rules(
    question: str, history: list[dict[str, str]] | None = None
) -> IntentResult:
    q = unicodedata.normalize("NFKC", question or "").strip()
    if not q:
        return IntentResult(Intent.CLARIFY, confidence=0.95, reason="问题为空")

    lowered = q.lower()

    # 多轮指代：如上一轮问“华东大区销售额”，本轮“那华南呢？”
    has_current_signal = any(k in lowered for k in _DATA_STRONG) or any(
        k in lowered for k in _KNOWLEDGE_STRONG
    )
    followup_shape = _is_followup_shape(q)
    if (
        followup_shape
        and not has_current_signal
        and not any(p in lowered for p in _CHITCHAT_PATTERNS)
    ):
        inherited = _inherit_followup(q, history)
        if inherited is not None:
            return inherited
    if len(q) <= 12 and any(
        p in lowered if p not in ("hi", "hello") else re.fullmatch(rf"{p}[!?. ]*", lowered)
        for p in _CHITCHAT_PATTERNS
    ):
        return IntentResult(
            Intent.CHITCHAT, detect_category(q), 0.95, "问候/闲聊", "rule"
        )

    # 写操作意图：有明确对象和新值，且不是“怎么修改/更新流程”这类知识问题
    write_verbs = (
        "更新", "修改", "改成", "改为", "调整为", "设置为", "标记为",
        "删除", "新增", "插入", "补录", "改价", "调价", "入库", "出库",
        "升级为", "降级为", "增加", "减少",
    )
    knowledge_like = any(k in lowered for k in (
        "怎么", "如何", "流程", "政策", "制度", "权限", "谁可以", "日志", "审计",
    ))
    has_write_verb = any(v in lowered for v in write_verbs)
    has_write_target = bool(re.search(r"(SO\d+|订单|产品|商品|库存|客户|价格|等级|薪资)", q))
    has_new_value = bool(re.search(
        r"(SO\d+|改为|改成|调整为|设置为|标记为|增加|减少|删除|新增|插入|"
        r"升级为|降级为|入库|出库|\d+)", q
    ))
    if has_write_verb and has_write_target and has_new_value and not knowledge_like:
        return IntentResult(
            Intent.DATA_UPDATE,
            detect_category(q),
            0.93,
            "识别到数据更新特征",
            "rule",
        )

    data_hits = [k for k in _DATA_STRONG if k in lowered]
    knowledge_hits = [k for k in _KNOWLEDGE_STRONG if k in lowered]
    has_data_verb = any(k in lowered for k in _DATA_VERBS)
    has_grouping = (
        any(k in lowered for k in ("各", "按", "每", "分别", "哪些", "哪个",
                                   "今年", "去年", "本月", "上月", "最近",
                                   "季度", "年度"))
        or bool(re.search(r"20\d{2}\s*年", q))
    )
    has_dimension = any(k in lowered for k in (
        "大区", "区域", "地区", "品类", "类别", "产品", "商品", "行业",
        "渠道", "月份", "部门", "客户", "员工", "销售员",
    ))
    category = detect_category(q)

    # 明确的指标定义问题（如“GMV 是什么”）应走知识库
    definition_like = any(k in lowered for k in ("是什么", "是指", "定义", "什么是"))
    if definition_like and not any(k in lowered for k in ("统计", "查询", "计算", "多少", "列出")):
        return IntentResult(
            Intent.KNOWLEDGE_QA, category, 0.92 if knowledge_hits else 0.82,
            "指标/概念定义类问题", "rule",
        )

    if knowledge_hits and any(
        marker in lowered for marker in ("政策", "流程", "制度", "保修", "手册", "使用说明")
    ) and not has_data_verb:
        return IntentResult(Intent.KNOWLEDGE_QA, category, 0.90, "企业制度或使用说明")

    if data_hits and (has_data_verb or len(data_hits) >= 2 or has_grouping or has_dimension):
        confidence = min(0.97, 0.86 + 0.03 * len(data_hits))
        return IntentResult(
            Intent.DATA_QUERY, category, confidence,
            f"命中数据查询特征: {', '.join(data_hits[:4])}", "rule",
        )

    if knowledge_hits:
        return IntentResult(
            Intent.KNOWLEDGE_QA, category,
            min(0.95, 0.82 + 0.02 * len(knowledge_hits)),
            f"命中知识库特征: {', '.join(knowledge_hits[:3])}", "rule",
        )

    if any(k in lowered for k in _KNOWLEDGE_DOMAIN) and any(
        k in lowered for k in ("哪些", "有什么", "介绍", "说明", "怎么", "如何", "吗")
    ):
        return IntentResult(
            Intent.KNOWLEDGE_QA, category, 0.66, "企业/产品相关问答", "rule"
        )

    if re.search(r"(多少|几个|几笔|统计|查询|排名|趋势|明细)", q):
        return IntentResult(
            Intent.DATA_QUERY, category, 0.6, "弱数据查询特征", "rule"
        )

    if followup_shape:
        inherited = _inherit_followup(q, history)
        if inherited is not None:
            return inherited

    return IntentResult(
        Intent.CLARIFY, category, 0.4,
        "未能判断是数据查询还是知识问答，请补充业务对象/时间范围", "rule",
    )


class HybridIntentClassifier:
    """高置信规则直接命中，低置信才调用大模型，兼顾准确率与 token 成本。"""

    def __init__(self, llm, fast_path_threshold: float = 0.85):
        self.llm = llm
        self.threshold = fast_path_threshold

    async def classify(
        self, question: str, history: list[dict[str, str]] | None = None
    ) -> IntentResult:
        rule_result = classify_intent_rules(question, history)
        if rule_result.confidence >= self.threshold or getattr(self.llm, "mode", None) == "offline":
            return rule_result

        data, usage = await self.llm.classify_intent(question, history=history)
        if not data:
            return rule_result
        try:
            intent = Intent(str(data.get("intent", "")).strip())
        except ValueError:
            return rule_result
        category = str(data.get("category") or rule_result.category)
        if category not in {"sales", "customer", "product", "finance", "hr", "general"}:
            category = rule_result.category
        try:
            confidence = float(data.get("confidence", 0.6))
        except (TypeError, ValueError):
            confidence = 0.6
        return IntentResult(
            intent=intent,
            category=category,
            confidence=max(0.0, min(1.0, confidence)),
            reason=str(data.get("reason", "大模型分类")),
            method="llm",
            usage=usage,
        )
