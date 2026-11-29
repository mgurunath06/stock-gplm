from __future__ import annotations

import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ANDROID = ROOT / "android"
MAIN = ANDROID / "app" / "src" / "main"
KOTLIN = MAIN / "java" / "com" / "jaitralabs" / "stockgplm"


def _text(path: Path) -> str:
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{path} has a UTF-8 BOM"
    return raw.decode("utf-8")


def test_retrofit_routes_exist_in_openapi() -> None:
    source = _text(KOTLIN / "StockApi.kt")
    retrofit_paths = {
        "/" + value.lstrip("/")
        for _, value in re.findall(r'@(GET|POST)\("([^"]+)"\)', source)
    }
    openapi = json.loads(_text(ROOT / "src/stock_gplm/app/api/openapi.json"))
    assert retrofit_paths <= set(openapi["paths"])
    required_reads = {
        "/api/v1/today",
        "/api/v1/signals",
        "/api/v1/stocks/{symbol}",
        "/api/v1/stocks/{symbol}/bars",
        "/api/v1/stocks/{symbol}/fires",
        "/api/v1/strategies",
        "/api/v1/strategies/{id}",
        "/api/v1/recommendations",
        "/api/v1/health",
        "/api/v1/why",
        "/api/v1/events",
    }
    assert required_reads <= retrofit_paths
    assert "/api/v1/confirmations/{id}/confirm" in retrofit_paths
    assert "@POST\n    suspend fun requestWrite" in source


def test_catalog_uses_reviewed_versions_and_required_plugins() -> None:
    catalog = _text(ANDROID / "gradle/libs.versions.toml")
    expected = {
        "retrofit": "2.11.0",
        "kotlinx-serialization-json": "1.7.3",
        "kotlin": "2.1.20",
        "work": "2.9.1",
        "room": "2.6.1",
        "ksp": "2.1.20-1.0.32",
        "coroutines-test": "1.8.1",
        "code-scanner": "16.1.0",
    }
    for name, version in expected.items():
        assert re.search(rf'^{re.escape(name)}\s*=\s*"{re.escape(version)}"$', catalog, re.MULTILINE)
    app_build = _text(ANDROID / "app/build.gradle.kts")
    assert "libs.plugins.kotlin.serialization" in app_build
    assert "libs.androidx.room.ktx" in app_build
    assert "libs.androidx.work.runtime.ktx" in app_build
    assert "libs.google.code.scanner" in app_build


def test_room_cache_and_offline_contract() -> None:
    database = _text(KOTLIN / "CacheDatabase.kt")
    for entity in (
        "TodaySnapshotEntity",
        "SignalsEntity",
        "StrategiesEntity",
        "StockDetailEntity",
        "HealthEntity",
    ):
        assert f"data class {entity}" in database
    assert database.count('@ColumnInfo(name = "fetched_at")') == 5
    assert database.count("val etag: String?") >= 5
    repository = _text(KOTLIN / "StockRepository.kt")
    assert "Flow<RepositoryState>" in repository
    assert "offline - last updated" in repository


def test_worker_is_read_only_and_has_required_constraints() -> None:
    worker = _text(KOTLIN / "BackgroundRefreshWorker.kt")
    for call in ("refreshToday()", "refreshSignals()", "refreshHealth()"):
        assert call in worker
    for forbidden in ("requestWrite(", ".confirm(", "ConfirmationHelper", "RetrofitWriteApi"):
        assert forbidden not in worker
    assert "PeriodicWorkRequestBuilder<BackgroundRefreshWorker>(15, TimeUnit.MINUTES)" in worker
    assert "NetworkType.CONNECTED" in worker
    assert ".setRequiresBatteryNotLow(true)" in worker


def test_release_does_not_log_http_headers_or_bodies() -> None:
    catalog = _text(ANDROID / "gradle/libs.versions.toml").lower()
    sources = "\n".join(_text(path) for path in KOTLIN.glob("*.kt"))
    build = _text(ANDROID / "app/build.gradle.kts")
    assert "logging-interceptor" not in catalog
    assert "HttpLoggingInterceptor" not in sources
    assert "Level.BODY" not in sources
    assert "Level.HEADERS" not in sources
    release = build.split("release {", 1)[1].split("}", 1)[0]
    assert "logging" not in release.lower()


def test_qr_scanner_uses_qr_only_without_camera_permission() -> None:
    activity = _text(KOTLIN / "MainActivity.kt")
    manifest = _text(MAIN / "AndroidManifest.xml")
    assert "GmsBarcodeScanning.getClient" in activity
    assert "Barcode.FORMAT_QR_CODE" in activity
    assert "PairingPayloadParser.parse(scanned" in activity
    assert "android.permission.CAMERA" not in manifest
