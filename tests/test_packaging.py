"""The shipped packaging rules: a hardened container, no secrets in images, an installer that parses, a working entry point."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"


@pytest.fixture(scope="module")
def service() -> dict[str, object]:
    compose = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text())
    return compose["services"]["bot"]  # type: ignore[no-any-return]


def test_the_container_is_locked_down(service: dict[str, object]) -> None:
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in service["security_opt"]  # type: ignore[operator]
    assert service["init"] is True
    assert "privileged" not in service
    assert service.get("network_mode") != "host"
    assert "cap_add" not in service


def test_the_dashboard_is_published_on_loopback_only(service: dict[str, object]) -> None:
    ports = service["ports"]
    assert ports and all(str(p).startswith("127.0.0.1:") for p in ports)  # type: ignore[attr-defined]


def test_secrets_are_mounted_read_only_and_never_in_the_environment(
    service: dict[str, object],
) -> None:
    volumes = [str(v) for v in service["volumes"]]  # type: ignore[attr-defined]
    assert any(v.endswith(":/run/secrets:ro") for v in volumes)
    assert any(v.endswith("/app/config.yaml:ro") for v in volumes)
    env = service["environment"]
    assert isinstance(env, dict)
    for name in (
        n for n in env if not n.startswith("BOT__SECRETS__")
    ):  # these name where secrets live
        assert not any(w in name.upper() for w in ("KEY", "SECRET", "TOKEN", "PASSWORD")), name
    assert env["BOT__SECRETS__BACKENDS"] == '["docker"]'


def test_the_container_does_not_run_as_root(service: dict[str, object]) -> None:
    user = str(service["user"])
    assert not user.startswith("0")
    dockerfile = (DEPLOY / "Dockerfile").read_text()
    assert "USER 10001:10001" in dockerfile


def test_the_image_is_reproducible_and_carries_no_secrets() -> None:
    dockerfile = (DEPLOY / "Dockerfile").read_text()
    assert "--frozen" in dockerfile  # the lock file is authoritative
    assert "--no-dev" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    for forbidden in (
        "ENV BOT_LICENSE",
        "API_KEY",
        "SECRET=",
        "COPY secrets",
        "COPY .env",
        "COPY config.yaml",
    ):
        assert forbidden not in dockerfile, forbidden
    ignore = (ROOT / ".dockerignore").read_text() if (ROOT / ".dockerignore").exists() else ""
    for needed in ("secrets", ".env", "data", "*.pem"):
        assert needed in ignore, f".dockerignore must exclude {needed}"


def test_the_docker_config_starts_live_and_holds_no_secret() -> None:
    config = yaml.safe_load((DEPLOY / "config.docker.yaml").read_text())
    assert (
        config["mode"] == "live"
    )  # LIVE is the default everywhere; PAPER is a deliberate choice in setup
    text = (DEPLOY / "config.docker.yaml").read_text().lower()
    assert "password" not in text.replace("secrets never go", "")
    assert "api_key" not in text


@pytest.mark.skipif(sys.platform == "win32", reason="bash installer")
def test_the_installer_is_valid_shell_and_executable() -> None:
    script = DEPLOY / "install.sh"
    assert script.stat().st_mode & 0o111, "install.sh must be executable"
    subprocess.run(["bash", "-n", str(script)], check=True)
    text = script.read_text()
    assert "set -euo pipefail" in text
    assert "umask 077" in text
    assert "sudo" not in text  # never asks for or uses root
    assert "chmod 600" in text


def test_the_windows_installer_exists_and_does_not_disable_safety() -> None:
    text = (DEPLOY / "install.ps1").read_text()
    assert "$ErrorActionPreference" in text
    assert "Set-ExecutionPolicy" not in text  # it must not change the machine's policy


def test_python_dash_m_bot_runs_the_same_cli() -> None:
    out = subprocess.run(
        [sys.executable, "-m", "bot", "version"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip()


def test_the_bot_script_is_declared() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert 'bot = "bot.interfaces.cli:main"' in pyproject


def test_the_host_identity_reaches_the_container_through_the_installer_not_a_file_mount(
    service: dict[str, object],
) -> None:
    """BUG-028: bind-mounting the host's /etc/machine-id fails on Docker Desktop (macOS, Windows): the installer passes the id in."""
    volumes = " ".join(str(v) for v in service["volumes"])  # type: ignore[attr-defined]
    assert "machine-id" not in volumes
    env = service["environment"]
    assert isinstance(env, dict) and "BOT_MACHINE_ID" in env
    assert "BOT_MACHINE_ID" in (DEPLOY / "install.sh").read_text()
    assert (
        "MachineGuid" in (DEPLOY / "install.ps1").read_text()
        and "BOT_MACHINE_ID" in (DEPLOY / "install.ps1").read_text()
    )
    assert "BOT_MACHINE_ID" in (DEPLOY / ".env.example").read_text()


def test_every_github_workflow_is_valid_yaml() -> None:
    """BUG-053: ci.yml had an unquoted colon in a step name, so GitHub refused to run it (found on the first push)."""
    import yaml  # noqa: PLC0415

    workflows = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
    assert workflows
    for path in workflows:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(document, dict) and "jobs" in document, path.name
        for name, job in document["jobs"].items():
            assert job.get("steps"), f"{path.name}: job {name} has no steps"
