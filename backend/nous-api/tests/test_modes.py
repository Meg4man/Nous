"""Tests for the modes & routines engine. No Home Assistant, Ollama or network needed."""

import asyncio
import json
import shutil
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pydantic import ValidationError

from modes import Mode, ModesEngine, Routine

STARTERS = Path(__file__).parent.parent / "config"


class FakeAgent:
    def __init__(self, reply="Good morning."):
        self.reply, self.calls = reply, []

    async def chat(self, user, message, session_id=None, context=None):
        self.calls.append((user, message))

        class R:
            response = self.reply
        return R()


class Engine(ModesEngine):
    """Engine with Home Assistant replaced by a recorder."""

    def __init__(self, *a, fail_on=None, **kw):
        super().__init__(*a, **kw)
        self.ha_calls, self.fail_on = [], fail_on

    async def _ha_post(self, domain, service, payload):
        if self.fail_on == f"{domain}.{service}":
            raise RuntimeError("HA 500")
        self.ha_calls.append((domain, service, payload))


def run(coro):
    return asyncio.run(coro)


def write(cfg: Path, sub: str, name: str, obj: dict):
    (cfg / sub).mkdir(parents=True, exist_ok=True)
    (cfg / sub / f"{name}.json").write_text(json.dumps(obj))


def ha(domain="light", service="turn_on", entity_id="light.desk", **data):
    return {"type": "ha_service", "domain": domain, "service": service, "entity_id": entity_id, "data": data}


@pytest.fixture
def cfg(tmp_path):
    return tmp_path / "config"


# ── loading & validation ───────────────────────────────────────────────────────
def test_starter_configs_load_clean():
    e = ModesEngine(STARTERS)
    e.load()
    assert e.load_errors == []
    assert {"focus", "relax", "sleep"} <= set(e.modes)
    assert {"morning-greeting", "daily-news"} <= set(e.routines)


@pytest.mark.parametrize("action,why", [
    (ha("lock", "unlock", "lock.front_door"), "lock is never allowed"),
    (ha("automation", "trigger", "automation.x"), "automation not allowed"),
    (ha("light", "turn_on", "switch.desk"), "entity must match domain"),
    (ha("light", "turn_on", "light.desk; drop"), "bad entity chars"),
    (ha("light", "Turn On!"), "bad service name"),
    ({"type": "shell", "cmd": "rm -rf /"}, "unknown action type"),
    ({**ha(), "surprise": 1}, "extra field"),
])
def test_bad_actions_rejected(action, why):
    with pytest.raises(ValidationError):
        Mode(name="x", on_activate=[action])


def test_bad_names_and_times_rejected():
    for name in ["../etc/passwd", "Has Caps", "", "a" * 41, "-lead"]:
        with pytest.raises(ValidationError):
            Mode(name=name)
    for at in ["7:30", "24:00", "07:60", "noon"]:
        with pytest.raises(ValidationError):
            Routine(name="r", trigger={"type": "time", "at": at}, actions=[{"type": "say", "text": "hi"}])


def test_bad_file_skipped_others_still_load(cfg):
    write(cfg, "modes", "good", {"name": "good"})
    write(cfg, "modes", "bad", {"name": "bad", "on_activate": [ha("lock", "unlock", "lock.door")]})
    write(cfg, "modes", "mismatch", {"name": "other"})
    (cfg / "modes" / "broken.json").write_text("{not json")
    e = Engine(cfg)
    e.load()
    assert list(e.modes) == ["good"]
    assert len(e.load_errors) == 3
    assert any("must match filename" in x for x in e.load_errors)


