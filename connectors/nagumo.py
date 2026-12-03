import time

from urllib.parse import urlparse

from playwright.sync_api import (
    sync_playwright,
    Error as PlaywrightError
)

from connectors.base import (
    Connector,
    AccessDenied,
    TemporaryFailure,
    InvalidSource
)

from parsers.nagumo import parse_page


BASE = "https://www.nagumo.com.br"

PREFIX = (
    "/on/demandware.store/"
    "Sites-Nagumo-Site/"
    "pt_BR/"
)


class NagumoConnector(Connector):

    def __init__(self, plan):

        self.plan = plan

        self.browser = None
        self.context = None
        self.playwright = None

        self.selected = None
        self.budget = None
        self.last_request = 0.0

        self.interval = max(
            3.0,
            float(plan.get("interval_seconds", 3))
        )

    def close(self):

        try:

            if self.context is not None:
                self.context.close()

        finally:

            try:

                if self.browser is not None:
                    self.browser.close()

            finally:

                try:

                    if self.playwright is not None:
                        self.playwright.stop()

                finally:

                    self.context = None
                    self.browser = None
                    self.playwright = None
                    self.selected = None

    def _check(self, status, headers, path):

        print(
            f"[HTTP] {path} | status={status}",
            flush=True
        )

        if status in (401, 403, 429):

            retry_after = headers.get(
                "retry-after",
                "nao informado"
            )

            raise AccessDenied(
                f"HTTP {status}; coleta suspensa. "
                f"Retry-After: {retry_after}"
            )

        if status in (500, 502, 503, 504):

            raise TemporaryFailure(
                f"Falha temporaria HTTP {status}"
            )

        if status != 200:

            raise InvalidSource(
                f"Resposta HTTP inesperada: {status}"
            )

    def _pace(self):

        if self.budget:
            self.budget.ensure()
        elapsed = (
            time.monotonic() - self.last_request
        )

        remaining = self.interval - elapsed

        if remaining > 0:
            time.sleep(min(remaining, self.budget.remaining()) if self.budget else remaining)

        if self.budget:
            self.budget.ensure()
        self.last_request = time.monotonic()

    def _get(self, path, params=None):

        if self.context is None:
            raise InvalidSource(
                "Sessao do navegador indisponivel"
            )

        self._pace()

        try:

            response = self.context.request.get(
                BASE + path,
                params=params,
                timeout=self.budget.timeout_ms() if self.budget else 60000,
                max_redirects=0,
                fail_on_status_code=False
            )

        except PlaywrightError as exc:

            raise TemporaryFailure(
                "Falha de conexao com o Nagumo"
            ) from exc

        try:

            self._check(
                response.status,
                response.headers,
                path
            )

            try:

                data = response.json()

            except ValueError as exc:

                raise InvalidSource(
                    "Resposta do Nagumo nao e JSON"
                ) from exc

            if not isinstance(data, dict):

                raise InvalidSource(
                    "Formato JSON inesperado"
                )

            return data

        finally:

            response.dispose()

    def _select(self, store):

        self.close()

        entry = self.plan["stores"][store.code]

        print(
            f"[INFO] Selecionando {store.name} "
            f"({store.code})",
            flush=True
        )

        try:

            self.playwright = (
                sync_playwright().start()
            )

            self.browser = (
                self.playwright.chromium.launch(
                    headless=True
                )
            )

            self.context = (
                self.browser.new_context(
                    locale="pt-BR",
                    timezone_id="America/Sao_Paulo"
                )
            )

            self._pace()

            page = self.context.new_page()

            response = page.goto(
                BASE,
                wait_until="domcontentloaded",
                timeout=self.budget.timeout_ms() if self.budget else 60000
            )

        except PlaywrightError as exc:

            self.close()

            raise TemporaryFailure(
                "Falha ao abrir o Nagumo"
            ) from exc

        if response is None:

            raise InvalidSource(
                "Site Nagumo sem resposta"
            )

        if urlparse(response.url).hostname != "www.nagumo.com.br":

            raise InvalidSource(
                "Host inesperado na navegacao"
            )

        self._check(
            response.status,
            response.headers,
            "/"
        )

        data = self._get(
            PREFIX + "Stores-SelectStore",
            {
                "storeId": store.code,
                "method": "Retirada",
                "lat": str(entry["lat"]),
                "lng": str(entry["lng"])
            }
        )

        if data.get("success") is not True:

            raise InvalidSource(
                f"Nao foi possivel selecionar "
                f"a filial {store.code}"
            )

        returned = data.get("storeId")

        if returned is not None:

            if str(returned) not in (
                str(store.code),
                "M_" + str(store.code)
            ):

                raise InvalidSource(
                    "Filial retornada diverge da solicitada"
                )

        self.selected = store.code

        print(
            f"[OK] Selecao aceita: {store.name}",
            flush=True
        )

        if returned is None:

            print(
                "[INFO] Identidade da filial nao "
                "confirmada explicitamente pela fonte. "
                "Dados destinados ao staging.",
                flush=True
            )

    def fetch(self, store, category, cursor):

        entry = self.plan["stores"][store.code]

        category_id = entry["categories"].get(
            category,
            category
        )

        try:

            offset = int(cursor or "0")

        except (ValueError, TypeError) as exc:

            raise InvalidSource(
                "Cursor invalido"
            ) from exc

        size = self.plan.get("page_size", 40)

        maximum = self.plan.get(
            "max_offset",
            999
        )

        if offset < 0 or offset > maximum:

            raise InvalidSource(
                f"Limite de paginacao atingido: "
                f"{offset}. Categoria incompleta."
            )

        if self.selected != store.code:

            self._select(store)

        print(
            f"[INFO] Loja={store.code} | "
            f"Categoria={category_id} | "
            f"Offset={offset} | "
            f"Tamanho={size}",
            flush=True
        )

        data = self._get(
            PREFIX + "Search-UpdateGrid",
            {
                "cgid": category_id,
                "start": offset,
                "sz": size
            }
        )

        print(
            f"[INFO] Campos retornados: "
            f"{list(data.keys())}",
            flush=True
        )

        items = data.get(
            "productsSearchResult",
            []
        )

        print(
            f"[INFO] Produtos brutos: "
            f"{len(items) if isinstance(items, list) else 0}",
            flush=True
        )

        # Only explicit catalog identity counts as publication evidence.
        # Selection success alone is not proof of which catalog was served.
        from validators.store import catalog_store_evidence
        evidence = catalog_store_evidence(data, store.code)
        result = parse_page(
            data,
            store.code,
            category_id,
            offset,
            size
        )

        print(
            f"[OK] Produtos processados: "
            f"{len(result.products)}",
            flush=True
        )

        result.store_evidence = evidence
        result.session_associated = self.selected == store.code
        from core.category_discovery import children
        result.discovered_categories = children(data, category_id)
        return result