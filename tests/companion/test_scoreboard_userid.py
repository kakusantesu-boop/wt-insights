"""计分板显示为数字 ID 时，直接上报 userid。

战雷可以把计分板上的昵称显示成纯数字 ID。开了那个设置再打开这个开关，
客户端就把数字当 userid 报上去，服务端不用再拿昵称去 Gaijin 做前缀搜索
——「未找到玩家 ID」和「昵称对应多个玩家」这两种失败态都出自那一步。

这里最要紧的不是"能认出数字"，而是**认不准时必须放弃**：把 O 修成 0 之类的
补救一旦修错，就会把别人的战绩安到这一行上，而且界面上看起来完全正常。
"""

from __future__ import annotations

import pytest

from companion.ocr import parse_scoreboard_userid


@pytest.mark.parametrize(
    "text,expected",
    [
        ("10000001", 10000001),      # 正常
        ("  10000001  ", 10000001),  # 两侧空白
        ("#10000001", 10000001),     # OCR 常粘上的前导符号
        ("(10000001)", 10000001),    # 括号
        ("10000002", 10000002),
    ],
)
def test_reads_a_plain_numeric_id(text, expected) -> None:
    assert parse_scoreboard_userid(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "HEALTHY__HORSE",     # 根本不是数字
        "1000000O",           # 末位是字母 O —— 绝不能修成 0
        "7126 7881",          # 中间断开，多半是糊了两格
        "100000011234567",    # 太长，不像 userid
        "1234",               # 太短
        "0123456",            # 前导零
        "",                   # 空
        "   ",                # 全空白
        "-10000001",          # 负号
        "10000001abc",        # 数字后面粘了字母
    ],
)
def test_refuses_anything_it_cannot_read_exactly(text) -> None:
    """宁可退回昵称，也不能猜出一个看起来合法的错 id。"""

    assert parse_scoreboard_userid(text) is None


class _FakeStabilizer:
    def __init__(self, rows):
        self._rows = rows

    def stable(self):
        return self._rows


class _Recognition:
    def __init__(self, text, confidence=0.99):
        self.text = text
        self.confidence = confidence


def _teams_from(rows, *, shows_userid: bool):
    """直接驱动 _teams()，绕开截图和 OCR 引擎。"""

    from companion.ocr import OcrRosterProvider

    provider = OcrRosterProvider.__new__(OcrRosterProvider)
    provider.stabilizer = _FakeStabilizer(rows)
    provider.scoreboard_shows_userid = shows_userid
    return provider._teams()


def test_userid_is_attached_only_when_the_toggle_is_on() -> None:
    rows = {("friendly", 0): _Recognition("10000001")}

    off = _teams_from(rows, shows_userid=False)
    assert off["friendly"][0]["userid"] is None
    assert off["friendly"][0]["raw_name"] == "10000001"

    on = _teams_from(rows, shows_userid=True)
    assert on["friendly"][0]["userid"] == 10000001
    # raw_name 仍然保留原始文本：服务端拿到 userid 后会用库里的真实昵称显示，
    # 但这一格的原始识别结果要留着，排查时才知道 OCR 到底看见了什么
    assert on["friendly"][0]["raw_name"] == "10000001"


def test_an_unreadable_row_falls_back_to_the_name_instead_of_guessing() -> None:
    """一行认不出不影响别行，且那一行退回昵称解析，不是丢掉。"""

    rows = {
        ("friendly", 0): _Recognition("10000001"),
        ("friendly", 1): _Recognition("1000000O"),   # 末位字母 O
        ("enemy", 0): _Recognition("10000002"),
    }
    teams = _teams_from(rows, shows_userid=True)
    friendly = {player["row"]: player for player in teams["friendly"]}

    assert friendly[0]["userid"] == 10000001
    assert friendly[1]["userid"] is None                 # 不猜
    assert friendly[1]["raw_name"] == "1000000O"         # 但行还在
    assert teams["enemy"][0]["userid"] == 10000002


def test_id_mode_requires_exact_agreement_across_frames() -> None:
    """数字没有"长得像"这回事：差一位就是另一个人。

    模糊相似度是为昵称的 OCR 抖动准备的；用在 ID 上会把 10000001 和
    10000004 当成同一个人，于是把战绩安到隔壁。
    """

    from companion.ocr import OcrRosterProvider
    from tests.companion.test_ocr import TEST_LAYOUT  # 复用既有校准夹具

    common = dict(capture=None, recognizer=None, layout=TEST_LAYOUT)
    loose = OcrRosterProvider(**common, similarity_threshold=0.88)
    strict = OcrRosterProvider(**common, similarity_threshold=0.88,
                               scoreboard_shows_userid=True)

    assert loose.stabilizer.similarity_threshold == 0.88
    assert strict.stabilizer.similarity_threshold == 1.0
