"""Read-only MCP-сервер (FastMCP, stdio) строго с двумя инструментами.

Инструменты принимают только ID из закрытого списка трёх встроенных демо-счетов.
Никаких путей, URL, фильтров, параметров записи и обращений к сети: используется
только встроенный ``httpx.MockTransport``. Переменные окружения не читаются.
В stdout выводятся только сообщения протокола MCP.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from .models import InvoiceHeader
from .reconciler import parse_demo_invoice
from .reconciler import reconcile_demo_invoice as _run_reconcile_demo

DemoInvoiceId = Literal[
    "invoice_01_ok",
    "invoice_02_discrepancies",
    "invoice_03_duplicate",
]

ALLOWED_INVOICE_IDS: tuple[str, str, str] = (
    "invoice_01_ok",
    "invoice_02_discrepancies",
    "invoice_03_duplicate",
)

mcp = FastMCP("1c-invoice-reconcile-demo")


def _require_invoice_id(invoice_id: str) -> str:
    if invoice_id not in ALLOWED_INVOICE_IDS:
        raise ValueError(
            "Неизвестный invoice_id. Допустимы только: " + ", ".join(ALLOWED_INVOICE_IDS)
        )
    return invoice_id


def get_demo_invoice_parsed(invoice_id: DemoInvoiceId) -> dict[str, Any]:
    """Вернуть разобранные позиции встроенного демо-счёта и проверку арифметики/НДС."""
    _require_invoice_id(invoice_id)
    parsed, validation = parse_demo_invoice(invoice_id)
    header = InvoiceHeader.from_parsed(parsed)
    computed_by_line = {
        item.line_number: item.model_dump(mode="json") for item in validation.line_math
    }
    lines = []
    for line in parsed.lines:
        math = computed_by_line[line.line_number]
        lines.append(
            {
                **line.model_dump(mode="json"),
                "computed_line_sum": math["computed_line_sum"],
                "computed_vat": math["computed_vat"],
                "computed_line_total": math["computed_line_total"],
                "line_sum_ok": math["line_sum_ok"],
                "vat_ok": math["vat_ok"],
            }
        )
    return {
        "invoice_id": invoice_id,
        "demo_data": True,
        "read_only": True,
        "invoice": header.model_dump(mode="json"),
        "lines": lines,
        "totals": validation.totals.model_dump(mode="json"),
        "math_ok": validation.math_ok,
        "vat_mode_supported": validation.vat_mode_supported,
        "vat_rates_recognized": validation.vat_rates_recognized,
        "issues": [issue.model_dump(mode="json") for issue in validation.issues],
    }


def reconcile_demo_invoice(invoice_id: DemoInvoiceId) -> dict[str, Any]:
    """Вернуть полный структурированный результат сверки встроенного демо-счёта."""
    _require_invoice_id(invoice_id)
    result = _run_reconcile_demo(invoice_id)
    return result.model_dump(mode="json")


# Регистрация ровно двух read-only инструментов с закрытым списком ID.
mcp.tool(name="get_demo_invoice_parsed")(get_demo_invoice_parsed)
mcp.tool(name="reconcile_demo_invoice")(reconcile_demo_invoice)


def _forbid_extra_arguments() -> None:
    """Закрывает схемы аргументов: лишние поля и additionalProperties=false."""
    manager = getattr(mcp, "_tool_manager", None)
    get_tool = getattr(manager, "get_tool", None)
    if not callable(get_tool):
        # Другая версия SDK без get_tool: FastMCP всё равно валидирует сигнатуру,
        # а закрытый Literal не пропускает чужие invoice_id.
        return
    for tool_name in ("get_demo_invoice_parsed", "reconcile_demo_invoice"):
        tool = get_tool(tool_name)
        arg_model = tool.fn_metadata.arg_model
        arg_model.model_config["extra"] = "forbid"
        arg_model.model_rebuild(force=True)
        schema = arg_model.model_json_schema(by_alias=True)
        schema["additionalProperties"] = False
        tool.parameters = schema


_forbid_extra_arguments()


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
