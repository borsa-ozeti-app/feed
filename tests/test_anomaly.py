import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from piyasa_sade_engine.anomaly_scanner import (
    ANOMALY_FEED_PATH,
    DATA_NOTE,
    MAX_ITEMS,
    MIN_FEED_SCORE,
    STATE_EXPIRY_DAYS,
    STATE_MIN_SCORE,
    TECH_ENGINES,
    _extract_distinctive_company_query_name,
    _fetch_symbol_recent_news,
    _fmt_tr_num,
    _fmt_tr_pct,
    _load_state,
    _merge_news_sources,
    _update_state,
    build_anomaly_feed,
    compute_calibrated_score,
    score_symbol_bars,
    score_to_level,
    validate_anomaly_feed,
)
from piyasa_sade_engine.bist_calendar import IST_TZ
from piyasa_sade_engine.news_aggregator import extract_related_tickers
from piyasa_sade_engine.spk_guardrail import is_spk_compliant


def _make_bars(
    closes,
    *,
    volumes=None,
    opens=None,
    highs=None,
    lows=None,
    start_date=date(2026, 10, 1),
):
    bars = []
    for i, c in enumerate(closes):
        d = start_date + timedelta(days=i)
        o = opens[i] if opens is not None else c
        h = highs[i] if highs is not None else max(o, c) * 1.005
        l = lows[i] if lows is not None else min(o, c) * 0.995
        v = volumes[i] if volumes is not None else 100_000.0
        bars.append(
            {
                "date": d.isoformat(),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": float(v),
            }
        )
    return bars


def _make_valid_feed():
    return {
        "schema_version": 1,
        "generated_at": "2026-12-24T15:00:00+00:00",
        "market_status": "closed",
        "universe": "BIST",
        "scanned_count": 625,
        "scored_count": 600,
        "active_engines": 6,
        "data_note": DATA_NOTE,
        "summary": {
            "strong_count": 1,
            "attention_count": 1,
            "watch_count": 0,
            "unexplained_count": 1,
        },
        "items": [
            {
                "symbol": "TEST1",
                "name": "TEST ŞİRKETİ 1",
                "price": 120.5,
                "change_1d": 6.2,
                "ret_10d": 19.4,
                "ret_20d": 32.1,
                "vs_xu100_20d": 28.4,
                "rvol": 4.2,
                "score": 82,
                "level": "strong",
                "is_unexplained": True,
                "news_count_7d": 0,
                "active_engine_count": 6,
                "engine_scores": {
                    "rvol": 83,
                    "pre_move": 0,
                    "xu100_divergence": 78,
                    "parabolic": 76,
                    "gap_reversal": 0,
                    "unexplained_move": 90,
                },
                "evidences": [
                    "Hacim 20G ortalamanın 4,2 katına çıktı",
                    "BIST 100'e göre 20G +%28,4 pozitif ayrışma",
                    "Son 7 günde eşleşen haber/KAP kaydı yok",
                ],
                "alternative": "Kurumsal portföy değişimi olabilir.",
                "first_seen_date": "2026-12-24",
                "first_seen_price": 120.5,
                "since_first_seen_pct": 0.0,
            },
            {
                "symbol": "TEST2",
                "name": "TEST ŞİRKETİ 2",
                "price": 45.0,
                "change_1d": 3.0,
                "ret_10d": 10.0,
                "ret_20d": 18.0,
                "vs_xu100_20d": 15.0,
                "rvol": 2.4,
                "score": 61,
                "level": "attention",
                "is_unexplained": False,
                "news_count_7d": 2,
                "active_engine_count": 6,
                "engine_scores": {
                    "rvol": 54,
                    "pre_move": 0,
                    "xu100_divergence": 42,
                    "parabolic": 0,
                    "gap_reversal": 0,
                    "unexplained_move": 0,
                },
                "evidences": [
                    "Hacim 20G ortalamanın 2,4 katına çıktı",
                ],
                "alternative": "Endeks dışı sektör rotasyonu olabilir.",
                "first_seen_date": "2026-12-20",
                "first_seen_price": 40.0,
                "since_first_seen_pct": 12.5,
            },
        ],
        "all_scores": {
            "TEST1": 82,
            "TEST2": 61,
        },
    }


