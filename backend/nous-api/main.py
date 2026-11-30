"""
nous-api — main entry point
Orchestration brain for the Nous local-first AI home system.

Binds exclusively to the Tailscale interface. Will not start if the
configured NOUS_BIND_HOST is not available on the machine.
"""

import os
import socket
import sys
from contextlib import asynccontextmanager

import structlog
import uvicorn
from dotenv import load_dotenv
from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware

from agent import NousAgent
from auth import auth_router, get_current_user, verify_api_key
from modes import get_engine
from proactive import ProactiveWorker, get_scheduler
from schemas import (
    ChatRequest,
    ChatResponse,
    MemoryQueryRequest,
    MemoryWriteRequest,
    MobileRequest,
    StatusResponse,
    VoiceResponse,
)

load_dotenv()

# ── Structured logging ─────────────────────────────────────────────────────────
structlog.configure(
    processors=[
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.stdlib.add_log_level,
        structlog.processors.JSONRenderer(),
    ]
)
log = structlog.get_logger("nous.main")

# ── Lazy-loaded models (voice / vision) ────────────────────────────────────────
_whisper_model = None
_moondream_model = None


def _get_whisper():
    global _whisper_model
    if _whisper_model is None:
        from faster_whisper import WhisperModel
        log.info("whisper.loading", model="tiny")
        _whisper_model = WhisperModel("tiny", device="cpu", compute_type="int8")
        log.info("whisper.ready")
    return _whisper_model


def _get_moondream():
    """Return the Ollama host — moondream runs via Ollama, no local model load needed."""
    return os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434")

# ── Tailscale bind guard ───────────────────────────────────────────────────────
BIND_HOST = os.getenv("NOUS_BIND_HOST", "")
BIND_PORT = int(os.getenv("NOUS_BIND_PORT", "8080"))


def _assert_tailscale_interface() -> None:
    """
    Refuse to start if NOUS_BIND_HOST is not a local interface address.
    This prevents silent fallback to 0.0.0.0 if Tailscale is down.
    """
    if not BIND_HOST:
        log.error("startup.failed", reason="NOUS_BIND_HOST not set in environment")
        sys.exit(1)

    # Enumerate all local interface IPs
    local_ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            local_ips.add(info[4][0])
        # Also grab IPs bound to all interfaces via a quick connect trick
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            local_ips.add(s.getsockname()[0])
    except OSError:
        pass

    # Accept loopback for local dev, Tailscale (100.x.x.x), and explicitly set addresses
    tailscale_range = BIND_HOST.startswith("100.")
    is_loopback = BIND_HOST in ("127.0.0.1", "::1", "localhost")

    if not (tailscale_range or is_loopback or BIND_HOST in local_ips):
        log.error(
            "startup.failed",
            reason=f"NOUS_BIND_HOST={BIND_HOST} is not a local interface — Tailscale may not be up",
        )
        sys.exit(1)

    log.info("startup.bind_verified", host=BIND_HOST, port=BIND_PORT)


# ── Application lifespan ───────────────────────────────────────────────────────
agent: NousAgent | None = None
proactive_worker: ProactiveWorker | None = None
modes_engine = get_engine()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global agent, proactive_worker

    _assert_tailscale_interface()

    log.info("startup.initialising_agent")
    agent = NousAgent()
    await agent.initialise()

    log.info("startup.starting_proactive_worker")
    proactive_worker = ProactiveWorker(agent=agent)
    await proactive_worker.start()

    log.info("startup.loading_modes")
    modes_engine.agent = agent
    modes_engine.load()
    modes_engine.register_routines(get_scheduler())

    log.info("startup.ready", host=BIND_HOST, port=BIND_PORT)
    yield

    # ── Shutdown ──
    log.info("shutdown.stopping_proactive_worker")
    await proactive_worker.stop()
    log.info("shutdown.complete")


# ── FastAPI app ────────────────────────────────────────────────────────────────
app = FastAPI(
    title="nous-api",
    description="Orchestration brain for the Nous local-first AI home system",
    version="0.1.0",
    # Disable docs on non-loopback in production — only expose locally
    docs_url="/docs" if BIND_HOST in ("127.0.0.1", "localhost") else None,
    redoc_url=None,
    lifespan=lifespan,
)

# CORS: allow only the Nous web interface and mobile app origins
# In production, replace with your actual Tailscale hostnames / IPs
_ALLOWED_ORIGINS = [
    f"http://{BIND_HOST}:3000",   # SvelteKit dev
    f"https://{BIND_HOST}:3000",
    "http://localhost:3000",       # local dev only
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)

