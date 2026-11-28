from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from companion import ocr
from companion.ocr import (
    AutoLayoutOcrRosterProvider,
    CapturedFrame,
    MssCaptureBackend,
    MssRegionPayload,
    MultiScriptRecognitionBackend,
    NormalizedRect,
    OcrCaptureNotReady,
    OcrConfigurationError,
    OcrDependencyError,
    OcrError,
    OcrRosterProvider,
    RapidOcrRecognitionBackend,
    Recognition,
    RowSlot,
    ScoreboardLayout,
    WindowsScoreboardGuard,
    clean_nickname,
    derive_layouts_for_resolution,
    physical_monitor_resolutions,
    union_layout_capture_regions,
)
from companion.roster import roster_hash, validate_roster


LEFT_ROW_0 = NormalizedRect(0.10, 0.20, 0.35, 0.25)
LEFT_ROW_1 = NormalizedRect(0.10, 0.26, 0.35, 0.31)
RIGHT_ROW_0 = NormalizedRect(0.60, 0.20, 0.85, 0.25)

TEST_LAYOUT = ScoreboardLayout(
    calibrated=True,
    profile_name="synthetic-test-layout",
    expected_width=1000,
    expected_height=500,
    left_side="friendly",
    right_side="enemy",
    left_slots=(LEFT_ROW_0,),
    right_slots=(RIGHT_ROW_0,),
)


class FakeCapture:
    def __init__(self, frames: list[dict[tuple[str, int], object]]) -> None:
        self.frames = list(frames)
        self.calls = 0

    def capture(self) -> CapturedFrame:
        payload = self.frames.pop(0)
        self.calls += 1
        return CapturedFrame(
            payload=payload,
            width=1000,
            height=500,
            captured_at=datetime(
                2026, 8, 7, 7, 0, self.calls, tzinfo=timezone.utc
            ),
        )

    @staticmethod
    def validate_expected_size(width: int, height: int) -> None:
        if (width, height) != (1000, 500):
            raise OcrConfigurationError(
                f"expected {width}x{height}, fake capture is 1000x500"
            )


class FakeRecognizer:
    def recognize(
        self, frame: CapturedFrame, slot: RowSlot
    ) -> Recognition | None:
        value = frame.payload.get((slot.side, slot.row))
        if value is None:
            return None
        text, confidence = value
        return Recognition(text, confidence)


def _provider(
    frames: list[dict[tuple[str, int], object]],
    **kwargs,
) -> OcrRosterProvider:
    return OcrRosterProvider(
        FakeCapture(frames),
        FakeRecognizer(),
        layout=TEST_LAYOUT,
        battle={"domain": "ground", "mode": "historical"},
        **kwargs,
    )


def test_default_layout_is_explicitly_uncalibrated_and_refuses_capture() -> None:
    capture = FakeCapture([])
    provider = OcrRosterProvider(capture, FakeRecognizer())

    with pytest.raises(OcrConfigurationError, match="uncalibrated"):
        provider.begin_battle()
    with pytest.raises(OcrConfigurationError, match="uncalibrated"):
        provider.poll()
    assert capture.calls == 0


def test_normalized_rois_convert_to_pixels_and_keep_fixed_team_rows() -> None:
    rect = NormalizedRect(0.10, 0.20, 0.30, 0.40)
    assert rect.to_pixels(1000, 500) == ocr.PixelRect(100, 100, 300, 200)

    layout = ScoreboardLayout(
        calibrated=True,
        profile_name="fixed-rows",
        expected_width=1000,
        expected_height=500,
        left_slots=(LEFT_ROW_0, LEFT_ROW_1),
        right_slots=(RIGHT_ROW_0,),
    )
    slots = layout.iter_slots()
    assert [
        (slot.column, slot.side, slot.row)
        for slot in slots
    ] == [
        ("left", "friendly", 0),
        ("left", "friendly", 1),
        ("right", "enemy", 0),
    ]


