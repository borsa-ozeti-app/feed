"""
Piyasa Sade — BIST Anomali Radarı Tarayıcısı (6 Kalibreli Motor)
- TradingView BIST Tarayıcısı ile tüm aktif BIST hisselerini (~625 hisse) alır.
- Yahoo Finance 2mo/1d OHLCV verilerini HTTP Keep-Alive havuzuyla (timeout <= 8 sn)
  çeker ve TradingView resmi kapanışıyla çapraz doğrular.
- 6 kalibreli motor (0-100, yetersiz geçmişte None):
  1) rvol              — Göreli hacim patlaması (bugün / 20G ort.)
  2) pre_move          — Hareket öncesi sıkışma (10G yatay + ATR daralması + hacim)
  3) xu100_divergence  — BIST 100'den belirgin ayrışma (20G, yedek 10G)
  4) parabolic         — Aşırı ısınma / parabolik hızlanma (bölünme korumalı)
  5) gap_reversal      — Boşluklu açılış + gün içi dönüş / fitil reddi (son 3 seans)
  6) unexplained_move  — Son 7 günde eşleşen haber/KAP olmadan güçlü teknik sinyal
- Yalnızca OHLCV ve haber/KAP çapraz kontrolü kullanır; AKD, L2 ve tick taraf
  kimliği ücretsiz veride bulunmaz.
"""
from __future__ import annotations

import concurrent.futures
import email.utils
import json
import math
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

import requests

try:
    from piyasa_sade_engine.bist_calendar import IST_TZ, get_market_status
    from piyasa_sade_engine.movers_aggregator import (
        _clean_company_name,
        _create_session,
        _fetch_all_bist_from_tradingview,
    )
    from piyasa_sade_engine.news_aggregator import (
        USER_AGENT,
        _GENERIC_COMPANY_WORDS,
        _tr_lower,
        clean_title_and_source,
        is_noise,
        sanitize_headline,
    )
except ImportError:
    from bist_calendar import IST_TZ, get_market_status
    from movers_aggregator import (
        _clean_company_name,
        _create_session,
        _fetch_all_bist_from_tradingview,
    )
    from news_aggregator import (
        USER_AGENT,
        _GENERIC_COMPANY_WORDS,
        _tr_lower,
        clean_title_and_source,
        is_noise,
        sanitize_headline,
    )

DATA_NOTE = (
    "AKD, L2 emir defteri ve tick taraf kimliği ücretsiz veride yoktur; "
    "sadece OHLCV + haber/KAP çapraz kontrolü kullanılır."
)

OUTPUT_DIR = Path(__file__).resolve().parent / "output"
ECONOMY_FEED_PATH = OUTPUT_DIR / "economy_feed.json"
ANOMALY_FEED_PATH = OUTPUT_DIR / "anomaly_feed.json"
ANOMALY_STATE_PATH = OUTPUT_DIR / "anomaly_state.json"

TECH_ENGINES: Tuple[str, ...] = (
    "rvol",
    "pre_move",
    "xu100_divergence",
    "parabolic",
    "gap_reversal",
)
VALID_LEVELS = {"strong", "attention", "watch", "normal"}
MAX_ITEMS = 80
STATE_EXPIRY_DAYS = 30
STATE_MIN_SCORE = 60
MIN_FEED_SCORE = 40
PRE_MOVE_FLAG_MIN_SCORE = 45
MAX_NEWS_CHECK_CANDIDATES = 35
NEWS_CHECK_WORKERS = 12
NEWS_CHECK_TIMEOUT_SECONDS = 4
MAX_RECENT_NEWS = 2
YAHOO_TIMEOUT_SECONDS = 8
SPLIT_JUMP_LIMIT = 0.22  # BIST ±%10 devre kesici üstündeki tek gün sıçramaları bölünme kabul edilir


def _clamp_score(val: float) -> int:
    if not math.isfinite(val):
        return 0
    return int(max(0, min(100, round(val))))


def _lin_scale(x: float, x0: float, x1: float, y0: float, y1: float) -> float:
    if x1 <= x0:
        return y1
    t = max(0.0, min(1.0, (x - x0) / (x1 - x0)))
    return y0 + t * (y1 - y0)


def _fmt_tr_num(val: float, decimals: int = 1) -> str:
    return f"{val:.{decimals}f}".replace(".", ",")


def _fmt_tr_pct(val: float, decimals: int = 1, signed: bool = True) -> str:
    sign = "+" if signed and val > 0 else ("-" if val < 0 else "")
    return f"{sign}%{_fmt_tr_num(abs(val), decimals)}"


def _ist_date_from_ts(ts: float) -> date:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(IST_TZ).date()


def _parse_iso_datetime(raw: Any) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_date_key(raw: Any) -> Optional[date]:
    if isinstance(raw, datetime):
        return raw.astimezone(IST_TZ).date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str) and len(raw) >= 10:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None
    return None


def _normalize_ticker(raw: Any) -> str:
    s = str(raw or "").strip().upper()
    if s.endswith(".IS"):
        s = s[:-3]
    return s


