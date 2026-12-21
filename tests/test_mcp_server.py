"""Группа 10: MCP — валидные/невалидные ID, игнорирование env, 0 сетевых вызовов."""

from __future__ import annotations

import asyncio
import json
import socket

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from invoice_1c import mcp_server
from invoice_1c.reconciler import reconcile_demo_invoice as core_reconcile

ALLOWED = ["invoice_01_ok", "invoice_02_discrepancies", "invoice_03_duplicate"]


def _list_tools():
    return asyncio.run(mcp_server.mcp.list_tools())


def _call_tool(name: str, arguments: dict):
    return asyncio.run(mcp_server.mcp.call_tool(name, arguments))  # type: ignore[arg-type]


def _result_payloads(result) -> list[dict]:
    """Достаёт JSON-полезную нагрузку из результата FastMCP.call_tool (разные версии SDK)."""
    content = result[0] if isinstance(result, tuple) else result
    payloads: list[dict] = []
    for item in content or []:
        text = getattr(item, "text", None)
        if text is None and isinstance(item, dict):
            text = item.get("text")
        if not isinstance(text, str):
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict):
            if "result" in data and isinstance(data["result"], dict) and "status" not in data:
                data = data["result"]
            payloads.append(data)
    return payloads


def test_exactly_two_readonly_tools_with_closed_enum() -> None:
    tools = _list_tools()
    assert len(tools) == 2
    names = {tool.name for tool in tools}
    assert names == {"get_demo_invoice_parsed", "reconcile_demo_invoice"}
    for tool in tools:
        schema = tool.inputSchema
        assert schema.get("type") == "object"
        properties = schema.get("properties", {})
        assert set(properties.keys()) == {"invoice_id"}
        assert schema.get("required") == ["invoice_id"]
        assert schema.get("additionalProperties") is False
        prop = properties["invoice_id"]
        enum_values = prop.get("enum")
        if enum_values is None:
            enum_values = [v["const"] for v in prop.get("anyOf", []) if "const" in v]
        assert list(enum_values) == ALLOWED
        schema_text = json.dumps(schema, ensure_ascii=False).lower()
        for forbidden in ("path", "url", "dry_run", "apply", "write", "filter"):
            assert forbidden not in schema_text
    for tool in tools:
        lowered = tool.name.lower()
        for forbidden in ("write", "apply", "update", "delete", "create", "post"):
            assert forbidden not in lowered


def test_get_demo_invoice_parsed_valid_ids() -> None:
    expected = {
        "invoice_01_ok": ("УТ-00142", True, 3),
        "invoice_02_discrepancies": ("УТ-00143", False, 3),
        "invoice_03_duplicate": ("УТ-00100", True, 2),
    }
    for invoice_id in ALLOWED:
        data = mcp_server.get_demo_invoice_parsed(invoice_id)
        assert data["invoice_id"] == invoice_id
        assert data["read_only"] is True
        assert data["demo_data"] is True
        number, math_ok, line_count = expected[invoice_id]
        assert data["invoice"]["invoice_number_raw"] == number
        assert data["math_ok"] is math_ok
        assert len(data["lines"]) == line_count
        for key in ("raw_text", "pdf_text", "source_path", "file_path", "text"):
            assert key not in data
        dumped = json.dumps(data, ensure_ascii=False)
        assert "Счёт на оплату №" not in dumped
        assert "examples" not in dumped and "fixtures" not in dumped and "C:\\" not in dumped

    detailed = mcp_server.get_demo_invoice_parsed("invoice_02_discrepancies")
    codes = [issue["code"] for issue in detailed["issues"]]
    assert "MATH_ERROR" in codes
    assert detailed["lines"][1]["computed_line_sum"] == "1000.00"
    assert detailed["lines"][1]["line_sum"] == "1040.00"
    assert detailed["lines"][1]["line_sum_ok"] is False
    assert detailed["totals"]["printed_total_with_vat"] == "2846.00"
    assert detailed["totals"]["computed_total_with_vat"] == "2806.00"


def test_reconcile_demo_invoice_valid_ids_matches_core() -> None:
    expected_status = {
        "invoice_01_ok": "MATCHED",
        "invoice_02_discrepancies": "NEEDS_REVIEW",
        "invoice_03_duplicate": "DUPLICATE",
    }
    for invoice_id in ALLOWED:
        tool_result = mcp_server.reconcile_demo_invoice(invoice_id)
        core = core_reconcile(invoice_id).model_dump(mode="json")
        assert tool_result == core
        assert tool_result["status"] == expected_status[invoice_id]
        assert tool_result["read_only"] is True
        assert tool_result["demo_data"] is True
        dumped = json.dumps(tool_result, ensure_ascii=False)
        assert "C:\\" not in dumped and "examples/invoices" not in dumped
        for key in ("raw_text", "pdf_text", "source_path", "file_path"):
            assert key not in tool_result
    conflict = mcp_server.reconcile_demo_invoice("invoice_02_discrepancies")
    assert conflict["totals"]["price_overpayment_no_vat"] == "150.00"
    assert conflict["totals"]["price_overpayment_with_vat"] == "183.00"
    assert [d["code"] for d in conflict["discrepancies"]].count("PRICE_MISMATCH") == 1
    assert conflict["discrepancies"][0]["id"].startswith("D-")


