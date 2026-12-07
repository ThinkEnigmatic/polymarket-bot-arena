"""Direct Polymarket CLOB client for live trading."""

import json
import logging
import math
from pathlib import Path

from py_clob_client.client import ClobClient
from py_clob_client.clob_types import (
    MarketOrderArgs,
    OpenOrderParams,
    OrderArgs,
    OrderType,
    PartialCreateOrderOptions,
)
from py_clob_client.order_builder.constants import BUY
from py_order_utils.model import POLY_PROXY

import config

logger = logging.getLogger(__name__)

_client = None


def _load_creds():
    with open(config.POLYMARKET_KEY_PATH) as f:
        return json.load(f)


def get_client() -> ClobClient:
    """Get or create the CLOB client singleton."""
    global _client
    if _client is None:
        creds = _load_creds()
        pk = creds["private_key"]
        funder = creds.get("wallet_address")  # configured proxy wallet holding USDC
        _client = ClobClient(
            host=config.POLYMARKET_HOST,
            key=pk,
            chain_id=config.POLYMARKET_CHAIN_ID,
            funder=funder,
            signature_type=POLY_PROXY,  # type 1: Polymarket proxy wallet
        )
        # Derive API credentials from the wallet
        _client.set_api_creds(_client.create_or_derive_api_creds())
        logger.info(f"Polymarket CLOB client initialized (funder={funder})")
    return _client


def get_usdc_balance() -> float:
    """Get USDC balance from Polymarket CLOB (funder wallet collateral)."""
    try:
        from py_clob_client.clob_types import BalanceAllowanceParams, AssetType
        client = get_client()
        result = client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
        raw = result.get("balance", "0")
        return int(raw) / 1e6  # USDC has 6 decimals
    except Exception as e:
        logger.error(f"USDC balance check failed: {e}")
        return None


def get_market_info(token_id: str) -> dict:
    """Get current market/book info for a token."""
    try:
        client = get_client()
        book = client.get_order_book(token_id)
        return {
            "bids": book.bids if book.bids else [],
            "asks": book.asks if book.asks else [],
            # The client returns book levels in API order, which is not a safe
            # contract for identifying top-of-book by index.
            "best_bid": max(float(level.price) for level in book.bids) if book.bids else 0,
            "best_ask": min(float(level.price) for level in book.asks) if book.asks else 1,
        }
    except Exception as e:
        logger.error(f"Market info error: {e}")
        return {}