# ── Routers ────────────────────────────────────────────────────────────────────
app.include_router(auth_router)   # POST /auth/token


# ── Dependency: authenticated user (JWT or API key) ───────────────────────────
async def authenticated(
    jwt_user: str | None = Depends(get_current_user),
    api_key_valid: bool = Depends(verify_api_key),
) -> str:
    """Accept either a valid JWT or a valid API key."""
    if jwt_user:
        return jwt_user
    if api_key_valid:
        return "service"
    raise HTTPException(status_code=401, detail="Not authenticated")


# ── Health / status ────────────────────────────────────────────────────────────
@app.get("/status", response_model=StatusResponse, tags=["system"])
async def status():
    """
    Public health check — no auth required.
    Returns service availability for each backend component.
    """
    if agent is None:
        raise HTTPException(status_code=503, detail="Agent not initialised")
    return await agent.get_status()


# ── Chat ───────────────────────────────────────────────────────────────────────
@app.post("/chat", response_model=ChatResponse, tags=["interaction"])
async def chat(
    request: ChatRequest,
    user: str = Depends(authenticated),
):
    """
    Main text chat endpoint. Input is sanitised, passed through the
    hallucination guard, then routed to the LangGraph agent.
    """
    if agent is None or agent.agent is None:
        raise HTTPException(status_code=503, detail="Agent not ready — Ollama may still be starting up") from None
    log.info("chat.request", user=user, message_len=len(request.message))
    try:
        response = await agent.chat(user=user, message=request.message, session_id=request.session_id)
    except Exception as exc:
        log.error("chat.agent_error", error=str(exc))
        raise HTTPException(
            status_code=503,
            detail="Agent error — Ollama may have crashed or run out of memory",
        ) from exc
    log.info("chat.response", user=user, confidence=response.confidence)
    return response

async def _piper_tts(piper_host: str, text: str) -> str:
    """Synthesise `text` via a Wyoming Piper server. Returns a WAV data URI."""
    import asyncio
    import base64
    import io
    import wave
    from urllib.parse import urlparse

    from wyoming.audio import AudioChunk
    from wyoming.client import AsyncTcpClient
    from wyoming.tts import Synthesize

    u = urlparse(piper_host if "//" in piper_host else f"tcp://{piper_host}")
    host, port = u.hostname or "127.0.0.1", u.port or 10200

    pcm, fmt = bytearray(), None
    async with AsyncTcpClient(host, port) as client:
        await client.write_event(Synthesize(text=text).event())
        while True:
            event = await asyncio.wait_for(client.read_event(), timeout=30)
            if event is None:
                break
            if AudioChunk.is_type(event.type):
                chunk = AudioChunk.from_event(event)
                fmt = fmt or (chunk.rate, chunk.width, chunk.channels)
                pcm.extend(chunk.audio)
            elif event.type == "audio-stop":
                break
    if not pcm or fmt is None:
        raise RuntimeError("Piper returned no audio")

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setframerate(fmt[0])
        w.setsampwidth(fmt[1])
        w.setnchannels(fmt[2])
        w.writeframes(bytes(pcm))
    return "data:audio/wav;base64," + base64.b64encode(buf.getvalue()).decode()

# ── Voice ──────────────────────────────────────────────────────────────────────
@app.post("/voice", response_model=VoiceResponse, tags=["interaction"])
async def voice(
    audio: UploadFile = File(..., description="Audio file (wav/mp3/ogg/webm)"),  # noqa: B008
    session_id: str | None = Form(None),
    user: str = Depends(authenticated),
):
    """
    Accepts audio (multipart) → Faster-Whisper STT → agent → text response.
    Piper TTS (Wyoming protocol) synthesises the reply; audio_url is null if Piper is down.
    """
    if agent is None or agent.agent is None:
        raise HTTPException(status_code=503, detail="Agent not ready")

    import pathlib as _pl
    import tempfile
    suffix = _pl.Path(audio.filename or "audio.wav").suffix or ".wav"
    audio_bytes = await audio.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio file")

    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(audio_bytes)
        tmp_path = tmp.name

    try:
        whisper = _get_whisper()
        segments, _ = whisper.transcribe(tmp_path, beam_size=1, language="en")
        transcript = " ".join(s.text.strip() for s in segments).strip()
    except Exception as exc:
        log.error("voice.transcribe_failed", error=str(exc))
        raise HTTPException(status_code=500, detail=f"Transcription failed: {exc}") from exc
    finally:
        import os as _os
        _os.unlink(tmp_path)

    if not transcript:
        raise HTTPException(status_code=422, detail="Could not transcribe audio — try a clearer recording")

    log.info("voice.transcribed", user=user, transcript_len=len(transcript))

    try:
        chat_response = await agent.chat(user=user, message=transcript, session_id=session_id)
    except Exception as exc:
        log.error("voice.agent_error", error=str(exc))
        raise HTTPException(status_code=503, detail="Agent error") from exc

    # ── Piper TTS (optional, Wyoming protocol) ────────────────────────────────
    # rhasspy/wyoming-piper speaks Wyoming over raw TCP (no HTTP API), so use the
    # wyoming client. Returns a WAV data URI. Fails gracefully: if Piper is down,
    # audio_url is null and the text response is still returned.
    audio_url: str | None = None
    piper_host = os.getenv("PIPER_HOST", "")
    if piper_host and chat_response.response:
        try:
            audio_url = await _piper_tts(piper_host, chat_response.response)
            log.info("voice.tts_ok", user=user)
        except Exception as _exc:
            log.warning("voice.tts_unavailable", error=str(_exc))

    return VoiceResponse(
        transcript=transcript,
        response=chat_response.response,
        audio_url=audio_url,
        session_id=chat_response.session_id,
        confidence=chat_response.confidence,
    )


