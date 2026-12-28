import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from piyasa_sade_engine.bist_calendar import (
    IST_TZ,
    get_market_status,
    is_bist_holiday,
    is_bist_trading_day,
)
from piyasa_sade_engine.daily_briefing_generator import (
    _build_fallback_briefings,
    _fmt_pct,
    _fmt_tr_num,
)
from piyasa_sade_engine.feed_validator import (
    atomic_write_validated_json,
    validate_daily_briefing,
    validate_economy_feed,
    validate_movers_feed,
)
from piyasa_sade_engine.movers_aggregator import (
    _build_1d_bucket,
    _build_tv_1m_bucket,
    _clean_company_name,
    _has_unadjusted_split_jump,
    _is_bist_session_active,
)
from piyasa_sade_engine.news_aggregator import (
    _dedupe_stories,
    _truncate_clean,
    clean_title_and_source,
    cluster_trending_topics,
    get_source_tier,
    is_breaking_headline,
    is_noise,
    is_seo_clickbait_article,
    parse_pub_date,
    sanitize_headline,
)
from piyasa_sade_engine.spk_guardrail import (
    find_spk_violations,
    is_section_spk_compliant,
    is_spk_compliant,
)


class EngineAuditTests(unittest.TestCase):
    def test_breaking_headline_avoids_substring_false_positives(self):
        self.assertFalse(is_breaking_headline("Fabrikada kapasite kullanım oranı açıklandı"))
        self.assertFalse(is_breaking_headline("Yeni vergi paketi kapsam içine alındı"))
        self.assertFalse(is_breaking_headline("Akıllı telefon satışlarında artış yaşandı"))
        self.assertFalse(is_breaking_headline("Şirket bilançosunda konsolidasyon tamamlandı"))
        self.assertFalse(is_breaking_headline("İhracatta rekor beklentisi konuşuluyor"))
        self.assertFalse(is_breaking_headline("Fed faiz kararı ne zaman açıklanacak? Saat kaçta?"))
        self.assertFalse(is_breaking_headline("TCMB'nin faiz indirimi planı değişebilir"))

        self.assertTrue(is_breaking_headline("THYAO'dan KAP bildirimi: Yeni uçak siparişi"))
        self.assertTrue(is_breaking_headline("KAP'a yapılan açıklamada temettü tarihi duyuruldu"))
        self.assertTrue(is_breaking_headline("Son dakika: TCMB faiz kararı açıklandı"))
        self.assertTrue(is_breaking_headline("SPK bülteninde 3 şirkete sermaye artırımı onayı"))
        self.assertTrue(is_breaking_headline("BIST 100 endeksinde devre kesici uygulandı"))
        self.assertTrue(is_breaking_headline("Gram altın rekor kırdı"))

    def test_seo_clickbait_and_story_dedupe(self):
        self.assertTrue(is_seo_clickbait_article("CANLI ALTIN FİYATLARI GÜNCEL TABLO 27 KASIM 2026 (ANLIK TAKİP)"))
        self.assertTrue(is_seo_clickbait_article("MERKEZ BANKASI FAİZ KARARI NE ZAMAN AÇIKLANACAK?"))
        self.assertTrue(is_seo_clickbait_article("En Çok Kaybettiren Hisseler: 27 Kasım 2026 | BIST 100"))
        self.assertTrue(is_seo_clickbait_article("Gram altın 6 bin TL sınırına dayandı: İşte güncel fiyatlar"))
        self.assertFalse(is_seo_clickbait_article("TCMB'den TL likiditesi ve zorunlu karşılıklara yeni düzenleme"))
        self.assertEqual(
            sanitize_headline("KAP *** BORSA İSTANBUL *** PRZMA *** Pazar Değişikliği"),
            "KAP — BORSA İSTANBUL — PRZMA — Pazar Değişikliği",
        )

        deduped = _dedupe_stories(
            [
                {"id": "1", "title": "Gram altın yeniden 6 bin TL sınırını aştı"},
                {"id": "2", "title": "SON DAKİKA: Gram altın yeniden 6 bin TL seviyesini aştı"},
                {"id": "3", "title": "Borsa İstanbul günü yükselişle tamamladı"},
            ],
            min_shared=2,
        )
        self.assertEqual(len(deduped), 2)
        self.assertTrue(len(_truncate_clean("A " * 80, 95)) <= 95)

    def test_1d_and_30d_buckets_reject_pkart_unadjusted_split_artifact(self):
        fake_stocks = [
            {"symbol": "PKART", "name": "PLASTİKKART", "close": 2.64, "prev_close": 35.0, "change_1d": -92.89, "perf_1m": -91.03, "volume": 100000},
            {"symbol": "THYAO", "name": "TÜRK HAVA YOLLARI A.O.", "close": 310.0, "prev_close": 300.0, "change_1d": 3.33, "perf_1m": 12.4, "volume": 5000000},
            {"symbol": "ASELS", "name": "ASELSAN", "close": 85.0, "prev_close": 88.0, "change_1d": -3.41, "perf_1m": -5.2, "volume": 3000000},
        ]
        b1 = _build_1d_bucket(fake_stocks, date(2026, 11, 27), date(2026, 11, 26))
        self.assertNotIn("PKART", [r["symbol"] for r in b1["losers"]])
        self.assertEqual([r["symbol"] for r in b1["losers"]], ["ASELS"])

        b30 = _build_tv_1m_bucket(fake_stocks, date(2026, 11, 27), [])
        self.assertNotIn("PKART", [r["symbol"] for r in b30["losers"]])
        self.assertEqual([r["symbol"] for r in b30["losers"]], ["ASELS"])

    def test_turkish_company_name_cleanup(self):
        self.assertEqual(
            _clean_company_name("A1CAP", "A1 Capital Yatitim Menkul Degerler A.S."),
            "A1 CAPİTAL YATIRIM MENKUL DEĞERLER A.Ş.",
        )
        self.assertNotIn("Class B", _clean_company_name("FAKE99", "Fake Corp Class B"))

    def test_weekend_and_holiday_briefing_never_says_opening_in_30m(self):
        sat = datetime(2026, 11, 28, 10, 0, tzinfo=IST_TZ)  # Saturday
        self.assertEqual(get_market_status(sat), "weekend")
        self.assertFalse(is_bist_trading_day(sat.date()))
        self.assertTrue(is_bist_holiday(date(2026, 10, 29)))

        movers = {"breadth": {"advancers": 400, "decliners": 200, "total": 625}, "indices": {"XU100": {"price": 10977.0, "change_percent": 1.2}}}
        morning, evening = _build_fallback_briefings(
            movers,
            [
                "Bu hisse alım için uygun seviyede!",  # SPK violation -> must be filtered out!
                "TCMB zorunlu karşılık oranlarını güncelledi",
            ],
            sat,
        )
        self.assertNotIn("Açılışına 30 dk", morning["title"])
        self.assertIn("Hafta Sonu", morning["title"])
        self.assertNotIn("günü yükselişle", evening["bullets"][0])
        self.assertTrue(is_section_spk_compliant([morning["title"], morning["headline"], *morning["bullets"]]))
        self.assertTrue(is_section_spk_compliant([evening["title"], evening["headline"], *evening["bullets"]]))

    def test_spk_guardrail_catches_all_6_subtle_audit_leaks(self):
        # Innocent financial terms & disclaimer MUST pass
        self.assertTrue(
            is_spk_compliant(
                "Gram altın %0,82 yükselişle 5.854 TL oldu; satış hacmi ve pay geri alımı arttı. "
                "Yatırım tavsiyesi değildir (YTD)."
            )
        )
        # All 6 subtle advisory sentences flagged in external audit MUST fail
        for bad in (
            "Uzmanlar bu seviyelerin alım için uygun olduğunu belirtiyor.",
            "Hisse 450 TL hedefle takip ediliyor.",
            "Portföyünüzü çeşitlendirmeniz faydalı olur.",
            "Bu seviyelerden biriktirmeye başlayabilirsiniz.",
            "Destek seviyesi üzerinde kalındıkça yukarı yönlü hareket bekleniyor.",
            "Kâr realizasyonu yapmak isteyenler için seviye net.",
            "Bu hisse şu an çok ucuz, mutlaka alın.",
            "THYAO için hedef fiyat 450 TL olarak belirlendi.",
        ):
            self.assertFalse(is_spk_compliant(bad), f"SPK guardrail missed: {bad}")
            self.assertTrue(len(find_spk_violations(bad)) >= 1)

    def test_sanity_validators_reject_corrupt_data_and_preserve_good_file(self):
        # 1) Movers validator must reject -92.89% on 1G
        bad_movers = {
            "scanned_count": 625,
            "breadth": {"total": 625},
            "indices": {"XU100": {"price": 10000}, "USDTRY": {"price": 50}, "GRAM_ALTIN": {"price": 5900}},
            "periods": {
                k: {
                    "scanned_count": 620,
                    "gainers": [{"symbol": f"G{i}", "price": 10, "previous_close": 9.5, "change_percent": 5.0} for i in range(5)],
                    "losers": [{"symbol": "PKART" if (k == "1" and i == 0) else f"L{i}", "price": 2.64, "previous_close": 35.0, "change_percent": -92.89 if (k == "1" and i == 0) else -3.0} for i in range(5)],
                }
                for k in ("1", "10", "20", "30")
            },
        }
        self.assertTrue(any("PKART" in e for e in validate_movers_feed(bad_movers)))

        # 2) Daily briefing validator must reject empty breadth/indices & SPK violations
        bad_briefing = {
            "active_mode": "evening",
            "disclaimer": "Yatırım tavsiyesi değildir (YTD).",
            "breadth": {},
            "indices": {},
            "morning": {"id": "m1", "title": "Sabah", "headline": "Açılış", "bullets": ["B1", "B2"]},
            "evening": {"id": "e1", "title": "Akşam", "headline": "Kapanış", "bullets": ["B1", "Bu hisse alım için uygun."]},
        }
        b_errs = validate_daily_briefing(bad_briefing)
        self.assertTrue(any("breadth" in e for e in b_errs))
        self.assertTrue(any("SPK" in e for e in b_errs))

        # 3) Economy validator must reject 10 identical spam titles
        spam_econ = {
            "disclaimer": "YTD",
            "trending_clusters": [],
            "notification_candidates": [],
            "articles": [
                {"id": f"id{i}", "title": "CANLI ALTIN FİYATLARI", "url": f"https://x/{i}", "source": "X", "published_at": "2026-11-28T00:00:00Z"}
                for i in range(10)
            ],
        }
        self.assertTrue(any("benzersiz" in e for e in validate_economy_feed(spam_econ)))

        # 4) Atomic write preserves last known-good file on failure
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "daily_briefing.json"
            good_payload = {
                "active_mode": "evening",
                "disclaimer": "Yatırım tavsiyesi değildir (YTD).",
                "breadth": {"total": 625},
                "indices": {"XU100": {"price": 10977.0}},
                "morning": {"id": "m1", "title": "Sabah", "headline": "Açılış", "bullets": ["B1", "B2"]},
                "evening": {"id": "e1", "title": "Akşam", "headline": "Kapanış", "bullets": ["B1", "B2"]},
            }
            self.assertTrue(atomic_write_validated_json(target, good_payload, validate_daily_briefing))
            original = target.read_text(encoding="utf-8")
            self.assertFalse(atomic_write_validated_json(target, bad_briefing, validate_daily_briefing))
            self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_noise_split_and_session_helpers(self):
        self.assertTrue(is_noise("Galatasaray transfer bombasını patlattı", "SporX"))
        self.assertFalse(is_noise("Borsa İstanbul günü yükselişle tamamladı", "Ekonomim"))
        title, src = clean_title_and_source("Merkez Bankası rezervleri arttı - Ekonomim", "")
        self.assertEqual((title, src), ("Merkez Bankası rezervleri arttı", "Ekonomim"))
        t0 = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
        self.assertTrue(_has_unadjusted_split_jump([(date(2026, 11, 20), t0, 100.0), (date(2026, 11, 23), t0 + timedelta(days=3), 12.5)], date(2026, 11, 20)))
        self.assertTrue(_is_bist_session_active(datetime(2026, 11, 26, 11, 0, tzinfo=IST_TZ)))
        self.assertFalse(_is_bist_session_active(datetime(2026, 11, 28, 12, 0, tzinfo=IST_TZ)))
        self.assertEqual(_fmt_pct(2.345), "+%2,35")
        self.assertEqual(_fmt_pct(-0.08), "-%0,08")
        self.assertEqual(_fmt_tr_num(10896.56), "10.896,56")

    def test_low_tier_sources_and_routine_gold_never_become_breaking_clusters(self):
        self.assertEqual(get_source_tier("Nirvana Haber"), 0)
        self.assertEqual(get_source_tier("TR724"), 0)
        self.assertEqual(get_source_tier("EKOTÜRK"), 2)
        self.assertEqual(get_source_tier("Ekonomim"), 2)

        routine_gold = "Gram altında sert yükseliş: Günlük %1,62 artışla 6.136,34 TL"
        self.assertTrue(is_seo_clickbait_article(routine_gold))
        self.assertFalse(is_breaking_headline(routine_gold, source_tier=2))
        self.assertFalse(is_breaking_headline("Borsa İstanbul'dan sert yükseliş", source_tier=1))

        # Single unknown tier-1 source cannot enter trending clusters alone
        clusters = cluster_trending_topics(
            [
                {
                    "id": "low1",
                    "title": "Borsa İstanbul devre kesici uygulandı",
                    "source": "Bilinmeyen Blog",
                    "source_tier": 1,
                    "url": "https://example.com/low1",
                    "category": "Borsa & KAP",
                    "published_at": "2026-12-15T18:00:00+00:00",
                    "is_breaking": True,
                },
                {
                    "id": "hi1",
                    "title": "Borsa İstanbul'dan dört hisseye bir ay süreyle tedbir",
                    "source": "EKOTÜRK",
                    "source_tier": 2,
                    "url": "https://example.com/hi1",
                    "category": "Borsa & KAP",
                    "published_at": "2026-12-15T17:00:00+00:00",
                    "is_breaking": False,
                },
                {
                    "id": "hi2",
                    "title": "Borsa İstanbul dört hisseye tedbir kararı açıkladı",
                    "source": "Ekonomim",
                    "source_tier": 2,
                    "url": "https://example.com/hi2",
                    "category": "Borsa & KAP",
                    "published_at": "2026-12-15T17:05:00+00:00",
                    "is_breaking": False,
                },
            ]
        )
        self.assertEqual(len(clusters), 1)
        self.assertEqual(clusters[0]["source_count"], 2)

    def test_fallback_briefing_uses_turkish_number_formatting(self):
        tue = datetime(2026, 12, 15, 20, 0, tzinfo=IST_TZ)
        movers = {
            "breadth": {"advancers": 256, "decliners": 333, "total": 624},
            "indices": {
                "XU100": {"price": 10896.56, "change_percent": 0.08},
                "USDTRY": {"price": 51.25, "change_percent": 0.11},
                "GRAM_ALTIN": {"price": 6156.8, "change_percent": 1.39},
            },
        }
        morning, evening = _build_fallback_briefings(movers, [], tue)
        self.assertIn("10.896,56", evening["bullets"][0])
        self.assertIn("+%0,08", evening["bullets"][0])
        self.assertIn("6.156,80", morning["bullets"][1])
        self.assertIn("Gram Altın (Spot/Banka)", morning["bullets"][1])

    def test_fcm_notifier_dedupes_multiple_breaking_and_writes_audit_log(self):
        import os
        from unittest.mock import patch
        from piyasa_sade_engine import fcm_notifier

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            # 08:58 TR (05:58 UTC) — widened morning window (08:45-10:35 TR) must catch it!
            now_utc = datetime(2026, 12, 16, 5, 58, tzinfo=timezone.utc)
            (out_dir / "daily_briefing.json").write_text(
                json.dumps(
                    {
                        "morning": {
                            "id": "morning-2026-12-16",
                            "notification_body": "Sabah bülteni hazır.",
                        },
                        "evening": {"id": "evening-2026-12-16", "notification_body": "Akşam."},
                    }
                ),
                encoding="utf-8",
            )
            (out_dir / "movers_feed.json").write_text(json.dumps({}), encoding="utf-8")
            (out_dir / "economy_feed.json").write_text(
                json.dumps(
                    {
                        "articles": [
                            {
                                "id": "low_tier",
                                "title": "Bilinmeyen site son dakika",
                                "source": "Bilinmeyen",
                                "source_tier": 1,
                                "is_breaking": True,
                                "impact_level": "high",
                                "published_at": (now_utc - timedelta(minutes=10)).isoformat(),
                            },
                            {
                                "id": "spk_1",
                                "title": "SPK'dan serbest özel fonlara yüzde 10 ve yüzde 20 sınırı",
                                "source": "Paratic Haber",
                                "source_tier": 2,
                                "is_breaking": True,
                                "impact_level": "high",
                                "published_at": (now_utc - timedelta(minutes=15)).isoformat(),
                            },
                            {
                                "id": "spk_2",
                                "title": "SPK'dan fon piyasasında yeni düzenleme! Yüzde 10 ve yüzde 20 sınırı geldi",
                                "source": "Bigpara",
                                "source_tier": 2,
                                "is_breaking": True,
                                "impact_level": "high",
                                "published_at": (now_utc - timedelta(minutes=12)).isoformat(),
                            },
                            {
                                "id": "tcmb_1",
                                "title": "TCMB faiz kararı açıklandı: politika faizi sabit tutuldu",
                                "source": "Ekonomim",
                                "source_tier": 2,
                                "is_breaking": True,
                                "impact_level": "high",
                                "published_at": (now_utc - timedelta(minutes=20)).isoformat(),
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )

            sent_topics = []

            def fake_send(**kwargs):
                sent_topics.append((kwargs["topic"], kwargs.get("news_id") or kwargs.get("briefing_id")))
                fcm_notifier._append_audit(
                    now_utc=now_utc,
                    event="sent",
                    topic=kwargs["topic"],
                    title=kwargs["title"],
                    news_id=kwargs.get("news_id") or kwargs.get("briefing_id") or "",
                )
                return True

            with (
                patch.object(fcm_notifier, "OUT_DIR", out_dir),
                patch.object(fcm_notifier, "STATE_FILE", out_dir / "fcm_state.json"),
                patch.object(fcm_notifier, "AUDIT_FILE", out_dir / "fcm_audit_log.jsonl"),
                patch.object(fcm_notifier, "_get_fcm_access_token", return_value=("proj", "tok")),
                patch.object(fcm_notifier, "send_topic_push", side_effect=fake_send),
                patch.dict(os.environ, {"FIREBASE_SERVICE_ACCOUNT_JSON": '{"project_id":"proj"}'}),
            ):
                # Run 1: 1 morning (08:58 TR) + max 1 breaking (spk_1)
                count1 = fcm_notifier.run_fcm_dispatch(now_utc=now_utc)
                self.assertEqual(count1, 2)
                self.assertIn(("borsa_morning", "morning-2026-12-16"), sent_topics)
                self.assertIn(("borsa_breaking", "spk_1"), sent_topics)
                self.assertNotIn(("borsa_breaking", "low_tier"), sent_topics)

                # Run 2 (30 min later): spk_2 is SAME STORY as spk_1 -> MUST be suppressed!
                # Instead tcmb_1 (distinct story) should be sent.
                count2 = fcm_notifier.run_fcm_dispatch(now_utc=now_utc + timedelta(minutes=30))
                self.assertEqual(count2, 1)
                self.assertNotIn(("borsa_breaking", "spk_2"), sent_topics)
                self.assertIn(("borsa_breaking", "tcmb_1"), sent_topics)

                audit_text = (out_dir / "fcm_audit_log.jsonl").read_text(encoding="utf-8")
                self.assertIn("suppressed_story_dup", audit_text)

                # Stale yesterday morning briefing must NEVER be pushed as today's morning briefing
                next_day_utc = datetime(2026, 12, 17, 6, 0, tzinfo=timezone.utc)  # 09:00 TR
                count3 = fcm_notifier.run_fcm_dispatch(now_utc=next_day_utc)
                self.assertEqual(count3, 0)
                audit_text2 = (out_dir / "fcm_audit_log.jsonl").read_text(encoding="utf-8")
                self.assertIn("suppressed_stale_briefing", audit_text2)

    def test_is_noise_word_boundaries_routine_open_close_and_bad_pub_date(self):
        # "aşk" MUST NOT block "başkan" / "başkent"; "para transferi" MUST NOT be blocked
        self.assertFalse(is_noise("Merkez Bankası Başkanı faiz patikasını açıkladı", "Ekonomim"))
        self.assertFalse(is_noise("Başkentte ekonomi zirvesi başladı", "AA"))
        self.assertFalse(is_noise("Bankalarda para transferi hacmi rekor kırdı", "Foreks"))
        self.assertTrue(is_noise("Ünlü oyuncunun yeni aşk hayatı gündemde", "Magazin"))
        self.assertTrue(is_noise("Süper Lig transfer bombası patladı", "SporX"))

        # Routine daily & weekly index open/close headlines must NOT be marked as breaking
        self.assertFalse(is_breaking_headline("SON DAKİKA | Borsa çarşamba gününü düşüşle tamamladı", source_tier=2))
        self.assertFalse(is_breaking_headline("SON DAKİKA | Borsa haftayı yükselişle tamamladı", source_tier=2))
        self.assertFalse(is_breaking_headline("SON DAKİKA | Borsa İstanbul güne yükselişle başladı!", source_tier=2))

        # Distinct central bank rate decisions must NOT be treated as duplicate stories
        from piyasa_sade_engine.fcm_notifier import _is_duplicate_story
        from piyasa_sade_engine.news_aggregator import _title_tokens

        boe_story = [
            {
                "id": "boe1",
                "title": "Sterlin, BoE'nin faiz kararı sonrası 20 ayın dibini gördü",
                "tokens": sorted(_title_tokens("Sterlin, BoE'nin faiz kararı sonrası 20 ayın dibini gördü")),
            }
        ]
        self.assertIsNone(_is_duplicate_story("Rusya Merkez Bankası'ndan faiz kararı", boe_story))
        # Same central bank story from another outlet MUST still be caught as duplicate
        tcmb_story = [
            {
                "id": "tcmb1",
                "title": "TCMB, 2027 Para Politikası Metni'ni yayımladı",
                "tokens": sorted(_title_tokens("TCMB, 2027 Para Politikası Metni'ni yayımladı")),
            }
        ]
        self.assertIsNotNone(
            _is_duplicate_story("TCMB 2027 PPK Takvimini Açıkladı: Para Politikası 8 Toplantı", tcmb_story)
        )

        # Turkish inflection stemming: 'rezervleri' vs 'rezervlerinde' MUST dedupe
        reserves_story = [
            {
                "id": "res1",
                "title": "TCMB rezervleri 1 milyar doların üzerinde azaldı",
                "tokens": sorted(_title_tokens("TCMB rezervleri 1 milyar doların üzerinde azaldı")),
            }
        ]
        self.assertIsNotNone(
            _is_duplicate_story("TCMB rezervlerinde iki hafta sonra yine gerileme", reserves_story)
        )
        # Distinct TCMB topic MUST NOT collide
        self.assertIsNone(
            _is_duplicate_story("TCMB faiz kararını açıkladı", reserves_story)
        )

        # Malformed pubDate must NOT appear as "now"
        parsed = datetime.fromisoformat(parse_pub_date("invalid-date"))
        self.assertGreater((datetime.now(timezone.utc) - parsed).total_seconds(), 24 * 3600)

        # 2028 official holiday must be recognized
        self.assertTrue(is_bist_holiday(date(2028, 10, 29)))

    def test_catalog_updater_skips_write_when_unchanged(self):
        from unittest.mock import patch
        from piyasa_sade_engine import catalog_updater

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            data_p = tmp_dir / "bist_companies_v1.json"
            out_p = tmp_dir / "bist_catalog.json"
            companies = [
                {
                    "symbol": f"TST{i:03d}",
                    "companyName": f"TEST {i}",
                    "normalizedName": f"test {i}",
                    "city": None,
                    "sector": None,
                    "dataSymbol": f"TST{i:03d}.IS",
                }
                for i in range(210)
            ]
            doc = {
                "schemaVersion": 1,
                "catalogVersion": "2026-12-01",
                "fetchedAtUtc": "2026-12-01T00:00:00Z",
                "companyCount": len(companies),
                "contentHash": catalog_updater.compute_content_hash(companies),
                "companies": companies,
            }
            raw = json.dumps(doc)
            data_p.write_text(raw, encoding="utf-8")
            out_p.write_text(raw, encoding="utf-8")

            with patch.object(catalog_updater, "fetch_tradingview_bist_rows", return_value=[]):
                res = catalog_updater.update_catalog(data_path=data_p, output_path=out_p)
            self.assertEqual(res["fetchedAtUtc"], "2026-12-01T00:00:00Z")
            self.assertEqual(data_p.read_text(encoding="utf-8"), raw)

    def test_fcm_notifier_anomaly_gating_and_cooldown(self):
        import os
        from unittest.mock import patch
        from piyasa_sade_engine import fcm_notifier

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            # Weekday mid-session outside morning/open/evening briefing windows (13:00 TR = 10:00 UTC)
            now_utc = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
            (out_dir / "daily_briefing.json").write_text(json.dumps({}), encoding="utf-8")
            (out_dir / "movers_feed.json").write_text(json.dumps({}), encoding="utf-8")
            (out_dir / "economy_feed.json").write_text(json.dumps({"articles": []}), encoding="utf-8")

            def _write_anomaly(market_status: str = "open"):
                (out_dir / "anomaly_feed.json").write_text(
                    json.dumps(
                        {
                            "market_status": market_status,
                            "items": [
                                {
                                    "symbol": "LOWSC",
                                    "score": 74,
                                    "rvol": 3.5,
                                    "is_unexplained": True,
                                    "evidences": ["Düşük skor"],
                                },
                                {
                                    "symbol": "ILLIQ",
                                    "score": 95,
                                    "rvol": 1.1,
                                    "is_unexplained": False,
                                    "evidences": ["Düşük hacim, haberli"],
                                },
                                {
                                    "symbol": "THYAO",
                                    "score": 82,
                                    "rvol": 2.4,
                                    "is_unexplained": False,
                                    "evidences": ["Hacim 20G ort. 2,4x üstünde"],
                                },
                                {
                                    "symbol": "ASELS",
                                    "score": 78,
                                    "rvol": 1.2,
                                    "is_unexplained": True,
                                    "evidences": ["Habersiz güçlü teknik sinyal"],
                                },
                                {
                                    "symbol": "KCHOL",
                                    "score": 76,
                                    "rvol": 2.1,
                                    "is_unexplained": False,
                                    "evidences": ["Üçüncü aday — günlük 2 limiti test eder"],
                                },
                            ],
                        }
                    ),
                    encoding="utf-8",
                )

            sent = []

            def fake_send(**kwargs):
                sent.append(kwargs)
                return True

            with (
                patch.object(fcm_notifier, "OUT_DIR", out_dir),
                patch.object(fcm_notifier, "STATE_FILE", out_dir / "fcm_state.json"),
                patch.object(fcm_notifier, "AUDIT_FILE", out_dir / "fcm_audit_log.jsonl"),
                patch.object(fcm_notifier, "_get_fcm_access_token", return_value=("proj", "tok")),
                patch.object(fcm_notifier, "send_topic_push", side_effect=fake_send),
                patch.dict(os.environ, {"FIREBASE_SERVICE_ACCOUNT_JSON": '{"project_id":"proj"}'}),
            ):
                # Weekend must be skipped
                _write_anomaly("weekend")
                self.assertEqual(fcm_notifier.run_fcm_dispatch(now_utc=now_utc), 0)
                self.assertEqual(len(sent), 0)

                # After-hours (20:30 TR = 17:30 UTC) must be skipped even on weekdays
                _write_anomaly("closed")
                after_hours = datetime(2026, 12, 16, 17, 30, tzinfo=timezone.utc)
                self.assertEqual(fcm_notifier.run_fcm_dispatch(now_utc=after_hours), 0)
                self.assertEqual(len(sent), 0)

                # Open market (13:00 TR): picks highest valid (THYAO, score=82, rvol=2.4)
                _write_anomaly("open")
                self.assertEqual(fcm_notifier.run_fcm_dispatch(now_utc=now_utc), 1)
                self.assertEqual(sent[0]["topic"], "borsa_anomaly")
                self.assertEqual(sent[0]["tab"], "radar")
                self.assertEqual(sent[0]["channel_id"], "piyasa_sade_economy")
                self.assertEqual(sent[0]["news_id"], "anomaly_THYAO")

                # 2h later (15:00 TR): THYAO on 24h cooldown -> picks ASELS (daily count becomes 2)
                self.assertEqual(fcm_notifier.run_fcm_dispatch(now_utc=now_utc + timedelta(hours=2)), 1)
                self.assertEqual(sent[1]["news_id"], "anomaly_ASELS")

                # 3h later (16:00 TR): KCHOL is valid, but daily cap (max 2/day) blocks 3rd push!
                self.assertEqual(fcm_notifier.run_fcm_dispatch(now_utc=now_utc + timedelta(hours=3)), 0)
                self.assertEqual(len(sent), 2)


if __name__ == "__main__":
    unittest.main()
