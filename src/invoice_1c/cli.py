"""CLI демо-проекта: `demo`, `check <pdf>`, `mcp`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .formatting import money_ru
from .mock_odata import (
    MockODataServer,
    load_journal_seed,
    load_organization_profile,
    load_sku_mapping,
)
from .models import DocumentStatus, ReconcileResult
from .odata_client import ODataClient
from .paths import DEMO_INVOICE_IDS, EXPECTED_DEMO_STATUSES
from .reconciler import reconcile_demo_invoice, reconcile_pdf
from .reporter import DISCLAIMER, write_all_outputs

HEADER_LINE = "Сверка счёта поставщика с заказом 1С (демо, только чтение)"


def _configure_stdout() -> None:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - консоль может не поддерживать reconfigure
            pass


def _invoice_caption(result: ReconcileResult) -> str:
    header = result.invoice
    if header is None:
        return f"{result.invoice_id} | {result.status.value}"
    return (
        f"№ {header.invoice_number_raw} от {header.invoice_date.isoformat()} | "
        f"{header.seller_name} | заказ {header.order_number} | {result.status.value}"
    )


def _overpayment_phrase(result: ReconcileResult) -> str | None:
    totals = result.totals
    if totals.price_overpayment_no_vat is None or totals.price_overpayment_no_vat <= 0:
        return None
    header = result.invoice
    currency_code = header.currency if header is not None else "RUB"
    rate = totals.price_overpayment_vat_rate
    rate_label = rate.label if rate is not None else "—"
    no_vat = money_ru(totals.price_overpayment_no_vat, currency_code=currency_code)
    if totals.price_overpayment_with_vat is None:
        return f"+{no_vat} без НДС (с НДС не рассчитан)"
    with_vat = money_ru(totals.price_overpayment_with_vat, currency_code=currency_code)
    return f"+{no_vat} без НДС / +{with_vat} с НДС {rate_label}"


def format_summary(result: ReconcileResult) -> list[str]:
    lines = [f"[{result.invoice_id}] {_invoice_caption(result)}"]
    overpayment = _overpayment_phrase(result)
    if overpayment:
        header = result.invoice
        number = header.invoice_number_raw if header else result.invoice_id
        lines.append(f"  Главный результат: счёт {number}: переплата {overpayment}")
    if result.invoice is not None:
        header = result.invoice
        currency_code = header.currency
        lines.append(
            f"  Итог счёта: без НДС {money_ru(header.total_base, currency_code=currency_code)}, "
            f"НДС {money_ru(header.total_vat, currency_code=currency_code)}, "
            f"к оплате {money_ru(header.total_with_vat, currency_code=currency_code)}"
        )
        lines.append(
            f"  Строк в счёте: {len(result.lines)}; сопоставлено с заказом: "
            f"{sum(1 for item in result.line_reconciliations if item.order_line_number is not None)}; "
            f"расхождений: {len(result.discrepancies)}"
        )
        if result.totals.price_overpayment_no_vat is None:
            lines.append(
                "  Денежный эффект не рассчитывается: неподдерживаемая валюта, "
                "режим НДС или заказ не подтверждён"
            )
    if result.journal.exact_duplicate:
        lines.append(
            f"  Локальный журнал: {result.journal.journal_id} — {result.journal.basis}"
        )
    for issue in result.discrepancies:
        where = f"строка {issue.line_number}" if issue.line_number is not None else "документ"
        if issue.order_line_number is not None:
            where += f" / заказ {issue.order_line_number}"
        diff = ""
        if issue.difference_no_vat is not None:
            diff = (
                f" | разница "
                f"{money_ru(issue.difference_no_vat, currency_code=issue.currency)} без НДС"
            )
            if issue.difference_with_vat is not None:
                diff += (
                    f" / {money_ru(issue.difference_with_vat, currency_code=issue.currency)} "
                    "с НДС"
                )
        elif issue.difference_with_vat is not None:
            amount = money_ru(issue.difference_with_vat, currency_code=issue.currency)
            if issue.field in ("vat_amount", "total_vat"):
                diff = f" | отклонение НДС {amount}"
            elif issue.field in ("line_total", "total_with_vat"):
                diff = f" | отклонение итога {amount} с НДС"
            else:
                diff = f" | разница {amount} с НДС"
        lines.append(f"  {issue.id} [{issue.code.value}] ({where}): {issue.message}{diff}")
        lines.append(f"     Действие: {issue.action}")
    if result.status is DocumentStatus.MATCHED:
        lines.append("  ✓ " + result.actions[0])
    elif result.status is DocumentStatus.DUPLICATE:
        lines.append("  ✓ " + result.actions[0])
    return lines


def run_demo() -> int:
    results: list[ReconcileResult] = []
    for invoice_id in DEMO_INVOICE_IDS:
        try:
            results.append(reconcile_demo_invoice(invoice_id))
        except Exception as exc:  # noqa: BLE001 - любой технический сбой должен дать код != 0
            print(f"ОШИБКА: не удалось обработать {invoice_id}: {exc}", file=sys.stderr)
            return 1

    try:
        artifacts = write_all_outputs(results)
    except Exception as exc:  # noqa: BLE001
        print(f"ОШИБКА: не удалось записать отчёты: {exc}", file=sys.stderr)
        return 1

    print(HEADER_LINE)
    print(DISCLAIMER)
    print()
    for result in results:
        print("\n".join(format_summary(result)))
        print()
    print("Артефакты:")
    for key in ("xlsx", "json", "data_js", "docs_xlsx", "docs_invoices"):
        print(f"  {key}: {artifacts[key]}")

    unexpected = [
        (result.invoice_id, result.status.value)
        for result in results
        if result.status.value != EXPECTED_DEMO_STATUSES[result.invoice_id]
    ]
    if unexpected:
        for invoice_id, status in unexpected:
            print(
                f"ОШИБКА: {invoice_id} получил статус {status}, "
                f"ожидался {EXPECTED_DEMO_STATUSES[invoice_id]}",
                file=sys.stderr,
            )
        return 1

    print()
    print("Эталонные статусы демо-счетов подтверждены: MATCHED / NEEDS_REVIEW / DUPLICATE.")
    return 0


def run_check(pdf_path: str) -> int:
    path = Path(pdf_path)
    server = MockODataServer(strict=False)
    organization = load_organization_profile()
    sku_mapping = load_sku_mapping()
    journal = load_journal_seed()
    with server.make_http_client() as http_client:
        odata = ODataClient(server.base_url, client=http_client)
        result = reconcile_pdf(
            path,
            invoice_id=path.stem or "local_file",
            odata=odata,
            organization=organization,
            sku_mapping=sku_mapping,
            journal=journal,
        )
    print(HEADER_LINE)
    print(DISCLAIMER)
    print()
    print("\n".join(format_summary(result)))
    return 0 if result.status is DocumentStatus.MATCHED else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="invoice-1c",
        description="Сверка PDF-счёта поставщика с заказом 1С:УТ 11.5 (демо, только чтение)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("demo", help="прогнать 3 демо-PDF и сохранить XLSX/JSON/docs/data.js")
    check_parser = subparsers.add_parser("check", help="проверить локальный PDF-счёт (лимиты 5 МБ, 1 стр.)")
    check_parser.add_argument("pdf", help="путь к локальному PDF-файлу")
    subparsers.add_parser("mcp", help="запустить read-only MCP-сервер (stdio)")
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdout()
    args = build_parser().parse_args(argv)
    if args.command == "demo":
        return run_demo()
    if args.command == "check":
        return run_check(args.pdf)
    if args.command == "mcp":
        from .mcp_server import main as mcp_main

        mcp_main()
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
