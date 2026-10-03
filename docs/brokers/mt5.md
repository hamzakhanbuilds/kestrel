# MetaTrader 5 (FX, any MT5 broker) — via a bridge

MetaTrader 5 has no network API; the official `MetaTrader5` Python package is Windows-only and talks to a local terminal. So:
`tools/mt5_bridge.py` runs next to the terminal (loopback, bearer token, one lock because the package is not thread-safe) and
`bot/brokers/mt5/` (`Mt5HttpBridge` + `Mt5Adapter`) is the client. Docs read **2026-10-02** (mql5.com: order_send, trade actions,
order properties, trade result). The reference bridge is tested only against a fake package, never a real terminal.

Mapping: quantities in units (lots × contract size); `comment` (31 chars) carries our reference and `magic` marks our orders; hedging
accounts are refused (or `netting_confirmed=True` when the mode is unreadable); passive limits → pending orders; **a marketable
limit becomes a market deal whose `deviation` stops at the limit price** (MT5 rejects non-passive limits); stops/stop-limits map to
STOP/STOP_LIMIT pending orders; pending orders accept GTC/DAY only; volume changes are not supported (cancel and re-place);
retcode 10012 → ambiguous, 10031 → not sent, 10024 → rate limit, others → rejected. Prices are rounded to the symbol's digits.

UNVERIFIED (memory): numeric constants, retcodes beyond 10004/10006/10014/10015/10016/10019, symbol `filling_mode` flags, history
order/deal field names, `margin_mode` values, which symbols count as FX (path starting "Forex").
