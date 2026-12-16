"""Unraid SSH transport shared by the incremental runner and publisher."""

import os
from pathlib import Path, PurePosixPath, PureWindowsPath


SSH = [
    "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
    "-o", "UpdateHostKeys=no", "-o", "ConnectTimeout=15",
]


def unraid_source(configured: str) -> tuple[str, PurePosixPath]:
    path = PureWindowsPath(configured)
    if not path.drive.startswith("\\\\") and os.name == "nt":
        path = PureWindowsPath(Path(configured).resolve(strict=True))
    if not path.drive.startswith("\\\\") or ".." in path.parts:
        raise ValueError(f"Expected an Unraid share path, got {configured}")
    host, share = path.drive[2:].split("\\")
    return host, PurePosixPath("/mnt/user", share, *path.parts[1:])


def unraid_ssh(host: str, command: str) -> list[str]:
    prefix = ["wsl.exe", "--exec"] if os.name == "nt" else []
    return [*prefix, *SSH, "-T", "-o", "ServerAliveInterval=15", "--", f"root@{host}", command]
