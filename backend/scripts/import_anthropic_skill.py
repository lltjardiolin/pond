#!/usr/bin/env python3
"""Import one skill from Anthropic's skills repository into Pond, unchanged (Release 3.10 Task 5).

    python3 backend/scripts/import_anthropic_skill.py <name> <commit> <dest>

Run by the builder, never at deploy: it reads `skills/<name>/` at `<commit>` of `anthropics/skills` through
`gh api` (gh must be signed in), writes every file byte for byte into `<dest>` (which must not exist or be empty),
drops the files listed in REMOVE (each with the reason), and writes the `.pond.json` sidecar Pond's loader reads,
with each kept file's git blob SHA-1 so a test can prove nothing was edited. No file is ever edited, and
LICENSE.txt is never dropped. Standard library only.
"""
import base64
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import sys
from pathlib import Path, PurePosixPath

REPO = "anthropics/skills"
LICENSE = "Apache-2.0"
ATTRIBUTION = "From Anthropic's skills, © Anthropic, Apache License 2.0"
SIDECAR = ".pond.json"
_COMMIT = re.compile(r"^[0-9a-f]{40}$")

# The files dropped from each import, by path inside the skill folder, with the reason: only a file that cannot run in
# the Studio (it needs the network, Playwright, `npm install` or a desktop). Decided from the folders at the pinned
# commit: nothing qualifies. scripts/office/soffice.py builds an LD_PRELOAD shim with gcc only when AF_UNIX sockets
# are blocked, and the Studio's sandbox (Docker's default seccomp, even with no network) allows them; thumbnail.py
# and accept_changes.py run LibreOffice through it. The verbatim SKILL.md files name all three.
REMOVE: dict[str, dict[str, str]] = {
    "pptx": {},
    "docx": {},
}


class ImportRefused(Exception):
    """Why the import stopped, in plain words."""


def blob_sha(data: bytes) -> str:
    """The git blob SHA-1 of `data` (what `git hash-object` prints)."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def run_gh(path: str) -> dict:
    """GET `path` from the GitHub API through gh; the parsed JSON."""
    proc = subprocess.run(["gh", "api", path], capture_output=True, timeout=120)
    if proc.returncode != 0:
        raise ImportRefused(f"gh api {path} failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return json.loads(proc.stdout)


def _safe(rel: str) -> PurePosixPath:
    p = PurePosixPath(rel)
    if p.is_absolute() or not p.parts or any(part in ("", ".", "..") for part in p.parts):
        raise ImportRefused(f"unsafe path in the tree: {rel}")
    return p


def import_skill(name: str, commit: str, dest: Path, *, gh=run_gh, remove: dict[str, str] | None = None) -> dict:
    """Write `skills/<name>/` at `commit` into `dest` and return the sidecar written there."""
    if not _COMMIT.match(commit):
        raise ImportRefused("the commit must be a full 40-character commit SHA")
    remove = dict(REMOVE.get(name, {}) if remove is None else remove)
    if "LICENSE.txt" in remove:
        raise ImportRefused("LICENSE.txt is never removed")
    dest = Path(dest)
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise ImportRefused(f"{dest} is not empty")
    if gh(f"repos/{REPO}/commits/{commit}").get("sha") != commit:
        raise ImportRefused(f"commit {commit} is not in {REPO}")
    tree = gh(f"repos/{REPO}/git/trees/{commit}?recursive=1")
    if tree.get("truncated"):
        raise ImportRefused("the tree listing came back truncated")
    prefix = f"skills/{name}/"
    entries = {e["path"][len(prefix):]: e for e in tree.get("tree", [])
               if e.get("type") == "blob" and e["path"].startswith(prefix)}
    if "SKILL.md" not in entries:
        raise ImportRefused(f"skills/{name}/SKILL.md is not at commit {commit}")
    if "LICENSE.txt" not in entries:
        raise ImportRefused(f"skills/{name}/LICENSE.txt is not at commit {commit}")
    missing = sorted(set(remove) - set(entries))
    if missing:
        raise ImportRefused(f"to remove but not in the folder: {', '.join(missing)}")
    kept: dict[str, bytes] = {}
    for rel in sorted(set(entries) - set(remove)):
        _safe(rel)
        blob = gh(f"repos/{REPO}/git/blobs/{entries[rel]['sha']}")
        if blob.get("encoding") != "base64":
            raise ImportRefused(f"{rel}: the blob is not base64")
        data = base64.b64decode(blob["content"])
        if blob_sha(data) != entries[rel]["sha"]:
            raise ImportRefused(f"{rel}: the bytes do not match the blob SHA")
        kept[rel] = data
    side = {"source": f"https://github.com/{REPO}/tree/{commit}/skills/{name}", "license": LICENSE,
            "version": commit[:7], "attribution": ATTRIBUTION, "for": ["agents"], "commit": commit,
            "removed": sorted(remove), "blobs": {rel: entries[rel]["sha"] for rel in sorted(kept)}}
    # everything is fetched and checked before the first byte is written; the files go into a folder next to `dest`
    # and it is renamed into place at the end, so a failed write leaves no half-written `dest`
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{dest.name}.import-", dir=dest.parent))
    work.chmod(0o755)  # mkdtemp makes it 0700; the folder is read by Pond, not only by the builder
    try:
        for rel, data in kept.items():
            path = work.joinpath(*_safe(rel).parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (work / SIDECAR).write_text(json.dumps(side, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if dest.exists():
            dest.rmdir()  # empty, checked above
        work.rename(dest)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return side


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    name, commit, dest = argv
    try:
        side = import_skill(name, commit, Path(dest))
    except ImportRefused as exc:
        print(f"Import stopped: {exc}", file=sys.stderr)
        return 1
    print(f"Imported {name} at {commit[:7]}: {len(side['blobs'])} files kept, {len(side['removed'])} removed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
