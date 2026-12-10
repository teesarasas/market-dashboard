import numpy as np
import pandas as pd
import pytest

import config
from bot import run, store, telegram
from indicators import signals

NOW = pd.Timestamp("2026-11-24 07:21", tz="UTC")     # Tuesday, a minute after the 07:10 bar closed


def frame(passing, n=40):
    """Indicator-like frame of n 10m bars ending with the bar that closed just before NOW, plus one forming bar.
    passing: list of bools for the closed bars (aligned to the end)."""
    idx = pd.date_range(end=NOW.floor("10min"), periods=n + 1, freq="10min")   # last label = forming bar
    ok = np.zeros(n + 1, bool)
    ok[n - len(passing):n] = passing
    ok[-1] = True                                                               # forming bar always "passes"
    return pd.DataFrame({
        "close": 1.1, "ema_h1": 1.09, "state": np.where(ok, "Trend up", "Range"),
        "adx": np.where(ok, 32.0, 18.0), "di_spread": 40.0, "adr_used": 60.0, "prev_day_pos": 80.0,
        "score": 3.0, "natr": 0.05, "atr": 0.001, "adr": 0.008,
        "open": 1.1, "high": 1.101, "low": 1.099,
    }, index=idx)


ALL = config.SIGNAL_ALERT_CONDITIONS


def test_start_on_last_closed_bar_ignores_forming_bar():
    ind = frame([False] * 6 + [True])
    assert signals.starts(ind, NOW, ALL, 6, 2) == [ind.index[-2]]


def test_no_repeat_while_passing_and_cooldown():
    assert signals.starts(frame([False] * 6 + [True, True]), NOW, ALL, 6, 1) == []          # still passing
    blip = [False] * 6 + [True] + [False] * 3 + [True]                                     # failed only 3 bars
    assert signals.starts(frame(blip), NOW, ALL, 6, 1) == []
    gap = [False] * 6 + [True] + [False] * 6 + [True]                                      # failed 6 bars
    assert signals.starts(frame(gap), NOW, ALL, 6, 1) != []


def test_lookback_catches_a_missed_run_and_stale_data_is_ignored():
    ind = frame([False] * 6 + [True, True])
    assert signals.starts(ind, NOW, ALL, 6, 2) == [ind.index[-3]]
    assert signals.starts(ind, NOW + pd.Timedelta(hours=2), ALL, 6, 2) == []


def test_extra_conditions_block_alert_not_setup():
    ind = frame([False] * 6 + [True])
    ind["ema_h1"] = 1.2                                    # price below the H1 EMA in an uptrend
    assert signals.starts(ind, NOW, config.SIGNAL_RECORD_CONDITIONS, 6, 1) != []
    assert signals.starts(ind, NOW, ALL, 6, 1) == []


def test_message_shows_checks_and_open_trade_warning():
    ind = frame([False] * 6 + [True])
    info = signals.describe("EURUSD", "EUR/USD", ind, ind.index[-2], {"EUR": {"rank": 2}, "USD": {"rank": 7}})
    warn = signals.rule_warnings(info, {"open": [("GBPUSD", "Long"), ("USDJPY", "Long")], "trades_today": 4,
                                        "loss_today_pct": 1.05}, {"GBPUSD": "GBP/USD", "USDJPY": "USD/JPY"})
    text = signals.message(info, warn)
    assert text.startswith("🟢 LONG EURUSD")
    assert "closed 14:20 (Bangkok)" in text                       # 07:10 UTC bar closes 07:20 UTC = 14:20 BKK
    assert "✅ H1 above EMA120" in text and "✅ Score +3.0" in text and "EUR #2 vs USD #7" in text
    assert "⚠️ Open trades: 2 of 2" in text
    assert "Same bet as your open GBPUSD long: both short USD" in text      # EURUSD long also sells USD
    assert "USDJPY" not in text                                              # USDJPY long buys USD: opposite bet
    assert "Trades today: 4 of 4" in text and "daily stop is hit" in text


def test_rule_warnings_quiet_when_all_fine_and_unknown_log():
    info = {"symbol": "XAUUSD", "bought": "XAU", "sold": "USD"}
    assert signals.rule_warnings(info, {"open": [], "trades_today": 1, "loss_today_pct": 0.3}, {}) == [
        "Open trades: 0 of 2"]
    assert signals.rule_warnings(info, {"open": None}, {}) == ["Open trades: unknown (trade log unreachable)"]
    # gold long and an open EURUSD long are the same USD-short bet
    w = signals.rule_warnings(info, {"open": [("EURUSD", "Long")], "trades_today": 1, "loss_today_pct": 0},
                              {"EURUSD": "EUR/USD"})
    assert any("both short USD" in x for x in w)


