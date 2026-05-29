from fastapi import FastAPI
from typing import Literal
from pydantic import BaseModel, Field
from .engine import create_user_engine, create_order_engine


app = FastAPI()

SIDE = Literal["long", "short"]
SYMBOL = Literal["BTC-PERP"]
TYPE = Literal["limit", "market"]


class User(BaseModel):
    userId: str
    initialBalance: int = Field(gt=0)


class UserIn(BaseModel):
    userId: str
    initialBalance: float = Field(gt=0)

class Order(BaseModel):
    userId: str
    symbol: SYMBOL
    side: SIDE
    type: TYPE
    price: float = Field(gt=0)
    quantity: float = Field(gt=0)
    leverage: int = Field(gt=1, lt=10, default=1)
    postOnly: bool
    clientOrderId: str

@app.post("/api/users")
async def create_user(user: UserIn):
    return create_user_engine(user)

@app.post("/api/orders")
def create_order(order: Order):
    return create_order_engine(order)
