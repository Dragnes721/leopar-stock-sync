from dataclasses import dataclass


@dataclass
class PushResult:
    ok: bool
    amount_pushed: int | None = None
    error: str | None = None
    external_id: int | None = None
    # True → outbox marks dead immediately (no exponential backoff retries).
    permanent: bool = False
