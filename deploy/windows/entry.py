"""What ``kestrel.exe`` runs."""

import multiprocessing
import sys

from bot.desktop import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
