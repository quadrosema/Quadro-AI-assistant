from dataclasses import dataclass

@dataclass
class TurnStarted:
    request_id: str
    source: str
    text: str

@dataclass
class TurnQueued:
    request_id: str
    source: str

@dataclass
class NodeUpdate:
    request_id: str
    node: str
    content: str

@dataclass
class TurnResponse:
    request_id: str
    text: str
    is_tool_call: bool

@dataclass
class TurnEnded:
    request_id: str

@dataclass
class TurnError:
    request_id: str
    error: str
    interrupted: bool = False

# Forward-compatible placeholders — defined now, emitted starting Phase 2.
@dataclass
class TelemetrySnapshot:
    metrics: dict

@dataclass
class SystemStatus:
    state: str
    detail: str = ""

@dataclass
class TurnPhase:
    request_id: str
    phase: str