# ── Mobile ─────────────────────────────────────────────────────────────────────
@app.post("/mobile", response_model=ChatResponse, tags=["interaction"])
async def mobile(
    request: MobileRequest,
    user: str = Depends(authenticated),
):
    """
    Mobile app endpoint — same as /chat but accepts device context
    (location, battery, foreground app) for proactive awareness.
    """
    if agent is None or agent.agent is None:
        raise HTTPException(status_code=503, detail="Agent not ready — Ollama may still be starting up")
    log.info("mobile.request", user=user, device=request.device_id)
    try:
        response = await agent.chat(
            user=user,
            message=request.message,
            session_id=request.session_id,
            context=request.device_context,
        )
    except Exception as exc:
        log.error("mobile.agent_error", error=str(exc))
        raise HTTPException(
            status_code=503,
            detail="Agent error — Ollama may have crashed or run out of memory",
        ) from exc
    return response


# ── Vision ─────────────────────────────────────────────────────────────────────
@app.post("/vision", response_model=ChatResponse, tags=["interaction"])
async def vision(
    image: UploadFile = File(..., description="Image file (jpg/png/webp)"),  # noqa: B008
    question: str = Form("Describe what you see in this image."),
    session_id: str | None = Form(None),
    user: str = Depends(authenticated),
):
    """
    Accepts an image (multipart) → Moondream2 caption → agent response.
    """
    if agent is None or agent.agent is None:
        raise HTTPException(status_code=503, detail="Agent not ready")

    image_bytes = await image.read()
    if not image_bytes:
        raise HTTPException(status_code=400, detail="Empty image file")

    try:
        import base64

        import httpx
        b64 = base64.b64encode(image_bytes).decode()
        ollama_host = _get_moondream()
        payload = {
            "model": "moondream",
            "prompt": question,
            "images": [b64],
            "stream": False,
        }
        async with httpx.AsyncClient() as client:
            r = await client.post(f"{ollama_host}/api/generate", json=payload, timeout=60)
        r.raise_for_status()
        description = r.json().get("response", "").strip()
    except Exception as exc:
        log.error("vision.describe_failed", error=str(exc))
        raise HTTPException(status_code=500, detail=f"Vision analysis failed: {exc}") from exc

    log.info("vision.described", user=user, description_len=len(description))

    prompt = f"[Image description: {description}]\n\nUser question: {question}"
    try:
        response = await agent.chat(user=user, message=prompt, session_id=session_id)
    except Exception as exc:
        log.error("vision.agent_error", error=str(exc))
        raise HTTPException(status_code=503, detail="Agent error") from exc

    return response


# ── Memory ─────────────────────────────────────────────────────────────────────
@app.get("/memory", tags=["memory"])
async def memory_query(
    request: MemoryQueryRequest = Depends(),
    user: str = Depends(authenticated),
):
    """Query Nous memory (ChromaDB + pgvector) by semantic search."""
    log.info("memory.query", user=user, query=request.query)
    return await agent.memory_query(query=request.query, limit=request.limit)


@app.post("/memory", tags=["memory"])
async def memory_write(
    request: MemoryWriteRequest,
    user: str = Depends(authenticated),
):
    """Write a fact or interaction to Nous memory."""
    log.info("memory.write", user=user, content_len=len(request.content))
    return await agent.memory_write(content=request.content, metadata=request.metadata)


# ── Modes, routines & events ───────────────────────────────────────────────────
def _modes_http(exc: Exception) -> HTTPException:
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc.args[0]) if exc.args else "Not found")
    return HTTPException(status_code=422, detail=str(exc)[:500])


