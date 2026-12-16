# Borsa Özeti — Sunucusuz Veri, AI Bülten & FCM Motoru

**Borsa Özeti** mobil uygulaması (`com.piyasasade.app`) için \$0/ay maliyetli, GitHub Actions + GitHub Pages CDN üzerinde çalışan Python veri ve yapay zekâ özet hattı.

## Üretilen Canlı Akışlar (`piyasa_sade_engine/output/`)
- `economy_feed.json` — Gürültüsüz ekonomi/KAP haberleri, kaynak kademeleri, ilgili hisse etiketleri, olay bazlı gündem kümeleri ve Gemini toplu özetleri (`news_aggregator.py`).
- `movers_feed.json` — Tüm BIST (~625 hisse) için `1G / 10G / 20G / 30G` İlk 15 yükselen & düşenler, piyasa genişliği, XU100/XU030, döviz ve Gram Altın (Spot/Banka) (`movers_aggregator.py`).
- `daily_briefing.json` — Resmi BIST tatil takvimine (`2025–2028`) uyumlu Sabah & Akşam AI bültenleri (`daily_briefing_generator.py`).
- `bist_catalog.json` — Yeni halka arzlar için otomatik OTA şirket kataloğu (`catalog_updater.py`).

## Gereken GitHub Secrets
- `GEMINI_API_KEY` — Google AI Studio Free Tier anahtarı (haber özetleri ve günlük bülten için).
- `FIREBASE_SERVICE_ACCOUNT_JSON` — Firebase Service Account JSON (FCM v1 push bildirimleri için).

## Yerel Çalıştırma ve Testler
```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

> Tüm çıktılar SPK mevzuatına uygundur; yatırım tavsiyesi içermez (YTD).
