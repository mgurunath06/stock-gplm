from __future__ import annotations

import re
import tomllib
from pathlib import Path
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[2]
ANDROID = ROOT / "android"


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_android_scaffold_files_exist() -> None:
    expected = {
        "android/.gitignore",
        "android/settings.gradle.kts",
        "android/build.gradle.kts",
        "android/gradle.properties",
        "android/gradle/libs.versions.toml",
        "android/gradle/wrapper/gradle-wrapper.properties",
        "android/gradlew",
        "android/gradlew.bat",
        "android/app/build.gradle.kts",
        "android/app/src/main/AndroidManifest.xml",
        "android/app/src/main/res/xml/network_security_config.xml",
        "android/app/src/main/res/values/styles.xml",
        "android/app/src/main/java/com/jaitralabs/stockgplm/MainActivity.kt",
        ".github/workflows/android.yml",
        "docs/rebuild/deploy/android-signing.md",
    }
    assert not [path for path in sorted(expected) if not (ROOT / path).is_file()]


def test_pinned_offline_versions() -> None:
    catalog = tomllib.loads(read("android/gradle/libs.versions.toml"))["versions"]
    assert catalog["agp"] == "8.8.2"
    assert catalog["kotlin"] == "2.1.20"
    assert catalog["ksp"] == "2.1.20-1.0.32"
    assert catalog["compose-bom"] == "2024.06.00"
    assert catalog["room"] == "2.6.1"
    assert catalog["okhttp"] == "4.12.0"
    wrapper = read("android/gradle/wrapper/gradle-wrapper.properties")
    assert "gradle-8.11.1-bin.zip" in wrapper


def test_sdk_package_and_release_signing_sources() -> None:
    build = read("android/app/build.gradle.kts")
    assert 'namespace = "com.jaitralabs.stockgplm"' in build
    assert 'applicationId = "com.jaitralabs.stockgplm"' in build
    assert "compileSdk = 36" in build
    assert "minSdk = 29" in build
    assert "targetSdk = 36" in build
    for name in (
        "GPLM_KEYSTORE",
        "GPLM_KEYSTORE_PASSWORD",
        "GPLM_KEY_ALIAS",
        "GPLM_KEY_PASSWORD",
    ):
        assert f'System.getenv("{name}")' in build or f'signingValue("{name}"' in build
    assert 'rootProject.file("keystore.properties")' in build
    assert "assembling an unsigned release APK" in build


def test_manifest_has_exact_permissions_and_cleartext_is_off() -> None:
    manifest = ElementTree.parse(ANDROID / "app/src/main/AndroidManifest.xml").getroot()
    android_name = "{http://schemas.android.com/apk/res/android}name"
    permissions = {node.attrib[android_name] for node in manifest.findall("uses-permission")}
    assert permissions == {
        "android.permission.INTERNET",
        "android.permission.POST_NOTIFICATIONS",
        "android.permission.FOREGROUND_SERVICE",
        "android.permission.FOREGROUND_SERVICE_REMOTE_MESSAGING",
        "android.permission.RECEIVE_BOOT_COMPLETED",
    }
    config = read("android/app/src/main/res/xml/network_security_config.xml")
    assert 'cleartextTrafficPermitted="false"' in config


def test_secret_files_and_password_literals_are_absent() -> None:
    forbidden_files = [
        path
        for path in ANDROID.rglob("*")
        if path.is_file() and (path.suffix.lower() in {".jks", ".keystore"} or path.name == "keystore.properties")
    ]
    assert forbidden_files == []
    literal = re.compile(r"(?i)(?:storePassword|keyPassword|password)\s*[=:]\s*['\"]([^'\"]+)['\"]")
    findings: list[str] = []
    for path in ANDROID.rglob("*"):
        if (not path.is_file() or path.suffix.lower() in {".jar", ".png", ".webp", ".apk", ".dex"}
                or {"build", ".gradle", ".kotlin"} & set(path.relative_to(ANDROID).parts)):  # local build output
            continue
        text = path.read_text(encoding="utf-8")
        for match in literal.finditer(text):
            if not match.group(1).startswith("<"):
                findings.append(f"{path.relative_to(ROOT)}:{match.group(0)}")
    assert findings == []


def test_gitignore_and_ci_are_safe_and_complete() -> None:
    ignored = set(read("android/.gitignore").splitlines())
    assert {"*.jks", "*.keystore", "keystore.properties", "local.properties", "build/"} <= ignored
    workflow = read(".github/workflows/android.yml")
    assert '"rebuild/**"' in workflow and "main" in workflow
    assert "distribution: temurin" in workflow and 'java-version: "21"' in workflow
    assert "assembleDebug assembleRelease" in workflow
    assert "ANDROID_KEYSTORE_B64" in workflow
    assert "upload-artifact@v4" in workflow
    assert "app-debug.apk" in workflow
    assert "release/*.apk" in workflow
    assert not re.search(r"(?i)\b(?:echo|printenv|set\s+-x)\b.*(?:PASSWORD|KEYSTORE_B64)", workflow)

