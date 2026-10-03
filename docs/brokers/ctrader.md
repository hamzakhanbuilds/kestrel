# cTrader Open API (FX; demo and live)

Adapter: `bot/brokers/ctrader/` (`adapter.py` on `restbase.py`, `connection.py` = JSON-over-WebSocket transport). Docs read
**2026-10-02** (help.ctrader.com/open-api: overview, messages, model messages). Tested against a scripted fake connection plus a
loopback WebSocket test of the real transport; never against a live server.

Documented: protobuf/JSON over TCP/WebSocket; app auth then account auth; `ProtoOANewOrderReq` fields (`volume` in 0.01 units,
`clientOrderId` ≤ 50 chars); execution/error events; reconcile; deal list; symbols; spot events (prices ×1e5); trendbars;
limits 50 req/s (5/s historical). **UNVERIFIED (from memory):** all numeric enum values, payload numbers other than those the
docs list, the JSON framing (`clientMsgId`/`payloadType`/`payload`, port 5036, heartbeat 51), `ProtoOAOrderListReq` (2175),
`executedVolume`/`accountType` fields, margin figures (not available: `margin_used` is reported as 0).

Safety: hedging accounts open opposite positions instead of closing, so the adapter refuses to connect unless the account is
NETTED (`accountType`, or `netting_confirmed=True`). Quantities are base-currency units (volume = units × 100). FX symbols only
(6 uppercase letters); symbols can be restricted with `symbols=[...]`. Quotes stream from spot events; history via trendbars.
