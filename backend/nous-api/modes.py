"""
nous-api — modes & routines engine

MODES    are named states you switch into ("focus", "sleep"). Activating one runs its
         on_activate actions; switching away (or deactivating) runs on_deactivate.
ROUTINES are triggered automations: at a clock time, when an event is posted to
         POST /events/{event} (e.g. "presence_arrived"), or manually.

Both live as one JSON file each under NOUS_CONFIG_DIR (default: ./config):
    config/modes/<name>.json
    config/routines/<name>.json
    config/proposed/<kind>-<name>.json   <- written by Nous itself, inert until approved

Security model
--------------
* Config is user-authored (or user-approved) data, not LLM output at runtime, so its Home
  Assistant calls run directly — but only for an allowlist of domains. `lock` is deliberately
  excluded: a config file must never be able to unlock a door.
* Nous can WRITE configs (propose_mode_or_routine tool) but only into config/proposed/, and a
  proposal does nothing until a human approves it via POST /proposals/{id}/approve. The agent
  has no tool to approve.
* Every model forbids unknown fields, names are restricted to [a-z0-9_-], and the filename must
  match the name inside — no path traversal, no silently ignored typos.
* A broken file is skipped and reported in load_errors; it never stops the others loading.
"""

import asyncio
import json
import os
import re
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

import httpx
import structlog
from apscheduler.triggers.cron import CronTrigger
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

log = structlog.get_logger("nous.modes")

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
PROPOSAL_RE = re.compile(r"^(mode|routine)-([a-z0-9][a-z0-9_-]{0,39})$")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

# Stricter than tools/homeassistant.py: no `lock`, no `automation`.
ALLOWED_DOMAINS = frozenset({
    "light", "switch", "climate", "media_player", "cover", "fan",
    "scene", "script", "input_boolean", "input_number", "notify",
})
MAX_ACTIONS = 20
MAX_DATA_CHARS = 2000
MAX_PROPOSALS = 20
MAX_PROPOSAL_CHARS = 20_000


# ── Config models ──────────────────────────────────────────────────────────────
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HAServiceAction(_Strict):
    type: Literal["ha_service"]
    domain: str
    service: str = Field(pattern=r"^[a-z_]{1,40}$")
    entity_id: str | list[str] | None = None
    data: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check(self):
        if self.domain not in ALLOWED_DOMAINS:
            raise ValueError(f"domain '{self.domain}' is not allowed (allowed: {sorted(ALLOWED_DOMAINS)})")
        if self.entity_id is None:
            ids: list[str] = []
        elif isinstance(self.entity_id, str):
            ids = [self.entity_id]
        else:
            ids = self.entity_id
        for ent in ids:
            if not ENTITY_RE.fullmatch(ent):
                raise ValueError(f"invalid entity_id '{ent}'")
            if ent.split(".")[0] != self.domain:
                raise ValueError(f"entity_id '{ent}' does not belong to domain '{self.domain}'")
        if len(json.dumps(self.data)) > MAX_DATA_CHARS:
            raise ValueError(f"data too large (max {MAX_DATA_CHARS} chars)")
        return self


class SayAction(_Strict):
    """Text for Nous to speak. Until a speaker is wired up it lands in the outbox (GET /outbox)."""
    type: Literal["say"]
    text: str = Field(min_length=1, max_length=500)


class AgentPromptAction(_Strict):
    """Run a prompt through the Nous agent (so it can search, query HA, ...) and speak the reply."""
    type: Literal["agent_prompt"]
    prompt: str = Field(min_length=1, max_length=1000)
    speak: bool = True


Action = Annotated[HAServiceAction | SayAction | AgentPromptAction, Field(discriminator="type")]


class TimeTrigger(_Strict):
    type: Literal["time"]
    at: str
    days: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = Field(
        default_factory=lambda: list(DAYS), min_length=1
    )

    @field_validator("at")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v):
            raise ValueError("at must be HH:MM in 24h time, e.g. '07:30'")
        return v


class EventTrigger(_Strict):
    type: Literal["event"]
    event: str = Field(pattern=NAME_RE.pattern)


class ManualTrigger(_Strict):
    type: Literal["manual"]


Trigger = Annotated[TimeTrigger | EventTrigger | ManualTrigger, Field(discriminator="type")]


class Mode(_Strict):
    name: str = Field(pattern=NAME_RE.pattern)
    description: str = Field("", max_length=300)
    dnd: bool = Field(False, description="While active, proactive suggestions and skip_if_dnd routines are held back")
    on_activate: list[Action] = Field(default_factory=list, max_length=MAX_ACTIONS)
    on_deactivate: list[Action] = Field(default_factory=list, max_length=MAX_ACTIONS)