@app.get("/modes", tags=["modes"])
async def modes_snapshot(user: str = Depends(authenticated)):
    """Configured modes and routines, the active mode, and any config files that failed to load."""
    return modes_engine.snapshot()


@app.post("/modes/deactivate", tags=["modes"])
async def modes_deactivate(user: str = Depends(authenticated)):
    log.info("modes.deactivate_request", user=user)
    return await modes_engine.deactivate_mode(source=f"api:{user}")


@app.post("/modes/{name}/activate", tags=["modes"])
async def modes_activate(name: str, user: str = Depends(authenticated)):
    log.info("modes.activate_request", user=user, mode=name)
    try:
        return await modes_engine.activate_mode(name, source=f"api:{user}")
    except (LookupError, ValueError) as exc:
        raise _modes_http(exc) from exc


@app.post("/routines/{name}/run", tags=["modes"])
async def routines_run(name: str, user: str = Depends(authenticated)):
    """Run a routine now, ignoring its enabled flag, cooldown and DnD."""
    log.info("routines.run_request", user=user, routine=name)
    try:
        return await modes_engine.run_routine(name, source=f"api:{user}", force=True)
    except (LookupError, ValueError) as exc:
        raise _modes_http(exc) from exc


@app.post("/events/{event}", tags=["modes"])
async def events_fire(event: str, user: str = Depends(authenticated)):
    """
    Fire an event (e.g. presence_arrived). Home Assistant automations or the ESP32 satellite
    POST here; every enabled routine triggered by that event runs, honouring cooldown and DnD.
    """
    log.info("events.fired", user=user, event_name=event)
    try:
        return {"event": event, "routines": await modes_engine.fire_event(event, source=user)}
    except ValueError as exc:
        raise _modes_http(exc) from exc


@app.get("/outbox", tags=["modes"])
async def outbox(user: str = Depends(authenticated)):
    """The last 50 things Nous 'said' via modes/routines — for a speaker or the app to pick up."""
    return {"messages": list(modes_engine.outbox)}


@app.get("/proposals", tags=["modes"])
async def proposals_list(user: str = Depends(authenticated)):
    """Modes/routines Nous has drafted. Inert until approved."""
    return {"proposals": modes_engine.list_proposals()}


@app.post("/proposals/{proposal_id}/approve", tags=["modes"])
async def proposals_approve(proposal_id: str, user: str = Depends(authenticated)):
    log.info("proposals.approve", user=user, proposal=proposal_id)
    try:
        return modes_engine.approve(proposal_id)
    except (LookupError, ValueError) as exc:
        raise _modes_http(exc) from exc


@app.post("/proposals/{proposal_id}/reject", tags=["modes"])
async def proposals_reject(proposal_id: str, user: str = Depends(authenticated)):
    log.info("proposals.reject", user=user, proposal=proposal_id)
    try:
        return modes_engine.reject(proposal_id)
    except (LookupError, ValueError) as exc:
        raise _modes_http(exc) from exc


@app.post("/config/reload", tags=["modes"])
async def config_reload(user: str = Depends(authenticated)):
    """Re-read config/modes and config/routines after editing files by hand."""
    modes_engine.load()
    modes_engine.register_routines(get_scheduler())
    return modes_engine.snapshot()


# ── WebSocket stream ───────────────────────────────────────────────────────────
@app.websocket("/stream")
async def stream(websocket: WebSocket):
    """
    Streaming chat over WebSocket. Auth via query param: ?token=<jwt>
    Messages are streamed token-by-token from the LLM.
    """
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=4001, reason="Missing token")
        return

    # Validate JWT before accepting the connection
    from auth import decode_jwt
    user = decode_jwt(token)
    if not user:
        await websocket.close(code=4003, reason="Invalid token")
        return

    if agent is None or agent.agent is None:
        await websocket.close(code=1013, reason="Agent not ready — Ollama may still be starting up")
        return

    await websocket.accept()
    log.info("ws.connected", user=user)

    try:
        while True:
            data = await websocket.receive_text()
            async for chunk in agent.stream(user=user, message=data):
                await websocket.send_text(chunk)
    except WebSocketDisconnect:
        log.info("ws.disconnected", user=user)


# ── Entry point ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host=BIND_HOST,
        port=BIND_PORT,
        reload=False,          # never reload in production
        log_level=os.getenv("LOG_LEVEL", "info").lower(),
        # TLS: add ssl_keyfile / ssl_certfile here when you have certs
        # For Tailscale, the tunnel itself handles encryption — plain HTTP is fine on the TS interface
    )
