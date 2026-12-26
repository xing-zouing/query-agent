from __future__ import annotations

from app.rag.chunking import chunk_text


def test_chunking_bounds_and_overlap() -> None:
    text = "# 标题\n\n" + "这是一段用于测试的中文文本。" * 200
    chunks = chunk_text(text, max_chars=300, overlap=50)
    assert chunks
    assert all(len(chunk) <= 360 for chunk in chunks)
    assert len(chunks) > 1


def test_knowledge_retrieval(context) -> None:
    kb = context.knowledge
    gmv = kb.search("GMV 的定义是什么？")
    assert gmv
    assert gmv[0].source == "data_handbook.md"

    refund = kb.search("公司的退款政策是什么？")
    assert refund
    assert refund[0].source in {"faq.md", "sales_policy.md"}

    departments = kb.search("公司有哪些部门？")
    assert departments
    assert departments[0].source == "company_overview.md"


def test_knowledge_stats(context) -> None:
    stats = context.knowledge.stats()
    assert stats["chunks"] > 20
    assert stats["source_count"] >= 5
