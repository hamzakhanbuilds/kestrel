"""The read-only monitor for beta testers' shared trades (``python -m bot.monitor``).

It stands alone: it imports the wire contract (``bot.sharing.wire``) and the invite format, never the trading bot's runtime, and it
has no way to reach a tester's computer.
"""
