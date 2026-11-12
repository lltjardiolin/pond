import httpx
import pytest
import respx

from uacc.connectors.base import AuthFailed, Busy, NotFound, Target, UnsupportedCapability
from uacc.connectors.hermes import HermesConnector

from .conftest import TEST_KEY


def target(tmp_path, profile="wren", with_key=True):
    key = tmp_path / "k"
    key.write_text(TEST_KEY)
    key.chmod(0o600)
    return Target("hermes-test", profile, "http://hermes.test", True, f"file:{key}" if with_key else None)


@pytest.fixture
async def hermes():
    async with httpx.AsyncClient() as c:
        yield HermesConnector(c)


@respx.mock
async def test_named_profile_uses_prefix_and_bearer(hermes, tmp_path):
    route = respx.get("http://hermes.test/p/wren/api/sessions").respond(json={"data": [], "has_more": False})
    await hermes.list_sessions(target(tmp_path))
    assert route.called
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {TEST_KEY}"


@respx.mock
async def test_default_profile_has_no_prefix(hermes, tmp_path):
    route = respx.get("http://hermes.test/api/sessions").respond(json={"data": [], "has_more": False})
    await hermes.list_sessions(target(tmp_path, "default"))
    assert route.called


async def test_disabled_routes_never_touch_network(hermes, tmp_path):
    router = respx.mock(assert_all_called=False)
    any_call = router.route().respond(200)
    with router:
        with pytest.raises(UnsupportedCapability):
            await hermes._call(target(tmp_path), "POST", "/v1/runs/{run_id}/stop", params={"run_id": "run_1"})
        with pytest.raises(UnsupportedCapability):
            await hermes._call(target(tmp_path), "DELETE", "/api/sessions/{session_id}", params={"session_id": "x"})
    assert not any_call.called


async def test_native_ids_cannot_inject_paths(hermes, tmp_path):
    router = respx.mock(assert_all_called=False)
    any_call = router.route().respond(200)
    with router:
        for bad in ["../../v1/runs", "a/b", "x?y=1", "", "a b"]:
            with pytest.raises(NotFound):
                await hermes.get_messages(target(tmp_path), bad)
    assert not any_call.called


@respx.mock
async def test_missing_key_fails_closed_without_network(hermes, tmp_path):
    with pytest.raises(AuthFailed):
        await hermes.list_sessions(target(tmp_path, with_key=False))


@respx.mock
async def test_error_mapping_and_no_secret_in_errors(hermes, tmp_path):
    respx.get("http://hermes.test/p/wren/api/sessions").respond(401)
    with pytest.raises(AuthFailed) as exc:
        await hermes.list_sessions(target(tmp_path))
    assert TEST_KEY not in str(exc.value)
    respx.get("http://hermes.test/p/wren/api/sessions/s1/messages").respond(429, headers={"Retry-After": "1"})
    with pytest.raises(Busy):
        await hermes.get_messages(target(tmp_path), "s1")


@respx.mock
async def test_create_run_sends_idempotency_key_and_flags_replay(hermes, tmp_path):
    route = respx.post("http://hermes.test/p/wren/v1/runs").respond(
        202, json={"run_id": "run_abc", "status": "started", "replayed": True}, headers={"Idempotency-Replayed": "true"})
    body = await hermes.create_run(target(tmp_path), session_id="s1", text="hi", idempotency_key="cmd-1")
    assert body["replayed"] is True
    req = route.calls.last.request
    assert req.headers["Idempotency-Key"] == "cmd-1"
    assert b'"session_id":"s1"' in req.content.replace(b" ", b"")
