import json
import math

from pathlib import Path

from models.store import Store
from connectors.base import InvalidSource


BASE_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = BASE_DIR / "data"

LATITUDE = -23.5325875
LONGITUDE = -46.335124

DEPARTAMENTOS = [
    "acougue",
    "basicos-e-matinais",
    "bazar",
    "bebidas",
    "frios-e-laticinios",
    "higiene-e-perfumaria",
    "hortifruti",
    "limpeza",
    "padaria",
    "peixaria",
    "pet-shop",
    "mercearia-doce",
    "mercearia-salgada"
]


def load_plan(
    path=None,
    selected_stores=None,
    selected_categories=None
):

    data = {}

    if path:

        arquivo = Path(path)

        if not arquivo.is_absolute():
            arquivo = BASE_DIR / arquivo

        if arquivo.exists():

            data = json.loads(
                arquivo.read_text(encoding="utf-8")
            )

    stores_data = json.loads(
        (DATA_DIR / "stores.json").read_text(
            encoding="utf-8"
        )
    )

    known = {
        str(item["code"]): item
        for item in stores_data
    }

    wanted = set(
        selected_stores or known.keys()
    )

    unknown = wanted - set(known)

    if unknown:

        raise InvalidSource(
            f"Filiais desconhecidas: {unknown}"
        )

    size = data.get("page_size", 40)
    maximum = data.get("max_offset", 999)
    interval = data.get("interval_seconds", 3)

    if type(size) is not int or not 1 <= size <= 40:

        raise InvalidSource(
            "Tamanho de pagina invalido"
        )

    if type(maximum) is not int or maximum < 0:

        raise InvalidSource(
            "Limite de paginacao invalido"
        )

    if (
        type(interval) not in (int, float)
        or not math.isfinite(interval)
        or interval < 3
    ):

        raise InvalidSource(
            "Intervalo de consultas invalido"
        )

    data["page_size"] = size
    data["max_offset"] = maximum
    data["interval_seconds"] = interval

    candidates = json.loads((DATA_DIR / "catalog_candidates.json").read_text(encoding="utf-8"))
    entries = data.get("stores", {})

    stores = []
    categories = {}
    final_entries = {}

    for code, item in known.items():

        if code not in wanted:
            continue

        entry = entries.get(code, {})

        # Coordenadas de referencia utilizadas no
        # scraper antigo, nao coordenadas da filial.

        lat = entry.get("lat")
        lng = entry.get("lng")

        if lat is None:
            lat = LATITUDE

        if lng is None:
            lng = LONGITUDE

        lat = float(lat)
        lng = float(lng)

        if not -90 <= lat <= 90:
            raise InvalidSource("Latitude invalida")

        if not -180 <= lng <= 180:
            raise InvalidSource("Longitude invalida")

        cats = entry.get("categories") or {
            category: category
            for category in DEPARTAMENTOS
        }

        if data.get("use_subcategories", True):
            expanded = {}
            for parent, identifier in cats.items():
                # Public navigation paths are candidates, not confirmed IDs.
                for candidate in candidates:
                    if candidate["path"].split("/")[0] == parent:
                        expanded[candidate["path"]] = candidate.get("confirmed_id") or candidate["candidate"]
                expanded[parent] = identifier
            cats = expanded

        if selected_categories:

            unknown_categories = (
                set(selected_categories) - set(cats)
            )

            if unknown_categories:

                raise InvalidSource(
                    f"Categorias desconhecidas: "
                    f"{unknown_categories}"
                )

            cats = {
                category: identifier
                for category, identifier in cats.items()
                if any(category == selected or category.startswith(selected + "/") for selected in selected_categories)
            }

        final_entries[code] = {
            "lat": lat,
            "lng": lng,
            "categories": cats,
            "verified": entry.get("verified", False)
        }

        stores.append(
            Store(
                code=code,
                name=item["name"],
                verified=entry.get("verified", False)
            )
        )

        categories[code] = list(cats.keys())

    data["stores"] = final_entries

    print("=" * 60)
    print("MERCADEZ - PLANEJAMENTO DA COLETA")
    print("=" * 60)

    print(
        f"[INFO] Filiais selecionadas: {len(stores)}"
    )

    for store in stores:

        print(
            f"[INFO] {store.code} - {store.name} - "
            f"{len(categories[store.code])} categorias",
            flush=True
        )

    return data, stores, categories