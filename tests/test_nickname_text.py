from __future__ import annotations

from app.live.service import _canonical_roster
from companion.roster import canonical_roster
from nickname_text import nickname_key, normalize_nickname


def test_normalization_preserves_kana_and_cjk_but_folds_fullwidth_ascii() -> None:
    assert normalize_nickname("　Ｐｌａｙｅｒ＿１　") == "Player_1"
    assert normalize_nickname("ﾌﾟﾚｲﾔｰA") == "ﾌﾟﾚｲﾔｰA"
    assert normalize_nickname("玩家简体") == "玩家简体"
    assert normalize_nickname("玩家繁體") == "玩家繁體"


def test_nickname_key_only_adds_case_insensitive_matching() -> None:
    assert nickname_key("ÉCLAIR") == nickname_key("E\u0301clair")
    assert nickname_key("ﾌﾟﾚｲﾔｰA") != nickname_key("プレイヤーA")


def test_companion_and_server_canonical_hash_input_preserve_kana() -> None:
    teams = {
        "friendly": [
            {
                "row": 0,
                "raw_name": "ﾌﾟﾚｲﾔｰA",
                "confidence": 0.9,
                "userid": None,
            }
        ],
        "enemy": [],
    }

    local = canonical_roster(teams)
    server = _canonical_roster(teams)
    assert local == server
    assert "ﾌﾟﾚｲﾔｰA" in local
    assert "プレイヤーA" not in local