def _normalize_bars(bars: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_day: Dict[date, Dict[str, Any]] = {}
    ordered: List[Dict[str, Any]] = []
    for idx, b in enumerate(bars or []):
        if not isinstance(b, dict):
            continue
        close_raw = b.get("close")
        if close_raw is None:
            continue
        try:
            c = float(close_raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(c) or c <= 0:
            continue

        def _opt_price(key: str) -> float:
            val = b.get(key)
            if val is None:
                return c
            try:
                f = float(val)
                return f if math.isfinite(f) and f > 0 else c
            except (TypeError, ValueError):
                return c

        o = _opt_price("open")
        h = max(_opt_price("high"), o, c)
        l = min(_opt_price("low"), o, c)
        vol_raw = b.get("volume")
        try:
            v = float(vol_raw) if vol_raw is not None else 0.0
            if not math.isfinite(v) or v < 0:
                v = 0.0
        except (TypeError, ValueError):
            v = 0.0

        d = _parse_date_key(b.get("date"))
        row = {
            "date": d.isoformat() if d else f"idx-{idx:06d}",
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": v,
        }
        if d is not None:
            by_day[d] = row
        else:
            ordered.append(row)

    if by_day:
        return [by_day[k] for k in sorted(by_day)]
    return ordered


def _window_has_split_artifact(closes: List[float], start_idx: int) -> bool:
    for i in range(max(1, start_idx), len(closes)):
        prev_c = closes[i - 1]
        cur_c = closes[i]
        if prev_c > 0 and abs(cur_c - prev_c) / prev_c > SPLIT_JUMP_LIMIT:
            return True
    return False


def _calc_return_pct(closes: List[float], lookback: int) -> Optional[float]:
    if len(closes) <= lookback:
        return None
    start_idx = len(closes) - 1 - lookback
    if _window_has_split_artifact(closes, start_idx + 1):
        return None
    prev_c = closes[start_idx]
    cur_c = closes[-1]
    if prev_c <= 0 or not math.isfinite(prev_c) or not math.isfinite(cur_c):
        return None
    return ((cur_c - prev_c) / prev_c) * 100.0


def score_to_level(score: int) -> str:
    if score >= 75:
        return "strong"
    if score >= 60:
        return "attention"
    if score >= 40:
        return "watch"
    return "normal"


def compute_calibrated_score(
    engine_scores: Dict[str, Optional[int]],
    is_unexplained: bool = False,
) -> int:
    active = [
        int(engine_scores[k])
        for k in TECH_ENGINES
        if engine_scores.get(k) is not None
    ]
    if not active:
        return 0
    top2 = sorted(active, reverse=True)[:2]
    mean_top2 = sum(top2) / len(top2)
    mean_all = sum(active) / len(active)
    base = 0.55 * mean_top2 + 0.45 * mean_all
    if is_unexplained and base >= 45.0:
        base += 10.0
    return _clamp_score(base)


def _calc_rvol(bars: List[Dict[str, Any]]) -> Tuple[Optional[int], Optional[float]]:
    prior_vols = [b["volume"] for b in bars[-21:-1] if b["volume"] > 0]
    today_vol = bars[-1]["volume"]
    if len(prior_vols) < 5 or today_vol <= 0:
        return None, None
    avg_vol = sum(prior_vols) / len(prior_vols)
    if avg_vol <= 0:
        return None, None
    rvol = today_vol / avg_vol
    if rvol < 1.6:
        score = 0
    elif rvol < 2.0:
        score = _clamp_score(_lin_scale(rvol, 1.6, 2.0, 20.0, 45.0))
    elif rvol < 3.5:
        score = _clamp_score(_lin_scale(rvol, 2.0, 3.5, 45.0, 78.0))
    elif rvol < 6.0:
        score = _clamp_score(_lin_scale(rvol, 3.5, 6.0, 78.0, 96.0))
    else:
        score = 100
    return score, rvol


def _calc_pre_move(
    bars: List[Dict[str, Any]],
    ret_10d: Optional[float],
    rvol: Optional[float],
) -> Tuple[Optional[int], Optional[float]]:
    if len(bars) < 21 or ret_10d is None or rvol is None:
        return None, None
    trs: List[float] = []
    for i in range(max(1, len(bars) - 20), len(bars)):
        prev_c = bars[i - 1]["close"]
        b = bars[i]
        if prev_c > 0 and abs(b["close"] - prev_c) / prev_c > SPLIT_JUMP_LIMIT:
            continue
        tr = max(
            b["high"] - b["low"],
            abs(b["high"] - prev_c),
            abs(b["low"] - prev_c),
        )
        if math.isfinite(tr) and tr >= 0:
            trs.append(tr)
    if len(trs) < 15:
        return None, None
    atr_5 = sum(trs[-5:]) / 5.0
    atr_20 = sum(trs) / len(trs)
    if atr_20 <= 0:
        return None, None
    atr_ratio = atr_5 / atr_20

    if abs(ret_10d) <= 8.0 and atr_ratio < 0.90 and rvol >= 1.4:
        comp = _lin_scale(0.90 - atr_ratio, 0.0, 0.40, 38.0, 78.0)
        vol_bonus = _lin_scale(rvol, 1.4, 3.2, 8.0, 22.0)
        quiet_bonus = 8.0 if abs(ret_10d) <= 4.5 else 0.0
        return _clamp_score(comp + vol_bonus + quiet_bonus), atr_ratio
    return 0, atr_ratio


def _calc_xu100_divergence(
    ret_20d: Optional[float],
    ret_10d: Optional[float],
    xu100_ret_20d: Optional[float],
    xu100_ret_10d: Optional[float],
) -> Tuple[Optional[int], Optional[float], Optional[int]]:
    vs: Optional[float] = None
    horizon: Optional[int] = None
    if ret_20d is not None and xu100_ret_20d is not None:
        vs = ret_20d - xu100_ret_20d
        horizon = 20
    elif ret_10d is not None and xu100_ret_10d is not None:
        vs = ret_10d - xu100_ret_10d
        horizon = 10
    if vs is None:
        return None, None, None

    div = abs(vs)
    if div < 10.0:
        score = 0
    elif div < 25.0:
        score = _clamp_score(_lin_scale(div, 10.0, 25.0, 25.0, 75.0))
    elif div < 45.0:
        score = _clamp_score(_lin_scale(div, 25.0, 45.0, 75.0, 95.0))
    else:
        score = 100
    return score, vs, horizon


def _calc_parabolic(
    closes: List[float],
    ret_10d: Optional[float],
    ret_20d: Optional[float],
) -> Tuple[Optional[int], int]:
    if len(closes) < 11:
        return None, 0
    big_bars = 0
    clean_bars = 0
    start_idx = max(1, len(closes) - 10)
    for i in range(start_idx, len(closes)):
        prev_c = closes[i - 1]
        if prev_c <= 0:
            continue
        daily_ret = (closes[i] - prev_c) / prev_c
        if abs(daily_ret) > SPLIT_JUMP_LIMIT:
            continue
        clean_bars += 1
        if daily_ret >= 0.065:
            big_bars += 1
    if clean_bars == 0 and ret_10d is None and ret_20d is None:
        return None, 0
    if ret_20d is not None and ret_20d < 0:
        return 0, big_bars

    parts: List[float] = []
    if ret_20d is not None and ret_20d >= 25.0:
        parts.append(min(100.0, 45.0 + (ret_20d - 25.0) * 1.5))
    if ret_10d is not None and ret_10d >= 18.0:
        parts.append(min(100.0, 50.0 + (ret_10d - 18.0) * 2.0))
    if big_bars >= 2:
        parts.append(min(100.0, 45.0 + (big_bars - 2) * 18.0))

    if not parts:
        return 0, big_bars
    score = max(parts)
    if len(parts) >= 2:
        score += 10.0
    return _clamp_score(score), big_bars


def _calc_gap_reversal(bars: List[Dict[str, Any]]) -> Tuple[Optional[int], Optional[float]]:
    if len(bars) < 2:
        return None, None
    best_score = 0.0
    best_gap_pct: Optional[float] = None
    last_idx = len(bars) - 1
    start_idx = max(1, len(bars) - 3)
    for i in range(start_idx, len(bars)):
        prev_c = bars[i - 1]["close"]
        if prev_c <= 0:
            continue
        b = bars[i]
        gap = (b["open"] - prev_c) / prev_c
        if abs(gap) > SPLIT_JUMP_LIMIT or abs(gap) < 0.035:
            continue

        rng = max(0.0, b["high"] - b["low"])
        reversed_intraday = False
        wick_ratio = 0.0
        if gap > 0:
            reversed_intraday = b["close"] < b["open"]
            if rng > 0:
                wick_ratio = (b["high"] - max(b["open"], b["close"])) / rng
        else:
            reversed_intraday = b["close"] > b["open"]
            if rng > 0:
                wick_ratio = (min(b["open"], b["close"]) - b["low"]) / rng

        if not reversed_intraday and wick_ratio < 0.45:
            continue

        base = _lin_scale(abs(gap), 0.035, 0.10, 35.0, 82.0)
        bonus = 0.0
        if reversed_intraday:
            bonus += 12.0
        if wick_ratio >= 0.45:
            bonus += _lin_scale(wick_ratio, 0.45, 0.85, 6.0, 14.0)
        recency = 1.0 - 0.10 * (last_idx - i)
        candidate = (base + bonus) * recency
        if candidate > best_score:
            best_score = candidate
            best_gap_pct = gap * 100.0

    return _clamp_score(best_score), best_gap_pct


def _build_evidences(
    engine_scores: Dict[str, Optional[int]],
    *,
    rvol: Optional[float],
    ret_10d: Optional[float],
    ret_20d: Optional[float],
    vs_xu100: Optional[float],
    vs_horizon: Optional[int],
    atr_ratio: Optional[float],
    big_bars: int,
    gap_pct: Optional[float],
    is_unexplained: bool,
) -> List[str]:
    ranked: List[Tuple[int, str]] = []
    s_rvol = engine_scores.get("rvol")
    if s_rvol is not None and s_rvol >= 20 and rvol is not None:
        ranked.append((s_rvol, f"Hacim 20G ortalamanın {_fmt_tr_num(rvol, 1)} katına çıktı"))

    s_pre = engine_scores.get("pre_move")
    if s_pre is not None and s_pre >= 20 and atr_ratio is not None and ret_10d is not None:
        ranked.append((
            s_pre,
            f"10G yatay bantta ({_fmt_tr_pct(ret_10d)}) ATR sıkışması ve hacim artışı",
        ))

    s_div = engine_scores.get("xu100_divergence")
    if s_div is not None and s_div >= 25 and vs_xu100 is not None:
        yon = "pozitif" if vs_xu100 >= 0 else "negatif"
        h_lbl = f"{vs_horizon or 20}G"
        ranked.append((
            s_div,
            f"BIST 100'e göre {h_lbl} {_fmt_tr_pct(vs_xu100)} {yon} ayrışma",
        ))

    s_par = engine_scores.get("parabolic")
    if s_par is not None and s_par >= 30:
        if ret_20d is not None and ret_20d >= 25.0:
            ranked.append((
                s_par,
                f"20G {_fmt_tr_pct(ret_20d)} hızlı yükseliş ({big_bars} güçlü gün)",
            ))
        elif ret_10d is not None and ret_10d >= 18.0:
            ranked.append((
                s_par,
                f"10G {_fmt_tr_pct(ret_10d)} aşırı hızlanma eğilimi",
            ))
        else:
            ranked.append((
                s_par,
                f"Son 10 seansta {big_bars} adet sert yükseliş günü",
            ))

    s_gap = engine_scores.get("gap_reversal")
    if s_gap is not None and s_gap >= 25 and gap_pct is not None:
        ranked.append((
            s_gap,
            f"{_fmt_tr_pct(gap_pct)} boşluklu açılış sonrası gün içi dönüş/fitil reddi",
        ))

    ranked.sort(key=lambda x: x[0], reverse=True)
    evidences = [msg for _, msg in ranked[:3]]
    if is_unexplained:
        evidences.append("Son 7 günde eşleşen haber/KAP kaydı yok")
    return evidences[:4]


def _build_alternative(engine_scores: Dict[str, Optional[int]], is_unexplained: bool) -> str:
    dominant = max(
        TECH_ENGINES,
        key=lambda k: engine_scores.get(k) if engine_scores.get(k) is not None else -1,
    )
    if dominant == "pre_move":
        return "Bilanço veya sektör katalizörü öncesi olağan volatilite sıkışması olabilir."
    if dominant == "rvol":
        return "Kurumsal portföy değişimi, endeks düzenlemesi veya blok işlem kaynaklı olabilir."
    if dominant == "parabolic":
        return "Sektörel momentum veya güçlü bilanço fiyatlaması sürüyor olabilir."
    if dominant == "gap_reversal":
        return "Seans açılışındaki likidite dengesizliği veya kâr realizasyonu olabilir."
    if is_unexplained:
        return "Haber akışı dışında kalan yerel kurum hareketi veya sektör bazlı geçiş olabilir."
    return "Endeks dışı sektör rotasyonu veya olağan piyasa dalgalanması olabilir."


def _determine_phase_label(
    engine_scores: Dict[str, Optional[int]],
    *,
    is_pre_move: bool,
    ret_20d: Optional[float],
) -> str:
    if is_pre_move and (ret_20d is None or abs(ret_20d) <= 12.0):
        return "Erken Sıkışma (Pre-Move)"
    if (engine_scores.get("parabolic") or 0) >= 65:
        return "Aşırı Hareket (Pump Riski)"
    if (engine_scores.get("rvol") or 0) >= 65:
        return "Hacim Patlaması"
    if (engine_scores.get("gap_reversal") or 0) >= 60:
        return "Boşluk & Dönüş"
    if (engine_scores.get("xu100_divergence") or 0) >= 60:
        return "Endeksten Sert Ayrışma"
    return "Olağandışı Hareket"


def _build_summary_tr(
    phase_label: str,
    *,
    change_1d: float,
    rvol: Optional[float],
    ret_10d: Optional[float],
    ret_20d: Optional[float],
    vs_xu100: Optional[float],
    vs_horizon: Optional[int],
    gap_pct: Optional[float],
    is_unexplained: bool,
    news_count_7d: int,
) -> str:
    def _with_news_tail(core: str, *, allow_rvol_tail: bool = False) -> str:
        if is_unexplained:
            return f"{core}; son 7 günde eşleşen KAP/haber kaydı bulunmadı."
        if news_count_7d > 0:
            return f"{core}; son 7 günde {news_count_7d} haber/KAP kaydı eşleşti."
        if allow_rvol_tail and rvol is not None and rvol >= 1.8:
            return f"{core}; hacim ortalamanın {_fmt_tr_num(rvol, 1)} katına çıktı."
        return f"{core}."

    if phase_label == "Erken Sıkışma (Pre-Move)":
        if rvol is not None:
            if is_unexplained:
                return (
                    f"Son 10 günde dar bantta sıkışırken hacim ortalamanın "
                    f"{_fmt_tr_num(rvol, 1)} katına çıktı; son 7 günde eşleşen KAP/haber kaydı bulunmadı."
                )
            return (
                f"Son 10 günde dar bantta sıkışırken hacim ortalamanın "
                f"{_fmt_tr_num(rvol, 1)} katına çıktı — erken kırılım sinyali."
            )
        return "Son 10 günde dar fiyat bandında sıkışma gözleniyor — erken kırılım sinyali."

    if phase_label == "Aşırı Hareket (Pump Riski)":
        if ret_20d is not None and ret_20d >= 20.0:
            core = f"20 günde {_fmt_tr_pct(ret_20d)} yükselerek aşırı hareket bölgesine girdi"
        elif ret_10d is not None and ret_10d >= 15.0:
            core = f"10 günde {_fmt_tr_pct(ret_10d)} yükselerek aşırı hareket bölgesine girdi"
        else:
            core = "Son seanslarda peş peşe sert yükselişlerle aşırı hızlandı"
        return _with_news_tail(core, allow_rvol_tail=True)

    if phase_label == "Hacim Patlaması":
        rvol_txt = _fmt_tr_num(rvol, 1) if rvol is not None else "2,0"
        core = (
            f"İşlem hacmi 20 günlük ortalamanın {rvol_txt} katına çıkarken "
            f"gün içi değişim {_fmt_tr_pct(change_1d)} oldu"
        )
        return _with_news_tail(core)

    if phase_label == "Boşluk & Dönüş":
        if gap_pct is not None:
            core = f"{_fmt_tr_pct(gap_pct)} boşluklu açılışın ardından gün içi sert yön dönüşü görüldü"
        else:
            core = "Boşluklu açılışın ardından gün içi sert yön dönüşü görüldü"
        return _with_news_tail(core)

    if phase_label == "Endeksten Sert Ayrışma":
        if vs_xu100 is not None:
            h = vs_horizon or 20
            yon = "yukarı" if vs_xu100 >= 0 else "aşağı"
            core = f"{h} günde {_fmt_tr_pct(vs_xu100)} farkla BIST 100'den {yon} yönlü sert ayrıştı"
        else:
            core = "BIST 100 endeksinden belirgin biçimde ayrıştı"
        return _with_news_tail(core, allow_rvol_tail=True)

    if ret_20d is not None and abs(ret_20d) >= 15.0:
        core = f"20 günde {_fmt_tr_pct(ret_20d)} hareketle olağan seyrinin dışına çıktı"
    elif rvol is not None and rvol >= 1.6:
        core = (
            f"Hacim 20 günlük ortalamanın {_fmt_tr_num(rvol, 1)} katına çıkarken "
            f"fiyat {_fmt_tr_pct(change_1d)} değişti"
        )
    else:
        core = f"Günlük {_fmt_tr_pct(change_1d)} değişimle olağan fiyat-hacim bandının dışına çıktı"
    return _with_news_tail(core)


def _normalize_recent_news(items: Optional[List[Dict[str, Any]]]) -> List[Dict[str, str]]:
    if not items:
        return []
    cleaned: List[Dict[str, str]] = []
    seen: set[str] = set()
    for entry in items:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "").strip()
        source = str(entry.get("source") or "").strip() or "Ekonomi Kaynağı"
        pub = str(entry.get("published_at") or "").strip()
        if not title:
            continue
        key = _tr_lower(title)[:60]
        if key in seen:
            continue
        seen.add(key)
        cleaned.append({
            "title": title,
            "source": source,
            "published_at": pub,
        })
        if len(cleaned) >= MAX_RECENT_NEWS:
            break
    return cleaned


def score_symbol_bars(
    bars: List[Dict[str, Any]],
    *,
    xu100_ret_20d: Optional[float] = None,
    xu100_ret_10d: Optional[float] = None,
    news_count_7d: int = 0,
    news_cross_check_available: bool = True,
    recent_news: Optional[List[Dict[str, Any]]] = None,
    symbol: str = "",
    name: str = "",
) -> Optional[Dict[str, Any]]:
    norm = _normalize_bars(bars)
    if len(norm) < 2:
        return None

    closes = [b["close"] for b in norm]
    last_close = closes[-1]
    prev_close = closes[-2]
    change_1d = ((last_close - prev_close) / prev_close) * 100.0 if prev_close > 0 else 0.0
    if abs(change_1d) > 11.5 and abs(change_1d) > SPLIT_JUMP_LIMIT * 100.0:
        return None

    ret_10d = _calc_return_pct(closes, 10)
    ret_20d = _calc_return_pct(closes, 20)

    s_rvol, rvol = _calc_rvol(norm)
    s_pre, atr_ratio = _calc_pre_move(norm, ret_10d, rvol)
    s_div, vs_xu100, vs_horizon = _calc_xu100_divergence(
        ret_20d, ret_10d, xu100_ret_20d, xu100_ret_10d
    )
    s_par, big_bars = _calc_parabolic(closes, ret_10d, ret_20d)
    s_gap, gap_pct = _calc_gap_reversal(norm)

    tech_scores: Dict[str, Optional[int]] = {
        "rvol": s_rvol,
        "pre_move": s_pre,
        "xu100_divergence": s_div,
        "parabolic": s_par,
        "gap_reversal": s_gap,
    }
    active_tech = [v for v in tech_scores.values() if v is not None]
    if not active_tech:
        return None

    max_tech = max(active_tech)
    if news_cross_check_available:
        is_unexplained = (int(news_count_7d) == 0) and (max_tech >= 50)
        if is_unexplained:
            s_unexp: Optional[int] = min(95, _clamp_score(80.0 + (max_tech - 50) * 0.30))
        else:
            s_unexp = 0
    else:
        is_unexplained = False
        s_unexp = None

    engine_scores: Dict[str, Optional[int]] = {
        **tech_scores,
        "unexplained_move": s_unexp,
    }

    total_score = compute_calibrated_score(engine_scores, is_unexplained=is_unexplained)
    is_pre_move = (
        engine_scores["pre_move"] is not None
        and engine_scores["pre_move"] >= PRE_MOVE_FLAG_MIN_SCORE
    )
    # Pre-Move (erken sıkışma) hisseleri doğası gereği henüz parabolik/ayrışma üretmediği için
    # güçlü sıkışma + hacim artışında 40 altı eşikte elenmemesi için taban skor korunur.
    if is_pre_move and rvol is not None and rvol >= 1.4:
        pre_floor = min(68, int(round(engine_scores["pre_move"] * 0.78)))
        if total_score < pre_floor:
            total_score = pre_floor
    level = score_to_level(total_score)
    active_engine_count = sum(1 for v in engine_scores.values() if v is not None)
    phase_label = _determine_phase_label(
        engine_scores,
        is_pre_move=is_pre_move,
        ret_20d=ret_20d,
    )
    summary_tr = _build_summary_tr(
        phase_label,
        change_1d=change_1d,
        rvol=rvol,
        ret_10d=ret_10d,
        ret_20d=ret_20d,
        vs_xu100=vs_xu100,
        vs_horizon=vs_horizon,
        gap_pct=gap_pct,
        is_unexplained=is_unexplained,
        news_count_7d=int(news_count_7d),
    )
    normalized_news = _normalize_recent_news(recent_news)

    vs_xu100_20d = (
        round(ret_20d - xu100_ret_20d, 2)
        if ret_20d is not None and xu100_ret_20d is not None
        else None
    )

    evidences = _build_evidences(
        engine_scores,
        rvol=rvol,
        ret_10d=ret_10d,
        ret_20d=ret_20d,
        vs_xu100=vs_xu100,
        vs_horizon=vs_horizon,
        atr_ratio=atr_ratio,
        big_bars=big_bars,
        gap_pct=gap_pct,
        is_unexplained=is_unexplained,
    )
    alternative = _build_alternative(engine_scores, is_unexplained)

    return {
        "symbol": _normalize_ticker(symbol),
        "name": (name or _normalize_ticker(symbol)).strip(),
        "price": round(last_close, 2),
        "change_1d": round(change_1d, 2),
        "ret_10d": round(ret_10d, 2) if ret_10d is not None else None,
        "ret_20d": round(ret_20d, 2) if ret_20d is not None else None,
        "vs_xu100_20d": vs_xu100_20d,
        "rvol": round(rvol, 2) if rvol is not None else None,
        "score": total_score,
        "level": level,
        "is_pre_move": is_pre_move,
        "phase_label": phase_label,
        "summary_tr": summary_tr,
        "is_unexplained": is_unexplained,
        "news_count_7d": int(news_count_7d),
        "recent_news": normalized_news,
        "active_engine_count": active_engine_count,
        "engine_scores": engine_scores,
        "evidences": evidences,
        "alternative": alternative,
    }


def _load_recent_news_data(
    economy_feed_path: Path = ECONOMY_FEED_PATH,
    now_utc: Optional[datetime] = None,
    known_symbols: Optional[set[str]] = None,
) -> Tuple[Dict[str, int], Dict[str, List[Dict[str, str]]], int]:
    if not economy_feed_path.exists():
        return {}, {}, 0
    try:
        payload = json.loads(economy_feed_path.read_text(encoding="utf-8"))
    except Exception:
        return {}, {}, 0

    ref = now_utc or datetime.now(timezone.utc)
    cutoff = ref - timedelta(days=7)
    title_candidates = {
        s for s in (known_symbols or set()) if len(s) >= 4
    }
    title_token_re = re.compile(r"(?<![A-ZÇĞİÖŞÜ0-9])([A-Z0-9]{4,})(?![A-ZÇĞİÖŞÜ0-9])")

    counts: Dict[str, int] = {}
    refs_by_sym: Dict[str, List[Tuple[datetime, Dict[str, str]]]] = {}
    tagged_article_count = 0
    for article in payload.get("articles") or []:
        if not isinstance(article, dict):
            continue
        pub_dt = _parse_iso_datetime(article.get("published_at"))
        if pub_dt is None or pub_dt < cutoff:
            continue

        matched_in_article: set[str] = set()
        for raw_t in article.get("related_tickers") or []:
            sym = _normalize_ticker(raw_t)
            if sym:
                matched_in_article.add(sym)

        title = str(article.get("title") or "").strip()
        if not matched_in_article and title_candidates and title:
            for token in title_token_re.findall(title):
                if token in title_candidates:
                    matched_in_article.add(token)

        if matched_in_article:
            tagged_article_count += 1
            source = str(article.get("source") or "").strip() or "Ekonomi Kaynağı"
            ref_obj = {
                "title": sanitize_headline(title) if title else "",
                "source": source,
                "published_at": pub_dt.isoformat(),
            }
            for sym in matched_in_article:
                counts[sym] = counts.get(sym, 0) + 1
                if ref_obj["title"]:
                    refs_by_sym.setdefault(sym, []).append((pub_dt, ref_obj))

    recent_by_sym: Dict[str, List[Dict[str, str]]] = {}
    for sym, entries in refs_by_sym.items():
        entries.sort(key=lambda pair: pair[0], reverse=True)
        recent_by_sym[sym] = _normalize_recent_news([r for _, r in entries])
    return counts, recent_by_sym, tagged_article_count


def _load_recent_news_counts(
    economy_feed_path: Path = ECONOMY_FEED_PATH,
    now_utc: Optional[datetime] = None,
    known_symbols: Optional[set[str]] = None,
) -> Tuple[Dict[str, int], int]:
    counts, _, tagged_count = _load_recent_news_data(
        economy_feed_path,
        now_utc=now_utc,
        known_symbols=known_symbols,
    )
    return counts, tagged_count


_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:T\.?\s*A\.?\s*[ŞS]\.?|A\.?\s*[ŞS]\.?|T\.?\s*A\.?\s*O\.?|A\.?\s*O\.?|LTD\.?|INC\.?)\b\.?",
    re.IGNORECASE,
)


