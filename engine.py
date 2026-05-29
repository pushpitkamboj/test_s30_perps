from typing import Literal
from pydantic import BaseModel
from .backend import UserIn, Order, SYMBOL, SIDE
import heapq
from uuid import uuid4
import time
import math

STATUS = Literal["resting", "filled", "partially_filled", "cancelled", "rejected"]

class Balance(BaseModel):
    available: float
    locked: float

class OrderRecord(Order):
    status: STATUS

class Fill(BaseModel):
    fill_id: str
    symbol: SYMBOL
    maker_order_id: str
    taker_order_id: str
    maker_user_id: str #already on table
    taker_user_id: str #just came on table
    price: float
    qty: float
    timestamp_ms: float

class Position(BaseModel):
    symbol: SYMBOL
    qty: float
    entry_price: float
    margin: float
    liquidation_price: float
    unrealized_pnl: float
    realized_pnl: float | None = None

users: dict[str, Balance] = {}
orders: dict[str, OrderRecord] = {}
fills: dict[str, Fill] = {}
position_by_user: dict[str, Position] = {}

order_books: dict[SYMBOL, dict[SIDE, any]] = {}

order_books["BTC-PERP"] = {
    "long": [],
    "short": []
}

def current_order_possible(order: OrderRecord):
    current_order_side = order.side
    opposite_side = "long" if current_order_side == "short" else "long"
    if not order_books["BTC-PERP"][opposite_side]:
        return False
    if current_order_side == "long":
        if order.side >= order_books["BTC-PERP"]["short"][0][0]:
            return True
    elif current_order_side == "short":
        if order.side <= order_books["BTC-PERP"]["long"][0][0]:
            return True
    return False


def create_user_engine(user: UserIn):
    if user.userId in users:
        return {
            "userId": "user is already created and exist"
        }
    users[user.userId] = Balance(
        available=user.initialBalance,
        locked=0
    )
    return {"userId": user.userId}

def update_order_status(taker_order_id, maker_order_id):
    current_order = orders[taker_order_id]
    order_on_book = orders[maker_order_id]
    if current_order.quantity > 0:
        current_order.status = "partially_filled"
    elif current_order.quantity == 0:
        current_order.status = "filled"
    if order_on_book.quantity > 0:
        order_on_book.status = "partially_filled"
    elif order_on_book.quantity == 0:
        order_on_book.status = "filled"
        heapq.heappop(order_books[order_on_book.symbol][order_on_book.side])


def execute_current_order(order: OrderRecord):
    trade_price = None
    trade_qty = None
    best_order = None
    best_order_id = None
    opposite_side = "short" if order.side == "long" else "long"

    best_price, order_dt, best_order_id = order_books[order.symbol][opposite_side][0]
    trade_price = best_price if opposite_side == "short" else -best_price
    best_order = orders[best_order_id]
    trade_qty = min(order.quantity, best_order.quantity)
    order.quantity -= trade_qty
    best_order.quantity -= trade_qty
    update_order_status(order.clientOrderId, best_order_id)

    fill_id = str(uuid4())
    fill_current = Fill(
        fill_id = fill_id,
        symbol=order.symbol,
        maker_order_id=best_order_id,
        taker_order_id=order.clientOrderId,
        maker_user_id=best_order.clientOrderId,
        taker_user_id=order.clientOrderId,
        price = trade_price,
        qty = trade_qty,
        timestamp_ms=time.time()
    )
    fills[fill_id] = fill_current
    return fill_current

def _get_signed_qty_change(side, qty):
    if side == "long":
        return qty
    else:
        return -qty
    
# longLiq = entryPrice * (1 - 1 / leverage + 0.005)

def calculate_liquidation_price(price, margin, qty, side): #this is more of bankcrupcy price, there should be some relaxation gap, but for simplicity we kept bankcrupcy as liq. price
    if side == "long":
        return price - (margin/qty)
    elif side == "short":
        return price + (margin/qty)
    
def _calculate_realized_pnl(entry_price: float, exit_price: float, position_qty: float, closed_qty: float):
    if position_qty > 0:
        return (exit_price - entry_price) * closed_qty
    return (entry_price - exit_price) * closed_qty

def _release_locked_collateral(user_id: str, margin_release: float, realized_pnl: float = 0):
    user = users[user_id]
    user.locked -= margin_release
    user.available += margin_release + realized_pnl


