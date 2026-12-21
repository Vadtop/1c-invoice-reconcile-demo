"""Вспомогательные функции тестов (не входят в публичный пакет)."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

from invoice_1c.mock_odata import (
    FIXTURES_DIR,
    MockODataServer,
    load_journal_seed,
    load_odata_fixture,
    load_organization_profile,
    load_sku_mapping,
)
from invoice_1c.odata_client import ODataClient
from invoice_1c.reconciler import reconcile_pdf


def route_by_name(odata: dict, name: str) -> dict:
    for response in odata["responses"]:
        if response["name"] == name:
            return response
    raise KeyError(name)


def reconcile_path(
    pdf_path: Path,
    *,
    server: MockODataServer | None = None,
    fixtures_dir: Path | None = None,
    sku_mapping: list | None = None,
    journal: list | None = None,
    invoice_id: str = "test_invoice",
) -> tuple:
    fixtures = fixtures_dir or FIXTURES_DIR
    server = server or MockODataServer(fixtures)
    organization = load_organization_profile(fixtures)
    sku = sku_mapping if sku_mapping is not None else load_sku_mapping(fixtures)
    journal_entries = journal if journal is not None else load_journal_seed(fixtures)
    with server.make_http_client() as http_client:
        odata = ODataClient(server.base_url, client=http_client)
        result = reconcile_pdf(
            pdf_path,
            invoice_id=invoice_id,
            odata=odata,
            organization=organization,
            sku_mapping=sku,
            journal=journal_entries,
        )
    return result, server


def make_fixture_dir(
    base_dir: Path,
    *,
    odata_mutator=None,
    sku_items: list[dict] | None = None,
    journal_entries: list[dict] | None = None,
) -> Path:
    target = base_dir / "fixtures"
    target.mkdir(parents=True, exist_ok=True)
    odata = copy.deepcopy(load_odata_fixture())
    if odata_mutator is not None:
        odata_mutator(odata)
    (target / "ut11_odata_responses.json").write_text(
        json.dumps(odata, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if sku_items is None:
        shutil.copyfile(FIXTURES_DIR / "sku_mapping.json", target / "sku_mapping.json")
    else:
        (target / "sku_mapping.json").write_text(
            json.dumps({"items": sku_items}, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if journal_entries is None:
        shutil.copyfile(FIXTURES_DIR / "journal_seed.json", target / "journal_seed.json")
    else:
        (target / "journal_seed.json").write_text(
            json.dumps({"entries": journal_entries}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return target
