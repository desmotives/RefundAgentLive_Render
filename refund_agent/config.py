"""Settings, read from environment variables (optionally from a .env file)."""
import os
from dataclasses import dataclass
from pathlib import Path


def load_env_file(path=".env"):
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Settings:
    db_path: str = "data/refund_agent.sqlite"
    checkpoint_path: str = "data/langgraph_checkpoints.sqlite"
    engine: str = "auto"                  # auto | langgraph | builtin
    max_attempts: int = 3                 # total attempts per node (1 initial + 2 retries)
    backoff_seconds: tuple = (2.0, 4.0)   # wait before retry 1 and retry 2
    jitter_seconds: float = 0.5           # random 0..jitter added to each wait
    reviewer_host: str = "127.0.0.1"
    reviewer_port: int = 5000

    @classmethod
    def from_env(cls):
        load_env_file()
        e = os.environ.get
        return cls(
            db_path=e("REFUND_DB_PATH", cls.db_path),
            checkpoint_path=e("REFUND_CHECKPOINT_PATH", cls.checkpoint_path),
            engine=e("REFUND_ENGINE", cls.engine),
            max_attempts=int(e("REFUND_MAX_ATTEMPTS", cls.max_attempts)),
            jitter_seconds=float(e("REFUND_JITTER_SECONDS", cls.jitter_seconds)),
            reviewer_host=e("REVIEWER_HOST", cls.reviewer_host),
            reviewer_port=int(e("REVIEWER_PORT", cls.reviewer_port)),
        )
