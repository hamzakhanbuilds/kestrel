"""Where the bot keeps its secrets: the OS keychain on a desktop, owner-only files in a container or on a headless server.

``secrets.backends`` in the configuration decides.  With ``keyring`` among the backends (the default) the signing keys, the
authenticator secrets and the broker credentials go to the operating system's keychain.  Without it (the Docker image sets
``["docker"]``) they live in files that only the bot's user can read:

* signing keys and authenticator secrets in ``<data_dir>/keys`` (directory 0700, files 0600; a file others can read is refused);
* broker credentials in the secrets directory (``/run/secrets`` in Docker), one file per credential named ``<broker>.<parameter>``.

Nothing is ever written to ``config.yaml`` or into the image.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from bot.core.config import AppConfig
from bot.core.secrets import KeyringSecrets
from bot.interfaces.auth import FileTotpSecrets, KeyringTotpSecrets, TotpSecrets
from bot.interfaces.files import atomic_write_text
from bot.risk.keys import FileKeyProvider, KeyProvider, KeyringKeyProvider

__all__ = ["SecretStores", "stores_for"]


@dataclass(frozen=True)
class SecretStores:
    limits_keys: KeyProvider
    token_keys: KeyProvider
    totp: TotpSecrets
    write_secret: Callable[[str, str], None]  # broker credentials (name, value)
    kind: str  # "keyring" | "files"


def stores_for(config: AppConfig) -> SecretStores:
    if "keyring" in config.secrets.backends:
        return SecretStores(
            KeyringKeyProvider("trading-bot-risk", "limits-hmac", create_if_missing=True),
            KeyringKeyProvider("trading-bot-risk", "approval-hmac", create_if_missing=True),
            KeyringTotpSecrets(),
            KeyringSecrets(config.secrets.keyring_service).set,
            "keyring",
        )
    keys = Path(config.data_dir) / "keys"
    secrets_dir = config.secrets.docker_secrets_dir

    def write(name: str, value: str) -> None:
        atomic_write_text(Path(secrets_dir) / name.lower(), value, mode=0o600)

    return SecretStores(
        FileKeyProvider(keys / "limits-hmac", create_if_missing=True),
        FileKeyProvider(keys / "approval-hmac", create_if_missing=True),
        FileTotpSecrets(keys),
        write,
        "files",
    )
