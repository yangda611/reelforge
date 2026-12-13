"""Windows extended-length paths for filesystem operations."""

import os
from pathlib import Path


def extended_windows_path(path: Path) -> Path:
    value = str(path)
    if os.name != "nt" or value.startswith("\\\\?\\"):
        return path
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + str(path.absolute()))
