"""Exotel AgentStream WebSocket protocol models and serialization helpers."""

from __future__ import annotations

import base64
from typing import Any, Literal, Union
from pydantic import BaseModel, ConfigDict, Field


class MediaFormat(BaseModel):
    """Audio format negotiated in the Exotel `start` event."""

    encoding: str = "audio/x-raw"
    sample_rate: Union[int, str] = "8000"
    bit_rate: Union[int, str] = "16"

    def sample_rate_hz(self, default: int = 8000) -> int:
        """Parse sample rate to an integer Hz value."""
        try:
            return int(self.sample_rate)
        except (TypeError, ValueError):
            return default


class ConnectedEvent(BaseModel):
    """Initial handshake event sent when the WebSocket connects."""

    event: Literal["connected"] = "connected"
    protocol: str = "CallStream"
    version: str = "1.0.0"


class StartMetadata(BaseModel):
    """Call metadata nested inside the `start` event."""

    model_config = ConfigDict(populate_by_name=True)

    stream_sid: str
    call_sid: str
    account_sid: str = ""
    from_number: str = Field(default="", alias="from")
    to_number: str = Field(default="", alias="to")
    direction: str = "inbound"
    custom_parameters: dict[str, Any] = Field(default_factory=dict)
    media_format: MediaFormat = Field(default_factory=MediaFormat)


class StartEvent(BaseModel):
    """Stream start event carrying call SID, phone numbers, and audio format."""

    event: Literal["start"] = "start"
    sequence_number: Union[int, str] = "1"
    stream_sid: str
    start: StartMetadata


class MediaPayload(BaseModel):
    """Media frame payload containing base64-encoded 16-bit mono PCM audio."""

    track: str = "inbound"
    chunk: Union[int, str] = 1
    timestamp: Union[int, str] = "0"
    payload: str

    def decode_pcm(self) -> bytes:
        """Decode the base64 audio payload into raw PCM bytes."""
        return base64.b64decode(self.payload, validate=True)


class MediaEvent(BaseModel):
    """Inbound or outbound audio chunk event."""

    event: Literal["media"] = "media"
    sequence_number: Union[int, str] = "2"
    stream_sid: str
    media: MediaPayload


class StopMetadata(BaseModel):
    """Metadata nested inside the `stop` event."""

    call_sid: str = ""
    account_sid: str = ""
    reason: str = "callended"


class StopEvent(BaseModel):
    """Stream termination event."""

    event: Literal["stop"] = "stop"
    sequence_number: Union[int, str] = "3"
    stream_sid: str
    stop: StopMetadata = Field(default_factory=StopMetadata)


class DtmfPayload(BaseModel):
    """DTMF keypad digit payload."""

    digit: str
    duration: Union[int, str] = "160"


class DtmfEvent(BaseModel):
    """Caller DTMF keypress event."""

    event: Literal["dtmf"] = "dtmf"
    sequence_number: Union[int, str] = "0"
    stream_sid: str
    dtmf: DtmfPayload


class MarkPayload(BaseModel):
    """Playback milestone label."""

    name: str


class MarkEvent(BaseModel):
    """Audio playback milestone event."""

    event: Literal["mark"] = "mark"
    stream_sid: str
    mark: MarkPayload


class ClearEvent(BaseModel):
    """Audio buffer flush / barge-in control event."""

    event: Literal["clear"] = "clear"
    stream_sid: str


ExotelEvent = Union[
    ConnectedEvent,
    StartEvent,
    MediaEvent,
    StopEvent,
    DtmfEvent,
    MarkEvent,
    ClearEvent,
]

_EVENT_MODELS: dict[str, type[BaseModel]] = {
    "connected": ConnectedEvent,
    "start": StartEvent,
    "media": MediaEvent,
    "stop": StopEvent,
    "dtmf": DtmfEvent,
    "mark": MarkEvent,
    "clear": ClearEvent,
}


def parse_exotel_event(raw: dict[str, Any]) -> ExotelEvent:
    """Validate and parse a JSON dict into a typed Exotel AgentStream event."""
    event_type = raw.get("event")
    model = _EVENT_MODELS.get(str(event_type))
    if model is None:
        raise ValueError(f"Unsupported Exotel event type: {event_type!r}")
    return model.model_validate(raw)  # type: ignore[return-value]


def encode_pcm_chunk(pcm_bytes: bytes) -> str:
    """Base64-encode raw 16-bit mono PCM bytes for an Exotel `media` payload."""
    return base64.b64encode(pcm_bytes).decode("ascii")
