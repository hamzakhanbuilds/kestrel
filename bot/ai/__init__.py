"""The AI layer (SPEC §12): Claude is advisory only and never in the order path.

Import rules (enforced by tests): this package may import ``bot.core`` and the read-only
``bot.risk.reporting`` only.  It never imports brokers, the OMS, the risk signer, the key store or
``keyring``; the customer's API key arrives through an injected callable.
"""
