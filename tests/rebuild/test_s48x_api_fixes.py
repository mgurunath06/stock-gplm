from __future__ import annotations

from datetime import datetime, timedelta, timezone

from stock_gplm.app.api.handlers import _confirmation_expired


def test_confirmation_boundary_uses_precise_injected_time() -> None:
    created = datetime(2026, 11, 29, 10, 0, 0, 987654, tzinfo=timezone.utc)
    record = {"created": created.isoformat(timespec="seconds"),
              "created_precise": created.isoformat(timespec="microseconds")}
    assert not _confirmation_expired(record, created + timedelta(seconds=119, microseconds=999999))
    assert _confirmation_expired(record, created + timedelta(seconds=120))
