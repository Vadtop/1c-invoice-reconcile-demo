"""Пути проекта (не зависят от текущего рабочего каталога)."""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FIXTURES_DIR = PROJECT_ROOT / "fixtures"
INVOICES_DIR = PROJECT_ROOT / "examples" / "invoices"
OUTPUT_DIR = PROJECT_ROOT / "examples" / "output"
DOCS_DIR = PROJECT_ROOT / "docs"

DEMO_INVOICE_IDS: tuple[str, str, str] = (
    "invoice_01_ok",
    "invoice_02_discrepancies",
    "invoice_03_duplicate",
)

EXPECTED_DEMO_STATUSES: dict[str, str] = {
    "invoice_01_ok": "MATCHED",
    "invoice_02_discrepancies": "NEEDS_REVIEW",
    "invoice_03_duplicate": "DUPLICATE",
}