def test_uniform_height_top_center_derives_common_viewports_safely() -> None:
    reference = ScoreboardLayout(
        calibrated=True,
        profile_name="ui75",
        expected_width=2560,
        expected_height=1600,
        ui_scale_percent=75,
        scaling_mode="uniform_height",
        scaling_anchor="top_center",
        scaling_min_factor=0.5,
        scaling_max_factor=2.0,
        left_slots=(NormalizedRect(0.25, 0.20, 0.50, 0.24),),
        right_slots=(NormalizedRect(0.50, 0.20, 0.75, 0.24),),
    )

    same_aspect = reference.for_resolution(1920, 1200)
    assert same_aspect is not None
    assert same_aspect.left_slots == reference.left_slots
    assert same_aspect.profile_name == "ui75@1920x1200"

    for width, height in (
        (1920, 1080),
        (2560, 1440),
        (3840, 2160),
    ):
        layout = reference.for_resolution(width, height)
        assert layout is not None
        assert layout.left_slots[0].left == pytest.approx(0.275)
        assert layout.left_slots[0].right == pytest.approx(0.5)
        assert layout.right_slots[0].left == pytest.approx(0.5)
        assert layout.right_slots[0].right == pytest.approx(0.725)
        assert layout.left_slots[0].top == pytest.approx(0.20)

    four_by_three = reference.for_resolution(1600, 1200)
    assert four_by_three is not None
    assert four_by_three.left_slots[0].left == pytest.approx(0.20)
    assert four_by_three.right_slots[0].right == pytest.approx(0.80)

    ultrawide = reference.for_resolution(3440, 1440)
    assert ultrawide is not None
    assert 0.0 < ultrawide.left_slots[0].left < 0.5
    assert 0.5 < ultrawide.right_slots[0].right < 1.0

    assert reference.for_resolution(800, 1200) is None
    assert reference.for_resolution(800, 450) is None
    assert derive_layouts_for_resolution(
        (reference,), 3840, 2400
    )[0].profile_name == "ui75@3840x2400"


def test_nickname_cleaning_preserves_underscores_and_unicode_letters() -> None:
    assert clean_nickname("[ACE]\u200b  Ｐｌａｙｅｒ＿１ |") == "Player_1"
    assert clean_nickname("=中队=  玩家_二") == "玩家_二"
    assert clean_nickname("-DEMO- ExamplePilot_2020") == "ExamplePilot_2020"
    assert clean_nickname("^DEMO^D3M0PILOT99") == "D3M0PILOT99"
    assert clean_nickname("^DEMO D3M0PILOT99") == "D3M0PILOT99"
    assert clean_nickname("ﾌﾟﾚｲﾔｰ_1") == "ﾌﾟﾚｲﾔｰ_1"
    assert clean_nickname("示例飛行员甲") == "示例飛行员甲"
    assert clean_nickname(" • | \n") == ""


def test_two_consecutive_frames_emit_a_valid_roster_snapshot() -> None:
    frames = [
        {
            ("friendly", 0): ("Local_Player", 0.80),
            ("enemy", 0): ("Enemy_One", 0.70),
        },
        {
            ("friendly", 0): ("Local_Player", 0.90),
            ("enemy", 0): ("Enemy_One", 0.90),
        },
        {
            ("friendly", 0): ("Local_Player", 0.99),
            ("enemy", 0): ("Enemy_One", 0.99),
        },
    ]
    provider = _provider(frames)
    provider.begin_battle()
    assert provider.capture_backend.calls == 0

    assert provider.poll() is None
    snapshot = provider.poll()
    assert snapshot is not None
    assert snapshot.revision == 1
    assert snapshot.provider == "ocr"
    assert snapshot.battle["mode"] == "historical"
    assert snapshot.teams["friendly"][0] == {
        "row": 0,
        "raw_name": "Local_Player",
        "confidence": 0.85,
        "userid": None,
    }
    assert snapshot.teams["enemy"][0]["confidence"] == 0.8
    assert snapshot.content_hash == roster_hash(snapshot.teams)
    validate_roster(
        {"battle": snapshot.battle, "teams": snapshot.teams}
    )

    # More frames with the same stable names must not create revision churn
    # merely because the OCR confidence changed.
    assert provider.poll() is None


def test_high_similarity_frames_use_the_higher_confidence_spelling() -> None:
    provider = _provider(
        [
            {("friendly", 0): ("Player_One", 0.80)},
            {("friendly", 0): ("Player_0ne", 0.96)},
        ],
        similarity_threshold=0.85,
    )
    provider.begin_battle()

    assert provider.poll() is None
    snapshot = provider.poll()
    assert snapshot is not None
    player = snapshot.teams["friendly"][0]
    assert player["raw_name"] == "Player_0ne"
    assert player["confidence"] == 0.88


def test_halfwidth_and_fullwidth_kana_are_not_merged_across_frames() -> None:
    provider = _provider(
        [
            {("friendly", 0): ("ﾌﾟﾚｲﾔｰA", 0.91)},
            {("friendly", 0): ("プレイヤーA", 0.99)},
            {("friendly", 0): ("ﾌﾟﾚｲﾔｰA", 0.91)},
            {("friendly", 0): ("プレイヤーA", 0.99)},
        ]
    )
    provider.begin_battle()

    assert provider.poll() is None
    assert provider.poll() is None
    assert provider.poll() is None
    assert provider.poll() is None


def test_dissimilar_text_restarts_the_consecutive_frame_count() -> None:
    provider = _provider(
        [
            {("enemy", 0): ("Alpha", 0.9)},
            {("enemy", 0): ("Bravo", 0.9)},
            {("enemy", 0): ("Bravo", 0.9)},
        ]
    )
    provider.begin_battle()

    assert provider.poll() is None
    assert provider.poll() is None
    snapshot = provider.poll()
    assert snapshot is not None
    assert snapshot.teams["enemy"][0]["raw_name"] == "Bravo"


