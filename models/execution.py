from dataclasses import dataclass
from models.product import Product
@dataclass
class Page:
    store_code: str
    products: list[Product]
    next_cursor: str | None

    store_evidence: str | None = None

    session_associated: bool = False
    discovered_categories: tuple[str, ...] = ()
