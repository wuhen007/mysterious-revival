"""Read local build metadata shared by validation and simulation commands."""

from __future__ import annotations

import re
from pathlib import Path


def plugin_version(plugin_root: Path) -> str:
    """Return the plugin version declared in metadata.yaml, if present."""
    metadata_path = Path(plugin_root) / "metadata.yaml"
    try:
        metadata_text = metadata_path.read_text(encoding="utf-8")
    except OSError:
        return "unknown"
    match = re.search(r"^version:\s*([^\s#]+)", metadata_text, flags=re.MULTILINE)
    return match.group(1) if match else "unknown"
