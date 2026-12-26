"""Start ``vp`` helpers that outlive the command that starts them."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import vibepod

# The directory vibepod is installed in: site-packages, or ``src`` in a checkout.
_INSTALL_DIR = Path(vibepod.__file__).resolve().parent.parent


def start_vp_helper(*args: str) -> subprocess.Popen[bytes]:
    """Run ``vp <args>`` in a process of its own that keeps running after this one exits.

    It starts in the directory vibepod is installed in. For ``python -m`` the working
    directory comes first on the module search path, and the user's working directory is often
    a workspace an agent can write: a ``vibepod`` package there would run on the host.
    """
    return subprocess.Popen(
        [sys.executable, "-m", "vibepod.cli", *args],
        cwd=_INSTALL_DIR,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
