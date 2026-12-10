"""Trend indicators. Pure pandas — no Streamlit — so they can be reused in backtests."""
import numpy as np
import pandas as pd

import config

TREND_UP = "Trend up"
TREND_DOWN = "Trend down"
CONFLICT = "Conflict"      # ADX says trend, but EMA side and DI spread do not clearly agree
RANGE = "Range"
NEUTRAL = "Neutral"        # between thresholds: do nothing


def wilder(series: pd.Series, length: int) -> pd.Series:
    return series.ewm(alpha=1 / length, adjust=False, min_periods=length).mean()


def true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    return pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)


def adx(df: pd.DataFrame, length: int):
    up = df["high"].diff()
    down = -df["low"].diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index)

    atr = wilder(true_range(df), length)
    plus_di = 100 * wilder(plus_dm, length) / atr
    minus_di = 100 * wilder(minus_dm, length) / atr
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return wilder(dx, length), plus_di, minus_di


def di_spread(plus_di: pd.Series, minus_di: pd.Series) -> pd.Series:
    """Signed DX: 100 x (+DI - -DI) / (+DI + -DI), from -100 (all down) to +100 (all up)."""
    return 100 * (plus_di - minus_di) / (plus_di + minus_di).replace(0, np.nan)


def di_direction(plus_di: pd.Series, minus_di: pd.Series, spread: pd.Series, spread_min: float):
    """(clearly up, clearly down). With spread_min = 0 this is exactly the old +DI > -DI rule."""
    up = (plus_di > minus_di) & (spread >= spread_min)
    down = ~(plus_di > minus_di) & ~(spread > -spread_min)
    return up, down


def adx_regime(adx_values: pd.Series) -> pd.Series:
    """'trend' / 'range' / 'neutral' with hysteresis."""
    regime, out = "neutral", []
    for v in adx_values:
        if np.isnan(v):
            regime = "neutral"
        elif regime == "trend":
            if v < config.ADX_TREND_OFF:
                regime = "range" if v < config.ADX_RANGE_ON else "neutral"
        elif regime == "range":
            if v > config.ADX_RANGE_OFF:
                regime = "trend" if v > config.ADX_TREND_ON else "neutral"
        else:
            if v > config.ADX_TREND_ON:
                regime = "trend"
            elif v < config.ADX_RANGE_ON:
                regime = "range"
        out.append(regime)
    return pd.Series(out, index=adx_values.index)


def htf_ema(close: pd.Series, rule: str, length: int) -> pd.Series:
    """EMA of a higher timeframe's closes, shown on the lower-timeframe index. Each bar sees the EMA as a
    live chart of that timeframe would at that moment: the current higher-timeframe bar is still forming
    and its close is this bar's close. NaN until there are `length` higher-timeframe bars."""
    hourly = close.resample(rule, label="left", closed="left").last().dropna()
    ema = hourly.ewm(span=length, adjust=False).mean()
    prev = ema.shift(1)                                   # EMA up to the previous completed bar
    bucket = close.index.floor(rule)
    prev_at = prev.reindex(bucket).to_numpy()
    count_at = pd.Series(np.arange(1, len(hourly) + 1), index=hourly.index).reindex(bucket).to_numpy()
    alpha = 2 / (length + 1)
    live = alpha * close.to_numpy() + (1 - alpha) * prev_at
    first = hourly.index[0] if len(hourly) else None
    live = np.where(bucket == first, close.to_numpy(), live)   # very first bar: EMA starts at the close
    return pd.Series(np.where(count_at >= length, live, np.nan), index=close.index)


def htf_closed_side(close: pd.Series, rule: str, length: int) -> pd.Series:
    """For each lower-timeframe bar, once it has closed: +1 if the last completed higher-timeframe bar closed
    above its EMA, -1 if below, NaN until the EMA exists. The last 10m bar of an hour completes that hour."""
    hourly = close.resample(rule, label="left", closed="left").last().dropna()
    ema = hourly.ewm(span=length, adjust=False).mean()
    side = np.sign(hourly - ema).where(np.arange(1, len(hourly) + 1) >= length)
    bucket = close.index.floor(rule)
    bar = pd.Timedelta(config.TIMEFRAME)
    ends_hour = (close.index + bar).floor(rule) != bucket
    current = side.reindex(bucket).to_numpy()              # this bar's own hour (complete only at its last bar)
    previous = side.shift(1).reindex(bucket).to_numpy()   # the hour before
    return pd.Series(np.where(ends_hour, current, previous), index=close.index)


def h1_label(close, ema_h1, closed_side):
    """H1 filter label. "Above"/"Below" when the live price and the last completed H1 bar agree;
    "Waiting" when the last H1 bar closed on the other side and the current hour hasn't confirmed yet."""
    if ema_h1 is None or pd.isna(ema_h1):
        return None
    live = 1 if close > ema_h1 else -1
    if closed_side is None or pd.isna(closed_side) or closed_side == live:
        return "Above" if live > 0 else "Below"
    return "Waiting"


def compute(df: pd.DataFrame) -> pd.DataFrame:
    """Adds all indicator columns to a 10m OHLC frame."""
    out = df.copy()
    out["ema"] = out["close"].ewm(span=config.EMA_LENGTH, adjust=False).mean()
    out["atr"] = wilder(true_range(out), config.ATR_LENGTH)
    out["adx"], out["plus_di"], out["minus_di"] = adx(out, config.ADX_LENGTH)
    out["di_spread"] = di_spread(out["plus_di"], out["minus_di"])
    out["score"] = (out["close"] - out["ema"]) / out["atr"]
    out["natr"] = out["atr"] / out["close"] * 100
    out["regime"] = adx_regime(out["adx"])
    out["ema_h1"] = htf_ema(out["close"], config.H1_RULE, config.H1_EMA_LENGTH)
    out["h1_closed_side"] = htf_closed_side(out["close"], config.H1_RULE, config.H1_EMA_LENGTH)

    # EMA lag: price has crossed the EMA but the EMA still slopes the other way
    out["ema_slope_atr"] = (out["ema"] - out["ema"].shift(config.SLOPE_BARS)) / out["atr"]
    out["ema_lag"] = (
        (np.sign(out["close"] - out["ema"]) != np.sign(out["ema_slope_atr"]))
        & (out["ema_slope_atr"].abs() > config.SLOPE_MIN_ATR)
    )

    above = out["close"] > out["ema"]
    di_up, di_down = di_direction(out["plus_di"], out["minus_di"], out["di_spread"], config.DI_SPREAD_MIN)
    is_trend = out["regime"] == "trend"

    out["state"] = np.select(
        [
            is_trend & above & di_up,
            is_trend & ~above & di_down,
            is_trend,
            out["regime"] == "range",
        ],
        [TREND_UP, TREND_DOWN, CONFLICT, RANGE],
        default=NEUTRAL,
    )

    # EMA needs warm-up before it means anything
    out.loc[out.index[: config.EMA_LENGTH], ["score", "state", "ema_slope_atr", "ema_lag"]] = [
        np.nan, NEUTRAL, np.nan, False
    ]
    return out