def _extract_distinctive_company_query_name(symbol: str, company_name: str) -> str:
    raw = (company_name or "").strip()
    if not raw:
        return ""
    cleaned = _LEGAL_SUFFIX_RE.sub(" ", raw)
    cleaned = re.sub(r"[-/(),]+", " ", cleaned)
    words = [w.strip(" .") for w in cleaned.split() if w.strip(" .")]
    if not words:
        return ""

    if len(words) >= 3 and _tr_lower(words[0]) in {"türkiye", "t"}:
        next_low = _tr_lower(words[1])
        if next_low not in _GENERIC_COMPANY_WORDS:
            words = words[1:]

    w0 = words[0]
    w0_low = _tr_lower(w0)
    if len(w0) >= 6 and w0_low not in _GENERIC_COMPANY_WORDS:
        candidate = w0
    elif len(words) >= 3 and (
        (w0_low in {"türk", "türkiye"} and _tr_lower(words[1]) in {"hava", "iş", "halk", "garanti", "vakıflar"})
        or _tr_lower(words[1]) == "ve"
    ):
        candidate = " ".join(words[:3])
    elif len(words) >= 2:
        candidate = " ".join(words[:2])
    else:
        candidate = w0

    candidate = candidate.strip()
    if len(candidate) < 3 or _normalize_ticker(candidate) == _normalize_ticker(symbol):
        return ""
    return candidate


