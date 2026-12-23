"""Global multi-market trading system (commercial edition)."""

import os

# CVE-2026-104874 (multidict 6.7.0-6.9.0, C extension): a reference leak in items-view set
# operations.  The locked multidict (6.9.1, pinned by ccxt) is past the advisory; the pure-Python
# implementation is still selected as a precaution (tests/security/test_dependency_mitigation.py).
# Chosen before anything imports multidict.
os.environ.setdefault("MULTIDICT_NO_EXTENSIONS", "1")

__version__ = "0.1.0"
