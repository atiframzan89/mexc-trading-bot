"""MEXC futures webhook bot.

TradingView (or anything else) POSTs JSON to /webhook:
    {"secret": "...", "action": "buy" | "sell" | "close", "symbol": "ETH_USDT", "price": 2000}

  buy   -> go long  (closes a short first if one is open)
  sell  -> go short (closes a long first if one is open)
  close -> close whatever is open

The current position per symbol is kept in STATE_FILE so restarts don't lose it.
With DRY_RUN=true (the default) orders are only logged and returned, never sent.

MEXC contract order sides: 1 open long, 2 close short, 3 open short, 4 close long.
"""
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from pathlib import Path

import requests
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel


def _bool(name, default):
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
DRY_RUN = _bool("DRY_RUN", True)
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
MEXC_API_KEY = os.getenv("MEXC_API_KEY", "")
MEXC_API_SECRET = os.getenv("MEXC_API_SECRET", "")
MEXC_BASE_URL = os.getenv("MEXC_BASE_URL", "https://contract.mexc.com")
ORDER_VOL = float(os.getenv("ORDER_VOL", "1"))            # contracts per order
LEVERAGE = int(os.getenv("LEVERAGE", "5"))
OPEN_TYPE = int(os.getenv("OPEN_TYPE", "1"))              # 1 isolated, 2 cross
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "1.5"))  # 0 disables the stop loss

OPEN_LONG, CLOSE_SHORT, OPEN_SHORT, CLOSE_LONG = 1, 2, 3, 4
MARKET = 5

log = logging.getLogger("mexc-bot")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = FastAPI(title="mexc-bot")
_lock = threading.Lock()


class Signal(BaseModel):
    secret: str
    action: str
    symbol: str
    price: float


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE_FILE)


def build_order(symbol, side, price):
    order = {"symbol": symbol, "price": price, "vol": ORDER_VOL, "leverage": LEVERAGE,
             "side": side, "type": MARKET, "openType": OPEN_TYPE}
    if STOP_LOSS_PCT > 0 and side in (OPEN_LONG, OPEN_SHORT):
        factor = 1 - STOP_LOSS_PCT / 100 if side == OPEN_LONG else 1 + STOP_LOSS_PCT / 100
        order["stopLossPrice"] = round(price * factor, 8)
    return order


def submit(order):
    if DRY_RUN:
        log.info("DRY_RUN order %s", order)
        return {"dry_run": True}
    body = json.dumps(order, separators=(",", ":"))
    ts = str(int(time.time() * 1000))
    sig = hmac.new(MEXC_API_SECRET.encode(), (MEXC_API_KEY + ts + body).encode(),
                   hashlib.sha256).hexdigest()
    resp = requests.post(f"{MEXC_BASE_URL}/api/v1/private/order/submit", data=body, timeout=10,
                         headers={"ApiKey": MEXC_API_KEY, "Request-Time": ts,
                                  "Signature": sig, "Content-Type": "application/json"})
    data = resp.json()
    if not data.get("success"):
        raise RuntimeError(f"MEXC rejected order {order}: {data}")
    log.info("order placed %s -> %s", order, data)
    return data


@app.get("/")
def health():
    return {"ok": True, "dry_run": DRY_RUN}


@app.post("/webhook")
def webhook(sig: Signal):
    if not WEBHOOK_SECRET or not hmac.compare_digest(sig.secret, WEBHOOK_SECRET):
        raise HTTPException(status_code=401, detail="bad secret")
    action = sig.action.strip().lower()
    if action not in ("buy", "sell", "close"):
        raise HTTPException(status_code=400, detail=f"unknown action {sig.action!r}")
    if not DRY_RUN and not (MEXC_API_KEY and MEXC_API_SECRET):
        raise HTTPException(status_code=500, detail="MEXC_API_KEY / MEXC_API_SECRET not set")

    with _lock:
        state = load_state()
        current = state.get(sig.symbol)  # "long", "short" or None
        target = {"buy": "long", "sell": "short", "close": None}[action]

        sides = []
        if current != target:
            if current == "long":
                sides.append((CLOSE_LONG, None))
            elif current == "short":
                sides.append((CLOSE_SHORT, None))
            if target == "long":
                sides.append((OPEN_LONG, "long"))
            elif target == "short":
                sides.append((OPEN_SHORT, "short"))

        results = []
        for side, new_position in sides:
            order = build_order(sig.symbol, side, sig.price)
            try:
                response = submit(order)
            except Exception as exc:
                log.error("order failed: %s", exc)
                raise HTTPException(status_code=502,
                                    detail={"error": str(exc), "results": results})
            if new_position:
                state[sig.symbol] = new_position
            else:
                state.pop(sig.symbol, None)
            save_state(state)
            results.append({"order": order, "response": response})

    return {"action": action, "symbol": sig.symbol, "position": state.get(sig.symbol),
            "results": results}