# ── modes ──────────────────────────────────────────────────────────────────────
def test_switching_modes_runs_old_deactivate_then_new_activate(cfg):
    write(cfg, "modes", "a", {"name": "a", "dnd": True,
                              "on_activate": [ha(entity_id="light.a", brightness_pct=10)],
                              "on_deactivate": [ha("light", "turn_off", "light.a")]})
    write(cfg, "modes", "b", {"name": "b", "on_activate": [ha(entity_id="light.b")]})
    e = Engine(cfg)
    e.load()
    run(e.activate_mode("a"))
    assert e.active == "a" and e.dnd_active()
    out = run(e.activate_mode("b"))
    assert out["previous"] == "a" and e.active == "b" and not e.dnd_active()
    assert [c[:2] for c in e.ha_calls] == [("light", "turn_on"), ("light", "turn_off"), ("light", "turn_on")]
    assert e.ha_calls[0][2] == {"brightness_pct": 10, "entity_id": "light.a"}
    run(e.deactivate_mode())
    assert e.active is None


def test_one_failing_action_does_not_stop_the_rest(cfg):
    write(cfg, "modes", "m", {"name": "m", "on_activate": [
        ha("light", "turn_on", "light.a"), ha("switch", "turn_on", "switch.b"),
        {"type": "say", "text": "done"}]})
    e = Engine(cfg, fail_on="light.turn_on")
    e.load()
    out = run(e.activate_mode("m"))
    assert [r["ok"] for r in out["results"]] == [False, True, True]
    assert out["outputs"] == ["done"] and e.active == "m"


def test_unknown_mode_is_lookup_error(cfg):
    e = Engine(cfg)
    e.load()
    with pytest.raises(LookupError):
        run(e.activate_mode("nope"))


# ── routines ───────────────────────────────────────────────────────────────────
def _event_routine(**over):
    base = {"name": "greet", "trigger": {"type": "event", "event": "presence_arrived"},
            "actions": [{"type": "agent_prompt", "prompt": "Greet me. It is {weekday} {time}."}],
            "cooldown_minutes": 60}
    return {**base, **over}


def test_event_fires_routine_and_cooldown_blocks_repeat(cfg):
    write(cfg, "routines", "greet", _event_routine())
    e = Engine(cfg)
    e.agent = FakeAgent("Welcome home.")
    e.load()
    first = run(e.fire_event("presence_arrived"))
    assert first[0]["outputs"] == ["Welcome home."]
    assert "{weekday}" not in e.agent.calls[0][1] and "{time}" not in e.agent.calls[0][1]
    assert run(e.fire_event("presence_arrived"))[0] == {"routine": "greet", "skipped": "cooldown"}
    assert run(e.run_routine("greet", force=True))["outputs"] == ["Welcome home."]  # manual ignores cooldown
    assert [m["text"] for m in e.outbox] == ["Welcome home.", "Welcome home."]


def test_disabled_and_dnd_routines_are_skipped_but_manual_runs(cfg):
    write(cfg, "routines", "off", _event_routine(name="off", enabled=False))
    write(cfg, "routines", "quiet", _event_routine(name="quiet", skip_if_dnd=True, cooldown_minutes=0))
    write(cfg, "modes", "focus", {"name": "focus", "dnd": True})
    e = Engine(cfg)
    e.agent = FakeAgent()
    e.load()
    run(e.activate_mode("focus"))
    res = {r["routine"]: r for r in run(e.fire_event("presence_arrived"))}
    assert res["off"]["skipped"] == "disabled" and res["quiet"]["skipped"] == "dnd"
    assert "results" in run(e.run_routine("off"))


def test_agent_prompt_without_agent_fails_gracefully(cfg):
    write(cfg, "routines", "greet", _event_routine())
    e = Engine(cfg)
    e.load()
    out = run(e.run_routine("greet"))
    assert out["results"][0]["ok"] is False


def test_event_name_validated(cfg):
    e = Engine(cfg)
    e.load()
    with pytest.raises(ValueError):
        run(e.fire_event("../x"))
    assert run(e.fire_event("no_such_event")) == []


