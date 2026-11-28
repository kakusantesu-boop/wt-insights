from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .wt8111 import Wt8111Client


def record(
    client: Wt8111Client,
    output: str | Path,
    *,
    interval_seconds: float = 1.0,
    duration_seconds: float | None = None,
) -> int:
    """Record raw 8111 observations as NDJSON for later threshold calibration."""

    path = Path(output)
    path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    count = 0
    with path.open("a", encoding="utf-8") as stream:
        while duration_seconds is None or time.monotonic() - started < duration_seconds:
            sample = client.poll()
            item = {
                "captured_at": datetime.now(timezone.utc)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z"),
                **sample.summary(),
                "raw": sample.raw,
            }
            stream.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
            stream.write("\n")
            stream.flush()
            count += 1
            time.sleep(interval_seconds)
    return count
