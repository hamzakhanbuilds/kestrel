"""Global multi-market trading system (commercial edition)."""

import os

# CVE-2026-104874 (multidict 6.7.0-6.9.0, C extension): a reference leak in items-view set
# operations.  ccxt 4.5.85 pins multidict 6.7.1 and no newer ccxt exists, so the library cannot
# be upgraded; the pure-Python implementation does not leak (held by
# tests/security/test_dependency_mitigation.py).  Chosen before anything imports multidict.
os.environ.setdefault("MULTIDICT_NO_EXTENSIONS", "1")

__version__ = "0.1.0"