def _strong_bull_bars():
    # 25 bars: 15 flat + 10 steady strong climb (~+35% over 20d, >+18% over 10d, 3+ bars >= +6.5%)
    closes = [100.0] * 15
    for _ in range(10):
        closes.append(closes[-1] * 1.07 if len(closes) in (21, 22, 23) else closes[-1] * 1.015)
    volumes = [100_000.0] * 24 + [500_000.0]
    return _make_bars(closes, volumes=volumes)


class AnomalyScannerTests(unittest.TestCase):
    def test_insufficient_history_returns_none_and_does_not_crash(self):
        self.assertIsNone(score_symbol_bars([]))
        self.assertIsNone(score_symbol_bars(_make_bars([100.0])))
        # 3 flat bars with zero volume: all tech engines return None -> overall None
        bars_3 = _make_bars([100.0, 100.5, 101.0], volumes=[0.0, 0.0, 0.0])
        res = score_symbol_bars(bars_3, symbol="TINY", name="TINY CO")
        # gap_reversal runs with len >= 2 and returns 0 (not None), so check other engines are None
        if res is not None:
            self.assertIsNone(res["engine_scores"]["rvol"])
            self.assertIsNone(res["engine_scores"]["pre_move"])
            self.assertIsNone(res["engine_scores"]["xu100_divergence"])
            self.assertIsNone(res["engine_scores"]["parabolic"])
            self.assertLess(res["score"], MIN_FEED_SCORE)

    def test_zero_volume_and_flat_bars_produce_normal_score(self):
        bars = _make_bars([50.0] * 30, volumes=[0.0] * 30)
        res = score_symbol_bars(
            bars,
            xu100_ret_20d=0.0,
            xu100_ret_10d=0.0,
            symbol="FLAT",
            name="FLAT CO",
        )
        self.assertIsNotNone(res)
        self.assertIsNone(res["engine_scores"]["rvol"])
        self.assertLess(res["score"], 40)
        self.assertEqual(res["level"], "normal")
        self.assertFalse(res["is_unexplained"])

    def test_split_artifact_guard_prevents_false_parabolic_and_gap_reversal(self):
        # Single-day > 22% jump on the final bar -> score_symbol_bars drops it completely
        closes_last_jump = [100.0] * 24 + [135.0]
        opens_last_jump = [100.0] * 24 + [135.0]
        self.assertIsNone(
            score_symbol_bars(
                _make_bars(closes_last_jump, opens=opens_last_jump, volumes=[100_000.0] * 25),
                xu100_ret_20d=0.0,
                xu100_ret_10d=0.0,
                symbol="SPLT1",
            )
        )

        # Single-day > 22% jump 2 sessions ago (inside lookback window) with reversal wick
        closes_mid_jump = [100.0] * 22 + [135.0, 134.0, 134.5]
        opens_mid_jump = [100.0] * 22 + [138.0, 134.0, 134.5]
        highs_mid_jump = [100.5] * 22 + [142.0, 134.5, 135.0]
        lows_mid_jump = [99.5] * 22 + [133.0, 133.5, 134.0]
        volumes_mid_jump = [100_000.0] * 25
        res = score_symbol_bars(
            _make_bars(
                closes_mid_jump,
                opens=opens_mid_jump,
                highs=highs_mid_jump,
                lows=lows_mid_jump,
                volumes=volumes_mid_jump,
            ),
            xu100_ret_20d=0.0,
            xu100_ret_10d=0.0,
            symbol="SPLT2",
        )
        self.assertIsNotNone(res)
        self.assertIsNone(res["ret_10d"])
        self.assertIsNone(res["ret_20d"])
        self.assertEqual(res["engine_scores"]["parabolic"], 0)
        self.assertEqual(res["engine_scores"]["gap_reversal"], 0)

    def test_unexplained_boost_with_zero_news_vs_with_news(self):
        bars = _strong_bull_bars()
        res_no_news = score_symbol_bars(
            bars,
            xu100_ret_20d=0.0,
            xu100_ret_10d=0.0,
            news_count_7d=0,
            symbol="UNEX",
            name="UNEX CO",
        )
        res_with_news = score_symbol_bars(
            bars,
            xu100_ret_20d=0.0,
            xu100_ret_10d=0.0,
            news_count_7d=2,
            symbol="UNEX",
            name="UNEX CO",
        )
        self.assertIsNotNone(res_no_news)
        self.assertIsNotNone(res_with_news)
        self.assertTrue(res_no_news["is_unexplained"])
        self.assertFalse(res_with_news["is_unexplained"])
        self.assertEqual(res_with_news["engine_scores"]["unexplained_move"], 0)
        self.assertGreater(res_no_news["engine_scores"]["unexplained_move"], 0)

        # Boost is +10, capped at 100
        self.assertEqual(res_no_news["score"], min(100, res_with_news["score"] + 10))
        self.assertTrue(
            any("haber/KAP" in ev for ev in res_no_news["evidences"])
        )
        self.assertFalse(
            any("haber/KAP" in ev for ev in res_with_news["evidences"])
        )

    def test_pre_move_triggers_on_tight_band_atr_compression_and_rising_volume(self):
        closes = [100.0] * 25
        highs = [104.0 if i < 20 else 100.8 for i in range(25)]
        lows = [96.0 if i < 20 else 99.2 for i in range(25)]
        volumes = [100_000.0] * 24 + [220_000.0]  # rvol = 2.2 >= 1.5
        res = score_symbol_bars(
            _make_bars(closes, highs=highs, lows=lows, volumes=volumes),
            xu100_ret_20d=0.0,
            xu100_ret_10d=0.0,
            symbol="COIL",
            name="COIL CO",
        )
        self.assertIsNotNone(res)
        self.assertGreater(res["engine_scores"]["pre_move"], 40)
        self.assertTrue(
            any("ATR" in ev for ev in res["evidences"])
        )

    def test_gap_reversal_triggers_on_large_gap_with_intraday_reversal(self):
        closes = [100.0] * 24 + [101.0]
        opens = [100.0] * 24 + [106.0]   # +6% gap up (>= 3.5%)
        highs = [100.5] * 24 + [109.0]   # long upper wick + intraday reversal
        lows = [99.5] * 24 + [100.8]
        volumes = [100_000.0] * 25
        res = score_symbol_bars(
            _make_bars(closes, opens=opens, highs=highs, lows=lows, volumes=volumes),
            xu100_ret_20d=0.0,
            xu100_ret_10d=0.0,
            symbol="GAPR",
            name="GAPR CO",
        )
        self.assertIsNotNone(res)
        self.assertGreater(res["engine_scores"]["gap_reversal"], 45)
        self.assertTrue(
            any("boşluklu" in ev for ev in res["evidences"])
        )

    def test_compute_calibrated_score_ignores_none_engines(self):
        only_two = {
            "rvol": 80,
            "pre_move": None,
            "xu100_divergence": 80,
            "parabolic": None,
            "gap_reversal": None,
        }
        all_populated_same = {k: 80 for k in TECH_ENGINES}
        self.assertEqual(
            compute_calibrated_score(only_two, is_unexplained=False),
            compute_calibrated_score(all_populated_same, is_unexplained=False),
        )
        self.assertEqual(
            compute_calibrated_score(only_two, is_unexplained=False),
            80,
        )
        self.assertEqual(
            compute_calibrated_score(only_two, is_unexplained=True),
            90,
        )
        # Empty / all None returns 0
        self.assertEqual(
            compute_calibrated_score({k: None for k in TECH_ENGINES}, is_unexplained=True),
            0,
        )
        # Cap at 100
        self.assertEqual(
            compute_calibrated_score({k: 95 for k in TECH_ENGINES}, is_unexplained=True),
            100,
        )

    def test_score_to_level_exact_boundaries(self):
        self.assertEqual(score_to_level(39), "normal")
        self.assertEqual(score_to_level(40), "watch")
        self.assertEqual(score_to_level(59), "watch")
        self.assertEqual(score_to_level(60), "attention")
        self.assertEqual(score_to_level(74), "attention")
        self.assertEqual(score_to_level(75), "strong")
        self.assertEqual(score_to_level(100), "strong")

    def test_validate_anomaly_feed_accepts_valid_and_rejects_corrupt(self):
        valid = _make_valid_feed()
        self.assertEqual(validate_anomaly_feed(valid), [])

        # Unsorted items
        unsorted = _make_valid_feed()
        unsorted["items"] = list(reversed(unsorted["items"]))
        self.assertTrue(any("azalan" in e for e in validate_anomaly_feed(unsorted)))

        # Invalid level
        bad_level = _make_valid_feed()
        bad_level["items"][0]["level"] = "critical"
        self.assertTrue(any("level" in e for e in validate_anomaly_feed(bad_level)))

        # Bad summary count
        bad_summary = _make_valid_feed()
        bad_summary["summary"]["strong_count"] = -1
        self.assertTrue(any("summary.strong_count" in e for e in validate_anomaly_feed(bad_summary)))

        # > 4 evidences
        too_many_ev = _make_valid_feed()
        too_many_ev["items"][0]["evidences"] = ["a", "b", "c", "d", "e"]
        self.assertTrue(any("evidences" in e for e in validate_anomaly_feed(too_many_ev)))

        # Out-of-range all_scores
        bad_all_scores = _make_valid_feed()
        bad_all_scores["all_scores"]["TEST1"] = 105
        self.assertTrue(any("all_scores" in e for e in validate_anomaly_feed(bad_all_scores)))

        below_min_scores = _make_valid_feed()
        below_min_scores["all_scores"]["LOW"] = MIN_FEED_SCORE - 1
        self.assertTrue(any("all_scores" in e for e in validate_anomaly_feed(below_min_scores)))

    def test_state_persistence_since_first_seen_and_30_day_expiry(self):
        day0 = date(2026, 11, 1)
        day5 = day0 + timedelta(days=5)
        day40 = day0 + timedelta(days=STATE_EXPIRY_DAYS + 10)

        # Day 0: symbol reaches STATE_MIN_SCORE (60) -> recorded in state
        scored_d0 = [{"symbol": "PERS", "price": 100.0, "score": STATE_MIN_SCORE}]
        state = _update_state({}, scored_d0, day0)
        self.assertIn("PERS", state)
        self.assertEqual(scored_d0[0]["first_seen_date"], day0.isoformat())
        self.assertEqual(scored_d0[0]["first_seen_price"], 100.0)
        self.assertEqual(scored_d0[0]["since_first_seen_pct"], 0.0)

        # Day 5: price moved to 112.50, score dropped below 60 -> retains first_seen & computes +12.5%
        scored_d5 = [{"symbol": "PERS", "price": 112.5, "score": 45}]
        state_d5 = _update_state(state, scored_d5, day5)
        self.assertEqual(scored_d5[0]["first_seen_date"], day0.isoformat())
        self.assertEqual(scored_d5[0]["first_seen_price"], 100.0)
        self.assertEqual(scored_d5[0]["since_first_seen_pct"], 12.5)
        # last_seen_date should NOT advance because score < STATE_MIN_SCORE
        self.assertEqual(state_d5["PERS"]["last_seen_date"], day0.isoformat())

        # Day 40 (> 30 days since last_seen): expired and removed from state
        scored_d40 = [{"symbol": "PERS", "price": 120.0, "score": 45}]
        state_d40 = _update_state(state_d5, scored_d40, day40)
        self.assertNotIn("PERS", state_d40)
        self.assertIsNone(scored_d40[0]["first_seen_date"])
        self.assertIsNone(scored_d40[0]["first_seen_price"])
        self.assertIsNone(scored_d40[0]["since_first_seen_pct"])

        # Round-trip through build_anomaly_feed with temp dir + mocked fetchers
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            state_path = tmp_dir / "anomaly_state.json"
            econ_path = tmp_dir / "economy_feed.json"
            econ_path.write_text(json.dumps({"articles": []}), encoding="utf-8")
            state_path.write_text(
                json.dumps(
                    {
                        "BULL": {
                            "first_seen_date": "2026-12-10",
                            "first_seen_price": 100.0,
                            "last_seen_date": "2026-12-20",
                        },
                        "OLD1": {
                            "first_seen_date": "2026-10-01",
                            "first_seen_price": 50.0,
                            "last_seen_date": "2026-10-05",
                        },
                    }
                ),
                encoding="utf-8",
            )
            bull_bars = _strong_bull_bars()
            flat_bars = _make_bars([100.0] * 25)

            def fake_fetch(_session, yahoo_sym, **_kwargs):
                if yahoo_sym == "XU100.IS":
                    return flat_bars
                return bull_bars

            with (
                patch(
                    "piyasa_sade_engine.anomaly_scanner._fetch_all_bist_from_tradingview",
                    return_value=[{"symbol": "BULL", "name": "BULL A.S.", "close": bull_bars[-1]["close"], "prev_close": bull_bars[-2]["close"], "volume": 500_000.0}],
                ),
                patch(
                    "piyasa_sade_engine.anomaly_scanner._fetch_yahoo_ohlcv",
                    side_effect=fake_fetch,
                ),
                patch(
                    "piyasa_sade_engine.anomaly_scanner._fetch_symbol_recent_news",
                    return_value=(False, 0, []),
                ),
            ):
                feed, next_state = build_anomaly_feed(
                    economy_feed_path=econ_path,
                    state_path=state_path,
                    max_workers=2,
                    now_utc=datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc),
                )

            self.assertEqual(validate_anomaly_feed(feed), [])
            self.assertNotIn("OLD1", next_state)
            self.assertIn("BULL", next_state)
            item = feed["items"][0]
            self.assertEqual(item["first_seen_date"], "2026-12-10")
            self.assertEqual(item["first_seen_price"], 100.0)
            self.assertGreater(item["since_first_seen_pct"], 0.0)

    def test_turkish_decimal_comma_formatting_in_evidences(self):
        self.assertEqual(_fmt_tr_num(4.2, 1), "4,2")
        self.assertEqual(_fmt_tr_pct(28.4, 1), "+%28,4")
        bars = _strong_bull_bars()
        res = score_symbol_bars(
            bars,
            xu100_ret_20d=1.3,
            xu100_ret_10d=0.7,
            news_count_7d=0,
            symbol="TRFM",
            name="TRFM CO",
        )
        self.assertIsNotNone(res)
        self.assertTrue(len(res["evidences"]) >= 1)
        for ev in res["evidences"]:
            # Any decimal point between digits would violate Turkish comma formatting
            self.assertNotRegex(ev, r"\d+\.\d+", f"Found dot decimal in evidence: {ev}")
        joined = " | ".join(res["evidences"])
        self.assertIn(",", joined)

    def test_pre_move_phase_label_summary_tr_and_recent_news_fields(self):
        # 1) Pre-move tight coil -> is_pre_move=True, phase_label="Erken Sıkışma (Pre-Move)"
        closes = [100.0] * 25
        highs = [104.0 if i < 20 else 100.6 for i in range(25)]
        lows = [96.0 if i < 20 else 99.4 for i in range(25)]
        volumes = [100_000.0] * 24 + [230_000.0]
        pre = score_symbol_bars(
            _make_bars(closes, highs=highs, lows=lows, volumes=volumes),
            xu100_ret_20d=0.0,
            xu100_ret_10d=0.0,
            news_count_7d=0,
            news_cross_check_available=False,
            symbol="COIL",
            name="COIL SANAYİ A.Ş.",
        )
        self.assertIsNotNone(pre)
        self.assertTrue(pre["is_pre_move"])
        self.assertEqual(pre["phase_label"], "Erken Sıkışma (Pre-Move)")
        self.assertEqual(pre["recent_news"], [])
        self.assertIn("2,3", pre["summary_tr"])
        self.assertNotRegex(pre["summary_tr"], r"\d+\.\d+")
        self.assertTrue(is_spk_compliant(pre["summary_tr"]))

        # 2) Parabolic bull -> phase_label="Aşırı Hareket (Pump Riski)" + recent_news capped at 2
        sample_news = [
            {"title": "İlk KAP bildirimi", "source": "KAP", "published_at": "2026-12-24T10:00:00+00:00"},
            {"title": "İkinci haber", "source": "Ekonomim", "published_at": "2026-12-23T10:00:00+00:00"},
            {"title": "Üçüncü haber kesilmeli", "source": "Foreks", "published_at": "2026-12-22T10:00:00+00:00"},
        ]
        bull = score_symbol_bars(
            _strong_bull_bars(),
            xu100_ret_20d=0.5,
            xu100_ret_10d=0.2,
            news_count_7d=3,
            news_cross_check_available=True,
            recent_news=sample_news,
            symbol="PUMP",
            name="PUMP A.Ş.",
        )
        self.assertIsNotNone(bull)
        self.assertFalse(bull["is_pre_move"])
        self.assertEqual(bull["phase_label"], "Aşırı Hareket (Pump Riski)")
        self.assertEqual(len(bull["recent_news"]), 2)
        self.assertIn("3 haber/KAP", bull["summary_tr"])
        self.assertNotRegex(bull["summary_tr"], r"\d+\.\d+")
        self.assertTrue(is_spk_compliant(bull["summary_tr"]))

        # 3) Pure volume spike -> "Hacim Patlaması"
        vol_closes = [100.0] * 24 + [102.5]
        vol_vols = [100_000.0] * 24 + [450_000.0]
        rvol_item = score_symbol_bars(
            _make_bars(vol_closes, volumes=vol_vols),
            xu100_ret_20d=0.0,
            xu100_ret_10d=0.0,
            news_count_7d=0,
            news_cross_check_available=True,
            symbol="VOLX",
            name="VOLX A.Ş.",
        )
        self.assertIsNotNone(rvol_item)
        self.assertEqual(rvol_item["phase_label"], "Hacim Patlaması")
        self.assertIn("4,5", rvol_item["summary_tr"])
        self.assertIn("KAP/haber", rvol_item["summary_tr"])

        # 4) Gap reversal -> "Boşluk & Dönüş"
        gap_closes = [100.0] * 24 + [101.0]
        gap_opens = [100.0] * 24 + [107.0]
        gap_highs = [100.5] * 24 + [109.5]
        gap_lows = [99.5] * 24 + [100.8]
        gap_item = score_symbol_bars(
            _make_bars(gap_closes, opens=gap_opens, highs=gap_highs, lows=gap_lows),
            xu100_ret_20d=0.0,
            xu100_ret_10d=0.0,
            news_count_7d=0,
            news_cross_check_available=False,
            symbol="GAPP",
            name="GAPP A.Ş.",
        )
        self.assertIsNotNone(gap_item)
        self.assertEqual(gap_item["phase_label"], "Boşluk & Dönüş")
        self.assertNotRegex(gap_item["summary_tr"], r"\d+\.\d+")

        # 5) Negative XU100 divergence -> "Endeksten Sert Ayrışma"
        div_closes = [100.0] * 5 + [100.0 - i * 1.4 for i in range(1, 21)]
        div_item = score_symbol_bars(
            _make_bars(div_closes),
            xu100_ret_20d=5.0,
            xu100_ret_10d=2.0,
            news_count_7d=0,
            news_cross_check_available=True,
            symbol="DIVX",
            name="DIVX A.Ş.",
        )
        self.assertIsNotNone(div_item)
        self.assertEqual(div_item["phase_label"], "Endeksten Sert Ayrışma")
        self.assertIn("BIST 100", div_item["summary_tr"])
        self.assertNotRegex(div_item["summary_tr"], r"\d+\.\d+")

        # 6) Validator rejects malformed optional fields when present
        bad_news_feed = _make_valid_feed()
        bad_news_feed["items"][0]["recent_news"] = [
            {"title": "a", "source": "s", "published_at": "t"},
            {"title": "b", "source": "s", "published_at": "t"},
            {"title": "c", "source": "s", "published_at": "t"},
        ]
        self.assertTrue(any("recent_news" in e for e in validate_anomaly_feed(bad_news_feed)))

        bad_pre_feed = _make_valid_feed()
        bad_pre_feed["items"][0]["is_pre_move"] = "yes"
        self.assertTrue(any("is_pre_move" in e for e in validate_anomaly_feed(bad_pre_feed)))

    def test_targeted_rss_news_cross_check_offline_and_graceful_degradation(self):
        self.assertEqual(
            _extract_distinctive_company_query_name("POLHO", "POLİSAN HOLDİNG A.Ş."),
            "POLİSAN",
        )
        self.assertEqual(
            _extract_distinctive_company_query_name("THYAO", "TÜRK HAVA YOLLARI A.O."),
            "TÜRK HAVA YOLLARI",
        )
        self.assertEqual(
            _extract_distinctive_company_query_name("ASTOR", "ASTOR ENERJİ A.Ş."),
            "ASTOR ENERJİ",
        )

        ref_utc = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Polisan Holding KAP aciklamasi yapti - Ekonomim</title>
            <pubDate>Thu, 24 Dec 2026 10:00:00 GMT</pubDate>
            <source>Ekonomim</source>
          </item>
          <item>
            <title>POLHO yeni tesis yatirimi duyurdu - Foreks</title>
            <pubDate>Tue, 22 Dec 2026 09:00:00 GMT</pubDate>
            <source>Foreks</source>
          </item>
          <item>
            <title>Borsa gunu dususle kapatti: BIST 100 ozeti - ABC Haber</title>
            <pubDate>Thu, 24 Dec 2026 11:00:00 GMT</pubDate>
            <source>ABC Haber</source>
          </item>
          <item>
            <title>POLHO Şirket Profili ve Ortaklık Yapısı - Uzmanpara</title>
            <pubDate>Thu, 24 Dec 2026 11:00:00 GMT</pubDate>
            <source>Uzmanpara</source>
          </item>
          <item>
            <title>Cok eski haber - Foreks</title>
            <pubDate>Tue, 01 Dec 2026 09:00:00 GMT</pubDate>
            <source>Foreks</source>
          </item>
        </channel></rss>""".encode("utf-8")

        mock_session = MagicMock()
        resp_ok = MagicMock(status_code=200, content=rss_xml)
        mock_session.get.return_value = resp_ok
        ok, count_7d, refs = _fetch_symbol_recent_news(
            mock_session, "POLHO", "POLİSAN HOLDİNG A.Ş.", now_utc=ref_utc
        )
        self.assertTrue(ok)
        self.assertEqual(count_7d, 2)
        self.assertEqual(len(refs), 2)
        self.assertEqual(refs[0]["source"], "Ekonomim")

        # Empty valid RSS -> endpoint responded (ok=True, count=0)
        resp_empty = MagicMock(
            status_code=200,
            content=b'<?xml version="1.0"?><rss><channel></channel></rss>',
        )
        mock_session.get.return_value = resp_empty
        ok_empty, count_empty, refs_empty = _fetch_symbol_recent_news(
            mock_session, "POLHO", "POLİSAN HOLDİNG A.Ş.", now_utc=ref_utc
        )
        self.assertTrue(ok_empty)
        self.assertEqual(count_empty, 0)
        self.assertEqual(refs_empty, [])

        # Network error -> graceful degradation (ok=False, 0, [])
        mock_session.get.side_effect = RuntimeError("offline")
        ok_err, count_err, refs_err = _fetch_symbol_recent_news(
            mock_session, "POLHO", "POLİSAN HOLDİNG A.Ş.", now_utc=ref_utc
        )
        self.assertFalse(ok_err)
        self.assertEqual(count_err, 0)
        self.assertEqual(refs_err, [])

        # Merge deduplication between economy_feed and RSS
        merged_count, merged_refs = _merge_news_sources(
            1,
            [{"title": "Polisan Holding KAP aciklamasi yapti", "source": "Ekonomim", "published_at": "2026-12-24T10:00:00+00:00"}],
            2,
            refs,
        )
        self.assertEqual(merged_count, 2)
        self.assertEqual(len(merged_refs), 2)

        # End-to-end build_anomaly_feed: RSS returns (True, 0, []) -> news_cross_check_available=True & is_unexplained=True!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            econ_path = tmp_dir / "economy_feed.json"
            state_path = tmp_dir / "anomaly_state.json"
            econ_path.write_text(json.dumps({"articles": []}), encoding="utf-8")
            bull_bars = _strong_bull_bars()
            flat_bars = _make_bars([100.0] * 25)

            def fake_fetch(_session, yahoo_sym, **_kwargs):
                return flat_bars if yahoo_sym == "XU100.IS" else bull_bars

            with (
                patch(
                    "piyasa_sade_engine.anomaly_scanner._fetch_all_bist_from_tradingview",
                    return_value=[{"symbol": "POLHO", "name": "POLİSAN HOLDİNG A.Ş.", "close": bull_bars[-1]["close"], "prev_close": bull_bars[-2]["close"], "volume": 500_000.0}],
                ),
                patch(
                    "piyasa_sade_engine.anomaly_scanner._fetch_yahoo_ohlcv",
                    side_effect=fake_fetch,
                ),
                patch(
                    "piyasa_sade_engine.anomaly_scanner._fetch_symbol_recent_news",
                    return_value=(True, 0, []),
                ),
            ):
                feed, _ = build_anomaly_feed(
                    economy_feed_path=econ_path,
                    state_path=state_path,
                    max_workers=2,
                    now_utc=ref_utc,
                )

            self.assertEqual(validate_anomaly_feed(feed), [])
            self.assertTrue(feed["news_cross_check_available"])
            self.assertEqual(feed["summary"]["unexplained_count"], 1)
            self.assertTrue(feed["items"][0]["is_unexplained"])
            self.assertEqual(feed["items"][0]["recent_news"], [])
            self.assertIn("KAP/haber", feed["items"][0]["summary_tr"])

    def test_extract_related_tickers_company_names_turkish_case_and_no_false_positives(self):
        # Turkish İ/ı uppercase & lowercase + distinctive company roots
        self.assertIn("POLHO", extract_related_tickers("POLİSAN Holding'den yeni yatırım kararı"))
        self.assertIn("POLHO", extract_related_tickers("Polisan boya üretimini büyütüyor"))
        self.assertIn("ASELS", extract_related_tickers("ASELSAN yeni savunma sözleşmesi imzaladı"))
        self.assertIn("TUPRS", extract_related_tickers("Tüpraş'ın 4. çeyrek bilançosu açıklandı"))
        self.assertIn("KONTR", extract_related_tickers("Kontrolmatik uluslararası ihale kazandı"))
        self.assertIn("AEFES", extract_related_tickers("Anadolu Efes temettü tarihini duyurdu"))
        self.assertIn("BIMAS", extract_related_tickers("BİM yeni şube hedeflerini paylaştı"))
        self.assertIn("ISCTR", extract_related_tickers("İş Bankası'ndan KOBİ destek paketi"))

        # Generic / macro / short / substring words MUST NOT false-match
        false_positive_headlines = [
            "Türkiye Cumhuriyet Merkez Bankası politika faizini sabit tuttu",
            "Borsa İstanbul'da enerji, inşaat, sanayi, ticaret ve gıda hisseleri yükseldi",
            "Anadolu'da teknoloji, turizm, tekstil ve otomotiv yatırımları arttı",
            "İstanbul, Ankara, İzmir, Bursa ve Antalya'da gayrimenkul satışları",
            "Gram altın 6 bin TL sınırını aştı, yeni rekor kırıldı",
            "Hisse piyasasında yeni genel ve özel sermaye düzenlemesi",
            "Birim maliyetlerde ve finans hizmetlerinde artış görüldü",
            "Başkentte ekonomi zirvesi: Federal rezerv ve yükselen enflasyon",
            "Gelecek hafta kamu ve devlet destekli ulusal lojistik projesi",
            "Avrupa ve küresel piyasalarda petrol, demir, çelik ve çimento fiyatları",
        ]
        for headline in false_positive_headlines:
            self.assertEqual(
                extract_related_tickers(headline),
                [],
                f"False positive ticker match for: {headline}",
            )


if __name__ == "__main__":
    unittest.main()
