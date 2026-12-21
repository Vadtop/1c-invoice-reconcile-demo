"""Общие фикстуры тестов."""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for _path in (SCRIPTS_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from generate_demo_pdfs import DEMO_INVOICES, render_invoice_pdf_bytes  # noqa: E402
from helpers import reconcile_path  # noqa: E402


@pytest.fixture
def make_pdf(tmp_path):
    counter = {"n": 0}

    def _make(invoice: dict, name: str | None = None, *, omit_totals: bool = False) -> Path:
        counter["n"] += 1
        path = tmp_path / (name or f"invoice_{counter['n']}.pdf")
        path.write_bytes(render_invoice_pdf_bytes(invoice, omit_totals=omit_totals))
        return path

    return _make


@pytest.fixture
def invoice_data():
    def _make(base_id: str = "invoice_01_ok", **overrides) -> dict:
        data = copy.deepcopy(DEMO_INVOICES[base_id])
        data.update(overrides)
        return data

    return _make


@pytest.fixture
def run_pdf():
    return reconcile_path