_STATIC_HUB_NEWS_RE = re.compile(
    r"(?:şirket profili|ortaklık yapısı|haberleri ve kap açıklamaları|"
    r"hisse senedi fiyatları|canlı borsa|en çok yükselen hisseler|"
    r"en çok düşen hisseler|en çok kazandıran hisseler|en çok kaybettiren hisseler|"
    r"temettü takvimi|temettü verecek hisseler)",
    re.IGNORECASE,
)


def _build_symbol_relevance_re(symbol: str, short_name: str) -> re.Pattern[str]:
    terms: List[str] = []
    sym_low = _tr_lower(symbol).strip()
    if sym_low:
        terms.append(re.escape(sym_low) + r"(?:\.e)?")
    sn_low = _tr_lower(short_name).strip()
    if sn_low and len(sn_low) >= 3:
        terms.append(re.escape(sn_low))
        parts = sn_low.split()
        if len(parts) >= 2 and len(parts[0]) >= 5 and parts[0] not in _GENERIC_COMPANY_WORDS:
            terms.append(re.escape(parts[0]))
    return re.compile(
        r"(?<![a-zçğıöşü0-9])(?:" + "|".join(terms) + r")(?![a-zçğıöşü0-9])"
    )


def _fetch_symbol_recent_news(
    session: requests.Session,
    symbol: str,
    company_name: str,
    *,
    now_utc: Optional[datetime] = None,
    timeout: int = NEWS_CHECK_TIMEOUT_SECONDS,
) -> Tuple[bool, int, List[Dict[str, str]]]:
    """
    Tek bir BIST hissesi icin son 7 gunluk hedefli Google News RSS taramasi yapar.
    Donus: (endpoint_basarili_mi, son_7g_haber_sayisi, en_guncel_2_haber_ref)
    """
    sym = _normalize_ticker(symbol)
    if not sym:
        return False, 0, []

    short_name = _extract_distinctive_company_query_name(sym, company_name)
    if short_name:
        query = f'("{sym}" OR "{short_name}") (borsa OR KAP OR hisse) when:7d'
    else:
        query = f'"{sym}" (borsa OR KAP OR hisse) when:7d'

    url = (
        f"https://news.google.com/rss/search?q={quote_plus(query)}"
        "&hl=tr&gl=TR&ceid=TR:tr"
    )
    try:
        resp = session.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
        if resp.status_code != 200:
            return False, 0, []
        root = ET.fromstring(resp.content)
    except Exception:
        return False, 0, []

    ref_utc = now_utc or datetime.now(timezone.utc)
    cutoff = ref_utc - timedelta(days=7)
    max_future = ref_utc + timedelta(days=1)
    relevance_re = _build_symbol_relevance_re(sym, short_name)

    matched: List[Tuple[datetime, Dict[str, str]]] = []
    seen_titles: set[str] = set()
    for item in root.findall(".//item"):
        raw_title = (item.findtext("title") or "").strip()
        pub_raw = (item.findtext("pubDate") or "").strip()
        if not raw_title or not pub_raw:
            continue
        try:
            pub_dt = email.utils.parsedate_to_datetime(pub_raw)
            if pub_dt.tzinfo is None:
                pub_dt = pub_dt.replace(tzinfo=timezone.utc)
            pub_dt = pub_dt.astimezone(timezone.utc)
        except Exception:
            continue
        if pub_dt < cutoff or pub_dt > max_future:
            continue

        source_el = item.find("source")
        explicit_source = (source_el.text or "").strip() if source_el is not None else ""
        title, source = clean_title_and_source(raw_title, explicit_source)
        title = sanitize_headline(title)
        if (
            not title
            or is_noise(title, source)
            or _STATIC_HUB_NEWS_RE.search(title)
            or not relevance_re.search(_tr_lower(title))
        ):
            continue

        dedupe_key = _tr_lower(title)[:60]
        if dedupe_key in seen_titles:
            continue
        seen_titles.add(dedupe_key)
        matched.append((
            pub_dt,
            {
                "title": title,
                "source": source,
                "published_at": pub_dt.isoformat(),
            },
        ))

    matched.sort(key=lambda pair: pair[0], reverse=True)
    refs = [ref for _, ref in matched[:MAX_RECENT_NEWS]]
    return True, len(matched), refs


