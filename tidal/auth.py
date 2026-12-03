"""Credential validation and PKCE Hi-Res onboarding helpers for TIDAL Connect."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

_CERT_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----[\s\S]+?-----END CERTIFICATE-----"
)
_KEY_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]+?-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
)

_PKCE_WORKER_CODE = r"""
import json, sys
from pathlib import Path
import tidalapi

session = tidalapi.Session()
url = session.pkce_login_url()
sys.stdout.write(json.dumps({"ok": True, "auth_url": url}) + "\n")
sys.stdout.flush()

redirect_url = sys.stdin.readline().strip()
if not redirect_url:
    sys.stdout.write(json.dumps({"ok": False, "error": "Empty redirect URL"}) + "\n")
    sys.exit(1)

auth_json = session.pkce_get_auth_token(redirect_url)
session.process_auth_token(auth_json)
out_path = Path(sys.argv[1])
out_path.parent.mkdir(parents=True, exist_ok=True)
session.save_session_to_file(out_path)
sys.stdout.write(json.dumps({"ok": True, "session_path": str(out_path)}) + "\n")
sys.stdout.flush()
"""


def validate_certificate_pem(pem_text: str) -> tuple[bool, str]:
    """Validate that a PEM bundle contains a certificate, private key, and matching pubkey."""
    if not pem_text or not _CERT_RE.search(pem_text) or not _KEY_RE.search(pem_text):
        return False, "PEM must contain both a CERTIFICATE and a PRIVATE KEY block."

    try:
        cert_proc = subprocess.run(
            ["openssl", "x509", "-noout", "-pubkey"],
            input=pem_text,
            capture_output=True,
            text=True,
            timeout=5,
        )
        key_proc = subprocess.run(
            ["openssl", "pkey", "-pubout"],
            input=pem_text,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except FileNotFoundError:
        return True, ""
    except subprocess.SubprocessError as exc:
        return False, f"OpenSSL validation failed: {exc}"

    if cert_proc.returncode != 0 or key_proc.returncode != 0:
        return False, "Invalid X.509 certificate or private key in PEM."
    if cert_proc.stdout.strip() != key_proc.stdout.strip():
        return False, "Certificate public key does not match private key."
    return True, ""


def write_secret_file(path: str | Path, content: str) -> Path:
    """Write sensitive file content with 0o600 permissions."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except Exception:
        raise
    os.chmod(target, 0o600)
    return target


def resolve_python_executable(configured: str = "") -> str:
    """Return the Python interpreter path for python-tidal subprocesses."""
    if configured and os.path.isfile(configured) and os.access(configured, os.X_OK):
        return configured
    return sys.executable


class PkceLoginManager:
    """Manages an in-flight two-step OAuth PKCE login via python-tidal."""

    def __init__(self, python_bin: str, python_tidal_path: str, session_path: str):
        self._python_bin = python_bin
        self._python_tidal_path = python_tidal_path
        self._session_path = session_path
        self._proc: asyncio.subprocess.Process | None = None

    async def cancel(self) -> None:
        if self._proc and self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                self._proc.kill()
        self._proc = None

    async def start(self) -> dict[str, Any]:
        """Start PKCE login and return {'auth_url': ...}."""
        await self.cancel()
        if not self._python_tidal_path or not os.path.isdir(self._python_tidal_path):
            raise ValueError(
                f"python-tidal checkout not found at '{self._python_tidal_path}'"
            )

        py = resolve_python_executable(self._python_bin)
        env = os.environ.copy()
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{self._python_tidal_path}{os.pathsep}{existing}"
            if existing
            else self._python_tidal_path
        )
        env["PYTHONIOENCODING"] = "utf-8"

        self._proc = await asyncio.create_subprocess_exec(
            py,
            "-c",
            _PKCE_WORKER_CODE,
            self._session_path,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )

        assert self._proc.stdout is not None
        raw = await asyncio.wait_for(self._proc.stdout.readline(), timeout=15.0)
        if not raw:
            err = ""
            if self._proc.stderr is not None:
                err = (await self._proc.stderr.read()).decode("utf-8", errors="replace")
            await self.cancel()
            raise RuntimeError(f"Failed to start PKCE login: {err.strip() or 'no output'}")

        data = json.loads(raw.decode("utf-8"))
        if not data.get("ok"):
            await self.cancel()
            raise RuntimeError(data.get("error", "PKCE login initialization failed"))
        return {"auth_url": data["auth_url"]}

    async def complete(self, redirect_url: str) -> dict[str, Any]:
        """Finish an active PKCE login using the browser redirect URL."""
        if not self._proc or self._proc.returncode is not None:
            raise RuntimeError("No active PKCE login session. Start login first.")
        cleaned = (redirect_url or "").strip()
        if not cleaned:
            raise ValueError("Redirect URL must not be empty.")

        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write((cleaned + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

        raw = await asyncio.wait_for(self._proc.stdout.readline(), timeout=20.0)
        await self._proc.wait()
        if not raw:
            err = ""
            if self._proc.stderr is not None:
                err = (await self._proc.stderr.read()).decode("utf-8", errors="replace")
            self._proc = None
            raise RuntimeError(f"PKCE token exchange failed: {err.strip() or 'no output'}")

        data = json.loads(raw.decode("utf-8"))
        self._proc = None
        if not data.get("ok"):
            raise RuntimeError(data.get("error", "PKCE token exchange failed"))
        os.chmod(self._session_path, 0o600)
        return {"session_path": data["session_path"]}
