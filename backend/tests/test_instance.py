"""Instance settings (uacc.instance): the example file loads, and a missing or partial block gives safe defaults."""
import json

from uacc import instance
from uacc.config import ROOT
from uacc.registry import Registry, load_config

EXAMPLE = ROOT / "config" / "integrations.example.json"


def test_example_file_loads():
    inst = instance.load(EXAMPLE)
    assert inst.owner_name == "Sam" and inst.utc_offset_minutes == 0 and inst.bridge_name == "pond"
    assert [c["slug"] for c in inst.channels] == ["research", "ops", "sales", "general"]
    reg = Registry(load_config(EXAMPLE, tailnet_suffix="", webhook_hosts=["hooks.example.com"]))
    assert set(reg.main_agents()) == {"agent a", "agent c", "agent d", "agent e", "agent f"}
    assert reg.planner() == ("hermes-planner", "default")


def test_missing_file_and_bad_values_give_defaults(tmp_path):
    assert instance.load(tmp_path / "none.json") == instance.Instance()
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"integrations": [], "instance": {
        "owner_name": "", "utc_offset_minutes": 9999, "bridge_name": "Not Valid!", "connector_scope": 3,
        "internal_names": ["Ok", "", 5], "channels": [{"title": "no slug"}, {"slug": "x1"}]}}))
    inst = instance.load(bad)
    assert (inst.owner_name, inst.utc_offset_minutes, inst.bridge_name, inst.connector_scope) == \
        ("Owner", 0, "pond", "pond")
    assert inst.internal_names == ("Ok",)
    assert inst.channels == ({"slug": "x1", "title": "x1", "integration": None},)
    (tmp_path / "broken.json").write_text("{")
    assert instance.load(tmp_path / "broken.json") == instance.Instance()


def test_offset_sets_the_wall_clock():
    assert instance.Instance(utc_offset_minutes=-300).tz.utcoffset(None).total_seconds() == -300 * 60


def test_voice_lang_is_validated(tmp_path):
    f = tmp_path / "i.json"
    f.write_text(json.dumps({"instance": {"voice_lang": "fr-CA"}}))
    assert instance.load(f).voice_lang == "fr-CA"
    f.write_text(json.dumps({"instance": {"voice_lang": "not a lang!"}}))
    assert instance.load(f).voice_lang == "en-US"