def test_two_missing_frames_remove_a_previously_stable_row() -> None:
    provider = _provider(
        [
            {
                ("friendly", 0): ("Player", 0.9),
                ("enemy", 0): ("Enemy", 0.9),
            },
            {
                ("friendly", 0): ("Player", 0.9),
                ("enemy", 0): ("Enemy", 0.9),
            },
            {("enemy", 0): ("Enemy", 0.9)},
            {("enemy", 0): ("Enemy", 0.9)},
        ]
    )
    provider.begin_battle()

    assert provider.poll() is None
    first = provider.poll()
    assert first is not None and first.revision == 1
    assert provider.poll() is None
    removed = provider.poll()
    assert removed is not None
    assert removed.revision == 2
    assert removed.teams["friendly"] == []
    assert removed.teams["enemy"][0]["raw_name"] == "Enemy"
    assert removed.content_hash != first.content_hash


def test_blank_frames_mean_scoreboard_hidden_and_keep_stable_roster() -> None:
    provider = _provider(
        [
            {("friendly", 0): ("Player", 0.9)},
            {("friendly", 0): ("Player", 0.9)},
            {},
            {},
            {},
        ]
    )
    provider.begin_battle()

    assert provider.poll() is None
    first = provider.poll()
    assert first is not None and first.revision == 1
    assert provider.poll() is None
    assert provider.poll() is None
    assert provider.poll() is None


def test_calibrated_layout_fails_closed_on_capture_size_mismatch() -> None:
    capture = FakeCapture([{}])
    layout = ScoreboardLayout(
        calibrated=True,
        profile_name="1920x1080-only",
        expected_width=1920,
        expected_height=1080,
        left_slots=(LEFT_ROW_0,),
        right_slots=(RIGHT_ROW_0,),
    )
    provider = OcrRosterProvider(capture, FakeRecognizer(), layout=layout)
    provider.begin_battle()
    assert capture.calls == 0

    with pytest.raises(OcrConfigurationError, match=r"1920x1080.*1000x500"):
        provider.poll()
    assert capture.calls == 1


def test_poll_requires_active_battle_and_normalizes_backend_errors() -> None:
    capture = FakeCapture([])
    provider = OcrRosterProvider(
        capture,
        FakeRecognizer(),
        layout=TEST_LAYOUT,
    )
    with pytest.raises(OcrConfigurationError, match=r"begin_battle"):
        provider.poll()
    assert capture.calls == 0

    class BrokenCapture:
        def capture(self):
            raise RuntimeError("capture boom")

    broken = OcrRosterProvider(
        BrokenCapture(),
        FakeRecognizer(),
        layout=TEST_LAYOUT,
    )
    broken.begin_battle()
    with pytest.raises(OcrError, match=r"capture boom"):
        broken.poll()

    class BrokenRecognizer:
        def recognize(self, _frame, _slot):
            raise RuntimeError("recognition boom")

    recognition_failure = OcrRosterProvider(
        FakeCapture([{}]),
        BrokenRecognizer(),
        layout=TEST_LAYOUT,
    )
    recognition_failure.begin_battle()
    with pytest.raises(OcrError, match=r"recognition boom"):
        recognition_failure.poll()


def test_resume_hash_must_be_a_sha256_hex_digest() -> None:
    provider = _provider([])
    with pytest.raises(OcrConfigurationError, match=r"SHA-256"):
        provider.begin_battle(last_content_hash="z" * 64)


def test_physical_monitor_inventory_reads_metadata_without_grab(
    monkeypatch,
) -> None:
    instances = []

    class FakeMss:
        monitors = [
            {"width": 4480, "height": 1440},
            {"width": 1920, "height": 1080},
            {"width": 2560, "height": 1440},
        ]

        def __init__(self):
            self.grabs = 0
            self.closed = False
            instances.append(self)

        def grab(self, _region):
            self.grabs += 1
            raise AssertionError("monitor inventory must not grab pixels")

        def close(self):
            self.closed = True

    monkeypatch.setattr(
        ocr.importlib,
        "import_module",
        lambda name: SimpleNamespace(MSS=FakeMss)
        if name == "mss"
        else __import__(name),
    )

    assert physical_monitor_resolutions() == (
        (1, 1920, 1080),
        (2, 2560, 1440),
    )
    assert instances[-1].grabs == 0
    assert instances[-1].closed is True


def test_mss_dependency_is_lazy_and_has_an_actionable_error(
    monkeypatch,
) -> None:
    def missing(_name: str):
        raise ModuleNotFoundError("No module named 'mss'", name="mss")

    monkeypatch.setattr(ocr.importlib, "import_module", missing)
    with pytest.raises(OcrDependencyError, match=r"pip install mss"):
        MssCaptureBackend()


