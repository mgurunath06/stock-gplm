from __future__ import annotations

import re
from pathlib import Path
from xml.etree import ElementTree

from stock_gplm.app.api.worker import ApiWorker
from stock_gplm.app.eventlog import EventLog


ROOT = Path(__file__).resolve().parents[2]
ANDROID = ROOT / "android"
MAIN = ANDROID / "app" / "src" / "main"
KOTLIN = MAIN / "java" / "com" / "jaitralabs" / "stockgplm"


def _text(path: Path) -> str:
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{path} has a UTF-8 BOM"
    return raw.decode("utf-8")


class _Notifier:
    def __init__(self) -> None:
        self.notes: list[dict] = []

    def publish(self, note):
        self.notes.append(dict(note))
        return True


def test_worker_publishes_only_active_unmuted_enabled_fresh_notes(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.sqlite3")
    log.append_note("shadow", {"kind": "SETUP", "strategy": "shadow", "version": "1",
                               "strategy_states": ["Shadow"], "catch_up": False})
    log.append_note("muted-state", {"record_type": "drift_status", "action": "muted",
                                    "strategy_id": "muted", "strategy_version": "1",
                                    "muted": True, "outcome_seq": 1})
    log.append_note("muted", {"kind": "SETUP", "strategy": "muted", "version": "1",
                              "strategy_states": ["Active"], "catch_up": False})
    log.append_note("switch", {"record_type": "strategy_alert_setting", "strategy_id": "off",
                                "enabled": False})
    log.append_note("off", {"kind": "SETUP", "strategy": "off", "version": "1",
                            "strategy_states": ["Active"], "catch_up": False})
    log.append_note("catch-up", {"kind": "SETUP", "strategy": "catch", "version": "1",
                                 "strategy_states": ["Active"], "catch_up": True})
    log.append_note("active", {"kind": "SETUP", "strategy": "live", "version": "1",
                               "strategy_states": ["Active"], "catch_up": False,
                               "title": "RELIANCE BUY 15m · EMA",
                               "message": "Entry 100 · stop 98 · target 104"})
    notifier = _Notifier()
    result = ApiWorker(log, tmp_path / "cursor.json", notifier).process_once()  # type: ignore[arg-type]
    assert result["published"] == 1
    assert [note["strategy"] for note in notifier.notes] == ["live"]
    log.close()


def test_subscriber_contract_uses_secure_bearer_stream_resume_and_fallback() -> None:
    subscriber = _text(KOTLIN / "NtfySubscriber.kt")
    settings = _text(KOTLIN / "NtfySettings.kt")
    worker = _text(KOTLIN / "NtfyPollWorker.kt")
    assert "gplm-alerts,gplm-system/json" in subscriber
    assert '.header("Authorization", "Bearer ${config.readerToken}")' in subscriber
    assert 'addQueryParameter("since", sinceId ?: "all")' in subscriber
    assert "readTimeout(0, TimeUnit.MILLISECONDS)" in subscriber
    assert "NtfyBackoff.delayMillis" in subscriber
    assert "NtfyDeliveryStore" in subscriber and "tracker.accept(message.id)" in subscriber
    assert 'addQueryParameter("poll", "1")' in worker
    assert "PeriodicWorkRequestBuilder<NtfyPollWorker>(15, TimeUnit.MINUTES)" in worker
    assert "AndroidKeyStore" in settings and "AES/GCM/NoPadding" in settings
    assert "android.util.Log" not in settings and "println(" not in settings


def test_manifest_has_exact_notification_permissions_and_remote_messaging_service() -> None:
    manifest = ElementTree.parse(MAIN / "AndroidManifest.xml").getroot()
    name = "{http://schemas.android.com/apk/res/android}name"
    service_type = "{http://schemas.android.com/apk/res/android}foregroundServiceType"
    permissions = {node.attrib[name] for node in manifest.findall("uses-permission")}
    assert permissions == {
        "android.permission.INTERNET",
        "android.permission.POST_NOTIFICATIONS",
        "android.permission.FOREGROUND_SERVICE",
        "android.permission.FOREGROUND_SERVICE_REMOTE_MESSAGING",
        "android.permission.RECEIVE_BOOT_COMPLETED",
    }
    service = next(node for node in manifest.findall("application/service")
                   if node.attrib[name] == ".NtfySubscriber")
    assert service.attrib[service_type] == "remoteMessaging"
    assert any(node.attrib[name] == ".NtfyBootReceiver"
               for node in manifest.findall("application/receiver"))


def test_channels_trade_deep_link_and_no_firebase_dependency() -> None:
    notifications = _text(KOTLIN / "NtfyNotifications.kt")
    protocol = _text(KOTLIN / "NtfyProtocol.kt")
    activity = _text(KOTLIN / "MainActivity.kt")
    for contract in (
        '"signals", "Signals", NotificationManager.IMPORTANCE_HIGH',
        '"drift_decisions", "Drift decisions", NotificationManager.IMPORTANCE_HIGH',
        '"pc_system", "PC silent / system", NotificationManager.IMPORTANCE_HIGH',
        '"morning_ready", "Morning ready", NotificationManager.IMPORTANCE_DEFAULT',
        'setContentTitle(', "it.side", "it.arrow", "it.timeframe", "signal?.levels",
        'setGroup("stock-gplm-signal-${signal.symbol}")',
    ):
        assert contract in notifications
    assert '"stockgplm://stock/${symbol.trim().uppercase()}"' in protocol
    assert "initialStockSymbol" in activity and 'stockRoute = "stock/$initialStockSymbol"' in activity
    dependencies = (_text(ANDROID / "gradle/libs.versions.toml") +
                    _text(ANDROID / "app/build.gradle.kts")).lower()
    assert "firebase" not in dependencies and "fcm" not in dependencies


def test_notification_permission_is_requested_at_runtime() -> None:
    activity = _text(KOTLIN / "MainActivity.kt")
    assert "ActivityResultContracts.RequestPermission()" in activity
    assert "Manifest.permission.POST_NOTIFICATIONS" in activity
