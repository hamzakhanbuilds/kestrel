"""Deterministic Risk Engine: profiles, signed limits, seller ceilings, breakers, kill switch.

Only :mod:`bot.risk.reporting` may be imported by ``bot.ai`` and ``bot.learning`` (enforced by
``tests/risk/test_isolation.py``); everything else here is for the order path and its operators.
"""