def test_rollover_pause():
    ny = lambda s: pd.Timestamp(s, tz="America/New_York").tz_convert("UTC")
    assert signals.in_rollover_pause(ny("2026-11-24 16:40"))       # closes 16:50 NY
    assert signals.in_rollover_pause(ny("2026-11-24 17:40"))       # closes 17:50
    assert not signals.in_rollover_pause(ny("2026-11-24 17:50"))   # closes 18:00
    assert not signals.in_rollover_pause(ny("2026-11-24 16:30"))   # closes 16:40


def test_account_status_counts_today_only(monkeypatch, tmp_path):
    from data import tradelog
    log = tradelog.CsvLog(str(tmp_path / "t.csv"))
    base = {"pair": "EURUSD", "side": "Long", "entry": 1.1, "sl": 1.09, "balance": 100_000, "tags": [], "snapshot": {}}
    log.add({**base, "status": "closed", "entry_time": "2026-11-24T02:00:00+00:00", "pnl": -600.0})
    log.add({**base, "status": "closed", "entry_time": "2026-11-24T03:00:00+00:00", "pnl": -500.0})
    log.add({**base, "status": "open", "pair": "GBPUSD", "entry_time": "2026-11-24T06:00:00+00:00"})
    log.add({**base, "status": "closed", "entry_time": "2026-11-23T20:00:00+00:00", "pnl": -900.0})  # yesterday
    log.add({**base, "status": "skipped", "entry_time": "2026-11-24T05:00:00+00:00"})
    monkeypatch.setattr(tradelog, "get_log", lambda: (log, None))
    acc = run.account_status(NOW)
    assert acc["open"] == [("GBPUSD", "Long")] and acc["trades_today"] == 3
    assert abs(acc["loss_today_pct"] - 1.1) < 1e-9


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def __call__(self, token, chat, text, http=None):
        self.sent.append(text)


def test_run_sends_once_and_records(monkeypatch, tmp_path):
    ind_bars = {"EURUSD": frame([False] * 6 + [True], n=200)}
    monkeypatch.setattr(config, "DATA_PROVIDER", "demo")
    monkeypatch.setattr(config, "SIGNAL_DEMO_FILE", str(tmp_path / "s.csv"))
    monkeypatch.setattr(run.fetch, "fetch_10m", lambda p, g: (ind_bars, {}, NOW))
    # skip indicator maths: the frame already has the indicator columns
    monkeypatch.setattr(run, "find_events", lambda bars, now: [
        {"kind": k, **signals.describe("EURUSD", "EUR/USD", bars["EURUSD"], bars["EURUSD"].index[-2], {})}
        for k in ("setup", "alert")])
    monkeypatch.setattr(run, "account_status", lambda now: {"open": [("USDJPY", "Short")], "trades_today": 1,
                                                             "loss_today_pct": 0.0})
    fake = FakeTelegram()
    monkeypatch.setattr(telegram, "send", fake)
    assert run.main([], now=NOW) == 0
    assert len(fake.sent) == 1 and "Open trades: 1 of 2" in fake.sent[0]
    saved = pd.read_csv(tmp_path / "s.csv")
    assert sorted(saved["kind"]) == ["alert", "setup"] and saved.loc[saved.kind == "alert", "sent"].item()
    assert run.main([], now=NOW) == 0                      # second run: already recorded, nothing sent
    assert len(fake.sent) == 1 and len(pd.read_csv(tmp_path / "s.csv")) == 2


def test_weekend_skips_fetch(monkeypatch):
    def boom(*a):
        raise AssertionError("should not fetch on the weekend")
    monkeypatch.setattr(run.fetch, "fetch_10m", boom)
    assert run.main([], now=pd.Timestamp("2026-11-28 12:00", tz="UTC")) == 0     # Saturday


def test_quiet_hours(monkeypatch):
    monkeypatch.setattr(config, "SIGNAL_QUIET_HOURS", (1, 7))
    assert run.quiet(pd.Timestamp("2026-11-24 20:30", tz="UTC"))       # 03:30 Bangkok
    assert not run.quiet(pd.Timestamp("2026-11-24 03:00", tz="UTC"))   # 10:00 Bangkok


