from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urljoin, urlparse, parse_qs
import re

from connectors.base import InvalidSource
from models.product import Product
from models.execution import Page


def parse_page(data, store, category, offset, size=40):

    if not isinstance(data, dict):
        raise InvalidSource("Formato de catalogo invalido")

    items = data.get("productsSearchResult")

    if not isinstance(items, list):
        raise InvalidSource("Lista de produtos ausente")

    if offset < 0 or size <= 0:
        raise InvalidSource("Paginacao invalida")

    if len(items) > size:
        raise InvalidSource("Tamanho da pagina inconsistente")

    # Conferir filial quando informada pela fonte.

    returned_store = data.get("storeId")

    if returned_store is not None:
        if str(returned_store) not in (
            str(store),
            "M_" + str(store)
        ):
            raise InvalidSource("Filial divergente")

    # Conferir categoria pelos metadados disponiveis.

    search = data.get("productSearch")

    if not isinstance(search, dict):
        search = {}

    query = data.get("queryString", "")

    params = parse_qs(
        str(query).lstrip("?")
    )

    returned_category = (
        data.get("cgid")
        or search.get("cgid")
        or params.get("cgid", [None])[0]
    )

    if returned_category is not None:
        if str(returned_category) != str(category):
            raise InvalidSource("Categoria divergente")

    # Identificar total quando explicitamente disponivel.

    total = None

    for candidate in (
        data.get("totalResults"),
        search.get("totalResults"),
        search.get("totalCount")
    ):
        if isinstance(candidate, bool):
            continue

        try:
            value = int(candidate)

            if value >= 0:
                total = value
                break

        except (ValueError, TypeError):
            continue

    products = []
    seen = set()
    ignored = 0

    for item in items:

        try:

            if not isinstance(item, dict):
                raise ValueError("Produto invalido")

            sku = (
                item.get("productID")
                or item.get("productId")
                or item.get("id")
            )

            if (
                not isinstance(sku, (str, int))
                or isinstance(sku, bool)
                or not str(sku).strip()
            ):
                raise ValueError("SKU ausente")

            sku = str(sku).strip()

            if sku in seen:
                ignored += 1
                continue

            name = item.get("productName")

            if not isinstance(name, str) or not name.strip():
                raise ValueError("Nome ausente")

            raw = Decimal(
                str(item["price"]["sales"]["value"])
            )

            if (
                not raw.is_finite()
                or not 0 < raw <= Decimal("99999999.99")
            ):
                raise ValueError("Preco invalido")

            price = raw.quantize(
                Decimal("0.01"),
                rounding=ROUND_HALF_UP
            )

            if price <= 0:
                raise ValueError("Preco invalido")

            available = item.get("available")

            if not isinstance(available, bool):
                available = item.get("isAvailable")

            # Produto listado com preco, sem informacao
            # explicita de disponibilidade.
            # Nao assumir que existe estoque.

            if not isinstance(available, bool):
                available = False

            from recovery import gtin
            codes = {g for k in ("ean", "EAN", "gtin", "GTIN", "upc", "UPC", "gtin8", "gtin12", "gtin13", "gtin14") if (g := gtin(item.get(k)))}
            ean = next(iter(codes)) if len(codes) == 1 else None

            images = extract_images(item)

            products.append(
                Product(
                    sku=sku,
                    name=name.strip(),
                    price=price,
                    available=available,
                    ean=str(ean) if ean else None,
                    image_url=images[0] if images else None
                )
            )

            seen.add(sku)

        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            InvalidOperation
        ):
            ignored += 1
            continue

    end = offset + len(items)

    if total is not None and items and end > total:
        raise InvalidSource("Total e paginacao inconsistentes")

    if not items:

        if total is not None and offset < total:
            raise InvalidSource("Pagina vazia antes do total")

        next_cursor = None

    elif total is not None:

        next_cursor = (
            str(end)
            if end < total
            else None
        )

    elif len(items) >= size:

        next_cursor = str(end)

    else:

        next_cursor = None

    if items and not products:
        raise InvalidSource(
            "Catalogo retornado, mas nenhum produto valido"
        )

    print(
        f"[PARSER] Recebidos: {len(items)} | "
        f"Validos: {len(products)} | "
        f"Ignorados: {ignored} | "
        f"Total: {total} | "
        f"Proximo cursor: {next_cursor}",
        flush=True
    )

    return Page(
        str(store),
        products,
        next_cursor
    )


def extract_images(item):

    result = []

    def walk(value, depth=0):

        if depth > 10:
            return

        if isinstance(value, str):

            try:

                url = urljoin(
                    "https://www.nagumo.com.br/",
                    value.strip()
                )

                p = urlparse(url)

                if (
                    p.scheme == "https"
                    and p.hostname
                    and not p.username
                    and not p.password
                    and len(url) <= 2048
                    and not any(c.isspace() for c in url)
                    and not re.search(
                        r"https?://",
                        p.path,
                        re.I
                    )
                    and re.search(
                        r"\.(webp|png|jpe?g|gif|avif)$",
                        p.path,
                        re.I
                    )
                    and p.path.rsplit("/", 1)[-1].lower()
                    not in {
                        "meunagumo.png",
                        "noimage.png",
                        "placeholder.png"
                    }
                    and url not in result
                ):
                    result.append(url)

            except ValueError:
                pass

        elif isinstance(value, list):

            for v in value:
                walk(v, depth + 1)

        elif isinstance(value, dict):

            for v in value.values():
                walk(v, depth + 1)

    for key, value in item.items():

        if (
            "image" in key.lower()
            or "thumbnail" in key.lower()
        ):
            walk(value)

    return result