def _merge_news_sources(
    econ_count: int,
    econ_refs: List[Dict[str, str]],
    rss_count: int,
    rss_refs: List[Dict[str, str]],
) -> Tuple[int, List[Dict[str, str]]]:
    rss_keys = {_tr_lower(r.get("title", ""))[:60] for r in rss_refs if r.get("title")}
    overlap = sum(
        1 for e in econ_refs if _tr_lower(e.get("title", ""))[:60] in rss_keys
    )
    total_count = max(0, int(econ_count) + int(rss_count) - overlap)
    combined = list(rss_refs) + list(econ_refs)
    combined.sort(key=lambda r: str(r.get("published_at") or ""), reverse=True)
    return total_count, _normalize_recent_news(combined)


def _fetch_yahoo_ohlcv(
    session: requests.Session,
    yahoo_symbol: str,
    *,
    tv_close: Optional[float] = None,
    tv_prev: Optional[float] = None,
    tv_volume: Optional[float] = None,
    timeout: int = YAHOO_TIMEOUT_SECONDS,
) -> List[Dict[str, Any]]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}?interval=1d&range=2mo"
    try:
        resp = session.get(url, timeout=timeout)
        if resp.status_code != 200:
            return []
        res = ((resp.json().get("chart") or {}).get("result") or [None])[0]
        if not res:
            return []
        timestamps = res.get("timestamp") or []
        quote = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        opens = quote.get("open") or []
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []
        volumes = quote.get("volume") or []

        bars: List[Dict[str, Any]] = []
        for idx, t in enumerate(timestamps):
            c = closes[idx] if idx < len(closes) else None
            if t is None or c is None:
                continue
            try:
                cf = float(c)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(cf) or cf <= 0:
                continue

            def _pick(arr: List[Any], fallback: float) -> float:
                if idx >= len(arr) or arr[idx] is None:
                    return fallback
                try:
                    fv = float(arr[idx])
                    return fv if math.isfinite(fv) and fv > 0 else fallback
                except (TypeError, ValueError):
                    return fallback

            of = _pick(opens, cf)
            hf = max(_pick(highs, cf), of, cf)
            lf = min(_pick(lows, cf), of, cf)
            vf = 0.0
            if idx < len(volumes) and volumes[idx] is not None:
                try:
                    fv = float(volumes[idx])
                    if math.isfinite(fv) and fv >= 0:
                        vf = fv
                except (TypeError, ValueError):
                    vf = 0.0

            d_ist = _ist_date_from_ts(float(t))
            row = {
                "date": d_ist.isoformat(),
                "open": of,
                "high": hf,
                "low": lf,
                "close": cf,
                "volume": vf,
            }
            if bars and bars[-1]["date"] == row["date"]:
                bars[-1] = row
            elif not bars or row["date"] > bars[-1]["date"]:
                bars.append(row)

        if len(bars) < 2:
            return []

        if tv_close is not None and tv_close > 0:
            yahoo_last = bars[-1]["close"]
            if abs(yahoo_last - tv_close) / tv_close > 0.04:
                if tv_prev is not None and tv_prev > 0 and abs(yahoo_last - tv_prev) / tv_prev <= 0.03:
                    today_str = datetime.now(IST_TZ).date().isoformat()
                    if today_str > bars[-1]["date"]:
                        bars.append({
                            "date": today_str,
                            "open": tv_prev,
                            "high": max(tv_prev, tv_close),
                            "low": min(tv_prev, tv_close),
                            "close": tv_close,
                            "volume": float(tv_volume or 0.0),
                        })
                    else:
                        return []
                else:
                    return []
            else:
                bars[-1]["close"] = tv_close
                bars[-1]["high"] = max(bars[-1]["high"], tv_close)
                bars[-1]["low"] = min(bars[-1]["low"], tv_close)
                if tv_volume is not None and tv_volume > 0:
                    bars[-1]["volume"] = max(bars[-1]["volume"], float(tv_volume))

        return bars
    except Exception:
        return []


