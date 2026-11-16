"""Release 3.6.2 Task 2: which build of the app this server serves, so a page iOS kept alive can say "A new version of
Pond is ready.". The build id is the hashed main script's file name in frontend/dist/index.html (index-AbC123.js),
the same name the running page reads from its own module script; None when there is no dist (dev, tests)."""
import re
from pathlib import Path

# A module script tag, and in it a same-origin /assets/<plain name>.js source (attributes in any order, either quote).
_MODULE_TAG = re.compile(r"<script\b[^>]*\btype\s*=\s*[\"']module[\"'][^>]*>", re.IGNORECASE)
_ASSET_SRC = re.compile(r"\bsrc\s*=\s*[\"']/assets/([A-Za-z0-9_.-]+\.js)[\"']", re.IGNORECASE)


def build_from_index(html: str) -> str | None:
    """The first module script's file name under /assets/, or None when the page names none."""
    for tag in _MODULE_TAG.finditer(html):
        m = _ASSET_SRC.search(tag.group(0))
        if m and not m.group(1).startswith("."):
            return m.group(1)
    return None


class BuildReader:
    """Reads index.html once at startup and again only when the file changes (a rebuild without a restart must not
    leave the server naming the old build, or the bar would come back after every Update)."""

    def __init__(self, dist: Path):
        self.index = dist / "index.html"
        self._seen: tuple[int, int] | None = None
        self._build: str | None = None
        self.build()

    def build(self) -> str | None:
        try:
            st = self.index.stat()
        except OSError:
            self._seen, self._build = None, None
            return None
        key = (st.st_mtime_ns, st.st_size)
        if key != self._seen:
            try:
                self._build = build_from_index(self.index.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                return None
            self._seen = key
        return self._build
