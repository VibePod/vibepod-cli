"""Start ``vp`` helpers that outlive the command that starts them."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import vibepod
from vibepod.core.config import get_config_root

# The directory vibepod is installed in: site-packages, or ``src`` in a checkout.
_INSTALL_DIR = Path(vibepod.__file__).resolve().parent.parent


def start_vp_helper(*args: str) -> subprocess.Popen[bytes]:
    """Run ``vp <args>`` in a process of its own that keeps running after this one exits.

    It starts in the directory vibepod is installed in. For ``python -m`` the working
    directory comes first on the module search path, and the user's working directory is often
    a workspace an agent can write: a ``vibepod`` package there would run on the host. A
    relative ``VP_CONFIG_DIR`` is passed on resolved, so that the helper uses the same one.
    """
    env = dict(os.environ)
    if env.get("VP_CONFIG_DIR"):
        env["VP_CONFIG_DIR"] = str(get_config_root())
    return subprocess.Popen(
        [sys.executable, "-m", "vibepod.cli", *args],
        cwd=_INSTALL_DIR,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