def _load_state(state_path: Path) -> Dict[str, Dict[str, Any]]:
    if not state_path.exists():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _update_state(
    state: Dict[str, Dict[str, Any]],
    scored_results: List[Dict[str, Any]],
    today_ist: date,
) -> Dict[str, Dict[str, Any]]:
    today_str = today_ist.isoformat()
    cleaned: Dict[str, Dict[str, Any]] = {}
    for sym, entry in state.items():
        if not isinstance(entry, dict):
            continue
        last_seen = _parse_date_key(entry.get("last_seen_date"))
        first_seen = _parse_date_key(entry.get("first_seen_date"))
        first_price = entry.get("first_seen_price")
        if last_seen is None or first_seen is None:
            continue
        try:
            fp = float(first_price)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(fp) or fp <= 0:
            continue
        if (today_ist - last_seen).days > STATE_EXPIRY_DAYS:
            continue
        cleaned[_normalize_ticker(sym)] = {
            "first_seen_date": first_seen.isoformat(),
            "first_seen_price": round(fp, 2),
            "last_seen_date": last_seen.isoformat(),
        }

    for res in scored_results:
        sym = res["symbol"]
        price = float(res["price"])
        if res["score"] >= STATE_MIN_SCORE and price > 0:
            if sym in cleaned:
                cleaned[sym]["last_seen_date"] = today_str
            else:
                cleaned[sym] = {
                    "first_seen_date": today_str,
                    "first_seen_price": round(price, 2),
                    "last_seen_date": today_str,
                }

        st = cleaned.get(sym)
        if st:
            fp = float(st["first_seen_price"])
            pct = ((price - fp) / fp) * 100.0 if fp > 0 else None
            res["first_seen_date"] = st["first_seen_date"]
            res["first_seen_price"] = fp
            res["since_first_seen_pct"] = round(pct, 2) if pct is not None else None
        else:
            res["first_seen_date"] = None
            res["first_seen_price"] = None
            res["since_first_seen_pct"] = None

    return cleaned


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.stem}_",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def validate_anomaly_feed(data: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    if not isinstance(data, dict):
        return ["Kok JSON nesnesi dict degil."]

    if data.get("schema_version") != 1:
        errors.append("schema_version 1 olmali.")
    if data.get("universe") != "BIST":
        errors.append("universe 'BIST' olmali.")
    if data.get("active_engines") != 6:
        errors.append("active_engines 6 olmali.")

    for key in (
        "generated_at",
        "market_status",
        "scanned_count",
        "scored_count",
        "data_note",
        "summary",
        "items",
        "all_scores",
    ):
        if key not in data:
            errors.append(f"Eksik alan: {key}")

    if "news_cross_check_available" in data and not isinstance(
        data.get("news_cross_check_available"), bool
    ):
        errors.append("news_cross_check_available bool olmali.")

    summary = data.get("summary")
    if isinstance(summary, dict):
        for sk in ("strong_count", "attention_count", "watch_count", "unexplained_count"):
            val = summary.get(sk)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                errors.append(f"summary.{sk} gecerli int olmali.")
    else:
        errors.append("summary dict olmali.")

    items = data.get("items")
    if isinstance(items, list):
        if len(items) > MAX_ITEMS:
            errors.append(f"items uzunlugu {MAX_ITEMS} sinirini asti ({len(items)}).")
        prev_score: Optional[int] = None
        req_item_keys = (
            "symbol",
            "name",
            "price",
            "change_1d",
            "ret_10d",
            "ret_20d",
            "vs_xu100_20d",
            "rvol",
            "score",
            "level",
            "is_unexplained",
            "news_count_7d",
            "active_engine_count",
            "engine_scores",
            "evidences",
            "alternative",
            "first_seen_date",
            "first_seen_price",
            "since_first_seen_pct",
        )
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                errors.append(f"items[{idx}] dict degil.")
                continue
            for rk in req_item_keys:
                if rk not in item:
                    errors.append(f"items[{idx}].{rk} eksik.")
            sc = item.get("score")
            if isinstance(sc, bool) or not isinstance(sc, int) or not (MIN_FEED_SCORE <= sc <= 100):
                errors.append(f"items[{idx}].score gecersiz: {sc}")
            elif prev_score is not None and sc > prev_score:
                errors.append(f"items azalan sirada degil (idx={idx}).")
            if not isinstance(sc, bool) and isinstance(sc, int):
                prev_score = sc
            lvl = item.get("level")
            if lvl not in VALID_LEVELS:
                errors.append(f"items[{idx}].level gecersiz: {lvl}")
            ev = item.get("evidences")
            if not isinstance(ev, list) or len(ev) > 4:
                errors.append(f"items[{idx}].evidences en fazla 4 elemanli liste olmali.")
            if "is_pre_move" in item and not isinstance(item.get("is_pre_move"), bool):
                errors.append(f"items[{idx}].is_pre_move bool olmali.")
            if "phase_label" in item and (
                not isinstance(item.get("phase_label"), str)
                or not item["phase_label"].strip()
            ):
                errors.append(f"items[{idx}].phase_label bos olmayan str olmali.")
            if "summary_tr" in item and (
                not isinstance(item.get("summary_tr"), str)
                or not item["summary_tr"].strip()
            ):
                errors.append(f"items[{idx}].summary_tr bos olmayan str olmali.")
            if "recent_news" in item:
                rn = item.get("recent_news")
                if not isinstance(rn, list) or len(rn) > MAX_RECENT_NEWS:
                    errors.append(
                        f"items[{idx}].recent_news en fazla {MAX_RECENT_NEWS} elemanli liste olmali."
                    )
                else:
                    for n_idx, n_item in enumerate(rn):
                        if not isinstance(n_item, dict):
                            errors.append(f"items[{idx}].recent_news[{n_idx}] dict olmali.")
                            continue
                        for nk in ("title", "source", "published_at"):
                            if not isinstance(n_item.get(nk), str):
                                errors.append(
                                    f"items[{idx}].recent_news[{n_idx}].{nk} str olmali."
                                )
    else:
        errors.append("items liste olmali.")

    all_scores = data.get("all_scores")
    if isinstance(all_scores, dict):
        for sym, sc in all_scores.items():
            if not isinstance(sym, str) or not sym:
                errors.append("all_scores bos/gecersiz sembol iceriyor.")
                break
            if isinstance(sc, bool) or not isinstance(sc, int) or not (MIN_FEED_SCORE <= sc <= 100):
                errors.append(f"all_scores[{sym}] gecersiz skor: {sc}")
                break
    else:
        errors.append("all_scores dict olmali.")

    return errors


