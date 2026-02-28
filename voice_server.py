"""
OpenClaw voice gateway.

Phase 1 exposes a stable HTTP bridge for Siri Shortcuts.
Phase 2 adds a WebSocket endpoint for the native iOS voice client.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, List, Optional

from fastapi import FastAPI, Header, WebSocket, WebSocketDisconnect, status
from fastapi.responses import JSONResponse
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
import websockets


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("openclaw-voice-gateway")

SERVICE_NAME = "openclaw-voice-gateway"
DEFAULT_PORT = 8877

# Session rotation: maps stable alias (e.g. "siri-main") → active session ID
# Persisted to disk so resets survive server restarts
SESSION_MAP_PATH = os.path.join(os.path.dirname(__file__), ".session_map.json")
RESET_PHRASES = {"reset session", "reset context", "new session", "clear context", "start over"}


def _load_session_map() -> dict[str, str]:
    try:
        with open(SESSION_MAP_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_session_map(m: dict[str, str]) -> None:
    with open(SESSION_MAP_PATH, "w") as f:
        json.dump(m, f)


def resolve_session_id(alias: str) -> str:
    """Return the active session ID for a given alias."""
    m = _load_session_map()
    return m.get(alias, alias)


def rotate_session_id(alias: str) -> str:
    """Generate a new session ID for the alias, persist it, return the new ID."""
    new_id = f"{alias}-{int(time.time())}"
    m = _load_session_map()
    m[alias] = new_id
    _save_session_map(m)
    logger.info("session_rotated alias=%s new_id=%s", alias, new_id)
    return new_id


class ConfigurationError(RuntimeError):
    """Raised when required runtime configuration is missing."""


class UpstreamGatewayError(RuntimeError):
    """Raised when the local OpenClaw gateway cannot satisfy a request."""

    def __init__(self, code: str, message: str, status_code: int):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class Settings:
    voice_secret: str
    gateway_url: str
    gateway_token: str
    port: int = DEFAULT_PORT

    @classmethod
    def from_env(cls) -> "Settings":
        required = ("VOICE_SECRET", "GATEWAY_URL", "GATEWAY_TOKEN")
        missing = [key for key in required if not os.environ.get(key)]
        if missing:
            missing_list = ", ".join(missing)
            raise ConfigurationError(
                f"Missing required environment variables for {SERVICE_NAME}: {missing_list}"
            )

        port_value = os.environ.get("PORT", str(DEFAULT_PORT))
        try:
            port = int(port_value)
        except ValueError as exc:
            raise ConfigurationError(f"PORT must be an integer, got {port_value!r}") from exc

        return cls(
            voice_secret=os.environ["VOICE_SECRET"],
            gateway_url=os.environ["GATEWAY_URL"],
            gateway_token=os.environ["GATEWAY_TOKEN"],
            port=port,
        )


class ChatRequest(BaseModel):
    text: str = Field(..., min_length=1)
    session_id: str = "siri-main"
    client: str = "siri-shortcut"


class ChatResponse(BaseModel):
    reply: str
    session_id: str
    trace_id: str


class ErrorPayload(BaseModel):
    code: str
    message: str
    trace_id: str


class ErrorResponse(BaseModel):
    error: ErrorPayload


class HealthResponse(BaseModel):
    ok: bool
    service: str
    openclaw_gateway: str


def build_error_response(
    status_code: int,
    code: str,
    message: str,
    trace_id: str,
) -> JSONResponse:
    payload = ErrorResponse(
        error=ErrorPayload(code=code, message=message, trace_id=trace_id)
    )
    if hasattr(payload, "model_dump"):
        return JSONResponse(status_code=status_code, content=payload.model_dump())
    return JSONResponse(status_code=status_code, content=payload.dict())


def extract_text_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                if text:
                    parts.append(str(text))
        return " ".join(parts).strip()
    if isinstance(content, dict):
        text = content.get("text", "")
        return str(text).strip()
    return ""


class VoiceGateway:
    def __init__(self, settings: Settings):
        self.settings = settings

    async def is_gateway_reachable(self) -> bool:
        try:
            async with websockets.connect(
                self.settings.gateway_url,
                open_timeout=3,
                close_timeout=1,
            ):
                return True
        except Exception:
            return False

    async def send_chat(
        self,
        text: str,
        session_id: str,
        client: str,
        trace_id: str,
    ) -> str:
        msg_id = uuid.uuid4().hex[:8]
        idempotency_key = str(uuid.uuid4())
        session_key = f"voice-{session_id}"

        try:
            async with websockets.connect(
                self.settings.gateway_url,
                open_timeout=10,
                close_timeout=1,
            ) as ws:
                await self._await_connect_ack(ws, msg_id)

                send_frame = {
                    "type": "req",
                    "id": msg_id,
                    "method": "chat.send",
                    "params": {
                        "sessionKey": session_key,
                        "message": text,
                        "idempotencyKey": idempotency_key,
                        "deliver": False,
                    },
                }
                await ws.send(json.dumps(send_frame))
                logger.info(
                    "chat_upstream_send trace_id=%s session_id=%s client=%s text=%s",
                    trace_id,
                    session_id,
                    client,
                    text[:120],
                )

                return await self._await_chat_reply(
                    ws,
                    msg_id,
                    session_id,
                    trace_id,
                    session_key,
                )
        except UpstreamGatewayError:
            raise
        except (OSError, websockets.WebSocketException) as exc:
            raise UpstreamGatewayError(
                "gateway_unreachable",
                "The local OpenClaw gateway is unreachable.",
                503,
            ) from exc
        except Exception as exc:
            raise UpstreamGatewayError(
                "gateway_failure",
                "The local OpenClaw gateway returned an unexpected error.",
                502,
            ) from exc

    async def _await_connect_ack(self, ws: Any, msg_id: str) -> None:
        connect = {
            "type": "req",
            "id": f"{msg_id}-conn",
            "method": "connect",
            "params": {
                "minProtocol": 1,
                "maxProtocol": 3,
                "client": {
                    "id": "cli",
                    "version": "1.0.0",
                    "platform": "python",
                    "mode": "cli",
                },
                "auth": {"token": self.settings.gateway_token},
                "role": "operator",
                "scopes": ["operator.admin"],
            },
        }

        raw = await asyncio.wait_for(ws.recv(), timeout=5)
        try:
            frame = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise UpstreamGatewayError(
                "gateway_protocol_error",
                "The local OpenClaw gateway sent an invalid handshake frame.",
                502,
            ) from exc

        if frame.get("event") != "connect.challenge":
            raise UpstreamGatewayError(
                "gateway_protocol_error",
                "The local OpenClaw gateway did not issue a connect challenge.",
                502,
            )

        await ws.send(json.dumps(connect))

        deadline = asyncio.get_running_loop().time() + 8
        while asyncio.get_running_loop().time() < deadline:
            raw = await asyncio.wait_for(ws.recv(), timeout=5)
            try:
                frame = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                continue

            if frame.get("type") == "res" and frame.get("id") == f"{msg_id}-conn":
                if frame.get("ok") is True:
                    return
                raise UpstreamGatewayError(
                    "gateway_auth_failed",
                    "The local OpenClaw gateway rejected the configured gateway token.",
                    502,
                )

            if frame.get("event") in {"connect.ok", "connected"}:
                return

        raise UpstreamGatewayError(
            "gateway_timeout",
            "The local OpenClaw gateway timed out during connection setup.",
            504,
        )

    async def _await_chat_reply(
        self,
        ws: Any,
        msg_id: str,
        session_id: str,
        trace_id: str,
        session_key: str,
    ) -> str:
        expected_run_id: Optional[str] = None
        deadline = asyncio.get_running_loop().time() + 45
        while asyncio.get_running_loop().time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=30)
            except asyncio.TimeoutError as exc:
                raise UpstreamGatewayError(
                    "gateway_timeout",
                    "OpenClaw did not return a response before the timeout expired.",
                    504,
                ) from exc

            try:
                frame = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                continue

            # DEBUG: log every frame type so we can inspect gateway payload shape
            logger.debug(
                "ws_frame trace_id=%s type=%r event=%r id=%r payload_keys=%r",
                trace_id,
                frame.get("type"),
                frame.get("event"),
                frame.get("id"),
                list(frame.get("payload", {}).keys()) if isinstance(frame.get("payload"), dict) else None,
            )

            if frame.get("type") == "res" and frame.get("id") == msg_id:
                if frame.get("ok") is False:
                    raise UpstreamGatewayError(
                        "gateway_rejected_request",
                        "The local OpenClaw gateway rejected the chat request.",
                        502,
                    )

                run_id = frame.get("payload", {}).get("runId")
                if isinstance(run_id, str) and run_id:
                    expected_run_id = run_id
                    logger.info(
                        "ws_run_id trace_id=%s msg_id=%s run_id=%s session_key=%s",
                        trace_id,
                        msg_id,
                        run_id,
                        session_key,
                    )
                continue

            if frame.get("event") != "chat":
                continue

            payload = frame.get("payload", {})

            # DEBUG: log full chat event payload shape (excluding message content)
            logger.info(
                "ws_chat_event trace_id=%s state=%r role=%r runId=%r sessionKey=%r expected_run_id=%r expected_session_key=%r match=%r",
                trace_id,
                payload.get("state"),
                payload.get("message", {}).get("role"),
                payload.get("runId"),
                payload.get("sessionKey"),
                expected_run_id,
                session_key,
                self._payload_matches_request(payload, expected_run_id, session_key),
            )

            message = payload.get("message", {})
            if payload.get("state") != "final" or message.get("role") != "assistant":
                continue

            if not self._payload_matches_request(payload, expected_run_id, session_key):
                continue

            content = extract_text_content(message.get("content", ""))
            if content:
                logger.info(
                    "chat_upstream_reply trace_id=%s session_id=%s text=%s",
                    trace_id,
                    session_id,
                    content[:160],
                )
                return content

        raise UpstreamGatewayError(
            "gateway_timeout",
            "OpenClaw did not return a response before the timeout expired.",
            504,
        )

    @staticmethod
    def _payload_matches_request(
        payload: dict[str, Any],
        expected_run_id: Optional[str],
        expected_session_key: str,
    ) -> bool:
        payload_run_id = payload.get("runId")
        if expected_run_id:
            return payload_run_id == expected_run_id

        payload_session_key = payload.get("sessionKey")
        if not isinstance(payload_session_key, str):
            return False

        return payload_session_key == expected_session_key or payload_session_key.endswith(
            f":{expected_session_key}"
        )


def get_voice_gateway(app: FastAPI) -> VoiceGateway:
    gateway = getattr(app.state, "voice_gateway", None)
    if gateway is None:
        gateway = VoiceGateway(Settings.from_env())
        app.state.voice_gateway = gateway
    return gateway


def create_app(
    settings: Optional[Settings] = None,
    gateway: Optional[VoiceGateway] = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(inner_app: FastAPI):
        get_voice_gateway(inner_app)
        yield

    app = FastAPI(title=SERVICE_NAME, lifespan=lifespan)

    if gateway is not None:
        app.state.voice_gateway = gateway
    elif settings is not None:
        app.state.voice_gateway = VoiceGateway(settings)

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        voice_gateway = get_voice_gateway(app)
        reachable = await voice_gateway.is_gateway_reachable()
        return HealthResponse(
            ok=True,
            service=SERVICE_NAME,
            openclaw_gateway="reachable" if reachable else "unreachable",
        )

    async def handle_chat(
        req: ChatRequest,
        x_voice_secret: Optional[str],
    ) -> Any:
        voice_gateway = get_voice_gateway(app)
        trace_id = uuid.uuid4().hex[:12]
        started_at = time.perf_counter()

        if x_voice_secret != voice_gateway.settings.voice_secret:
            logger.warning("chat_unauthorized trace_id=%s session_id=%s", trace_id, req.session_id)
            return build_error_response(
                401,
                "unauthorized",
                "The x-voice-secret header is missing or invalid.",
                trace_id,
            )

        # Check for reset command
        normalized = req.text.strip().lower().rstrip(".")
        if normalized in RESET_PHRASES:
            rotate_session_id(req.session_id)
            return ChatResponse(
                reply="Done! Fresh session started. What's on your mind?",
                session_id=req.session_id,
                trace_id=trace_id,
            )

        # Resolve alias → active session ID
        active_session_id = resolve_session_id(req.session_id)

        try:
            reply = await voice_gateway.send_chat(
                req.text.strip(),
                active_session_id,
                req.client,
                trace_id,
            )
        except UpstreamGatewayError as exc:
            latency_ms = int((time.perf_counter() - started_at) * 1000)
            logger.error(
                "chat_failed trace_id=%s session_id=%s code=%s latency_ms=%s",
                trace_id,
                req.session_id,
                exc.code,
                latency_ms,
            )
            return build_error_response(exc.status_code, exc.code, exc.message, trace_id)

        latency_ms = int((time.perf_counter() - started_at) * 1000)
        logger.info(
            "chat_ok trace_id=%s session_id=%s client=%s latency_ms=%s",
            trace_id,
            req.session_id,
            req.client,
            latency_ms,
        )
        return ChatResponse(reply=reply, session_id=req.session_id, trace_id=trace_id)

    @app.post("/v1/chat", response_model=ChatResponse, responses={401: {"model": ErrorResponse}})
    async def chat_v1(
        req: ChatRequest,
        x_voice_secret: Optional[str] = Header(None),
    ) -> Any:
        return await handle_chat(req, x_voice_secret)

    @app.post("/chat", response_model=ChatResponse, responses={401: {"model": ErrorResponse}})
    async def chat_legacy(
        req: ChatRequest,
        x_voice_secret: Optional[str] = Header(None),
    ) -> Any:
        return await handle_chat(req, x_voice_secret)

    @app.post(
        "/v1/chat/plain",
        response_class=PlainTextResponse,
        responses={401: {"model": ErrorResponse}},
    )
    async def chat_plain_v1(
        req: ChatRequest,
        x_voice_secret: Optional[str] = Header(None),
    ) -> Any:
        result = await handle_chat(req, x_voice_secret)
        if isinstance(result, JSONResponse):
            return result
        return PlainTextResponse(result.reply)

    @app.post(
        "/chat/plain",
        response_class=PlainTextResponse,
        responses={401: {"model": ErrorResponse}},
    )
    async def chat_plain_legacy(
        req: ChatRequest,
        x_voice_secret: Optional[str] = Header(None),
    ) -> Any:
        result = await handle_chat(req, x_voice_secret)
        if isinstance(result, JSONResponse):
            return result
        return PlainTextResponse(result.reply)

    @app.websocket("/v1/stream")
    async def stream_voice(websocket: WebSocket) -> None:
        voice_gateway = get_voice_gateway(app)
        session_id = websocket.query_params.get("session_id") or "ios-live"
        trace_id = uuid.uuid4().hex[:12]

        if websocket.headers.get("x-voice-secret") != voice_gateway.settings.voice_secret:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        await websocket.accept()

        async def send_event(event_type: str, **payload: Any) -> None:
            frame = {"type": event_type, "session_id": session_id, "trace_id": trace_id}
            frame.update(payload)
            await websocket.send_json(frame)

        await send_event("ready", message="Voice stream connected.")

        try:
            while True:
                try:
                    frame = await websocket.receive_json()
                except ValueError:
                    await send_event(
                        "error",
                        code="invalid_json",
                        message="Expected a JSON message.",
                    )
                    continue

                message_type = frame.get("type")

                if message_type == "start_session":
                    requested = frame.get("session_id")
                    if isinstance(requested, str) and requested.strip():
                        session_id = requested.strip()
                    await send_event("ready", message="Voice session active.")
                    continue

                if message_type == "audio_chunk":
                    await send_event(
                        "error",
                        code="audio_chunk_not_supported",
                        message="This bridge currently accepts text_input events only.",
                    )
                    continue

                if message_type == "end_user_turn":
                    await send_event("assistant_end_turn")
                    continue

                if message_type == "stop_session":
                    await send_event("session_closed", reason="client_requested_stop")
                    await websocket.close()
                    return

                if message_type != "text_input":
                    await send_event(
                        "error",
                        code="unsupported_message_type",
                        message="Unsupported stream event type.",
                    )
                    continue

                text = str(frame.get("text", "")).strip()
                if not text:
                    await send_event(
                        "error",
                        code="missing_text",
                        message="text_input requires a non-empty text field.",
                    )
                    continue

                await send_event("partial_transcript", text=text, final=True)

                try:
                    reply = await voice_gateway.send_chat(text, session_id, "ios-voice", trace_id)
                except UpstreamGatewayError as exc:
                    await send_event("error", code=exc.code, message=exc.message)
                    continue

                await send_event("assistant_text", text=reply)
                await send_event("assistant_end_turn")
        except WebSocketDisconnect:
            logger.info("stream_disconnected trace_id=%s session_id=%s", trace_id, session_id)

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    config = Settings.from_env()
    uvicorn.run(app, host="0.0.0.0", port=config.port)
