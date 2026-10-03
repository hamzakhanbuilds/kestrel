"""Reference MetaTrader 5 bridge: runs on the Windows machine next to the terminal.

Usage (on that machine, with the terminal installed and logged in)::

    pip install MetaTrader5
    set MT5_BRIDGE_TOKEN=<long random secret>
    python tools/mt5_bridge.py --host 127.0.0.1 --port 8765

It exposes the whitelisted functions of the official ``MetaTrader5`` package over HTTP
(see ``bot/brokers/mt5/bridge.py`` for the protocol).  The package is **not thread-safe**,
so every call runs under one lock.  Listen on loopback and reach it through a private
tunnel; the protocol has no encryption.  ``dispatch`` and ``authorized`` are pure
functions so they can be tested without a terminal.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from bot.brokers.mt5.bridge import METHODS

NUMERIC_REQUEST_KEYS = ("volume", "price", "stoplimit", "sl", "tp")
_RES_OK = 1  # mt5.last_error() code when there was no error
_LOCK = threading.Lock()


def _plain(value: Any) -> Any:
    """Named tuples -> dicts, numpy rows -> dicts, tuples/arrays -> lists."""
    if hasattr(value, "_asdict"):
        return {k: _plain(v) for k, v in value._asdict().items() if k != "request"}
    if hasattr(value, "dtype") and getattr(value.dtype, "names", None):
        return {n: _plain(value[n]) for n in value.dtype.names}
    if hasattr(value, "item") and not isinstance(value, (list, tuple, dict)):
        return value.item()
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _dt(seconds: Any) -> datetime:
    return datetime.fromtimestamp(int(seconds), UTC)


def dispatch(mt5: Any, method: str, args: dict[str, Any]) -> dict[str, Any]:
    """Run one whitelisted call; always returns an ``{"ok": ...}`` object."""
    if method not in METHODS:
        return {"ok": False, "error": f"{method} is not a bridge method"}
    try:
        if method == "order_send":
            request = dict(args["request"])
            for key in NUMERIC_REQUEST_KEYS:
                if key in request:
                    request[key] = float(request[key])
            result = mt5.order_send(request)
        elif method in ("history_orders_get", "history_deals_get"):
            result = getattr(mt5, method)(_dt(args["date_from"]), _dt(args["date_to"]))
        elif method == "copy_rates_range":
            result = mt5.copy_rates_range(
                args["symbol"], int(args["timeframe"]), _dt(args["date_from"]), _dt(args["date_to"])
            )
        else:
            result = getattr(mt5, method)(**args)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if result is None:
        code, text = mt5.last_error()
        if code == _RES_OK:
            return {"ok": True, "result": [] if method.endswith("_get") else None}
        kind = (
            "not_connected" if code in (-10001, -10003, -10004, -10005) else "error"
        )  # IPC / auth / no-history style errors
        return {"ok": False, "error": f"MetaTrader5 error {code}: {text}", "kind": kind}
    return {"ok": True, "result": _plain(result)}


def authorized(header: str | None, token: str) -> bool:
    return bool(token) and header is not None and hmac.compare_digest(header, f"Bearer {token}")


def make_handler(mt5: Any, token: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:  # keep order data out of the console
            return

        def _reply(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            if self.path != "/call":
                self._reply(404, {"ok": False, "error": "not found"})
            elif not authorized(self.headers.get("Authorization"), token):
                self._reply(401, {"ok": False, "error": "unauthorized"})
            else:
                try:
                    msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                    method, args = str(msg["method"]), dict(msg.get("args") or {})
                except (ValueError, KeyError, TypeError):
                    self._reply(400, {"ok": False, "error": "bad request"})
                    return
                with _LOCK:
                    self._reply(200, dispatch(mt5, method, args))

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--login", type=int)
    parser.add_argument("--server")
    ns = parser.parse_args()
    token = os.environ.get("MT5_BRIDGE_TOKEN", "")
    if len(token) < 24:
        raise SystemExit("set MT5_BRIDGE_TOKEN to a random secret of at least 24 characters")
    import MetaTrader5 as mt5  # noqa: PLC0415 - only exists on the Windows machine

    ok = mt5.initialize(login=ns.login, server=ns.server) if ns.login else mt5.initialize()
    if not ok:
        raise SystemExit(f"MetaTrader5 initialize failed: {mt5.last_error()}")
    print(f"MT5 bridge listening on {ns.host}:{ns.port}")
    ThreadingHTTPServer((ns.host, ns.port), make_handler(mt5, token)).serve_forever()


if __name__ == "__main__":
    main()