def test_mss_monitor_zero_is_rejected_before_optional_import() -> None:
    with pytest.raises(OcrConfigurationError, match=r"at least 1"):
        MssCaptureBackend(monitor=0)


def test_mss_rejects_missing_or_wrong_size_monitor_before_grab(
    monkeypatch,
) -> None:
    instances = []

    class FakeMss:
        monitors = [
            {"width": 1000, "height": 500},
            {"width": 1000, "height": 500},
        ]

        def __init__(self):
            self.grabs = 0
            self.closed = False
            instances.append(self)

        def grab(self, _monitor):
            self.grabs += 1
            raise AssertionError("grab must not run during validation")

        def close(self):
            self.closed = True

    monkeypatch.setattr(
        ocr.importlib,
        "import_module",
        lambda name: SimpleNamespace(MSS=FakeMss)
        if name == "mss"
        else __import__(name),
    )

    with pytest.raises(OcrConfigurationError, match=r"does not exist"):
        MssCaptureBackend(
            monitor=2,
            expected_width=1000,
            expected_height=500,
        )
    assert instances[-1].grabs == 0
    assert instances[-1].closed is True

    with pytest.raises(OcrConfigurationError, match=r"1920x1080.*1000x500"):
        MssCaptureBackend(
            monitor=1,
            expected_width=1920,
            expected_height=1080,
        )
    assert instances[-1].grabs == 0
    assert instances[-1].closed is True


def test_capture_guard_requires_game_fullscreen_and_scoreboard_key(
    monkeypatch,
) -> None:
    monitor = {"left": 0, "top": 0, "width": 1920, "height": 1080}
    region = {"left": 700, "top": 300, "width": 1000, "height": 700}
    guard = WindowsScoreboardGuard()

    monkeypatch.setattr(
        guard,
        "_foreground_state",
        lambda: ("notes.exe", (0, 0, 1920, 1080), True),
    )
    with pytest.raises(OcrCaptureNotReady, match="not the foreground"):
        guard.ensure_capture_allowed(monitor, region)

    monkeypatch.setattr(
        guard,
        "_foreground_state",
        lambda: ("aces.exe", (0, 0, 600, 1080), True),
    )
    with pytest.raises(OcrCaptureNotReady, match="cover"):
        guard.ensure_capture_allowed(monitor, region)

    monkeypatch.setattr(
        guard,
        "_foreground_state",
        lambda: ("aces.exe", (600, 250, 1800, 1050), True),
    )
    with pytest.raises(OcrCaptureNotReady, match="complete physical monitor"):
        guard.ensure_capture_allowed(monitor, region)

    monkeypatch.setattr(
        guard,
        "_foreground_state",
        lambda: ("aces.exe", (0, 0, 1920, 1080), False),
    )
    with pytest.raises(OcrCaptureNotReady, match="scoreboard key"):
        guard.ensure_capture_allowed(monitor, region)

    monkeypatch.setattr(
        guard,
        "_foreground_state",
        lambda: ("aces.exe", (0, 0, 1920, 1080), True),
    )
    guard.ensure_capture_allowed(monitor, region)


def test_capture_guard_selects_foreground_game_monitor_only_when_held(
    monkeypatch,
) -> None:
    guard = WindowsScoreboardGuard()
    candidates = (
        (1, {"left": 0, "top": 0, "width": 1000, "height": 500}),
        (2, {"left": 1000, "top": 0, "width": 1000, "height": 500}),
    )
    monkeypatch.setattr(
        guard,
        "_foreground_state",
        lambda: ("aces.exe", (1000, 0, 2000, 500), True),
    )

    assert guard.select_monitor(candidates) == 2

    monkeypatch.setattr(
        guard,
        "_foreground_state",
        lambda: ("aces.exe", (1000, 0, 2000, 500), False),
    )
    with pytest.raises(OcrCaptureNotReady, match="scoreboard key"):
        guard.select_monitor(candidates)


def test_mss_guard_blocks_before_grab(monkeypatch) -> None:
    instances = []

    class FakeMss:
        monitors = [
            {"left": 0, "top": 0, "width": 1000, "height": 500},
            {"left": 0, "top": 0, "width": 1000, "height": 500},
        ]

        def __init__(self):
            self.grabs = 0
            instances.append(self)

        def grab(self, _monitor):
            self.grabs += 1
            raise AssertionError("private screen must not be captured")

        def close(self):
            return None

    class DenyGuard:
        @staticmethod
        def ensure_capture_allowed(_monitor, _region):
            raise OcrCaptureNotReady("not the foreground game")

    monkeypatch.setattr(
        ocr.importlib,
        "import_module",
        lambda name: SimpleNamespace(MSS=FakeMss)
        if name == "mss"
        else __import__(name),
    )
    backend = MssCaptureBackend(
        monitor=1,
        expected_width=1000,
        expected_height=500,
        capture_region=NormalizedRect(0.1, 0.1, 0.9, 0.9),
        capture_guard=DenyGuard(),
    )

    with pytest.raises(OcrCaptureNotReady, match="foreground game"):
        backend.capture()
    assert instances[-1].grabs == 0


