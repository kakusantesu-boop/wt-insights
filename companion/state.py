from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class StoredSession:
    client_session_id: str
    session_id: str
    viewer_url: str
    saved_at: str
    roster_revision: int = 0
    roster_hash: str | None = None


class LocalState:
    """Minimal crash recovery state; API credentials are never persisted."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.device_path = self.data_dir / "device.json"
        self.session_path = self.data_dir / "active_session.json"

    def _write_json(self, path: Path, value: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
        temporary.write_text(
            json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temporary.replace(path)

    def device_id(self) -> str:
        try:
            value = json.loads(self.device_path.read_text(encoding="utf-8"))
            device_id = value["device_id"]
            uuid.UUID(device_id)
            return device_id
        except (FileNotFoundError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            device_id = str(uuid.uuid4())
            self._write_json(self.device_path, {"device_id": device_id})
            return device_id

    def load_session(
        self, *, max_age: timedelta = timedelta(seconds=60)
    ) -> StoredSession | None:
        try:
            value = json.loads(self.session_path.read_text(encoding="utf-8"))
            stored = StoredSession(
                client_session_id=str(value["client_session_id"]),
                session_id=str(value["session_id"]),
                viewer_url=str(value["viewer_url"]),
                saved_at=str(value["saved_at"]),
                roster_revision=int(value.get("roster_revision", 0)),
                roster_hash=(
                    str(value["roster_hash"]) if value.get("roster_hash") else None
                ),
            )
            saved = datetime.fromisoformat(stored.saved_at.replace("Z", "+00:00"))
            if datetime.now(timezone.utc) - saved > max_age:
                return None
            if not stored.session_id.startswith("m_"):
                return None
            if stored.roster_revision < 0:
                return None
            return stored
        except (
            FileNotFoundError,
            KeyError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
        ):
            return None

    def save_session(self, value: StoredSession) -> None:
        self._write_json(self.session_path, asdict(value))

    def clear_session(self) -> None:
        try:
            self.session_path.unlink()
        except FileNotFoundError:
            pass
