from __future__ import annotations

from app.agent.intent import Intent, classify_intent_rules, detect_category


def test_data_query_intents() -> None:
    cases = [
        "统计 2025 年各大区的销售额并排序",
        "2025年各品类销售额",
        "2025年各大区利润",
        "销售额 Top 10 的产品有哪些？",
        "已完成订单的客单价是多少？",
        "最近 12 个月每月的销售额趋势",
        "哪些在售产品库存偏低？",
    ]
    for question in cases:
        result = classify_intent_rules(question)
        assert result.intent == Intent.DATA_QUERY, question
        assert result.confidence >= 0.85, (question, result)


def test_knowledge_intents() -> None:
    cases = [
        "公司的退款政策是什么？",
        "GMV 的定义是什么？",
        "公司有哪些部门？",
        "介绍一下公司的核心产品",
        "产品保修多久？",
    ]
    for question in cases:
        result = classify_intent_rules(question)
        assert result.intent == Intent.KNOWLEDGE_QA, question


def test_chitchat_and_clarify() -> None:
    assert classify_intent_rules("你好").intent == Intent.CHITCHAT
    assert classify_intent_rules("帮我看看").intent == Intent.CLARIFY


def test_category_detection() -> None:
    assert detect_category("2025年各大区利润") == "finance"
    assert detect_category("库存偏低的产品") == "product"
    assert detect_category("已完成订单的客单价是多少") == "sales"


def test_followup_inherits_previous_intent() -> None:
    data_history = [
        {"role": "user", "content": "2025年华东大区的销售额是多少？"},
        {"role": "assistant", "content": "华东大区销售额为 18,033,185.73 元。"},
    ]
    result = classify_intent_rules("那华南呢？", data_history)
    assert result.intent == Intent.DATA_QUERY
    assert result.category == "sales"
    assert result.confidence >= 0.85

    result = classify_intent_rules("那华南的销售额呢？", data_history)
    assert result.intent == Intent.DATA_QUERY
    assert result.category == "sales"

    knowledge_history = [
        {"role": "user", "content": "公司的退款政策是什么？"},
        {"role": "assistant", "content": "退款政策……"},
    ]
    result = classify_intent_rules("那售后呢？", knowledge_history)
    assert result.intent == Intent.KNOWLEDGE_QA

    # 没有历史时不能凭空继承
    assert classify_intent_rules("那华南呢？").intent == Intent.CLARIFY