def test_mss_captures_only_the_calibrated_nickname_region(
    monkeypatch,
) -> None:
    calls = []
    shot = SimpleNamespace(width=800, height=400)

    class FakeMss:
        monitors = [
            {"left": 0, "top": 0, "width": 1000, "height": 500},
            {"left": 100, "top": 50, "width": 1000, "height": 500},
        ]

        def grab(self, region):
            calls.append(("grab", region))
            return shot

        def close(self):
            return None

    class AllowGuard:
        @staticmethod
        def ensure_capture_allowed(monitor, region):
            calls.append(("guard", monitor, region))

    monkeypatch.setattr(
        ocr.importlib,
        "import_module",
        lambda name: SimpleNamespace(MSS=FakeMss)
        if name == "mss"
        else __import__(name),
    )
    backend = MssCaptureBackend(
        monitor=1,
        expected_width=1000,
        expected_height=500,
        capture_region=NormalizedRect(0.1, 0.1, 0.9, 0.9),
        capture_guard=AllowGuard(),
    )

    frame = backend.capture()

    expected_region = {"left": 200, "top": 100, "width": 800, "height": 400}
    assert calls[0] == ("guard", FakeMss.monitors[1], expected_region)
    assert calls[1] == ("grab", expected_region)
    assert frame.width == 1000
    assert frame.height == 500
    assert isinstance(frame.payload, MssRegionPayload)
    assert frame.payload.image is shot
    assert (frame.payload.left, frame.payload.top) == (100, 50)


def test_rapidocr_dependency_error_is_actionable(monkeypatch) -> None:
    def imports(name: str):
        if name == "numpy":
            return object()
        raise ModuleNotFoundError(
            "No module named 'rapidocr'",
            name="rapidocr",
        )

    monkeypatch.setattr(ocr.importlib, "import_module", imports)
    with pytest.raises(OcrDependencyError, match=r"pip install rapidocr"):
        RapidOcrRecognitionBackend()


def test_rapidocr_adapter_uses_recognition_only_on_each_row_crop() -> None:
    class FakeArray:
        ndim = 3
        shape = (100, 200, 4)

        def __init__(self) -> None:
            self.crop_key = None

        def __getitem__(self, key):
            self.crop_key = key
            return "cropped-row"

    array = FakeArray()

    class FakeNumpy:
        @staticmethod
        def asarray(_payload):
            return array

    calls = []

    def engine(image, **kwargs):
        calls.append((image, kwargs))
        return SimpleNamespace(
            txts=("Player_Name",),
            scores=(0.93,),
        )

    backend = RapidOcrRecognitionBackend(
        engine=engine,
        numpy_module=FakeNumpy,
    )
    frame = CapturedFrame(
        payload=MssRegionPayload(image=object(), left=10, top=10),
        width=200,
        height=100,
        captured_at=datetime.now(timezone.utc),
    )
    slot = RowSlot("friendly", 0, "left", NormalizedRect(0.1, 0.2, 0.5, 0.4))

    result = backend.recognize(frame, slot)

    assert result == Recognition("Player_Name", 0.93)
    assert calls == [
        (
            "cropped-row",
            {"use_det": False, "use_cls": False, "use_rec": True},
        )
    ]
    assert array.crop_key == (
        slice(10, 30),
        slice(10, 90),
        slice(None, 3),
    )


def test_multiscript_backend_uses_cyrillic_fallback_only_when_needed() -> None:
    class QueueRecognizer:
        def __init__(self, values):
            self.values = list(values)
            self.calls = 0

        def recognize(self, _frame, _slot):
            self.calls += 1
            return self.values.pop(0)

    primary = QueueRecognizer(
        [
            Recognition("SL 3#1", 0.82),
            Recognition("示例坦克驾驶员", 0.80),
            Recognition("ExampleGroundPilot", 0.99),
        ]
    )
    cyrillic = QueueRecognizer(
        [Recognition("^DEMO^ ТЕСТОВAЯПТИЦА#1", 0.91)]
    )
    backend = MultiScriptRecognitionBackend(
        primary=primary,
        cyrillic=cyrillic,
    )
    frame = CapturedFrame(
        payload=object(),
        width=1000,
        height=500,
        captured_at=datetime.now(timezone.utc),
    )
    slot = RowSlot("friendly", 0, "left", LEFT_ROW_0)

    assert backend.recognize(frame, slot) == Recognition(
        "^DEMO^ ТЕСТОВAЯПТИЦА#1",
        0.91,
    )
    assert backend.recognize(frame, slot) == Recognition(
        "示例坦克驾驶员",
        0.80,
    )
    assert backend.recognize(frame, slot) == Recognition(
        "ExampleGroundPilot",
        0.99,
    )
    assert cyrillic.calls == 1


