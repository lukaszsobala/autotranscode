"""The one Python package autotranscode needs beyond the standard library: numpy,
for lag-1 grain texture (texture.py).

`autotranscode update` moves the checkout and rebuilds tools; before 0.4.3 it never
ran pip, so a machine updated from 0.4.2 has the new code without numpy. Only the
grain code imports it, so every command starts regardless. A run that draws lag-1
grain installs numpy into its own virtual environment first; when it cannot, it
draws grain with the estimate's texture, as before 0.4.3, and says how to install it.
"""

from __future__ import annotations

import importlib
import importlib.util
import shlex
import subprocess
import sys
from collections.abc import Callable

from .config import Config
from .util import log

NUMPY = "numpy>=1.24"  # as in pyproject.toml's dependencies


def have_numpy() -> bool:
    return importlib.util.find_spec("numpy") is not None


def in_venv() -> bool:
    return sys.prefix != sys.base_prefix


def install_command() -> list[str]:
    return [sys.executable, "-m", "pip", "install", NUMPY]


def advice() -> str:
    """How to install numpy for this Python."""
    pip = shlex.join(install_command())
    return pip if in_venv() else f"sudo apt install python3-numpy (or {pip})"


def needs_numpy(cfg: Config) -> bool:
    return (cfg.grain.mode != "never" and cfg.grain.estimator == "svtfg"
            and cfg.grain.texture == "lag1")


def ensure_texture(cfg: Config,
                   run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
                   ) -> None:
    """Before a run that draws grain: numpy for lag-1 texture, installed with pip
    in a virtual environment, or else cfg.grain.texture set to "estimate"."""
    if not needs_numpy(cfg) or have_numpy():
        return
    why = "this Python is not a virtual environment, so autotranscode leaves it alone"
    if in_venv():
        command = [*install_command(), "--quiet", "--disable-pip-version-check"]
        log.info("grain: installing numpy, which lag-1 grain texture needs: %s",
                 shlex.join(command))
        try:
            done = run(command, check=False, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL)
        except OSError as exc:
            why = str(exc)
        else:
            importlib.invalidate_caches()
            if done.returncode == 0 and have_numpy():
                log.info("grain: numpy installed")
                return
            lines = (done.stderr or done.stdout or "").strip().splitlines()
            why = lines[-1] if lines else f"pip exited with {done.returncode}"
    log.warning("grain: numpy is not installed (%s); this run draws grain with the "
                "estimate's texture (grain.texture = \"estimate\"). To install it: %s",
                why, advice())
    cfg.grain.texture = "estimate"