def build_anomaly_feed(
    *,
    economy_feed_path: Path = ECONOMY_FEED_PATH,
    state_path: Path = ANOMALY_STATE_PATH,
    max_workers: int = 20,
    now_utc: Optional[datetime] = None,
) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
    ref_utc = now_utc or datetime.now(timezone.utc)
    ist_now = ref_utc.astimezone(IST_TZ)
    market_status = get_market_status(ist_now)

    session = _create_session(pool_size=max(24, max_workers + 4))

    xu100_bars = _fetch_yahoo_ohlcv(session, "XU100.IS", timeout=YAHOO_TIMEOUT_SECONDS)
    xu100_closes = [b["close"] for b in xu100_bars]
    xu100_ret_20d = _calc_return_pct(xu100_closes, 20)
    xu100_ret_10d = _calc_return_pct(xu100_closes, 10)

    tv_stocks = _fetch_all_bist_from_tradingview(session)
    known_symbols = {s["symbol"] for s in tv_stocks if s.get("symbol")}
    econ_counts, econ_recent_by_sym, tagged_article_count = _load_recent_news_data(
        economy_feed_path,
        now_utc=ref_utc,
        known_symbols=known_symbols,
    )
    econ_news_available = tagged_article_count > 0

    def _scan_one(
        stock: Dict[str, Any],
    ) -> Optional[Tuple[List[Dict[str, Any]], str, Dict[str, Any]]]:
        sym = stock["symbol"]
        bars = _fetch_yahoo_ohlcv(
            session,
            f"{sym}.IS",
            tv_close=stock.get("close"),
            tv_prev=stock.get("prev_close"),
            tv_volume=stock.get("volume"),
            timeout=YAHOO_TIMEOUT_SECONDS,
        )
        if not bars:
            return None
        display_name = _clean_company_name(sym, str(stock.get("name") or sym))
        prelim = score_symbol_bars(
            bars,
            xu100_ret_20d=xu100_ret_20d,
            xu100_ret_10d=xu100_ret_10d,
            news_count_7d=econ_counts.get(sym, 0),
            news_cross_check_available=econ_news_available,
            recent_news=econ_recent_by_sym.get(sym, []),
            symbol=sym,
            name=display_name,
        )
        if prelim is None:
            return None
        return bars, display_name, prelim

    scanned_records: List[Tuple[List[Dict[str, Any]], str, Dict[str, Any]]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        for rec in pool.map(_scan_one, tv_stocks):
            if rec is not None:
                scanned_records.append(rec)

    # Faz 2: Base skoru >= 40 olan en yuksek 35 aday icin gercek 7 gunluk Google News RSS capraz kontrolu
    candidate_indices = [
        idx
        for idx, (_, _, item) in enumerate(scanned_records)
        if item["score"] >= MIN_FEED_SCORE
    ]
    candidate_indices.sort(
        key=lambda idx: (
            scanned_records[idx][2]["score"],
            scanned_records[idx][2]["rvol"] or 0.0,
        ),
        reverse=True,
    )
    top_candidate_indices = candidate_indices[:MAX_NEWS_CHECK_CANDIDATES]

    any_rss_ok = False
    if top_candidate_indices:
        def _check_candidate(idx: int) -> Tuple[int, bool, int, List[Dict[str, str]]]:
            _, display_name, item = scanned_records[idx]
            ok, count_7d, refs = _fetch_symbol_recent_news(
                session,
                item["symbol"],
                display_name,
                now_utc=ref_utc,
                timeout=NEWS_CHECK_TIMEOUT_SECONDS,
            )
            return idx, ok, count_7d, refs

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(NEWS_CHECK_WORKERS, len(top_candidate_indices))
        ) as news_pool:
            for idx, rss_ok, rss_count, rss_refs in news_pool.map(
                _check_candidate, top_candidate_indices
            ):
                if not rss_ok:
                    continue
                any_rss_ok = True
                bars, display_name, item = scanned_records[idx]
                sym = item["symbol"]
                combined_count, combined_refs = _merge_news_sources(
                    econ_counts.get(sym, 0),
                    econ_recent_by_sym.get(sym, []),
                    rss_count,
                    rss_refs,
                )
                rescored = score_symbol_bars(
                    bars,
                    xu100_ret_20d=xu100_ret_20d,
                    xu100_ret_10d=xu100_ret_10d,
                    news_count_7d=combined_count,
                    news_cross_check_available=True,
                    recent_news=combined_refs,
                    symbol=sym,
                    name=display_name,
                )
                if rescored is not None:
                    scanned_records[idx] = (bars, display_name, rescored)

    news_cross_check_available = bool(econ_news_available or any_rss_ok)
    scored_results: List[Dict[str, Any]] = [item for _, _, item in scanned_records]

    prior_state = _load_state(state_path)
    next_state = _update_state(prior_state, scored_results, ist_now.date())

    scored_results.sort(key=lambda r: (r["score"], r["rvol"] or 0.0), reverse=True)
    qualifying = [r for r in scored_results if r["score"] >= MIN_FEED_SCORE]

    summary = {
        "strong_count": sum(1 for r in qualifying if r["level"] == "strong"),
        "attention_count": sum(1 for r in qualifying if r["level"] == "attention"),
        "watch_count": sum(1 for r in qualifying if r["level"] == "watch"),
        "unexplained_count": sum(1 for r in qualifying if r["is_unexplained"]),
        "pre_move_count": sum(1 for r in qualifying if r.get("is_pre_move")),
    }
    all_scores = {r["symbol"]: int(r["score"]) for r in qualifying}

    feed: Dict[str, Any] = {
        "schema_version": 1,
        "generated_at": ref_utc.isoformat(),
        "market_status": market_status,
        "universe": "BIST",
        "scanned_count": len(tv_stocks),
        "scored_count": len(scored_results),
        "active_engines": 6,
        "news_cross_check_available": news_cross_check_available,
        "data_note": DATA_NOTE,
        "summary": summary,
        "items": qualifying[:MAX_ITEMS],
        "all_scores": all_scores,
    }
    return feed, next_state


