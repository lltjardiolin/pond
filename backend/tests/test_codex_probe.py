"""Lock-down probe for the ChatGPT engine, as an opt-in pytest wrapper over uacc.codex_probe (which holds the logic
and is what production runs: `python -m uacc.codex_probe --user <uuid>`). It runs the REAL Codex CLI on a real
ChatGPT sign-in, so it is skipped unless UACC_CODEX_PROBE=1.

    UACC_CODEX_PROBE=1 UACC_CODEX_PROBE_USER=<user uuid> [UACC_CODEX_PROBE_HOMES=<dir holding <uuid>/auth.json>] \
        [UACC_CODEX_PROBE_MODEL=<slug>] uv run pytest -q -s tests/test_codex_probe.py

The second test is the same probe with a test image attached (`--image` on the module).
"""
import os
from pathlib import Path

import pytest

from uacc import codex_probe

pytestmark = pytest.mark.skipif(os.environ.get("UACC_CODEX_PROBE") != "1", reason="opt-in: UACC_CODEX_PROBE=1")


async def test_codex_tools_are_locked_down():
    homes = os.environ.get("UACC_CODEX_PROBE_HOMES")
    report = await codex_probe.probe(os.environ["UACC_CODEX_PROBE_USER"], homes=Path(homes) if homes else None,
                                     model=os.environ.get("UACC_CODEX_PROBE_MODEL") or None)
    codex_probe.print_report(report)
    assert not report["failures"], report["failures"]


async def test_codex_tools_are_locked_down_with_an_image():
    """Release 3.1 (Review Focus 3): the same probe with a test image through `codex exec -i`; must pass before
    chat_chatgpt_images is turned on (python -m uacc.codex_probe --user <uuid> --image)."""
    homes = os.environ.get("UACC_CODEX_PROBE_HOMES")
    report = await codex_probe.probe(os.environ["UACC_CODEX_PROBE_USER"], homes=Path(homes) if homes else None,
                                     model=os.environ.get("UACC_CODEX_PROBE_MODEL") or None, image=True)
    codex_probe.print_report(report)
    assert not report["failures"], report["failures"]
