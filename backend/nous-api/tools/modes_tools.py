"""
nous-api — modes & routines tools for the agent.

The agent can list and activate modes (verified like any other action), and it can PROPOSE new
modes/routines. A proposal is only a file in config/proposed/ — it does nothing until the user
approves it (POST /proposals/{id}/approve). The agent has no tool to approve its own proposals.
"""

import json

import structlog
from langchain_core.tools import tool

from hallucination import verify_tool_call
from modes import get_engine

log = structlog.get_logger("nous.tools.modes")


def _blocked(verification) -> str:
    return json.dumps({
        "error": "Tool execution blocked by safety check",
        "reason": verification.reasoning,
        "score": verification.score,
    })


@tool
async def list_modes_and_routines() -> str:
    """
    List the configured modes (e.g. focus, sleep), routines, which mode is active, and any
    pending config errors. Call this before activating a mode so you use an exact name.
    """
    return json.dumps(get_engine().snapshot())


@tool
async def activate_mode(name: str, _user_message: str = "") -> str:
    """
    Activate a mode by exact name (e.g. "focus"). Runs the mode's configured actions
    (lights, notifications, ...) and switches off whichever mode was active before.

    Args:
        name: Exact mode name from list_modes_and_routines.
        _user_message: Original user message for intent verification.
    """
    engine = get_engine()
    verification = await verify_tool_call(
        user_message=_user_message or f"Activate mode {name}",
        tool_name="mode_activate",
        tool_params={"name": name},
    )
    if not verification.passed:
        return _blocked(verification)
    try:
        return json.dumps(await engine.activate_mode(name, source="agent"))
    except LookupError as exc:
        return json.dumps({"error": str(exc.args[0])})


@tool
async def deactivate_mode(_user_message: str = "") -> str:
    """
    Deactivate the currently active mode and run its clean-up actions (e.g. restore normal lighting).

    Args:
        _user_message: Original user message for intent verification.
    """
    verification = await verify_tool_call(
        user_message=_user_message or "Deactivate the current mode",
        tool_name="mode_deactivate",
        tool_params={},
    )
    if not verification.passed:
        return _blocked(verification)
    return json.dumps(await get_engine().deactivate_mode(source="agent"))


@tool
async def propose_mode_or_routine(kind: str, config_json: str) -> str:
    """
    Propose a NEW mode or routine for the user to approve. This only saves a draft — nothing
    runs or changes until the user approves it, so tell them it is waiting for approval.

    Args:
        kind: "mode" or "routine".
        config_json: A JSON object (as a string). Unknown fields are rejected.
          Mode:    {"name": "...", "description": "...", "dnd": false,
                    "on_activate": [<action>...], "on_deactivate": [<action>...]}
          Routine: {"name": "...", "description": "...", "enabled": true,
                    "trigger": <trigger>, "actions": [<action>...],
                    "cooldown_minutes": 0, "skip_if_dnd": false}
          name: lowercase letters, digits, "-" and "_" only (max 40), and not already in use.
          trigger: {"type":"time","at":"07:30","days":["mon","tue"]}  (days optional = every day)
                   | {"type":"event","event":"presence_arrived"} | {"type":"manual"}
          action:  {"type":"ha_service","domain":"light","service":"turn_on",
                    "entity_id":"light.desk","data":{"brightness_pct":30}}
                   | {"type":"say","text":"..."}
                   | {"type":"agent_prompt","prompt":"..."}
          ha_service domains allowed: light, switch, climate, media_player, cover, fan, scene,
          script, input_boolean, input_number, notify. NEVER lock. entity_id must belong to the
          domain. Use real entity_ids from ha_get_states — do not invent them.
          Text may use {time}, {weekday}, {date}.
    """
    try:
        return json.dumps(get_engine().propose(kind, config_json))
    except ValueError as exc:  # includes pydantic ValidationError
        return json.dumps({"error": str(exc)[:700]})