def place_market_order(
    token_id: str,
    side: str,
    amount: float,
    *,
    max_price: float | None = None,
) -> dict:
    """Place a fill-or-kill market buy and report the actual fill.

    Args:
        token_id: The YES or NO token ID from the market
        side: "yes" or "no"
        amount: USDC amount to spend
        max_price: Optional maximum acceptable token price
    """
    try:
        amount = float(amount)
        if not math.isfinite(amount) or amount <= 0:
            return {"success": False, "error": "Amount must be a positive finite number"}

        client = get_client()

        # Refuse an empty book and enforce the caller's slippage ceiling before
        # signing. The ceiling is also embedded in the market-order arguments.
        book = client.get_order_book(token_id)
        if not book.asks:
            return {"success": False, "error": "No asks in order book"}
        best_ask = min(float(level.price) for level in book.asks)

        if max_price is not None:
            max_price = float(max_price)
            if not math.isfinite(max_price) or not 0 < max_price < 1:
                return {"success": False, "error": "max_price must be between 0 and 1"}
            if best_ask > max_price:
                return {
                    "success": False,
                    "error": f"Best ask {best_ask:.4f} exceeds max price {max_price:.4f}",
                }

        order_args = MarketOrderArgs(
            token_id=token_id,
            amount=round(amount, 2),
            side=BUY,
            price=max_price or 0,
            order_type=OrderType.FOK,
        )

        signed_order = client.create_market_order(order_args)
        result = client.post_order(signed_order, OrderType.FOK)
        status = str(result.get("status", "")).lower()
        matched = bool(result.get("success")) and status == "matched"

        if not matched:
            # FOK should never rest, but defensively cancel any unexpected live
            # order rather than leave capital reserved off-book from our state.
            order_id = result.get("orderID")
            if order_id and status in {"live", "delayed"}:
                try:
                    client.cancel(order_id)
                except Exception as cancel_error:
                    logger.critical(
                        f"Could not cancel unexpected {status} FOK order "
                        f"{order_id}: {cancel_error}"
                    )
            error = result.get("errorMsg") or f"Order was not fully matched (status={status or 'unknown'})"
            return {"success": False, "error": error, "result": result}

        try:
            # CLOB responses may encode fill amounts as 6-decimal integer strings ("5000000")
            # or decimal token strings ("5.0").
            raw_making = str(result["makingAmount"]).strip()
            raw_taking = str(result["takingAmount"]).strip()
            amount_spent = float(raw_making) if "." in raw_making else int(raw_making) / 1e6
            shares_received = float(raw_taking) if "." in raw_taking else int(raw_taking) / 1e6
        except (KeyError, TypeError, ValueError):
            logger.critical(f"Matched order response omitted fill amounts: {result}")
            return {
                "success": False,
                "error": "Matched order response omitted fill amounts; reconcile manually",
                "result": result,
            }

        if amount_spent <= 0 or shares_received <= 0:
            return {"success": False, "error": "CLOB returned invalid fill amounts", "result": result}

        fill_price = amount_spent / shares_received

        logger.info(
            f"Polymarket FOK matched: {side} ${amount_spent:.2f} "
            f"at {fill_price:.4f} ({shares_received:.4f} shares)"
        )
        return {
            "success": True,
            "order_id": result.get("orderID"),
            "price": fill_price,
            "size": shares_received,
            "amount_spent": amount_spent,
            "status": status,
            "result": result,
        }

    except Exception as e:
        logger.error(f"Polymarket order failed: {e}")
        return {"success": False, "error": str(e)}


def place_limit_order(
    token_id: str,
    side: str,
    size: float,
    price: float,
    *,
    order_type: str = "GTC",
    neg_risk: bool = False,
) -> dict:
    """Place a maker limit order on the Polymarket CLOB.

    Unlike place_market_order (which takes the best ask immediately), this
    posts a resting limit order to the book.  The order sits passively and
    earns the maker rebate when matched.

    Args:
        token_id: YES or NO token ID for the market.
        side:     "buy" to post a bid, "sell" to post an ask.
        size:     Number of shares (e.g. 10.0 → 10 contracts).
        price:    Limit price in USDC cents per share (0.0–1.0).
        order_type: "GTC" (default), "GTD", or "FOK".
        neg_risk: Set True for neg-risk markets (e.g. multi-outcome).

    Returns:
        {
            "success": bool,
            "order_id": str | None,
            "price": float,
            "size": float,
            "status": str,          # "live" | "matched" | "delayed" | …
            "result": dict,         # raw CLOB response
        }
    """
    from py_clob_client.clob_types import OrderArgs, OrderType
    from py_clob_client.order_builder.constants import BUY, SELL

    try:
        client = get_client()

        clob_side = BUY if side.lower() == "buy" else SELL
        clob_order_type = {
            "GTC": OrderType.GTC,
            "GTD": OrderType.GTD,
            "FOK": OrderType.FOK,
        }.get(order_type.upper(), OrderType.GTC)

        order_args = OrderArgs(
            price=round(price, 4),
            size=round(size, 2),
            side=clob_side,
            token_id=token_id,
        )

        if neg_risk:
            signed_order = client.create_order(
                order_args,
                PartialCreateOrderOptions(neg_risk=True),
            )
        else:
            signed_order = client.create_order(order_args)
        result = client.post_order(signed_order, clob_order_type)
        if not isinstance(result, dict):
            return {"success": False, "error": "Unexpected non-dict CLOB response", "result": result}
        if result.get("success") is False or result.get("errorMsg"):
            err_msg = result.get("errorMsg") or f"Limit order rejected (status={result.get('status', 'unknown')})"
            logger.warning(f"Polymarket limit order rejected: {err_msg}")
            return {
                "success": False,
                "order_id": result.get("orderID"),
                "price": price,
                "size": size,
                "status": result.get("status", "rejected"),
                "error": err_msg,
                "result": result,
            }

        logger.info(
            f"Polymarket limit order posted: {side} {size} @ {price:.4f} "
            f"({order_type}) order_id={result.get('orderID')}"
        )
        return {
            "success": True,
            "order_id": result.get("orderID"),
            "price": price,
            "size": size,
            "status": result.get("status", "unknown"),
            "result": result,
        }

    except Exception as e:
        logger.error(f"Polymarket limit order failed: {e}")
        return {"success": False, "error": str(e)}