def test_telegram_errors_hide_the_token():
    class Boom:
        def post(self, url, **kw):
            import requests
            raise requests.ConnectionError(f"cannot reach {url}")
    with pytest.raises(telegram.TelegramError) as e:
        telegram.send("123:SECRET", "42", "hi", http=Boom())
    assert "SECRET" not in str(e.value)


def test_supabase_known_and_add():
    calls = []

    class Resp:
        def __init__(self, data):
            self.status_code, self._d = 200, data
            self.text = "x" if data is not None else ""

        def json(self):
            return self._d

    class Http:
        def request(self, method, url, params=None, json=None, headers=None, timeout=None):
            calls.append((method, params, json, headers.get("Prefer")))
            return Resp([{"symbol": "EURUSD", "bar_time": "2026-11-24T07:10:00+00:00", "kind": "alert"}]
                        if method == "GET" else None)

    s = store.SupabaseSignals("https://x.supabase.co", "sb_secret_abc", http=Http())
    assert s.known(NOW) == {("EURUSD", pd.Timestamp("2026-11-24 07:10", tz="UTC"), "alert")}
    s.add([{"kind": "setup"}])
    assert calls[-1][0] == "POST" and calls[-1][3] == "return=minimal"


def test_recent_alert_csv_supabase_and_unknown(tmp_path):
    now = pd.Timestamp("2026-11-24 07:35", tz="UTC")
    csv = store.CsvSignals(str(tmp_path / "s.csv"))
    csv.add([{"kind": "alert", "symbol": "EURUSD", "side": "Long", "bar_time": pd.Timestamp("2026-11-24 07:10", tz="UTC")},
             {"kind": "setup", "symbol": "GBPUSD", "side": "Long", "bar_time": pd.Timestamp("2026-11-24 07:20", tz="UTC")},
             {"kind": "alert", "symbol": "EURUSD", "side": "Long", "bar_time": pd.Timestamp("2026-11-24 05:00", tz="UTC")}])
    assert store.recent_alert("EURUSD", "Long", now, csv) == ("yes", pd.Timestamp("2026-11-24 07:10", tz="UTC"))
    assert store.recent_alert("EURUSD", "Short", now, csv) == ("no", None)
    assert store.recent_alert("GBPUSD", "Long", now, csv) == ("no", None)          # setups don't count
    assert store.recent_alert("EURUSD", "Long", now + pd.Timedelta(hours=1), csv) == ("no", None)   # too old

    seen = {}

    class Resp:
        status_code, text = 200, "x"

        def json(self):
            return [{"bar_time": "2026-11-24T07:10:00+00:00"}]

    class Http:
        def request(self, method, url, params=None, json=None, headers=None, timeout=None):
            seen["params"] = dict(params) | {"bar_time": [v for k, v in params if k == "bar_time"]}
            return Resp()

    sb = store.SupabaseSignals("https://x.supabase.co", "sb_secret_abc", http=Http())
    assert store.recent_alert("EURUSD", "Long", now, sb)[0] == "yes"
    assert seen["params"]["kind"] == "eq.alert" and seen["params"]["symbol"] == "eq.EURUSD"

    class Broken:
        def latest_alert(self, *a):
            raise RuntimeError("down")
    assert store.recent_alert("EURUSD", "Long", now, Broken()) == ("unknown", "RuntimeError: down")


def test_one_trade_per_pair_per_day_mutes_but_records(monkeypatch, tmp_path):
    ind_bars = {"EURUSD": frame([False] * 6 + [True], n=200)}
    monkeypatch.setattr(config, "DATA_PROVIDER", "demo")
    monkeypatch.setattr(config, "SIGNAL_DEMO_FILE", str(tmp_path / "s.csv"))
    monkeypatch.setattr(run.fetch, "fetch_10m", lambda p, g: (ind_bars, {}, NOW))
    monkeypatch.setattr(run, "find_events", lambda bars, now: [
        {"kind": "alert", **signals.describe("EURUSD", "EUR/USD", bars["EURUSD"], bars["EURUSD"].index[-2], {})}])
    monkeypatch.setattr(run, "account_status", lambda now: {"open": [], "trades_today": 1, "loss_today_pct": 0.0,
                                                             "pairs_today": {"EURUSD": "short -1.00R"}})
    fake = FakeTelegram()
    monkeypatch.setattr(telegram, "send", fake)
    assert run.main([], now=NOW) == 0
    assert fake.sent == []
    saved = pd.read_csv(tmp_path / "s.csv")
    assert not saved["sent"].item() and "already traded EURUSD today (short -1.00R)" in saved["snapshot"].item()

    monkeypatch.setattr(config, "SIGNAL_MUTE_TRADED_TODAY", False)      # switch off -> sent as before
    assert run.muted_reason({"symbol": "EURUSD"}, {"pairs_today": {"EURUSD": "long open"}}) is None
    monkeypatch.setattr(config, "SIGNAL_MUTE_TRADED_TODAY", True)
    assert run.muted_reason({"symbol": "GBPUSD"}, {"pairs_today": {"EURUSD": "long open"}}) is None
    assert run.muted_reason({"symbol": "EURUSD"}, {"pairs_today": None}) is None   # log unreachable: not muted


