"""Is the gcloud login usable?

When its refresh token needs reauthentication, every IAP SSH fails non-interactively and the caller only
sees a closed tunnel; gcloud_login() names that instead.
"""
from __future__ import annotations

import shutil
import subprocess
from functools import lru_cache

from . import run as kit_run

GCLOUD_LOGIN = "gcloud auth login"


@lru_cache(maxsize=1)
def gcloud_login() -> tuple[bool | None, str]:
    """(ok, detail): (True, account), (False, why), or (None, "gcloud not installed").

    `gcloud auth print-access-token` refreshes the token the way IAP SSH does, so it fails exactly when
    the tunnels would. The token goes to a pipe and is never printed.
    """
    if not shutil.which("gcloud"):
        return None, "gcloud not installed"
    try:
        token = kit_run.run(
            ["gcloud", "auth", "print-access-token", "--quiet"], capture_output=True, text=True, timeout=30
        )
    except subprocess.TimeoutExpired:
        return False, "gcloud auth print-access-token timed out"
    if token.returncode != 0:
        text = token.stderr or ""
        if "Reauthentication" in text or "reauth" in text.lower():
            return False, "needs a new login"
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return False, (lines[-1] if lines else "no token").removeprefix("ERROR: ")
    account = kit_run.run(
        ["gcloud", "config", "get-value", "account", "--quiet"], capture_output=True, text=True, timeout=15
    )
    return True, account.stdout.strip() or "logged in"