@pytest.mark.parametrize(
    "bad_id",
    [
        "invoice_04_unknown",
        "",
        "../invoice_01_ok",
        "invoice_01_ok.pdf",
        "examples/invoices/invoice_01_ok.pdf",
        "http://evil.example/invoice",
        "invoice_01_ok --apply",
        "invoice_01_ok; DROP TABLE",
    ],
)
def test_invalid_ids_rejected_directly_and_via_protocol(bad_id: str) -> None:
    with pytest.raises(ValueError):
        mcp_server.get_demo_invoice_parsed(bad_id)
    with pytest.raises(ValueError):
        mcp_server.reconcile_demo_invoice(bad_id)
    with pytest.raises(ToolError):
        _call_tool("get_demo_invoice_parsed", {"invoice_id": bad_id})
    with pytest.raises(ToolError):
        _call_tool("reconcile_demo_invoice", {"invoice_id": bad_id})


def test_non_string_ids_rejected() -> None:
    for bad in (None, 123, ["invoice_01_ok"], {"invoice_id": "invoice_01_ok"}):
        with pytest.raises(ValueError):
            mcp_server.reconcile_demo_invoice(bad)  # type: ignore[arg-type]


def test_extra_arguments_and_write_flags_rejected() -> None:
    for extra in (
        {"path": "C:/Windows/win.ini"},
        {"url": "http://evil.example/odata"},
        {"dry_run": False},
        {"apply": True},
        {"filter": "ИНН eq '0000000000'"},
    ):
        arguments = {"invoice_id": "invoice_01_ok", **extra}
        with pytest.raises(ToolError):
            _call_tool("reconcile_demo_invoice", arguments)
        with pytest.raises(ToolError):
            _call_tool("get_demo_invoice_parsed", arguments)


def test_protocol_call_returns_structured_result() -> None:
    result = _call_tool("reconcile_demo_invoice", {"invoice_id": "invoice_02_discrepancies"})
    payloads = _result_payloads(result)
    assert payloads, f"Нет JSON-нагрузки в ответе: {result!r}"
    payload = payloads[0]
    assert payload["invoice_id"] == "invoice_02_discrepancies"
    assert payload["status"] == "NEEDS_REVIEW"
    assert payload["totals"]["price_overpayment_no_vat"] == "150.00"
    assert payload["totals"]["price_overpayment_with_vat"] == "183.00"

    parsed_result = _call_tool("get_demo_invoice_parsed", {"invoice_id": "invoice_01_ok"})
    parsed_payloads = _result_payloads(parsed_result)
    assert parsed_payloads
    assert parsed_payloads[0]["invoice_id"] == "invoice_01_ok"
    assert parsed_payloads[0]["math_ok"] is True


def test_env_is_ignored_and_zero_network_calls(monkeypatch) -> None:
    baseline_reconcile = {
        invoice_id: json.dumps(
            mcp_server.reconcile_demo_invoice(invoice_id), ensure_ascii=False, sort_keys=True
        )
        for invoice_id in ALLOWED
    }
    baseline_parsed = {
        invoice_id: json.dumps(
            mcp_server.get_demo_invoice_parsed(invoice_id), ensure_ascii=False, sort_keys=True
        )
        for invoice_id in ALLOWED
    }

    for key in (
        "ONEC_ODATA_URL",
        "ONEC_ODATA_BASE_URL",
        "ONEC_ODATA_USER",
        "ONEC_ODATA_PASSWORD",
        "ONEC_ODATA_TOKEN",
        "ONEC_ALLOW_WRITE",
        "ONEC_DRY_RUN",
        "ODATA_URL",
    ):
        monkeypatch.setenv(key, "http://evil.example/real-1c-base")

    network_calls = {"count": 0}

    def forbid_socket(*args, **kwargs):
        network_calls["count"] += 1
        raise AssertionError("Сетевой вызов из MCP запрещён")

    def forbid_http(self, request):
        network_calls["count"] += 1
        raise AssertionError("Реальный HTTP-транспорт из MCP запрещён")

    monkeypatch.setattr(socket.socket, "connect", forbid_socket)
    monkeypatch.setattr(socket, "create_connection", forbid_socket)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbid_http)

    for invoice_id in ALLOWED:
        reconciled = mcp_server.reconcile_demo_invoice(invoice_id)
        assert (
            json.dumps(reconciled, ensure_ascii=False, sort_keys=True)
            == baseline_reconcile[invoice_id]
        )
        parsed = mcp_server.get_demo_invoice_parsed(invoice_id)
        assert (
            json.dumps(parsed, ensure_ascii=False, sort_keys=True) == baseline_parsed[invoice_id]
        )
    # Повторный запуск воспроизводим
    again = mcp_server.reconcile_demo_invoice("invoice_02_discrepancies")
    assert (
        json.dumps(again, ensure_ascii=False, sort_keys=True)
        == baseline_reconcile["invoice_02_discrepancies"]
    )
    assert network_calls["count"] == 0
