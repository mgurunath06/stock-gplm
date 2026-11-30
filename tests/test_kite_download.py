"""Small offline tests for the Kite minute downloader (no network)."""
from __future__ import annotations

import gzip
import hashlib
import json
from datetime import date, datetime

import pytest

from stock_gplm.app import kite_download as kd


def test_checksum_matches_kite_definition():
    assert kd.checksum("k", "r", "s") == hashlib.sha256(b"krs").hexdigest()


def test_windows_cover_range_without_gaps():
    w = kd.windows(date(2015, 1, 1), date(2015, 4, 15), 60)
    assert w[0] == (date(2015, 1, 1), date(2015, 3, 1))
    assert w[-1][1] == date(2015, 4, 15)
    for (_, b), (c, _) in zip(w, w[1:]):
        assert (c - b).days == 1
    assert all((b - a).days < 60 for a, b in w)


def test_token_expiry_and_key_check(tmp_path):
    path = tmp_path / "t.json"
    now = datetime(2026, 12, 1, 9, 0, tzinfo=kd.IST)
    kd.save_token(path, "key1", "tok", now)
    assert kd.load_token(path, "key1", now) == "tok"
    with pytest.raises(kd.TokenExpired):
        kd.load_token(path, "key2", now)
    with pytest.raises(kd.TokenExpired):
        kd.load_token(path, "key1", datetime(2026, 12, 2, 6, 1, tzinfo=kd.IST))


def test_read_env_ignores_comments_and_quotes(tmp_path, monkeypatch):
    monkeypatch.delenv("KITE_API_KEY", raising=False)
    monkeypatch.delenv("KITE_API_SECRET", raising=False)
    f = tmp_path / "kite.env"
    f.write_text("# c\nKITE_API_KEY= 'abc' \nKITE_API_SECRET=xyz\n", encoding="utf-8")
    assert kd.read_env(f) == {"KITE_API_KEY": "abc", "KITE_API_SECRET": "xyz"}


class FakeTransport:
    def __init__(self):
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append(url)
        assert headers["Authorization"] == "token key:tok"
        if url.endswith("/instruments/NSE"):
            csv_text = ("instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,"
                        "lot_size,instrument_type,segment,exchange\n"
                        "738561,2885,RELIANCE,RELIANCE,0,,0,0.05,1,EQ,NSE,NSE\n"
                        "256265,1001,NIFTY 50,NIFTY 50,0,,0,0,0,EQ,INDICES,NSE\n")
            return 200, csv_text.encode()
        candles = [["2015-01-01T09:15:00+0530", 1, 2, 0.5, 1.5, 100]]
        return 200, json.dumps({"status": "success", "data": {"candles": candles}}).encode()


def test_download_writes_manifest_and_resumes(tmp_path):
    cfg = dict(kd.DEFAULTS, data_root=str(tmp_path / "raw"), start="2015-01-01")
    transport = FakeTransport()
    kite = kd.Kite("key", "tok", transport=transport, min_interval_s=0, sleep=lambda s: None)
    first = kd.download(cfg, kite, ["RELIANCE", "NOPE"], end=date(2015, 3, 31), log=lambda m: None)
    assert first["windows_fetched"] == 2 and first["missing"] == ["NOPE"]
    path = kd.window_path(tmp_path / "raw", "RELIANCE", date(2015, 1, 1), date(2015, 3, 1))
    assert gzip.decompress(path.read_bytes()).decode().splitlines()[0] == "timestamp,open,high,low,close,volume"
    assert kd.window_done(path)
    hist_calls = sum("/historical/" in u for u in transport.calls)
    again = kd.download(cfg, kite, ["RELIANCE"], end=date(2015, 3, 31), log=lambda m: None)
    assert again["windows_fetched"] == 0 and again["windows_skipped"] == 2
    assert sum("/historical/" in u for u in transport.calls) == hist_calls
    path.write_bytes(b"corrupt")
    assert not kd.window_done(path)


def test_token_rejection_stops(tmp_path):
    def transport(method, url, headers, body):
        return 403, json.dumps({"status": "error", "error_type": "TokenException", "message": "x"}).encode()
    kite = kd.Kite("key", "tok", transport=transport, min_interval_s=0, sleep=lambda s: None)
    with pytest.raises(kd.TokenExpired):
        kite.instruments()
