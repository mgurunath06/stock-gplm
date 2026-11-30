from __future__ import annotations

from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[2]
KOTLIN = ROOT / "android" / "app" / "src" / "main" / "java" / "com" / "jaitralabs" / "stockgplm"
DOC = ROOT / "docs" / "rebuild" / "deploy" / "android-acceptance.md"


def _text(path: Path) -> str:
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{path} has a UTF-8 BOM"
    return raw.decode("utf-8")


def _kotlin_items() -> list[tuple[str, str]]:
    source = _text(KOTLIN / "AcceptanceChecklist.kt")
    return re.findall(r'AcceptanceCheck\("([^"]+)",\s*"([^"]+)"', source)


def _markdown_items() -> list[tuple[str, str]]:
    source = _text(DOC)
    return re.findall(
        r'<!-- acceptance-id: ([a-z0-9-]+) -->\s*\n- \[ \] \*\*([^*]+)\.\*\*',
        source,
    )


def test_markdown_covers_every_required_real_device_check() -> None:
    text = _text(DOC).casefold()
    required = (
        "office mobile data",
        "battery saver",
        "phone restart",
        "force-stopped or swiped-away",
        "60 seconds",
        "airplane mode",
        "revoke from the pc",
        "revoke this phone on the phone",
        "pc silent alert",
        "today on office mobile data",
        "stocks on office mobile data",
        "stock on office mobile data",
        "strategies on office mobile data",
        "health on office mobile data",
        "alerts on office mobile data",
        "journal on office mobile data",
        "notification action: open chart",
        "notification action: snooze",
        "notification action: taken and confirm",
        "notification action: keep paused",
        "notification action: resume and confirm",
    )
    assert not [item for item in required if item not in text]
    assert "https://130-210-5-183.sslip.io" in text
    assert "gplm-alerts" in text and "gplm-system" not in text  # test publish is alert-topic only
    assert "git tag gate-4" in text


def test_markdown_and_android_use_one_item_for_item_checklist() -> None:
    kotlin = _kotlin_items()
    markdown = _markdown_items()
    assert len(kotlin) == 24
    assert kotlin == markdown
    assert len({item_id for item_id, _ in kotlin}) == len(kotlin)


def test_hidden_screen_is_local_records_latency_and_exports_plain_text() -> None:
    checklist = _text(KOTLIN / "AcceptanceChecklist.kt")
    store = _text(KOTLIN / "AcceptanceStore.kt")
    screen = _text(KOTLIN / "AcceptanceScreen.kt")
    health = _text(KOTLIN / "HealthScreen.kt")
    notifications = _text(KOTLIN / "NtfyNotifications.kt")
    acceptance_code = "\n".join((checklist, store, screen)).casefold()

    assert "detectTapGestures(onLongPress" in health and '"About"' in health
    assert "AcceptanceStatus.PASS" in screen and "AcceptanceStatus.FAIL" in screen
    assert "model.record(checkId, status, note, Instant.now())" in screen
    assert 'FILE_NAME = "android-acceptance.tsv"' in store
    assert "Context.MODE_PRIVATE" in store
    assert "Intent.ACTION_SEND" in screen and 'setType("text/plain")' in screen
    assert "THRESHOLD_MILLIS = 60_000L" in checklist
    assert "Duration.between(candleClose, arrival)" in checklist
    assert "CandleCloseTimestampParser.parse" in store
    assert "AcceptanceStore(context.applicationContext).recordLatency" in notifications
    assert not re.search(r"okhttp|retrofit|java\.net|https?://|stockapi", acceptance_code)


def test_jvm_model_tests_cover_state_latency_threshold_and_report() -> None:
    tests = _text(
        ROOT
        / "android"
        / "app"
        / "src"
        / "test"
        / "java"
        / "com"
        / "jaitralabs"
        / "stockgplm"
        / "AcceptanceChecklistTest.kt"
    )
    for contract in (
        "everyGateFourRequirementIsPresent",
        "passFailNoteAndTimeReplaceTheStateForOneCheck",
        "latencyUsesCandleCloseAndSixtySecondThreshold",
        "timestampParserAndReportContainRecordedEvidence",
        "60_000L",
        "60_001L",
        "report(",
    ):
        assert contract in tests
