from __future__ import annotations

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest

from app.agent.tools import ToolRuntime
from app.agent.intent import Intent, IntentResult
from app.core.exceptions import TemplateError
from app.llm.types import LLMResponse, ToolCall, Usage
from app.text2sql.local import match_local_template
from app.text2sql.templates import TemplateSelector


def test_render_and_execute_region_template(context) -> None:
    rendered = context.templates.render(
        "sales_by_dimension",
        {"dimension": "region", "status": "completed", "year": 2025},
        context.catalog.dialect,
    )
    assert "o.order_date >= '2025-01-01'" in rendered.sql
    assert "o.order_date < '2026-01-01'" in rendered.sql
    assert "o.status = 'completed'" in rendered.sql
    assert "ORDER BY revenue DESC" in rendered.sql
    assert rendered.variant == "region"

    result, _ = asyncio.run(context.executor.execute(rendered.sql))
    assert result.row_count == 6
    assert set(result.columns) >= {"dimension", "revenue", "gross_profit", "order_count"}


def test_order_extremum_template(context) -> None:
    rendered = context.templates.render(
        "order_extremum",
        {"metric": "revenue", "direction": "asc", "year": 2025, "top_n": 1},
        context.catalog.dialect,
    )
    assert "ORDER BY revenue ASC" in rendered.sql
    assert "LIMIT 1" in rendered.sql
    result, _ = asyncio.run(context.executor.execute(rendered.sql))
    assert result.row_count == 1
    assert set(result.columns) >= {
        "order_no", "customer_name", "status", "revenue", "gross_profit", "quantity"
    }


def test_month_template_dialects(context) -> None:
    sqlite_sql = context.templates.render(
        "sales_by_dimension", {"dimension": "month", "year": 2025}, "sqlite"
    ).sql
    mysql_sql = context.templates.render(
        "sales_by_dimension", {"dimension": "month", "year": 2025}, "mysql"
    ).sql
    assert "strftime('%Y-%m', o.order_date)" in sqlite_sql
    assert "DATE_FORMAT(o.order_date, '%Y-%m')" in mysql_sql


def test_template_defaults_and_clamping(context) -> None:
    rendered = context.templates.render(
        "sales_by_dimension",
        {"dimension": "region", "year": 2025, "top_n": 1000},
        context.catalog.dialect,
    )
    assert rendered.params["status"] == "completed"
    assert rendered.params["top_n"] == 100
    assert "LIMIT 100" in rendered.sql

    inventory = context.templates.render(
        "inventory_low", {"stock_threshold": 10}, context.catalog.dialect
    )
    assert inventory.params["top_n"] == 20
    assert "p.stock <= 10" in inventory.sql

    result, _ = asyncio.run(context.executor.execute(inventory.sql))
    assert result.row_count > 0


def test_template_coverage_rejects_partial_output(context) -> None:
    selector = TemplateSelector(
        context.templates, None, context.settings, context.catalog.dialect
    )
    allowed = {"sales_by_dimension"}
    employee_data = {
        "template": "sales_by_dimension",
        "params": {"dimension": "employee", "year": 2025},
        "confidence": 0.9,
    }
    # 模板输出没有部门字段，必须回退 Agent
    assert selector._from_llm(
        employee_data, allowed, question="2025年销售额前5的销售员及其部门"
    ) is None
    assert selector._from_llm(
        employee_data, allowed, question="2025年销售额前5的销售员"
    ) is not None

    region_data = {
        "template": "sales_by_dimension",
        "params": {"dimension": "region", "year": 2025},
        "confidence": 0.9,
    }
    # 模板输出没有客户数字段
    assert selector._from_llm(
        region_data, allowed, question="2025年每个大区的客户数、订单数和销售额"
    ) is None

    # 同比类问题不能套模板
    assert selector._from_llm(
        {
            "template": "sales_by_dimension",
            "params": {"dimension": "month", "year": 2025},
            "confidence": 0.9,
        },
        allowed,
        question="2025年销售额同比增长率",
    ) is None

    # 模板输出包含 method/total_amount 时可以命中
    payment_data = {
        "template": "payment_summary",
        "params": {"year": 2025},
        "confidence": 0.9,
    }
    assert selector._from_llm(
        payment_data, {"payment_summary"}, question="2025年各支付方式的成功回款金额"
    ) is not None


def test_template_param_validation(context) -> None:
    with pytest.raises(TemplateError):
        context.templates.render("not_exists", {}, "sqlite")
    with pytest.raises(TemplateError):
        context.templates.render(
            "sales_by_dimension", {"dimension": "unknown"}, "sqlite"
        )
    with pytest.raises(TemplateError):
        context.templates.render(
            "sales_by_dimension",
            {"dimension": "region", "start_date": "2025-01-01"},
            "sqlite",
        )
    with pytest.raises(TemplateError):
        context.templates.render(
            "sales_by_dimension",
            {"dimension": "region", "start_date": "2025-13-01",
             "end_date": "2026-01-01"},
            "sqlite",
        )
    with pytest.raises(TemplateError):
        context.templates.render(
            "sales_by_dimension", {"dimension": "region", "year": 1800}, "sqlite"
        )


def test_template_string_injection_is_escaped(context) -> None:
    payload = "华东大区' OR 1=1 --"
    rendered = context.templates.render(
        "sales_by_dimension",
        {"dimension": "region", "region": payload, "year": 2025},
        context.catalog.dialect,
    )
    assert "华东大区'' OR 1=1 --" in rendered.sql
    # 仍然可以通过只读校验，但只会当作字符串过滤，不会改变 SQL 语义
    assert "LIMIT" in context.executor.guard.validate(rendered.sql).sql
    result, _ = asyncio.run(context.executor.execute(rendered.sql))
    assert result.row_count == 0