def test_pairs_today_lists_each_trade(monkeypatch, tmp_path):
    from data import tradelog
    log = tradelog.CsvLog(str(tmp_path / "t.csv"))
    base = {"pair": "AUDUSD", "entry": 1.1, "sl": 1.09, "balance": 100_000, "tags": [], "snapshot": {}}
    log.add({**base, "status": "closed", "side": "Long", "entry_time": "2026-11-24T02:00:00+00:00",
             "pnl": -150.0, "r_result": -1.0})
    log.add({**base, "status": "open", "side": "Short", "entry_time": "2026-11-24T05:00:00+00:00"})
    log.add({**base, "status": "closed", "pair": "EURUSD", "side": "Long",
             "entry_time": "2026-11-23T20:00:00+00:00", "pnl": 100.0, "r_result": 0.7})   # yesterday
    log.add({**base, "status": "skipped", "pair": "GBPUSD", "side": "Long", "entry_time": "2026-11-24T04:00:00+00:00"})
    monkeypatch.setattr(tradelog, "get_log", lambda: (log, None))
    assert run.account_status(NOW)["pairs_today"] == {"AUDUSD": "long -1.00R, short open"}


def test_h1_waits_for_a_closed_hour_when_the_last_one_disagrees():
    from indicators import trend
    idx = pd.date_range("2026-12-09 00:00", periods=6 * 12, freq="10min", tz="UTC")   # 12 hours of 10m bars
    close = pd.Series(1.0, index=idx)
    close[idx >= "2026-12-09 10:00"] = 0.99          # hour 10 closes below the EMA (~1.0)
    close[idx >= "2026-12-09 11:20"] = 1.01          # hour 11: price pops back above at minute 20
    ema = trend.htf_ema(close, "1h", 3)
    side = trend.htf_closed_side(close, "1h", 3)
    lab = {t.strftime("%H:%M"): trend.h1_label(c, e, s) for t, c, e, s in zip(idx, close, ema, side)}
    assert lab["10:50"] == "Below"                   # hour 10 complete, below
    assert lab["11:20"] == "Waiting" and lab["11:40"] == "Waiting"   # live above, last closed hour below
    assert lab["11:50"] == "Above"                   # the 11:50 bar completes hour 11 above the EMA
    assert trend.h1_label(1.0, np.nan, 1) is None
    assert trend.h1_label(1.01, 1.0, np.nan) == "Above"   # no closed hour yet -> live side only


def test_waiting_blocks_the_alert_until_the_hour_closes():
    f = frame([True] * 7, n=200).copy()
    f["h1_closed_side"] = -1.0                       # last completed H1 bar closed below; live price above
    assert signals.starts(f, NOW, ALL, config.SIGNAL_COOLDOWN_BARS, config.SIGNAL_LOOKBACK_BARS) == []
    assert signals.bar_table(f)["H1 side"].iloc[-2] == "Waiting"
    f["h1_closed_side"] = 1.0
    assert signals.bar_table(f)["H1 side"].iloc[-2] == "Above"


def test_dashboard_uses_last_closed_bar_for_the_hour_side():
    from indicators import snapshot
    idx = pd.date_range("2026-12-09 10:30", periods=3, freq="10min", tz="UTC")     # 10:50 bar is still forming
    ind = pd.DataFrame({"h1_closed_side": [-1.0, -1.0, 1.0]}, index=idx)
    assert snapshot.last_closed_h1_side(ind) == -1.0  # hour 10 isn't complete until the 10:50 bar closes
