from enum import StrEnum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel


class InteractionStatus(StrEnum):
    PENDING = "Pending"
    COMPLETED = "Completed"
    ERROR = "Error"
    STOPPED = "Stopped"


class MessageType(StrEnum):
    QUESTION = "Question"
    ANSWER = "Answer"
    INTERRUPTION = "Interruption"
    ERROR = "Error"


class UMMessage(BaseModel):
    content: str = ""
    steps: Optional[List[Dict[str, Any]]] = None
    metadata: Optional[Dict[str, Any]] = {}
    type: MessageType


class UMInteraction(BaseModel):
    """A turn as UM sends it in a conversation or a branch: its status and the type of each of its messages."""

    class Message(BaseModel):
        type: MessageType

    id: str
    status: InteractionStatus
    messages: List[Message] = []


__all__ = ["InteractionStatus", "MessageType", "UMInteraction", "UMMessage"]