def test_external_template_library_usage_and_retrieval(context) -> None:
    assert context.templates.template_file.exists()
    assert len(context.templates.all()) >= 8

    context.templates.record_usage("sales_summary")
    context.templates.record_usage("sales_summary")
    summary = {item["name"]: item for item in context.templates.summary()}
    assert summary["sales_summary"]["usage_count"] >= 2

    by_table = context.templates.top_by_table(limit=10)
    assert "orders" in by_table
    assert all(len(items) <= 10 for items in by_table.values())

    candidates = context.templates.candidates(
        "2025年各大区的销售额", ["orders"], limit=5
    )
    assert candidates
    assert all("orders" in c.template.tables for c in candidates)
    assert any(
        c.template.name in {"sales_by_dimension", "sales_summary", "order_extremum"}
        for c in candidates
    )


class _FakeLLM:
    mock = False

    def __init__(self):
        self.calls = 0

    async def select_template(self, question, catalog, dialect):
        self.calls += 1
        return (
            {
                "template": "sales_by_dimension",
                "params": {"dimension": "region", "year": 2025},
                "confidence": 0.93,
                "reason": "fake",
            },
            Usage(100, 20, 120),
        )


def test_template_selector_llm_selects_from_candidates(context) -> None:
    fake = _FakeLLM()
    settings = SimpleNamespace(
        template_selector_mode="llm", template_confidence_threshold=0.5
    )
    selector = TemplateSelector(context.templates, fake, settings, "sqlite")
    selection, usage = asyncio.run(
        selector.select(
            "华东大区销售额",
            ["orders", "order_items", "customers", "regions"],
        )
    )
    assert fake.calls == 1
    assert selection is not None
    assert selection.method == "llm"
    assert selection.params["dimension"] == "region"
    assert usage.total_tokens == 120


def test_template_selector_mock_does_not_use_templates(context) -> None:
    class _MockLLM:
        mock = True

        async def select_template(self, *args, **kwargs):
            raise AssertionError("mock mode should not call template selector")

    settings = SimpleNamespace(
        template_selector_mode="llm", template_confidence_threshold=0.5
    )
    selector = TemplateSelector(context.templates, _MockLLM(), settings, "sqlite")
    selection, usage = asyncio.run(selector.select("华东大区销售额", ["orders"]))
    assert selection is None
    assert usage.total_tokens == 0


def test_catalog_contains_schema_and_params(context) -> None:
    catalog = context.templates.catalog_for_prompt()
    assert "sales_by_dimension" in catalog
    assert "dimension" in catalog
    assert "涉及表" in catalog
    assert "可选 region" in catalog


def _runtime(context) -> ToolRuntime:
    return ToolRuntime(
        catalog=context.catalog,
        schema_index=context.schema_index,
        knowledge=context.knowledge,
        executor=context.executor,
        optimizer=context.optimizer,
        templates=context.templates,
        allowed_tables=context.catalog.table_names,
    )


def test_agent_template_tools(context) -> None:
    runtime = _runtime(context)
    listed = asyncio.run(runtime.call("list_sql_templates", {"query": "大区销售额"}))
    payload = json.loads(listed)
    assert any(t["name"] == "sales_by_dimension" for t in payload["templates"])

    result = asyncio.run(runtime.call(
        "run_sql_template",
        {"template": "sales_by_dimension", "params": {"dimension": "region", "year": 2025}},
    ))
    data = json.loads(result)
    assert data["row_count"] == 6
    assert runtime.last_execution is not None
    assert runtime.last_template["name"] == "sales_by_dimension"

    bad = asyncio.run(runtime.call(
        "run_sql_template",
        {"template": "sales_by_dimension", "params": {"dimension": "not-a-dimension"}},
    ))
    assert "error" in json.loads(bad)

    # 手写 SQL 后不应继续展示旧模板
    asyncio.run(runtime.call("execute_sql", {"sql": "SELECT COUNT(*) FROM orders"}))
    assert runtime.last_template is None


def test_offline_template_preserves_month_window_and_rejects_partial_parse() -> None:
    match = match_local_template("最近1个月每月的销售额趋势", {}, today=date(2025, 3, 31))
    assert match == (
        "sales_by_dimension",
        {"start_date": "2025-02-28", "end_date": "2025-04-01",
         "dimension": "month", "rank_by": "revenue"},
    )
    assert match_local_template("2025年各大区销售额同比增长率", {}) is None
    assert match_local_template("2025年各大区销售额走势最低的三个月", {}) is None


@pytest.mark.parametrize("submit_final_sql", [False, True])
def test_agent_returns_only_final_sql_results(context, monkeypatch, submit_final_sql) -> None:
    class ScriptedModel:
        def __init__(self):
            self.calls = 0

        async def agent_chat(self, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(tool_calls=[
                    ToolCall("preview", "execute_sql", {"sql": "SELECT COUNT(*) FROM orders"})
                ])
            if submit_final_sql:
                return LLMResponse(tool_calls=[
                    ToolCall("final", "finalize_answer", {"sql": "SELECT COUNT(*) FROM customers"})
                ])
            return LLMResponse(content="结束")

    orchestrator = context.orchestrator
    monkeypatch.setattr(orchestrator, "llm", ScriptedModel())
    result = asyncio.run(orchestrator._run_agent(
        "客户总数是多少", ["customers", "orders"],
        IntentResult(Intent.DATA_QUERY, "customer"), [], [],
    ))
    if submit_final_sql:
        assert result["execution"].rows == [[60]]
        assert "customers" in result["sql"]
    else:
        assert result["execution"] is None and result["sql"] is None
