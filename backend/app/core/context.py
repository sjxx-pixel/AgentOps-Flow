from dataclasses import dataclass
from typing import Literal

Role = Literal["viewer", "operator", "admin"]


@dataclass(frozen=True)
class Principal:
    id: str
    workspace_id: str
    display_name: str = ""
    machine: bool = False


@dataclass(frozen=True)
class AccessContext:
    principal: Principal
    workspace_id: str
    role: Role
    correlation_id: str
