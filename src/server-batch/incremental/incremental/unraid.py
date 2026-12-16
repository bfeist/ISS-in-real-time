"""Stage working-tree scripts once per update and execute them on Unraid."""

import asyncio
import json
import os
import shlex
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from uuid import uuid4

from .config import PathsConfig
from .script_runner import OutputCallback, ScriptResult, ScriptRunner
from .unraid_ssh import unraid_source, unraid_ssh


class UnraidSession:
    def __init__(self, paths: PathsConfig, scripts: set[str], runner: ScriptRunner):
        self.paths = paths
        self.scripts = scripts
        self.runner = runner
        self.user = os.environ.get("ISSIRT_UNRAID_USER", "nobody")
        self.directory = f"/tmp/issirt-update-{uuid4().hex}"
        self.host: str | None = None
        self.ready = False

    def _ssh(self, host: str, command: str) -> list[str]:
        # Use the share's users group for new assets, including future SMB writes.
        return unraid_ssh(host, shlex.join([
            "setpriv", f"--reuid={self.user}", "--regid=users", "--clear-groups",
            "sh", "-c", "umask 002; " + command,
        ]))

    async def _stage_scripts(
        self, host: str, raw: PurePosixPath, web: PurePosixPath, on_output: OutputCallback | None,
    ) -> None:
        if on_output:
            on_output("stdout", f"Copying {len(self.scripts)} stage scripts to Unraid ({host})")
        with tempfile.TemporaryFile() as bundle:
            with tarfile.open(fileobj=bundle, mode="w:gz", dereference=True) as archive:
                base = self.paths.server_batch_dir.resolve()
                for name in sorted(self.scripts | {"batch_progress.py"}):
                    source = (base / name).resolve(strict=True)
                    archive.add(source, arcname=source.relative_to(base).as_posix(), recursive=False)
                archive.add(Path(__file__).with_name("unraid_supervisor.py"), arcname="supervisor.py")
                archive.add(Path(__file__).with_name("unraid-requirements.txt"), arcname="requirements.txt")
            bundle.seek(0)
            self.host = host
            setup = (
                f"test -d {shlex.quote(str(raw))} && test -d {shlex.quote(str(web))} && "
                f"mkdir -m 700 {self.directory} && tar --touch -xzf - -C {self.directory}"
            )
            result = await self.runner.run_command(
                self._ssh(host, setup), stdin=bundle, timeout_minutes=2, on_output=on_output,
            )
            if not result.success:
                await self.close()
                raise RuntimeError(f"Could not stage scripts on Unraid: {result.error_message}")
        self.ready = True

    async def run(
        self, script: str, args: list[str], timeout_minutes: float,
        on_output: OutputCallback | None,
    ) -> ScriptResult:
        host, web = unraid_source(str(self.paths.web_data_root))
        raw_host, raw = unraid_source(str(self.paths.raw_folder))
        if raw_host.casefold() != host.casefold():
            raise ValueError("RAW_FOLDER and WEB_ASSETS_FOLDER must be on the same Unraid host")

        if not self.ready:
            await self._stage_scripts(host, raw, web, on_output)

        if on_output:
            on_output("stdout", f"Running {script} on Unraid ({host})")
        if script == "4_photos/9i_web_flickr_flight_photos.py":
            # The last album for a date owns that manifest. SMB and shfs return
            # different directory orders. List names after classification completes.
            albums = self.paths.raw_folder / "photos_flickr" / "albums_categorized_photos"
            names = [path.name for path in albums.glob("*_flight.json")]
            with tempfile.TemporaryFile() as order:
                order.write(json.dumps(names).encode("utf-8"))
                order.seek(0)
                transfer = await self.runner.run_command(
                    self._ssh(host, f"cd {self.directory} && cat > album-order.json"),
                    stdin=order, timeout_minutes=1, on_output=on_output,
                )
            if not transfer.success:
                return transfer
            args = [*args, "--album-order", "album-order.json"]

        command = shlex.join([
            "env", f"RAW_FOLDER={raw}/", f"WEB_ASSETS_FOLDER={web}/", f"WEB_DATA_ROOT={web}/",
            "PYTHONIOENCODING=utf-8", "PYTHONUNBUFFERED=1", "PYTHONFAULTHANDLER=1",
            "ISSIRT_LINE_PROGRESS=1", "UV_CACHE_DIR=/mnt/user/appdata/issirt-incremental/uv-cache",
            "python3", "supervisor.py", "uv", "run", "--no-project", "--python", "/usr/bin/python3",
            "--with-requirements", "requirements.txt",
            "python", "-u", script, *args,
        ])
        return await self.runner.run_command(
            self._ssh(host, f"cd {self.directory} && exec {command}"),
            stdin=asyncio.subprocess.PIPE, timeout_minutes=timeout_minutes, on_output=on_output,
        )

    async def close(self) -> None:
        if self.host is not None:
            result = await self.runner.run_command(
                self._ssh(self.host, f"rm -rf -- {self.directory}"), timeout_minutes=1,
            )
            if not result.success:
                raise RuntimeError(f"Could not remove {self.directory} on Unraid: {result.error_message}")
            self.host = None
            self.ready = False
