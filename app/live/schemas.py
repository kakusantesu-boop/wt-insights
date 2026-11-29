from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..db import MAX_DB_INT


Domain = Literal["air", "ground", "naval", "unknown"]
Mode = Literal["arcade", "historical", "simulation", "unknown"]


class LiveApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BattleContext(LiveApiModel):
    domain: Domain = "unknown"
    mode: Mode = "unknown"
    map_name: str | None = Field(default=None, max_length=120)


class DetectionContext(LiveApiModel):
    source: str = Field(default="localhost:8111", max_length=80)
    signals: list[str] = Field(default_factory=list, max_length=16)


class CreateSessionRequest(LiveApiModel):
    client_session_id: str = Field(min_length=8, max_length=100)
    device_id: str | None = Field(default=None, max_length=100)
    companion_version: str | None = Field(default=None, max_length=40)
    detected_at: str | None = Field(default=None, max_length=40)
    battle: BattleContext = Field(default_factory=BattleContext)
    detection: DetectionContext | None = None


class RosterPlayer(LiveApiModel):
    row: int = Field(ge=0, le=63)
    raw_name: str = Field(min_length=1, max_length=64)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    userid: int | None = Field(default=None, gt=0, le=MAX_DB_INT)


class RosterTeams(LiveApiModel):
    friendly: list[RosterPlayer] = Field(default_factory=list, max_length=32)
    enemy: list[RosterPlayer] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def unique_rows(self) -> "RosterTeams":
        for side in ("friendly", "enemy"):
            rows = [player.row for player in getattr(self, side)]
            if len(rows) != len(set(rows)):
                raise ValueError(f"teams.{side} contains duplicate row numbers")
        return self


class RosterRequest(LiveApiModel):
    revision: int = Field(ge=1, le=MAX_DB_INT)
    roster_hash: str | None = Field(default=None, min_length=16, max_length=128)
    provider: str = Field(default="ocr", max_length=40)
    captured_at: str | None = Field(default=None, max_length=40)
    battle: BattleContext | None = None
    teams: RosterTeams