def test_multiscript_rejects_low_confidence_cyrillic_override() -> None:
    class StaticRecognizer:
        def __init__(self, value):
            self.value = value

        def recognize(self, _frame, _slot):
            return self.value

    frame = CapturedFrame(
        payload=object(),
        width=1000,
        height=500,
        captured_at=datetime.now(timezone.utc),
    )
    slot = RowSlot("friendly", 0, "left", LEFT_ROW_0)
    primary = Recognition("PlayerName", 0.94)

    low = MultiScriptRecognitionBackend(
        primary=StaticRecognizer(primary),
        cyrillic=StaticRecognizer(Recognition("Рлауер", 0.01)),
    )
    assert low.recognize(frame, slot) == primary

    missing = MultiScriptRecognitionBackend(
        primary=StaticRecognizer(None),
        cyrillic=StaticRecognizer(Recognition("Рлауер", 0.01)),
    )
    assert missing.recognize(frame, slot) is None

    high = MultiScriptRecognitionBackend(
        primary=StaticRecognizer(Recognition("SL 3#1", 0.82)),
        cyrillic=StaticRecognizer(
            Recognition("ТЕСТОВАЯПТИЦА#1", 0.91)
        ),
    )
    assert high.recognize(frame, slot) == Recognition(
        "ТЕСТОВАЯПТИЦА#1", 0.91
    )


def test_multiscript_default_does_not_enable_japanese_fallback(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        ocr.importlib,
        "import_module",
        lambda _name: (_ for _ in ()).throw(
            AssertionError("recognition must not import a Japanese model")
        ),
    )

    class StaticRecognizer:
        def __init__(self, value):
            self.value = value
            self.calls = 0

        def recognize(self, _frame, _slot):
            self.calls += 1
            return self.value

    primary_value = Recognition("ﾌﾟﾚｲﾔｰ", 0.70)
    primary = StaticRecognizer(primary_value)
    cyrillic = StaticRecognizer(None)
    backend = MultiScriptRecognitionBackend(
        primary=primary,
        cyrillic=cyrillic,
    )
    frame = CapturedFrame(
        payload=object(),
        width=1000,
        height=500,
        captured_at=datetime.now(timezone.utc),
    )
    slot = RowSlot("friendly", 0, "left", LEFT_ROW_0)

    assert backend._japanese_factory is None
    assert backend.recognize(frame, slot) == primary_value
    assert cyrillic.calls == 0


def test_multiscript_japanese_fallback_is_kana_gated_and_preserves_cjk() -> None:
    class QueueRecognizer:
        def __init__(self, values):
            self.values = list(values)
            self.calls = 0

        def recognize(self, _frame, _slot):
            self.calls += 1
            return self.values.pop(0)

    primary = QueueRecognizer(
        [
            Recognition("ﾌﾟﾚｲﾔｰ", 0.70),
            Recognition("プレイヤー", 0.70),
            Recognition("示例飛行员甲", 0.70),
            Recognition("LatinPlayer", 0.99),
        ]
    )
    japanese = QueueRecognizer(
        [
            Recognition("プレイヤー", 0.91),
            Recognition("プレイヤー", 0.92),
        ]
    )
    cyrillic = QueueRecognizer([])
    backend = MultiScriptRecognitionBackend(
        primary=primary,
        cyrillic=cyrillic,
        japanese=japanese,
    )
    frame = CapturedFrame(
        payload=object(),
        width=1000,
        height=500,
        captured_at=datetime.now(timezone.utc),
    )
    slot = RowSlot("friendly", 0, "left", LEFT_ROW_0)

    assert backend.recognize(frame, slot) == Recognition(
        "ﾌﾟﾚｲﾔｰ", 0.70
    )
    assert backend.recognize(frame, slot) == Recognition(
        "プレイヤー", 0.92
    )
    assert backend.recognize(frame, slot) == Recognition(
        "示例飛行员甲", 0.70
    )
    assert backend.recognize(frame, slot) == Recognition(
        "LatinPlayer", 0.99
    )
    assert japanese.calls == 2
    assert cyrillic.calls == 0


def _auto_layout(name: str, *, x_offset: float) -> ScoreboardLayout:
    return ScoreboardLayout(
        calibrated=True,
        profile_name=name,
        expected_width=1000,
        expected_height=500,
        left_slots=(
            NormalizedRect(x_offset, 0.20, x_offset + 0.10, 0.24),
            NormalizedRect(x_offset, 0.25, x_offset + 0.10, 0.29),
        ),
        right_slots=(
            NormalizedRect(x_offset + 0.40, 0.20, x_offset + 0.50, 0.24),
            NormalizedRect(x_offset + 0.40, 0.25, x_offset + 0.50, 0.29),
        ),
    )


