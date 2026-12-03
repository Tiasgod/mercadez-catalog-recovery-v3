from decimal import Decimal
from pydantic import BaseModel, Field, field_validator

class Product(BaseModel):
    sku: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=500)
    price: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    available: bool
    ean: str | None = None
    image_url: str | None = None
    @field_validator("sku", "name")
    @classmethod
    def nonblank(cls, v):
        if not v.strip(): raise ValueError("Campo vazio")
        return v.strip()
