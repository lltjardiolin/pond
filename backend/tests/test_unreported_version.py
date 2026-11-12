"""Builds that report version "unknown" are checked by endpoint-map fingerprint instead."""
from uacc.registry import Registry, _unreported_version_contract, endpoints_digest

CAPS = {"features": {}, "endpoints": {"runs": {"method": "POST", "path": "/v1/runs"}}}


class FakeHermes:
    def __init__(self, caps):
        self.caps = caps

    async def capabilities(self, target):
        return self.caps


def _registry(sha):
    entry = {"id": "x", "runtime_kind": "hermes", "display_name": "X", "base_url": "http://x.test",
             "pinned_version": "0.23.0", "use_profile_prefix": False, "profiles": [{"key": "default"}]}
    if sha:
        entry["unreported_version_endpoints_sha256"] = sha
    return Registry([entry])


async def test_unknown_with_matching_fingerprint_is_ok():
    assert await _unreported_version_contract(_registry(endpoints_digest(CAPS)), FakeHermes(CAPS), "x", None,
                                              "unknown") == "ok"


async def test_unknown_with_changed_endpoints_is_mismatch():
    changed = {"features": {}, "endpoints": {"runs": {"method": "POST", "path": "/v2/runs"}}}
    assert await _unreported_version_contract(_registry(endpoints_digest(CAPS)), FakeHermes(changed), "x", None,
                                              "unknown") == "contract_mismatch"


async def test_unknown_without_fingerprint_is_mismatch():
    assert await _unreported_version_contract(_registry(None), FakeHermes(CAPS), "x", None,
                                              "unknown") == "contract_mismatch"


async def test_wrong_reported_version_is_mismatch_even_with_fingerprint():
    assert await _unreported_version_contract(_registry(endpoints_digest(CAPS)), FakeHermes(CAPS), "x", None,
                                              "0.24.0") == "contract_mismatch"
