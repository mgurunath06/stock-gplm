"""Regression (found live 9 Dec): the paper tracker wrote trade_open through _PaperView, which lacked the method; the error was
swallowed and no entries or outcomes were recorded after S69."""
from stock_gplm.app.api import worker


def test_paper_view_forwards_trade_open() -> None:
    calls = []

    class Target:
        def append_trade_open(self, key, payload):
            calls.append((key, payload))
            return 1

    view = worker._PaperView.__new__(worker._PaperView)
    view.target = Target()
    view.events = []
    assert view.append_trade_open("k", {"entry_price": 1.0}) == 1
    assert calls == [("k", {"entry_price": 1.0})]