class Routine(_Strict):
    name: str = Field(pattern=NAME_RE.pattern)
    description: str = Field("", max_length=300)
    enabled: bool = True
    trigger: Trigger
    actions: list[Action] = Field(min_length=1, max_length=MAX_ACTIONS)
    cooldown_minutes: int = Field(0, ge=0, le=1440, description="Min minutes between automatic runs")
    skip_if_dnd: bool = False


# ── Engine ─────────────────────────────────────────────────────────────────────
class ModesEngine:
    def __init__(self, config_dir: str | Path | None = None):
        self.config_dir = Path(config_dir or os.getenv("NOUS_CONFIG_DIR") or Path(__file__).parent / "config")
        self.tz = os.getenv("NOUS_TIMEZONE", "Europe/Amsterdam")
        self.modes: dict[str, Mode] = {}
        self.routines: dict[str, Routine] = {}
        self.active: str | None = None
        self.load_errors: list[str] = []
        self.outbox: deque[dict] = deque(maxlen=50)
        self.agent = None  # NousAgent, set by main.py lifespan; needed for agent_prompt actions
        self._scheduler = None
        self._lock = asyncio.Lock()
        self._last_run: dict[str, datetime] = {}

    # ── loading ────────────────────────────────────────────────────────────────
    def load(self) -> None:
        """(Re)read every config file. A bad file is skipped and reported, never fatal."""
        modes: dict[str, Mode] = {}
        routines: dict[str, Routine] = {}
        errors: list[str] = []
        for sub, model, target in (("modes", Mode, modes), ("routines", Routine, routines)):
            folder = self.config_dir / sub
            if not folder.is_dir():
                continue
            for path in sorted(folder.glob("*.json")):
                try:
                    obj = model.model_validate_json(path.read_text(encoding="utf-8"))
                    if obj.name != path.stem:
                        raise ValueError(f"name '{obj.name}' must match filename '{path.stem}'")
                    target[obj.name] = obj
                except Exception as exc:
                    msg = f"{sub}/{path.name}: {str(exc)[:300]}"
                    errors.append(msg)
                    log.error("modes.load_failed", file=f"{sub}/{path.name}", error=str(exc)[:300])
        self.modes, self.routines, self.load_errors = modes, routines, errors
        if self.active and self.active not in self.modes:
            self.active = None
        log.info("modes.loaded", modes=len(modes), routines=len(routines), errors=len(errors))

    def snapshot(self) -> dict:
        return {
            "active": self.active,
            "dnd": self.dnd_active(),
            "modes": [{"name": m.name, "description": m.description, "dnd": m.dnd} for m in self.modes.values()],
            "routines": [
                {"name": r.name, "description": r.description, "enabled": r.enabled,
                 "trigger": r.trigger.model_dump(), "cooldown_minutes": r.cooldown_minutes}
                for r in self.routines.values()
            ],
            "load_errors": self.load_errors,
        }

    def dnd_active(self) -> bool:
        return bool(self.active and self.active in self.modes and self.modes[self.active].dnd)

    # ── helpers ────────────────────────────────────────────────────────────────
    def _now(self) -> datetime:
        return datetime.now(ZoneInfo(self.tz))

    def _render(self, text: str) -> str:
        now = self._now()
        return (text.replace("{time}", now.strftime("%H:%M"))
                    .replace("{weekday}", now.strftime("%A"))
                    .replace("{date}", now.strftime("%d %B %Y")))

    def _emit(self, source: str, text: str) -> None:
        self.outbox.append({"ts": self._now().isoformat(), "source": source, "text": text})

    async def _ha_post(self, domain: str, service: str, payload: dict) -> None:
        host = os.getenv("HA_HOST", "http://127.0.0.1:8123")
        token = os.getenv("HA_TOKEN", "")
        if not token:
            raise RuntimeError("HA_TOKEN not set")
        async with httpx.AsyncClient(base_url=host, timeout=10.0,
                                     headers={"Authorization": f"Bearer {token}"}) as client:
            resp = await client.post(f"/api/services/{domain}/{service}", json=payload)
            resp.raise_for_status()

    async def _agent_reply(self, prompt: str, label: str) -> str:
        if self.agent is None:
            raise RuntimeError("agent not available")
        reply = await self.agent.chat(user=f"routine:{label}", message=self._render(prompt))
        return reply.response

    async def _run_actions(self, actions: list, label: str) -> tuple[list[dict], list[str]]:
        """Run actions in order. One failing action never stops the rest."""
        results: list[dict] = []
        outputs: list[str] = []
        for act in actions:
            try:
                if isinstance(act, HAServiceAction):
                    payload = dict(act.data)
                    if act.entity_id:
                        payload["entity_id"] = act.entity_id
                    await self._ha_post(act.domain, act.service, payload)
                    detail = f"{act.domain}.{act.service}"
                elif isinstance(act, SayAction):
                    text = self._render(act.text)
                    self._emit(label, text)
                    outputs.append(text)
                    detail = "queued in outbox"
                else:
                    text = await self._agent_reply(act.prompt, label)
                    if act.speak:
                        self._emit(label, text)
                        outputs.append(text)
                    detail = "agent replied"
                results.append({"type": act.type, "ok": True, "detail": detail})
            except Exception as exc:
                log.warning("modes.action_failed", label=label, type=act.type, error=str(exc)[:200])
                results.append({"type": act.type, "ok": False, "error": str(exc)[:200]})
        return results, outputs

    # ── modes ──────────────────────────────────────────────────────────────────
    def _get_mode(self, name: str) -> Mode:
        if name not in self.modes:
            raise LookupError(f"unknown mode '{name}' (available: {sorted(self.modes)})")
        return self.modes[name]

    async def activate_mode(self, name: str, source: str = "api") -> dict:
        mode = self._get_mode(name)
        async with self._lock:
            previous = self.active
            results: list[dict] = []
            outputs: list[str] = []
            if previous and previous != name and previous in self.modes:
                r, o = await self._run_actions(self.modes[previous].on_deactivate, f"mode:{previous}:off")
                results += r
                outputs += o
            r, o = await self._run_actions(mode.on_activate, f"mode:{name}")
            results += r
            outputs += o
            self.active = name
        log.info("modes.activated", mode=name, previous=previous, source=source,
                 failed=sum(1 for x in results if not x["ok"]))
        return {"mode": name, "previous": previous, "results": results, "outputs": outputs}

    async def deactivate_mode(self, source: str = "api") -> dict:
        async with self._lock:
            previous = self.active
            if previous is None:
                return {"mode": None, "previous": None, "results": [], "outputs": []}
            results: list[dict] = []
            outputs: list[str] = []
            if previous in self.modes:
                results, outputs = await self._run_actions(self.modes[previous].on_deactivate, f"mode:{previous}:off")
            self.active = None
        log.info("modes.deactivated", mode=previous, source=source)
        return {"mode": None, "previous": previous, "results": results, "outputs": outputs}

    # ── routines ───────────────────────────────────────────────────────────────
    async def run_routine(self, name: str, source: str = "api", force: bool = True) -> dict:
        """
        force=True  (manual runs): ignore enabled / cooldown / DnD.
        force=False (schedule + events): honour all three.
        """
        if name not in self.routines:
            raise LookupError(f"unknown routine '{name}' (available: {sorted(self.routines)})")
        routine = self.routines[name]
        if not force:
            if not routine.enabled:
                return {"routine": name, "skipped": "disabled"}
            if routine.skip_if_dnd and self.dnd_active():
                return {"routine": name, "skipped": "dnd"}
            last = self._last_run.get(name)
            if routine.cooldown_minutes and last is not None:
                waited = (self._now() - last).total_seconds() / 60
                if waited < routine.cooldown_minutes:
                    return {"routine": name, "skipped": "cooldown"}
        # Stamp BEFORE running: a motion sensor firing repeatedly must not start overlapping runs.
        self._last_run[name] = self._now()
        results, outputs = await self._run_actions(routine.actions, f"routine:{name}")
        log.info("modes.routine_ran", routine=name, source=source, failed=sum(1 for x in results if not x["ok"]))
        return {"routine": name, "results": results, "outputs": outputs}

    async def fire_event(self, event: str, source: str = "api") -> list[dict]:
        if not NAME_RE.fullmatch(event):
            raise ValueError("event name must match [a-z0-9][a-z0-9_-]{0,39}")
        matching = [r.name for r in self.routines.values()
                    if r.trigger.type == "event" and r.trigger.event == event]
        return [await self.run_routine(n, source=f"event:{event}:{source}", force=False) for n in matching]

    async def _scheduled_run(self, name: str) -> None:
        try:
            await self.run_routine(name, source="schedule", force=False)
        except Exception as exc:  # scheduler jobs must never raise
            log.error("modes.scheduled_run_failed", routine=name, error=str(exc)[:200])

    def register_routines(self, scheduler) -> list[str]:
        """(Re)register every enabled time-triggered routine on an APScheduler instance."""
        self._scheduler = scheduler
        if scheduler is None:
            return []
        for job in list(scheduler.get_jobs()):
            if job.id.startswith("routine:"):
                scheduler.remove_job(job.id)
        ids: list[str] = []
        for r in self.routines.values():
            if r.enabled and r.trigger.type == "time":
                hour, minute = r.trigger.at.split(":")
                scheduler.add_job(
                    self._scheduled_run,
                    CronTrigger(hour=int(hour), minute=int(minute),
                                day_of_week=",".join(r.trigger.days), timezone=self.tz),
                    args=[r.name], id=f"routine:{r.name}", replace_existing=True,
                    misfire_grace_time=300, coalesce=True,
                )
                ids.append(f"routine:{r.name}")
        log.info("modes.routines_scheduled", jobs=ids)
        return ids

    # ── proposals (Nous-written configs, inert until a human approves) ─────────
    @property
    def _proposed_dir(self) -> Path:
        return self.config_dir / "proposed"

    @staticmethod
    def _write_atomic(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)

    def propose(self, kind: str, config: str | dict) -> dict:
        if kind not in ("mode", "routine"):
            raise ValueError("kind must be 'mode' or 'routine'")
        if isinstance(config, str):
            if len(config) > MAX_PROPOSAL_CHARS:
                raise ValueError("config too large")
            try:
                config = json.loads(config)
            except json.JSONDecodeError as exc:
                raise ValueError(f"config is not valid JSON: {exc}") from exc
        model = Mode if kind == "mode" else Routine
        obj = model.model_validate(config)
        existing = self.modes if kind == "mode" else self.routines
        if obj.name in existing:
            raise ValueError(f"{kind} '{obj.name}' already exists — propose it under a new name")
        folder = self._proposed_dir
        pending = list(folder.glob("*.json")) if folder.is_dir() else []
        proposal_id = f"{kind}-{obj.name}"
        if len(pending) >= MAX_PROPOSALS and not (folder / f"{proposal_id}.json").exists():
            raise ValueError(f"too many pending proposals (max {MAX_PROPOSALS}) — approve or reject some first")
        self._write_atomic(folder / f"{proposal_id}.json", obj.model_dump_json(indent=2))
        log.info("modes.proposed", proposal=proposal_id)
        return {"proposal_id": proposal_id, "status": "pending approval — nothing has changed yet"}

    def list_proposals(self) -> list[dict]:
        folder = self._proposed_dir
        out: list[dict] = []
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
            try:
                out.append({"proposal_id": path.stem, "config": json.loads(path.read_text(encoding="utf-8"))})
            except (OSError, json.JSONDecodeError):
                out.append({"proposal_id": path.stem, "error": "unreadable"})
        return out

    def _proposal_path(self, proposal_id: str) -> tuple[Path, str, str]:
        m = PROPOSAL_RE.fullmatch(proposal_id)
        if not m:
            raise ValueError("invalid proposal id")
        path = self._proposed_dir / f"{proposal_id}.json"
        if not path.is_file():
            raise LookupError(f"no such proposal '{proposal_id}'")
        return path, m.group(1), m.group(2)

    def approve(self, proposal_id: str) -> dict:
        path, kind, name = self._proposal_path(proposal_id)
        model = Mode if kind == "mode" else Routine
        obj = model.model_validate_json(path.read_text(encoding="utf-8"))
        if obj.name != name:
            raise ValueError("proposal name does not match its id")
        target = self.config_dir / ("modes" if kind == "mode" else "routines") / f"{name}.json"
        if target.exists():
            raise ValueError(f"{kind} '{name}' already exists")
        self._write_atomic(target, obj.model_dump_json(indent=2))
        path.unlink()
        self.load()
        if self._scheduler is not None:
            self.register_routines(self._scheduler)
        log.info("modes.approved", proposal=proposal_id)
        return {"approved": proposal_id, "kind": kind, "name": name}

    def reject(self, proposal_id: str) -> dict:
        path, _, _ = self._proposal_path(proposal_id)
        path.unlink()
        log.info("modes.rejected", proposal=proposal_id)
        return {"rejected": proposal_id}


# ── Singleton ──────────────────────────────────────────────────────────────────
_engine: ModesEngine | None = None


def get_engine() -> ModesEngine:
    global _engine
    if _engine is None:
        _engine = ModesEngine()
        _engine.load()
    return _engine
