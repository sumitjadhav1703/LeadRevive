"""Messaging interface. Only a mock exists: no real WhatsApp/SMS traffic is ever sent."""

import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class SentMessage:
    channel: str
    destination: str
    body: str
    provider_msg_id: str


class MessagingProvider(Protocol):
    def send(self, *, channel: str, destination: str, body: str) -> str:
        """Deliver a message and return the provider message id."""
        ...


@dataclass
class MockWhatsApp:
    sent: deque[SentMessage] = field(default_factory=lambda: deque(maxlen=1000))

    def send(self, *, channel: str, destination: str, body: str) -> str:
        msg_id = f"mock_{uuid.uuid4().hex[:16]}"
        self.sent.append(SentMessage(channel, destination, body, msg_id))
        return msg_id


_messenger = MockWhatsApp()


def get_messenger() -> MessagingProvider:
    return _messenger
