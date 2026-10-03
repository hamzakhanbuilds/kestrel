"""The risk disclosure shown by the first-run wizard (a summary of ``DISCLAIMER.md``; template for a lawyer to review).

The customer must type :data:`ACKNOWLEDGEMENT_PHRASE` exactly.  The wizard stores the text's SHA-256, the timestamp, the
license ID and the user, so a later change to this wording is visible in the audit trail.
"""

from __future__ import annotations

import hashlib

__all__ = ["ACKNOWLEDGEMENT_PHRASE", "RISK_DISCLOSURE", "disclosure_hash"]

ACKNOWLEDGEMENT_PHRASE = "I UNDERSTAND AND ACCEPT THE RISKS"

RISK_DISCLOSURE = f"""\
RISK DISCLOSURE - please read before trading with real money

1. This software is not investment advice. It executes rules that you choose and configure.
2. Trading can lose money, including all of your capital. Gaps can skip stop prices, orders can be delayed, rejected or
   partly filled, and brokers, data feeds and networks fail. Leveraged products can lose more than you deposited.
3. Nothing is guaranteed: not a return, a profit, a win rate or a drawdown limit. Backtests and paper results are simulations
   and past performance does not predict future results.
4. The Risk Engine, stops and kill switch are software safeguards. They reduce some risks; they do not remove risk, and they
   can fail or be bypassed by events outside the software's control.
5. You are responsible for every order the software sends from your account, for your settings, for monitoring the
   software, and for the laws, exchange rules, broker terms and taxes that apply to you.
6. AI features are advisory and can be wrong. They cannot change risk limits and cannot place orders by themselves.
7. Start small: use paper mode first, then the smallest live size. The first live trading days run at half the normal risk.

Type the following phrase exactly to confirm that you have read and understood this disclosure:
    {ACKNOWLEDGEMENT_PHRASE}
"""


def disclosure_hash(text: str = RISK_DISCLOSURE) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