class LayoutAwareRecognizer:
    def recognize(self, frame, slot):
        value = frame.payload.get(slot.roi)
        return Recognition(*value) if value is not None else None


def _auto_payload(
    preferred: ScoreboardLayout,
    other: ScoreboardLayout,
    *,
    ambiguous: bool = False,
) -> dict[NormalizedRect, tuple[str, float]]:
    payload: dict[NormalizedRect, tuple[str, float]] = {}
    preferred_names = {
        ("friendly", 0): "FalconOne",
        ("friendly", 1): "QuartzTwo",
        ("enemy", 0): "NimbusThree",
        ("enemy", 1): "VectorFour",
    }
    other_names = {
        ("friendly", 0): "AmberFive",
        ("friendly", 1): "RocketSix",
        ("enemy", 0): "SilverSeven",
        ("enemy", 1): "TangoEight",
    }
    for slot in preferred.iter_slots():
        payload[slot.roi] = (
            preferred_names[(slot.side, slot.row)],
            0.95,
        )
    for slot in other.iter_slots():
        payload[slot.roi] = (
            (
                other_names[(slot.side, slot.row)]
                if ambiguous
                else f"{slot.side}_duplicate"
            ),
            0.95,
        )
    return payload


def test_auto_layout_requires_two_clear_frames_then_roster_stability(
    caplog,
) -> None:
    caplog.set_level("INFO", logger="companion.ocr")
    preferred = _auto_layout("preferred", x_offset=0.10)
    other = _auto_layout("other", x_offset=0.25)
    payload = _auto_payload(preferred, other)
    capture = FakeCapture([payload, payload, payload, payload])
    provider = AutoLayoutOcrRosterProvider(
        capture,
        LayoutAwareRecognizer(),
        layouts=(other, preferred),
        battle={"domain": "ground", "mode": "historical"},
        auto_min_rows_per_side=2,
        auto_min_score_margin=3.0,
    )
    evidence = provider.score_frame(
        CapturedFrame(
            payload=payload,
            width=1000,
            height=500,
            captured_at=datetime.now(timezone.utc),
        )
    )
    assert evidence[0].layout.profile_name == "preferred"
    assert evidence[1].adjacent_duplicate_pairs == 2
    assert evidence[0].score - evidence[1].score >= 4.0
    provider.begin_battle(revision=7, last_content_hash="0" * 64)
    assert capture.calls == 0

    assert provider.poll() is None
    assert provider.selected_profile_name is None
    assert provider.poll() is None
    assert provider.selected_profile_name == "preferred"
    # Selection frames are never published. The selected layout still needs
    # the normal two stable roster frames.
    assert provider.poll() is None
    snapshot = provider.poll()
    assert snapshot is not None
    assert snapshot.revision == 8
    assert snapshot.provider == "ocr"
    assert len(snapshot.teams["friendly"]) == 2
    assert len(snapshot.teams["enemy"]) == 2
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert (
        "profile=preferred ui_scale=None resolution=1000x500"
        in messages
    )
    assert "score=" in messages and "margin=" in messages
    assert "FalconOne" not in messages
    assert "NimbusThree" not in messages


def test_auto_layout_ambiguity_and_insufficient_rows_fail_closed() -> None:
    first = _auto_layout("first", x_offset=0.10)
    second = _auto_layout("second", x_offset=0.25)
    ambiguous = _auto_payload(first, second, ambiguous=True)
    provider = AutoLayoutOcrRosterProvider(
        FakeCapture([ambiguous, ambiguous, ambiguous]),
        LayoutAwareRecognizer(),
        layouts=(first, second),
        auto_min_rows_per_side=2,
        auto_min_score_margin=3.0,
    )
    provider.begin_battle()
    assert provider.poll() is None
    assert provider.poll() is None
    assert provider.poll() is None
    assert provider.selected_profile_name is None

    one_side = {
        slot.roi: (f"friendly_{slot.row}", 0.99)
        for slot in first.iter_slots()
        if slot.side == "friendly"
    }
    insufficient = AutoLayoutOcrRosterProvider(
        FakeCapture([one_side, one_side]),
        LayoutAwareRecognizer(),
        layouts=(first, second),
        auto_min_rows_per_side=2,
    )
    insufficient.begin_battle()
    assert insufficient.poll() is None
    assert insufficient.poll() is None
    assert insufficient.selected_profile_name is None


