from dataclasses import dataclass


@dataclass
class PullStats:
    remote_skus: int = 0
    baselined: int = 0
    applied: int = 0
    unchanged: int = 0
    missing_locally: int = 0
    skipped_pending_push: int = 0
