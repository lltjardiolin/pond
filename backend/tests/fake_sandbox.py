"""The fake pond-sandbox helper for tests (Release 3.9 Task 4).

The real helper (`pond_sandbox/helper.py`) runs as root behind a Unix socket and is the only thing that talks to
Docker. Here the same `helper.handle` runs in-process behind an asyncio Unix server, with plain folders instead of
loop-mounted images (`mount=False`), Docker replaced by `FakeDocker` and mkfs/mount/umount by `FakeSystem`. No test
reaches Docker or needs root.
"""
import asyncio
import json
import os
import shutil
import socket
import tempfile
from pathlib import Path

import pytest

from pond_sandbox import helper
from uacc import sandbox as uacc_sandbox


class FakeDocker:
    """Stands in for the docker CLI. Records every argv. A `docker run` answers `script[command]`, else
    `(0, b"ok\\n", False)` (exit code, merged output, timed out); a run that timed out leaves its container
    running (in `containers`) until `docker rm -f`. `ps`, `rm -f` and `inspect` answer from `containers`.
    `hook(argv)` may answer any call first (return None to fall through)."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.timeouts: list[float] = []
        self.script: dict[str, tuple[int, bytes, bool]] = {}
        self.containers: set[str] = set()
        self.hook = None

    @property
    def runs(self) -> list[list[str]]:
        return [c for c in self.calls if c[:2] == ["docker", "run"]]

    def __call__(self, argv: list[str], timeout: float) -> tuple[int, bytes, bool]:
        self.calls.append(list(argv))
        self.timeouts.append(timeout)
        if self.hook and (answer := self.hook(argv)) is not None:
            return answer
        verb = argv[1]
        if verb == "run":
            result = self.script.get(argv[-1], (0, b"ok\n", False))
            if result[2]:
                self.containers.add(argv[argv.index("--name") + 1])
            return result
        if verb == "ps":
            return 0, "".join(f"{n}\n" for n in sorted(self.containers)).encode(), False
        name = argv[-1]
        if verb in ("rm", "kill"):
            if name in self.containers:
                self.containers.discard(name)
                return 0, f"{name}\n".encode(), False
            return 1, f"Error response from daemon: No such container: {name}\n".encode(), False
        if verb == "inspect":
            if name in self.containers:
                return 0, b"0123abcd\n", False
            return 1, f"Error: No such container: {name}\n".encode(), False
        return 0, b"", False


class FakeSystem:
    """Stands in for mkfs/mount/umount: records each argv and which folders are mounted."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.mounted: set[str] = set()

    def __call__(self, argv: list[str]) -> None:
        self.calls.append(list(argv))
        if argv[0] == "mount":
            self.mounted.add(argv[-1])
        elif argv[0] == "umount":
            self.mounted.discard(argv[-1])


STUDIO_IMAGE = "sha256:" + "5" * 64  # Release 3.10 Task 6: the Studio image's id in a studio-enabled helper


def make_env(root: Path, docker: FakeDocker, *, mount: bool = False, studio_image: str | None = None) -> helper.Env:
    """A helper `Env` over real folders under `root`, with plenty of free disk (tests set `env.free_bytes`).
    `studio_image` set: the Studio is set up (Release 3.10 Task 6)."""
    for sub in ("work", "images", "skills", "locks"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return helper.Env(root=root, image="sha256:" + "0" * 64, uacc_uid=993, system=FakeSystem(), docker=docker,
                      free_bytes=lambda: 100 * 2**30, mount=mount, run=root / "run", studio_image=studio_image)


def _send_with_fd(fileno: int, line: bytes, fd: int) -> None:
    """socket.send_fds on (a duplicate of) the transport's own socket, blocking, as the real helper sends."""
    sock = socket.socket(fileno=os.dup(fileno))
    sock.setblocking(True)  # shared with the transport's socket (one open file): put back before it is closed
    try:
        sent = socket.send_fds(sock, [line], [fd])
        if sent < len(line):
            sock.sendall(line[sent:])
    finally:
        sock.setblocking(False)
        sock.close()


async def serve(path: Path, env: helper.Env) -> asyncio.AbstractServer:
    """The helper's protocol over a Unix socket at `path`: one JSON line in, one JSON line back, per connection.
    Runs `helper.handle` in a thread, as the real helper's one process per connection would (no peer check)."""

    async def one(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await reader.readline()
            req = helper.parse_request(line.rstrip(b"\n"))
            if req is None:
                resp = helper.refusal("bad_request")
            else:
                resp = await asyncio.to_thread(helper.handle, req, env)
            fd = resp.pop("_fd", None)
            if fd is None:
                writer.write(json.dumps(resp).encode() + b"\n")
                await writer.drain()
            else:  # Release 3.10 Task 7: open_file's descriptor goes with the line, as the helper's
                try:
                    await asyncio.to_thread(_send_with_fd, writer.get_extra_info("socket").fileno(),
                                            json.dumps(resp).encode() + b"\n", fd)
                finally:
                    os.close(fd)
        finally:
            writer.close()

    return await asyncio.start_unix_server(one, path=str(path), limit=helper.LINE_BYTES_MAX + 1)


@pytest.fixture
async def sandbox(tmp_path, monkeypatch):
    """A fake helper on a Unix socket: `{"env", "docker", "socket"}`. `env.free_bytes` may be replaced."""
    monkeypatch.setattr(helper, "REMOVE_PAUSE_S", 0)
    docker = FakeDocker()
    env = make_env(tmp_path / "sandbox", docker)
    sockdir = Path(tempfile.mkdtemp(prefix="pond-sbx-"))  # short: a Unix socket path is at most 107 bytes
    sock_path = sockdir / "helper.sock"
    server = await serve(sock_path, env)
    monkeypatch.setattr(uacc_sandbox, "SOCKET", sock_path)  # Task 5: Pond's client talks to this helper
    uacc_sandbox.forget_ready()
    try:
        yield {"env": env, "docker": docker, "socket": sock_path}
    finally:
        server.close()
        await server.wait_closed()
        shutil.rmtree(sockdir, ignore_errors=True)
        uacc_sandbox.forget_ready()


@pytest.fixture
async def sandbox_with_studio(sandbox):
    """Release 3.10 Task 6 (Task 7 reuses it): the fake helper with the Studio set up (its config has a
    `studio_image`), so `usage` says studio true and `exec` takes the studio profile."""
    sandbox["env"].studio_image = STUDIO_IMAGE
    uacc_sandbox.forget_ready()
    return sandbox