def test_auto_layout_preserves_recovered_revision_and_content_hash() -> None:
    preferred = _auto_layout("preferred", x_offset=0.10)
    other = _auto_layout("other", x_offset=0.25)
    payload = _auto_payload(preferred, other)
    expected_teams = {
        "friendly": [
            {
                "row": row,
                "raw_name": ("FalconOne", "QuartzTwo")[row],
                "confidence": 0.95,
                "userid": None,
            }
            for row in range(2)
        ],
        "enemy": [
            {
                "row": row,
                "raw_name": ("NimbusThree", "VectorFour")[row],
                "confidence": 0.95,
                "userid": None,
            }
            for row in range(2)
        ],
    }
    recovered_hash = roster_hash(expected_teams)
    provider = AutoLayoutOcrRosterProvider(
        FakeCapture([payload, payload, payload, payload, payload]),
        LayoutAwareRecognizer(),
        layouts=(preferred, other),
        auto_min_rows_per_side=2,
        auto_min_score_margin=3.0,
    )
    provider.begin_battle(
        revision=12,
        last_content_hash=recovered_hash,
    )

    assert provider.poll() is None
    assert provider.poll() is None
    assert provider.poll() is None
    # The stable roster equals the recovered digest, so no lower/duplicate
    # revision is emitted after profile selection.
    assert provider.poll() is None
    assert provider.poll() is None
    assert provider.selected_profile_name == "preferred"


def test_auto_layout_wraps_recognizer_errors_with_candidate_context() -> None:
    layout = _auto_layout("profile-context", x_offset=0.10)

    class BrokenRecognizer:
        @staticmethod
        def recognize(_frame, _slot):
            raise RuntimeError("model failed")

    provider = AutoLayoutOcrRosterProvider(
        FakeCapture([{}]),
        BrokenRecognizer(),
        layouts=(layout,),
        auto_min_rows_per_side=1,
    )
    provider.begin_battle()

    with pytest.raises(
        OcrError,
        match=r"profile-context.*friendly row 0.*model failed",
    ):
        provider.poll()


def test_layout_union_is_bounded_to_candidate_nickname_rows() -> None:
    first = _auto_layout("first", x_offset=0.10)
    second = _auto_layout("second", x_offset=0.25)

    regions = union_layout_capture_regions(
        (first, second), padding=0.0
    )

    assert regions == {
        (1000, 500): NormalizedRect(0.10, 0.20, 0.75, 0.29)
    }


def test_auto_monitor_derives_regions_from_metadata_without_grabbing(
    monkeypatch,
) -> None:
    instances = []

    class FakeMss:
        monitors = [
            {"left": 0, "top": 0, "width": 8960, "height": 2400},
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
            {"left": 1920, "top": 0, "width": 2560, "height": 1440},
            {"left": 4480, "top": 0, "width": 3840, "height": 2160},
            {"left": 8320, "top": 0, "width": 1024, "height": 768},
        ]

        def __init__(self):
            self.grabs = 0
            instances.append(self)

        def grab(self, _region):
            self.grabs += 1
            raise AssertionError("metadata discovery must not capture pixels")

        def close(self):
            return None

    monkeypatch.setattr(
        ocr.importlib,
        "import_module",
        lambda name: SimpleNamespace(MSS=FakeMss)
        if name == "mss"
        else __import__(name),
    )
    allowed = {
        (1920, 1080),
        (2560, 1440),
        (3840, 2160),
    }
    backend = MssCaptureBackend(
        monitor="auto",
        capture_regions={},
        capture_region_resolver=lambda width, height: (
            NormalizedRect(0.2, 0.2, 0.8, 0.8)
            if (width, height) in allowed
            else None
        ),
    )

    assert backend.eligible_dimensions == allowed
    assert set(backend.capture_regions) == allowed
    assert instances[-1].grabs == 0


def test_auto_monitor_never_grabs_until_guard_selects_uniquely(
    monkeypatch,
) -> None:
    instances = []

    class FakeMss:
        monitors = [
            {"left": 0, "top": 0, "width": 2000, "height": 500},
            {"left": 0, "top": 0, "width": 1000, "height": 500},
            {"left": 1000, "top": 0, "width": 1000, "height": 500},
        ]

        def __init__(self):
            self.grabs = 0
            instances.append(self)

        def grab(self, _region):
            self.grabs += 1
            raise AssertionError("ambiguous monitor must not be captured")

        def close(self):
            return None

    class AmbiguousGuard:
        @staticmethod
        def select_monitor(_candidates):
            raise OcrCaptureNotReady("monitor is ambiguous")

        @staticmethod
        def ensure_capture_allowed(_monitor, _region):
            raise AssertionError("guard must select a monitor first")

    monkeypatch.setattr(
        ocr.importlib,
        "import_module",
        lambda name: SimpleNamespace(MSS=FakeMss)
        if name == "mss"
        else __import__(name),
    )
    backend = MssCaptureBackend(
        monitor="auto",
        capture_regions={
            (1000, 500): NormalizedRect(0.1, 0.2, 0.9, 0.8)
        },
        capture_guard=AmbiguousGuard(),
    )

    assert backend.eligible_dimensions == {(1000, 500)}
    with pytest.raises(OcrCaptureNotReady, match="ambiguous"):
        backend.capture()
    assert instances[-1].grabs == 0
