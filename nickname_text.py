from __future__ import annotations

import unicodedata


_FULLWIDTH_ASCII = str.maketrans(
    {
        **{
            codepoint: codepoint - 0xFEE0
            for codepoint in range(0xFF01, 0xFF5F)
        },
        0x3000: 0x20,
    }
)


def normalize_nickname(value: str) -> str:
    """Normalize safely without folding kana or CJK compatibility glyphs."""

    return (
        unicodedata.normalize("NFC", value)
        .translate(_FULLWIDTH_ASCII)
        .strip()
    )


def nickname_key(value: str) -> str:
    return normalize_nickname(value).casefold()
