# PyInstaller recipe for the desktop app: ``pyinstaller deploy/windows/kestrel.spec`` from the repository root.
# The bot loads brokers, key stores and database migrations by name at run time, so they are collected whole.
from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

datas, binaries, hidden = [], [], []
for package in (
    "bot", "alembic", "exchange_calendars", "tzdata", "keyring", "uvicorn",
    "anthropic", "ccxt", "ib_async", "reportlab", "segno",
):  # fmt: skip
    found = collect_all(package)
    datas += found[0]
    binaries += found[1]
    hidden += found[2]
hidden += collect_submodules("bot")
datas += collect_all("bot", include_py_files=True)[0]  # migrations are read from their files
for distribution in ("trading-bot", "keyring"):
    datas += copy_metadata(distribution)

a = Analysis(["entry.py"], pathex=["../.."], datas=datas, binaries=binaries, hiddenimports=hidden,
             excludes=["pytest", "hypothesis", "mypy", "tkinter"])  # fmt: skip
# UTF-8 mode: files and the console are read and written as on the Mac and Linux, not in the PC's code page.
exe = EXE(PYZ(a.pure), a.scripts, [("X utf8", None, "OPTION")], exclude_binaries=True, name="kestrel",
          console=True, upx=False)  # fmt: skip
COLLECT(exe, a.binaries, a.datas, name="kestrel", upx=False)
