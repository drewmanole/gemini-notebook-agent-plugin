"""Read local settings for the Codex plugin."""

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .config import get_storage_dir

UrlRpcVersion = Literal["v1", "v2"]


@dataclass(frozen=True)
class PluginSettings:
    url_rpc_version: UrlRpcVersion
    allowed_file_roots: tuple[Path, ...]


def get_plugin_settings() -> PluginSettings:
    """Read the URL method and file directories from plugin.toml."""
    path = get_storage_dir() / "plugin.toml"
    try:
        with path.open("rb") as config:
            data = tomllib.load(config)
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        raise ValueError("Cannot read plugin.toml. Check the file and permissions.") from None

    sources = data.get("sources", {})
    if not isinstance(sources, dict):
        raise ValueError("Use a sources table in plugin.toml.")
    url_rpc_version = sources.get("url_rpc", "v1")
    if url_rpc_version not in ("v1", "v2"):
        raise ValueError("Set sources.url_rpc to v1 or v2 in plugin.toml.")
    directories = sources.get("allowed_file_dirs", [])
    if not isinstance(directories, list):
        raise ValueError("Use a list of directories for sources.allowed_file_dirs.")

    roots = [Path.home() / "Documents" / "NotebookLM-Uploads"]
    for directory in directories:
        if not isinstance(directory, str) or not directory.strip() or not directory.isprintable():
            raise ValueError("Enter absolute paths in sources.allowed_file_dirs.")
        try:
            root = Path(directory).expanduser()
        except RuntimeError:
            raise ValueError("Enter absolute paths in sources.allowed_file_dirs.") from None
        if not root.is_absolute() or root == root.parent:
            raise ValueError("Enter absolute directory paths in sources.allowed_file_dirs.")
        roots.append(root)

    return PluginSettings(url_rpc_version, tuple(dict.fromkeys(roots)))


def validate_plugin_settings() -> None:
    """Check the local settings before starting the plugin."""
    get_plugin_settings()
