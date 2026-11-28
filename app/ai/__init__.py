"""Provider-neutral AI match-summary helpers.

The live service owns facts and rankings.  This package only prepares a
bounded packet and asks a configured model to express those facts concisely.
"""

from .client import (
    AIClientError,
    AIConfigurationError,
    AIHTTPError,
    AIResponseError,
    AITransportError,
    MatchSummaryClient,
    MatchSummaryConfig,
)
from .packet import PacketError, build_match_packet

__all__ = [
    "AIClientError",
    "AIConfigurationError",
    "AIHTTPError",
    "AIResponseError",
    "AITransportError",
    "MatchSummaryClient",
    "MatchSummaryConfig",
    "PacketError",
    "build_match_packet",
]
