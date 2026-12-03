from pydantic import BaseModel
class Store(BaseModel):
    code: str
    name: str
    verified: bool = False
