"""MockTransport синтетического профиля 1С:УТ 11.5 (OData v3, JSON).

Обслуживает ``fixtures/ut11_odata_responses.json``. Проверяет метод GET, путь,
отсутствие двойного кодирования и пробелов в виде ``+``, точный набор
декодированных параметров. Любой не-GET метод и любой неописанный запрос
отклоняются и записываются в ``unexpected``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx

from .models import (
    JournalEntry,
    OrganizationProfile,
    SkuMappingItem,
)
from .odata_client import ODataClient

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures"


def load_odata_fixture(fixtures_dir: Path | None = None) -> dict:
    path = (fixtures_dir or FIXTURES_DIR) / "ut11_odata_responses.json"
    return json.loads(path.read_text(encoding="utf-8"))


def load_organization_profile(fixtures_dir: Path | None = None) -> OrganizationProfile:
    fixture = load_odata_fixture(fixtures_dir)
    return OrganizationProfile.model_validate(fixture["organization"])


def load_sku_mapping(fixtures_dir: Path | None = None) -> list[SkuMappingItem]:
    path = (fixtures_dir or FIXTURES_DIR) / "sku_mapping.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    return [SkuMappingItem.model_validate(item) for item in data["items"]]


def load_journal_seed(fixtures_dir: Path | None = None) -> list[JournalEntry]:
    path = (fixtures_dir or FIXTURES_DIR) / "journal_seed.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    return [JournalEntry.model_validate(item) for item in data["entries"]]


def _error_body(code: str, message: str) -> dict:
    return {
        "odata.error": {
            "code": code,
            "message": {"lang": "ru", "value": message},
        }
    }


class MockODataServer:
    """Сервер в памяти поверх ``httpx.MockTransport``."""

    def __init__(self, fixtures_dir: Path | None = None, *, strict: bool = True) -> None:
        self.fixture = load_odata_fixture(fixtures_dir)
        self.base_url: str = self.fixture["base_url"]
        self.strict = strict
        parsed_base = urlsplit(self.base_url)
        self.base_path = parsed_base.path.rstrip("/")
        self.routes: dict[tuple[str, tuple[tuple[str, str], ...]], dict] = {}
        for response in self.fixture["responses"]:
            path = response.get("path") or response["entity_set"]
            query_key = tuple(sorted((str(k), str(v)) for k, v in response["query"].items()))
            self.routes[(path, query_key)] = response
        self.requests: list[dict] = []
        self.unexpected: list[dict] = []
        self.unmatched: list[dict] = []
        self._collection_paths = {
            response["entity_set"]
            for response in self.fixture["responses"]
            if "path" not in response
        }

    # --- разбор запроса -----------------------------------------------------

    @staticmethod
    def _raw_target(request: httpx.Request) -> tuple[str, str]:
        raw_path = request.url.raw_path
        if isinstance(raw_path, bytes):
            raw_path_str = raw_path.decode("ascii", errors="strict")
        else:
            raw_path_str = str(raw_path)
        if "?" in raw_path_str:
            path_part, query_part = raw_path_str.split("?", 1)
        else:
            path_part = raw_path_str
            query_part = request.url.query.decode("ascii", errors="strict") if request.url.query else ""
        return path_part, query_part

    def _reject(self, request: httpx.Request, status: int, code: str, reason: str, **extra: object) -> httpx.Response:
        record = {
            "method": request.method,
            "url": str(request.url),
            "reason": reason,
            **extra,
        }
        self.unexpected.append(record)
        headers = {"Allow": "GET"} if status == 405 else None
        return httpx.Response(status, json=_error_body(code, reason), headers=headers)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path_part, query_part = self._raw_target(request)
        log_entry = {
            "method": request.method,
            "url": str(request.url),
            "raw_path": path_part,
            "raw_query": query_part,
            "headers": {k.lower(): v for k, v in request.headers.items()},
        }
        self.requests.append(log_entry)

        if request.method != "GET":
            return self._reject(
                request,
                405,
                "METHOD_NOT_ALLOWED",
                "Синтетический профиль принимает только GET-запросы",
                raw_path=path_part,
            )

        # Пробел в виде «+» недопустим. Двойное кодирование проверяется ниже
        # по контексту: корректно закодированный литеральный «%20» в номере
        # заказа даёт %2520 и не является двойным кодированием.
        if "+" in query_part:
            return self._reject(
                request,
                400,
                "PLUS_AS_SPACE",
                "Пробел или плюс должны кодироваться через %20 / %2B, а не символом +",
                raw_path=path_part,
            )

        try:
            decoded_path = unquote(path_part, encoding="utf-8", errors="strict")
        except UnicodeDecodeError:
            return self._reject(request, 400, "BAD_ENCODING", "Некорректная UTF-8 последовательность в пути")

        prefix = self.base_path + "/"
        if not decoded_path.startswith(prefix):
            return self._reject(
                request,
                404,
                "UNEXPECTED_PATH",
                "Путь вне корня синтетического профиля",
                raw_path=path_part,
            )
        route_path = decoded_path[len(prefix) :]

        pairs = parse_qsl(query_part, keep_blank_values=True, strict_parsing=False)
        keys = [key for key, _ in pairs]
        if len(keys) != len(set(keys)):
            return self._reject(request, 400, "DUPLICATE_PARAM", "Повторяющийся параметр запроса")
        decoded_query = dict(pairs)
        if decoded_query.get("$format") != "json":
            return self._reject(
                request,
                400,
                "FORMAT_REQUIRED",
                "Обязателен параметр $format=json",
                raw_path=path_part,
            )

        query_key = tuple(sorted(decoded_query.items()))
        route = self.routes.get((route_path, query_key))
        if route is None:
            # Контекстная проверка двойного кодирования: сравниваем повторно
            # декодированные параметры с исходными значениями маршрутов.
            double_encoded_bytes = re.search(r"%25[89A-Fa-f][0-9A-Fa-f]", query_part)
            matches_double_route = False
            if re.search(r"%25[0-9A-Fa-f]{2}", query_part):
                try:
                    double_decoded = {
                        key: unquote(value, encoding="utf-8", errors="strict")
                        for key, value in decoded_query.items()
                    }
                except UnicodeDecodeError:
                    double_decoded = {}
                matches_double_route = (
                    route_path,
                    tuple(sorted(double_decoded.items())),
                ) in self.routes
            if double_encoded_bytes or matches_double_route:
                return self._reject(
                    request,
                    400,
                    "DOUBLE_ENCODING",
                    "Обнаружено двойное URL-кодирование",
                    raw_path=path_part,
                )
            # Нестрогий режим нужен только локальному CLI `check` для произвольного
            # PDF: поиск контрагента/заказа вне профиля честно даёт пустую выдачу.
            if not self.strict and route_path in self._collection_paths:
                self.unmatched.append(
                    {
                        "raw_path": path_part,
                        "decoded_path": decoded_path,
                        "decoded_query": decoded_query,
                    }
                )
                return httpx.Response(
                    200,
                    json={
                        "odata.metadata": f"{self.base_url}/$metadata#{route_path}",
                        "value": [],
                    },
                    headers={"Content-Type": "application/json; charset=utf-8"},
                )
            return self._reject(
                request,
                404,
                "UNEXPECTED_REQUEST",
                "Запрос не описан в синтетическом профиле",
                raw_path=path_part,
                decoded_path=decoded_path,
                decoded_query=decoded_query,
            )

        headers = {"Content-Type": "application/json; charset=utf-8"}
        return httpx.Response(200, json=route["body"], headers=headers)

    # --- удобные фабрики ----------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle_request)

    def make_http_client(self, *, timeout: float = 10.0) -> httpx.Client:
        return httpx.Client(
            transport=self.transport(),
            base_url=self.base_url,
            timeout=timeout,
            follow_redirects=False,
        )

    def make_odata_client(self, http_client: httpx.Client | None = None) -> ODataClient:
        if http_client is None:
            raise ValueError("Передайте httpx.Client, созданный через make_http_client()")
        return ODataClient(self.base_url, client=http_client)