def cancel_order(order_id: str) -> dict:
    """Cancel a resting limit order by order ID.

    Returns:
        {"success": bool, "result": dict | None, "error": str | None}
    """
    try:
        client = get_client()
        result = client.cancel(order_id=order_id)
        logger.info(f"Polymarket order cancelled: {order_id}")
        return {"success": True, "result": result}
    except Exception as e:
        logger.error(f"Polymarket cancel failed for {order_id}: {e}")
        return {"success": False, "error": str(e)}


def get_open_orders(token_id: str | None = None) -> list[dict]:
    """Fetch all open (resting) orders, optionally filtered by token_id.

    Returns a list of order dicts from the CLOB.
    """
    try:
        client = get_client()
        if token_id:
            orders = client.get_orders(OpenOrderParams(asset_id=token_id))
        else:
            orders = client.get_orders()
        return orders if isinstance(orders, list) else []
    except Exception as e:
        logger.error(f"get_open_orders failed: {e}")
        return []


def compute_maker_quotes(
    token_id: str,
    *,
    spread_ticks: int = 2,
    tick_size: float = 0.01,
    size: float = 10.0,
) -> dict:
    """Compute symmetric bid/ask quotes around the current mid-price.

    Used by maker bots to decide where to post limit orders.

    Args:
        token_id:     Token to quote.
        spread_ticks: Half-spread in ticks (default 2 → ±2¢).
        tick_size:    Minimum price increment (Polymarket = $0.01).
        size:         Shares to post on each side.

    Returns:
        {
            "mid":      float,
            "bid":      float,   # price to post a buy limit
            "ask":      float,   # price to post a sell limit
            "size":     float,
            "valid":    bool,    # False if no book data available
        }
    """
    info = get_market_info(token_id)
    best_bid = info.get("best_bid", 0.0)
    best_ask = info.get("best_ask", 1.0)

    if tick_size <= 0 or best_bid <= 0 or best_ask >= 1 or best_ask <= best_bid:
        return {"mid": 0.5, "bid": 0.0, "ask": 1.0, "size": size, "valid": False}

    mid = round((best_bid + best_ask) / 2, 4)
    half = spread_ticks * tick_size
    raw_bid = math.floor(((mid - half) + 1e-12) / tick_size) * tick_size
    raw_ask = math.ceil(((mid + half) - 1e-12) / tick_size) * tick_size
    bid = round(max(tick_size, raw_bid), 4)
    ask = round(min(1.0 - tick_size, raw_ask), 4)
    if ask <= bid:
        return {"mid": mid, "bid": 0.0, "ask": 1.0, "size": size, "valid": False}

    return {"mid": mid, "bid": bid, "ask": ask, "size": size, "valid": True}


def verify_connection() -> dict:
    """Verify the Polymarket CLOB connection works."""
    try:
        client = get_client()
        # Try to fetch server time as a connectivity check
        ok = client.get_ok()
        return {"connected": True, "status": ok}
    except Exception as e:
        return {"connected": False, "error": str(e)}
