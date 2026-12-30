"""Filesystem locations: the base dir every command writes its files under, and the cache dir.

The daemon's state dir is cli-watch-kit's (`<XDG_RUNTIME_DIR>/glab-cli-extras`, `GLAB_CLI_EXTRAS_STATE_DIR`).

Each location can be overridden by an environment variable, which the tests use to stay inside tmp dirs.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from cli_watch_kit.paths import AppPaths

if TYPE_CHECKING:
    from cc_blackbox import ActiveSession


APP = "glab-cli-extras"
ENV_PREFIX = "GLAB_CLI_EXTRAS_"
CACHE_DIR_ENV = f"{ENV_PREFIX}CACHE_DIR"
PATHS = AppPaths(APP, ENV_PREFIX, APP)
"""The paths of the watch app, `watch.app.APP.paths`, without importing the watch code into the one-shot commands."""
BASE_DIR_ENV = PATHS.base_dir_env


def sanitize_part(value: str) -> str:
    """Make one path component safe: no separators, no traversal, no characters Windows rejects."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "-", value).strip(".")
    cleaned = cleaned.replace("..", "-")
    return cleaned or "unknown"


def project_dir(root: Path, host: str, project: str) -> Path:
    """`<root>/<host>/<group>/<sub>/<project>`, each component sanitized."""
    path = root / sanitize_part(host)
    for part in project.split("/"):
        path = path / sanitize_part(part)
    return path


def find_session() -> ActiveSession | None:
    """The Claude Code session this process runs under, or None."""
    from cli_watch_kit.claude import find_session as kit_find_session

    return kit_find_session()


def base_dir(override: Path | None = None) -> Path:
    """The dir every command writes its resource dirs under; glab-watch gets the same one from cli-watch-kit.

    `override` wins, then `GLAB_CLI_EXTRAS_BASE_DIR`. Under a Claude Code session it is `<scratchpad>/glab-cli-extras`
    in the scratchpad the session uses, which Claude Code removes after a few months, or
    `<temp dir>/glab-cli-extras-<uid>/<session id>` when the session has none. Without a session it is
    `<temp dir>/glab-cli-extras-<uid>`. The temp dir is private to the user and the OS cleans it, so nothing is kept
    forever. Create dirs below it with cli-watch-kit's `make_dirs`, which never creates a scratchpad.
    """
    fixed = override is not None or os.environ.get(BASE_DIR_ENV)
    return PATHS.session_base_dir(None if fixed else find_session(), override)


def cache_dir() -> Path:
    """The per-user dir of what the commands remember about each GitLab host between runs.

    `GLAB_CLI_EXTRAS_CACHE_DIR` wins. Else `$XDG_CACHE_HOME/glab-cli-extras` (default `~/.cache`, macOS included, as
    for the config file), on Windows `%LOCALAPPDATA%\\glab-cli-extras\\cache`.
    """
    override = os.environ.get(CACHE_DIR_ENV)
    if override:
        return Path(override)
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / APP / "cache"
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    # The XDG spec says to ignore a relative path.
    return (Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".cache") / APP
