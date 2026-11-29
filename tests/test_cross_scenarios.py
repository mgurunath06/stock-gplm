from types import SimpleNamespace

import numpy as np

from stock_gplm.app.cross_scenarios import analyse, known, plan_stats, source_for
from stock_gplm.app.owner_discover import Search


def data(symbols):
    n = len(symbols)
    return SimpleNamespace(sym=np.array(symbols), dec_ns=np.arange(n) + 1,
        known_ns=np.full((n, 1), 40), bucket=np.full(n, 2),
        fnames=['atr_pct', 'rvol'], F=np.tile([.02, 1.2], (n, 1)),
        R=np.ones((n, 1)), open_end=np.zeros((n, 1)),
        close_ns=np.full((n, 1), 40), filled=np.ones((n, 1)))


def test_future_outcomes_cannot_enter_source():
    d = data(['A'] * 20)
    assert not known(d, 40, 0).any()
    assert known(d, 41, 0).all()
    assert source_for({15: d}, 15, 'A', {}, 40, 12, 0, 5) is None


def test_sector_fallback_precedes_neighbour_timeframe():
    d = data(['A'] * 3 + ['B'] * 20 + ['C'] * 20)
    other = data(['A'] * 30)
    tf, mask, label = source_for({15: d, 30: other}, 15, 'A',
        {'A': 'Bank', 'B': 'Bank', 'C': 'IT'}, 100, 12, 0, 5)
    assert tf == 15 and label == 'BORROWED_SECTOR'
    assert set(d.sym[mask]) == {'A', 'B'}
    tf, mask, label = source_for({15: d, 30: other}, 15, 'A', {}, 100, 12, 0, 5)
    assert tf == 30 and label == 'BORROWED_TIMEFRAME'


def test_own_history_preferred_and_open_trades_not_scored():
    d = data(['A'] * 20)
    assert source_for({15: d}, 15, 'A', {}, 100, 12, 0, 5)[2] == 'OWN'
    d.open_end[0, 0] = 1
    assert plan_stats(d, np.ones(20, bool), 0, 40)['eligible'] == 0
    assert plan_stats(d, np.ones(20, bool), 0, 41)['eligible'] == 19


def test_discovery_serializes_and_scores_only_target_window():
    import json
    d = data(['A'] * 120)
    d.F = np.column_stack([np.tile(np.arange(20), 6), np.ones(120)])
    d.bucket = np.where(d.F[:, 0] >= 10, 2, 0)
    d.known_ns = (d.dec_ns + 2)[:, None]
    d.close_ns = (d.dec_ns + 3)[:, None]
    d.horizons = [26]
    d.plans = ['NEXT_OPEN|SWING|T2R']
    d.times = np.array(['2026-09-01 09:15'] * 120)
    d.t = np.arange(120)
    d.MV = np.ones((120, 1, 9))
    d.MV[:, 0, 0] = np.where(d.bucket == 2, 4., .5)
    d.details = {}
    a = SimpleNamespace(horizon=26, min_history=30, peers=5, min_plan=5)
    sc = dict(quantiles=[.25, .5, .75], max_depth=2, top_singles=5, top_pairs=5,
              keep=3, min_support_move=10, min_support_trade=5, max_frac=.8, z_select=1.)
    r = analyse({15: d}, 15, 'A', {}, 81, 121, a, Search(sc))
    assert r['scenarios'] and r['test_crosses'] == 40
    assert r['scenarios'][0]['target_match']['n'] <= 40
    json.dumps(r, allow_nan=False)


def test_user_threshold_labels_are_not_net_profit_or_path_ordering():
    from stock_gplm.app.cross_scenarios import win_labels
    d = data(['A'] * 3)
    d.MV = np.zeros((3, 1, 9))
    d.MV[:, 0, 2] = [.01, .03, np.nan]
    r = win_labels(d, 0, 2., 'percent')
    assert r.bucket.tolist() == [0, 2, -1]
    assert d.bucket.tolist() == [2, 2, 2]
