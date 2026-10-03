"""Compliance hooks and exports (TASK 5 Part A).  Tooling for the customer and the seller: not legal advice.

* ``gate``       the order gate the OMS calls: India Algo-ID and orders-per-second, US intraday-margin equity (and the legacy
                 day-trader rule where a broker still applies it), EU/UK retail-eligibility blocklist, restricted markets
* ``audit``      the audit trail as CSV and JSON (orders, modifications, cancels, risk decisions, AI verdicts, parameter versions)
* ``tax``        tax-lot export with wash-sale tagging for the US
* ``strategy_docs`` white-box documentation of every strategy (logic, parameters, risk controls)
* ``retention``  data-retention checks (India requires five years of audit logs)
* ``exporter``   the single object the dashboard, CLI and Telegram use to export all of the above
"""