def main() -> None:
    feed, next_state = build_anomaly_feed()
    errors = validate_anomaly_feed(feed)
    if errors:
        raise RuntimeError("Anomaly feed dogrulamasi basarisiz: " + "; ".join(errors))

    _atomic_write_json(ANOMALY_FEED_PATH, feed)
    _atomic_write_json(ANOMALY_STATE_PATH, next_state)

    s = feed["summary"]
    print(
        f"BIST Anomali Radari tamamlandi: "
        f"tarandi={feed['scanned_count']}, skorlandi={feed['scored_count']}, "
        f"guclu={s['strong_count']}, dikkat={s['attention_count']}, "
        f"izle={s['watch_count']}, habersiz={s['unexplained_count']}, "
        f"pre_move={s.get('pre_move_count', 0)}, "
        f"haber_capraz_kontrol={feed['news_cross_check_available']}"
    )
    print("Ilk 10:")
    for item in feed["items"][:10]:
        flag = " [HABERSIZ]" if item["is_unexplained"] else ""
        pre = " [PRE-MOVE]" if item.get("is_pre_move") else ""
        print(
            f"  {item['symbol']:6s}  skor={item['score']:3d} ({item['level']:9s})  "
            f"1G={item['change_1d']:+6.2f}%  rvol={item['rvol']}  "
            f"faz={item.get('phase_label')}  haber7G={item['news_count_7d']}{pre}{flag}"
        )


if __name__ == "__main__":
    main()
