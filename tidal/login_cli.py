#!/usr/bin/env python3
"""CLI fallback for first-time TIDAL PKCE Hi-Res login over SSH."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from .auth import PkceLoginManager


async def _run(args: argparse.Namespace) -> int:
    mgr = PkceLoginManager(args.python_bin, args.python_tidal_path, args.session)
    res = await mgr.start()
    print("\nOpen this TIDAL login URL in your browser:\n")
    print(f"  {res['auth_url']}\n")
    redirect_url = input("Paste the full redirected URL here: ").strip()
    out = await mgr.complete(redirect_url)
    print(f"\nSaved PKCE session to {out['session_path']} (Hi-Res enabled).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="First-time TIDAL PKCE login for Berryaudio Hi-Res playback"
    )
    parser.add_argument(
        "--python-tidal-path",
        default="/opt/python-tidal",
        help="Path to python-tidal checkout",
    )
    parser.add_argument(
        "--session",
        default="/usr/local/etc/tidal-connect-ng/tidal-session.json",
        help="Output path for tidalapi PKCE session JSON",
    )
    parser.add_argument(
        "--python-bin",
        default="/opt/tidal-venv/bin/python",
        help="Python executable with tidalapi dependencies installed",
    )
    args = parser.parse_args()
    try:
        return asyncio.run(_run(args))
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