def update_entry_price_qty_margin(pos: Position, signed_fill_qty, fill_leverage, fill_price, user_id, symbol: SYMBOL):
    fill_abs_qty = abs(signed_fill_qty)
    fill_margin = (fill_price * fill_abs_qty) / fill_leverage

    if pos.qty * signed_fill_qty > 0: # SAME DIRECTION
        new_qty = pos.qty + signed_fill_qty
        pos.entry_price = (
            (pos.entry_price * abs(pos.qty)) + (fill_price * fill_abs_qty)
        ) / abs(new_qty)
        pos.margin += fill_margin #effective margin after combining the new fill
        pos.qty = new_qty
        pos.realized_pnl = None
        pos.unrealized_pnl = 0
        return pos

    if pos.qty * signed_fill_qty >= 0:
        return pos

    old_qty = pos.qty
    old_abs_qty = abs(old_qty)
    closed_qty = min(old_abs_qty, fill_abs_qty)
    realized_pnl = _calculate_realized_pnl(
        entry_price=pos.entry_price,
        exit_price=fill_price,
        position_qty=old_qty,
        closed_qty=closed_qty,
    )
    released_position_margin = pos.margin * (closed_qty / old_abs_qty)
    closing_fill_margin = (fill_price * closed_qty) / fill_leverage

    if (fill_abs_qty == old_abs_qty): # CLOSE
        pos.realized_pnl = realized_pnl
        pos.unrealized_pnl = 0
        _release_locked_collateral(
            user_id=user_id,
            margin_release=pos.margin + closing_fill_margin,
            realized_pnl=realized_pnl,
        )
        position_by_user[user_id][symbol] = None
        return None

    if fill_abs_qty < old_abs_qty: # REDUCTION
        remaining_qty = old_qty + signed_fill_qty
        pos.qty = remaining_qty
        pos.margin -= released_position_margin
        pos.realized_pnl = realized_pnl
        pos.unrealized_pnl = 0
        _release_locked_collateral(
            user_id=user_id,
            margin_release=released_position_margin + fill_margin,
            realized_pnl=realized_pnl,
        )
        return pos

    residual_qty = fill_abs_qty - old_abs_qty # FLIP
    residual_signed_qty = math.copysign(residual_qty, signed_fill_qty)
    new_margin = (fill_price * residual_qty) / fill_leverage
    pos.realized_pnl = realized_pnl
    pos.unrealized_pnl = 0
    _release_locked_collateral(
        user_id=user_id,
        margin_release=pos.margin + closing_fill_margin,
        realized_pnl=realized_pnl,
    )
    pos.entry_price = fill_price
    pos.qty = residual_signed_qty
    pos.margin = new_margin
    return pos


def calculate_position_from_fill(pos: Position, fill: Fill, side: SIDE, leverage, user_id: str):
    if pos is None:
        margin = (fill.price*fill.qty) / leverage
        liquidation = calculate_liquidation_price(fill.price, margin, fill.qty, side)
        qty = fill.qty if side == "long" else -fill.qty
        pos = Position(
            entry_price=fill.price,
            market=fill.symbol,
            qty=qty,
            margin=margin,
            liquidation_price=liquidation,
            unrealized_pnl=0,
            realized_pnl=None
        )
        position_by_user[user_id][fill.symbol] = pos
    else:
        signed_fill_qty = _get_signed_qty_change(side, fill.qty)
        updated_pos = update_entry_price_qty_margin(pos, signed_fill_qty, leverage, fill.price, user_id, fill.symbol)
        if updated_pos is None:
            return
        updated_pos.liquidation_price = calculate_liquidation_price(
            updated_pos.entry_price, #newly effective price
            updated_pos.margin,
            abs(updated_pos.qty), #newly effective qty
            "long" if updated_pos.qty > 0 else "short"
        )

def place_order_on_orderbook(order_id):
   current_order = orders[order_id]
   current_order_price = current_order.price
   current_order_time = time.time()
   current_order_side = current_order.side
   if current_order_side == "long":
        heapq.heappush(order_books[current_order.symbol]["long"], (-current_order_price, current_order_time, order_id))
   elif current_order_side == "short":
       heapq.heappush(order_books[current_order.symbol]["short"], (current_order_price, current_order_time, order_id))



def create_order_engine(order: Order):
    current_user = users[order.userId]
    margin = order.price * order.quantity

    if current_user.available < margin:
        return {
            "status": "rejected",
            "reason": "insufficient margin",
            "fills": [],
            "remainingQuantity": 0,
            "cancelledQuantity": 10,
            "margin": {
                "locked": 0,
                "used": 0,
                "released": 0
            }
        }
    order_record = OrderRecord(
        **order.model_dump(),
        status="open"
    )
    orders[order.clientOrderId] = order_record

    while current_order_possible(order):
        fill_current = execute_current_order(order)    
        position_of_current_user = position_by_user.get(fill_current.taker_user_id, {}).get(fill_current.symbol)
        position_of_resting_order_user = position_by_user.get(fill_current.maker_user_id, {}).get(fill_current.symbol)
        resting_order_side = "long" if order.side == "short" else "long"
        resting_order_id = fill_current.maker_order_id  
        resting_order_leverage = orders[resting_order_id].leverage
        calculate_position_from_fill(position_of_current_user, fill_current, order.side, order.leverage, fill_current.taker_user_id)
        calculate_position_from_fill(position_of_resting_order_user, fill_current, resting_order_side, resting_order_leverage, fill_current.maker_user_id)
        current_order_after_execution = orders[order.clientOrderId]
        if current_order_after_execution.status != "filled": # NO MATCH FOUND, STILL NOT FILLED, PUT IN ORDER BOOK
            place_order_on_orderbook(current_order_after_execution.clientOrderId)

            return {
                "status": current_order_after_execution.status,
                "reason": "all good",
                "fill_ids":[
                    fill_id
                    for fill_id in fills
                    if fills[fill_id].maker_order_id == order.userId
                ],
                "remaining_qunatity": current_order_after_execution.quantity,
                "cancelled_quantity": 0,
                "margin": {
                    "locked": 0,
                    "used": 0,
                    "release": 0
                }
            }



