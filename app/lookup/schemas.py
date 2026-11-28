from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from nickname_text import normalize_nickname


LookupScope = Literal[
    "air_arcade",
    "air_realistic",
    "air_simulation",
    "tank_arcade",
    "tank_realistic",
    "tank_simulation",
    "naval_arcade",
    "naval_realistic",
    "naval_simulation",
]


class LookupApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LookupEntryRequest(LookupApiModel):
    entry_id: str = Field(min_length=1, max_length=80)
    nickname: str = Field(min_length=1, max_length=64)

    @field_validator("entry_id")
    @classmethod
    def validate_entry_id(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("entry_id must be printable and non-empty")
        return value

    @field_validator("nickname")
    @classmethod
    def validate_nickname(cls, value: str) -> str:
        value = normalize_nickname(value)
        if not value:
            raise ValueError("nickname is empty after normalization")
        return value


class CreateLookupJobRequest(LookupApiModel):
    client_request_id: str = Field(min_length=8, max_length=100)
    scope: LookupScope
    entries: list[LookupEntryRequest] = Field(min_length=1, max_length=64)

    @field_validator("client_request_id")
    @classmethod
    def validate_request_id(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("client_request_id must be printable and non-empty")
        return value

    @model_validator(mode="after")
    def unique_entry_ids(self) -> "CreateLookupJobRequest":
        entry_ids = [entry.entry_id for entry in self.entries]
        if len(entry_ids) != len(set(entry_ids)):
            raise ValueError("entries contains duplicate entry_id values")
        return self