# ── scheduling ─────────────────────────────────────────────────────────────────
def test_time_routines_registered_and_reload_removes_stale(cfg):
    write(cfg, "routines", "news", {"name": "news", "trigger": {"type": "time", "at": "08:15", "days": ["mon", "fri"]},
                                    "actions": [{"type": "say", "text": "hi"}]})
    write(cfg, "routines", "off", {"name": "off", "enabled": False, "trigger": {"type": "time", "at": "09:00"},
                                   "actions": [{"type": "say", "text": "hi"}]})
    write(cfg, "routines", "ev", _event_routine(name="ev"))

    async def go():
        sched = AsyncIOScheduler()
        e = Engine(cfg)
        e.load()
        ids = e.register_routines(sched)
        assert ids == ["routine:news"]
        trig = str(sched.get_job("routine:news").trigger)
        assert "hour='8'" in trig and "minute='15'" in trig and "day_of_week='mon,fri'" in trig
        # The fire time must be 08:15 *Amsterdam* time, on a Monday or Friday — not UTC.
        job_trigger = sched.get_job("routine:news").trigger
        nxt = job_trigger.get_next_fire_time(None, datetime.now(ZoneInfo("Europe/Amsterdam")))
        assert str(job_trigger.timezone) == "Europe/Amsterdam"
        assert (nxt.hour, nxt.minute) == (8, 15) and nxt.strftime("%a") in ("Mon", "Fri")
        assert nxt.utcoffset().total_seconds() in (3600, 7200)
        (cfg / "routines" / "news.json").unlink()
        e.load()
        assert e.register_routines(sched) == [] and sched.get_jobs() == []
    run(go())


# ── proposals ──────────────────────────────────────────────────────────────────
def test_proposal_is_inert_until_approved(cfg):
    e = Engine(cfg)
    e.load()
    cfg_json = json.dumps({"name": "movie", "on_activate": [ha(entity_id="light.living_room", brightness_pct=15)]})
    assert "pending" in e.propose("mode", cfg_json)["status"]
    assert "movie" not in e.modes and not (cfg / "modes" / "movie.json").exists()
    assert e.list_proposals()[0]["proposal_id"] == "mode-movie"
    with pytest.raises(LookupError):
        run(e.activate_mode("movie"))
    e.approve("mode-movie")
    assert "movie" in e.modes and e.list_proposals() == []
    run(e.activate_mode("movie"))
    assert e.ha_calls[0][2]["brightness_pct"] == 15


def test_proposals_cannot_overwrite_or_smuggle(cfg):
    write(cfg, "modes", "focus", {"name": "focus"})
    e = Engine(cfg)
    e.load()
    with pytest.raises(ValueError, match="already exists"):
        e.propose("mode", {"name": "focus"})
    with pytest.raises(ValueError):
        e.propose("mode", {"name": "evil", "on_activate": [ha("lock", "unlock", "lock.front_door")]})
    with pytest.raises(ValueError):
        e.propose("mode", "{not json")
    with pytest.raises(ValueError):
        e.propose("shell", {"name": "x"})
    for bad in ["../../etc/passwd", "mode-../x", "mode-", "x"]:
        with pytest.raises(ValueError):
            e.approve(bad)
    assert list((cfg / "modes").glob("*.json")) == [cfg / "modes" / "focus.json"]


def test_proposal_cap_and_reject(cfg):
    e = Engine(cfg)
    e.load()
    for i in range(20):
        e.propose("mode", {"name": f"m{i}"})
    with pytest.raises(ValueError, match="too many"):
        e.propose("mode", {"name": "one-too-many"})
    e.propose("mode", {"name": "m3", "description": "revised"})  # re-proposing an existing draft is fine
    e.reject("mode-m3")
    assert len(e.list_proposals()) == 19


def test_starters_copy_cleanly_for_a_fresh_install(tmp_path):
    shutil.copytree(STARTERS, tmp_path / "c", ignore=shutil.ignore_patterns("proposed"))
    e = ModesEngine(tmp_path / "c")
    e.load()
    assert e.load_errors == []
