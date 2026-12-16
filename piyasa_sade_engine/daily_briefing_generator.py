"""
Piyasa Sade — Gemini Destekli Sabah Bülteni (Piyasa Öncesi 09:30) & Akşam Kapanış Özeti (18:25)
- APK içine API anahtarı koymadan, GitHub Actions üzerinde GEMINI_API_KEY ile çalışır ($0 maliyet).
- `movers_feed.json` (BIST piyasa genişliği, endeksler, yükselen/düşen liderler) +
  `economy_feed.json` + güncel Türkiye ekonomik takvim/gündem RSS başlıklarını birleştirir.
- SPK mevzuatına tam uyumlu (al/sat tavsiyesi içermez, yalnızca doğrulanmış veri ve gündem yorumu).
- Çıktı: `output/daily_briefing.json`
"""
from __future__ import annotations

import json
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

import requests

try:
    from piyasa_sade_engine.bist_calendar import (
        IST_TZ,
        get_market_status,
        is_bist_trading_day,
    )
    from piyasa_sade_engine.feed_validator import atomic_write_validated_json, validate_daily_briefing
    from piyasa_sade_engine.news_aggregator import is_seo_clickbait_article, sanitize_headline
    from piyasa_sade_engine.spk_guardrail import (
        find_spk_violations,
        is_section_spk_compliant,
        is_spk_compliant,
    )
except ImportError:
    from bist_calendar import (
        IST_TZ,
        get_market_status,
        is_bist_trading_day,
    )
    from feed_validator import atomic_write_validated_json, validate_daily_briefing
    from news_aggregator import is_seo_clickbait_article, sanitize_headline
    from spk_guardrail import (
        find_spk_violations,
        is_section_spk_compliant,
        is_spk_compliant,
    )

USER_AGENT = "Mozilla/5.0 PiyasaSade/1.5"

AGENDA_QUERIES = [
    '("TCMB" OR "faiz kararı" OR "enflasyon" OR "veri takvimi" OR "ekonomik takvim" OR "piyasalar güne") when:2d',
    '("KAP" OR "SPK" OR "bilanço" OR "temettü" OR "dava" OR "ihale" OR "bedelsiz") (BIST OR borsa OR hisse) when:2d',
    '("Fed" OR "ECB" OR "petrol" OR "ons altın" OR "Nasdaq" OR "küresel piyasalar") ekonomi when:2d',
]

NOISE_WORDS = {
    "futbol", "süper lig", "galatasaray", "fenerbahçe", "beşiktaş", "trabzonspor",
    "magazin", "dizi", "survivor", "burç", "reyting", "cinayet", "trafik kazası",
}


def _fetch_agenda_headlines() -> List[str]:
    headlines: List[str] = []
    seen: set[str] = set()
    for q in AGENDA_QUERIES:
        url = (
            f"https://news.google.com/rss/search?q={quote_plus(q)}"
            "&hl=tr&gl=TR&ceid=TR:tr"
        )
        try:
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=12)
            if resp.status_code != 200:
                continue
            root = ET.fromstring(resp.content)
            for item in root.findall(".//item")[:8]:
                title = (item.findtext("title") or "").strip()
                if not title:
                    continue
                lower = title.lower()
                if any(w in lower for w in NOISE_WORDS):
                    continue
                if title not in seen:
                    seen.add(title)
                    headlines.append(title)
        except Exception:
            continue
    return headlines[:18]


def _fmt_tr_num(val: Optional[float], decimals: int = 2) -> str:
    if val is None:
        return "-"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "-"
    raw = f"{num:,.{decimals}f}"
    return raw.replace(",", "_").replace(".", ",").replace("_", ".")


def _fmt_pct(val: Optional[float]) -> str:
    if val is None:
        return "-"
    num = float(val)
    sign = "+" if num > 0 else ("-" if num < 0 else "")
    formatted = f"{abs(num):.2f}".replace(".", ",")
    return f"{sign}%{formatted}"


def _build_fallback_briefings(
    movers: Dict[str, Any],
    headlines: List[str],
    ist_now: datetime,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    date_iso = ist_now.strftime("%Y-%m-%d")
    date_tr = ist_now.strftime("%d.%m.%Y")
    breadth = movers.get("breadth") or {}
    adv = int(breadth.get("advancers") or 0)
    dec = int(breadth.get("decliners") or 0)
    tot = int(breadth.get("total") or movers.get("scanned_count") or 0)
    idx = movers.get("indices") or {}
    xu100 = idx.get("XU100") or {}
    usd = idx.get("USDTRY") or {}
    gram = idx.get("GRAM_ALTIN") or {}
    p1 = (movers.get("periods") or {}).get("1") or {}
    top_g = (p1.get("gainers") or [])[:3]
    top_l = (p1.get("losers") or [])[:3]

    xu100_str = (
        f"BIST 100 {_fmt_tr_num(xu100.get('price'))} ({_fmt_pct(xu100.get('change_percent'))})"
        if xu100
        else "BIST 100 verisi güncelleniyor"
    )
    usd_str = (
        f"Dolar/TL {_fmt_tr_num(usd.get('price'))} ({_fmt_pct(usd.get('change_percent'))})"
        if usd
        else ""
    )
    gram_str = (
        f"Gram Altın (Spot/Banka) {_fmt_tr_num(gram.get('price'))} TL ({_fmt_pct(gram.get('change_percent'))})"
        if gram
        else ""
    )

    safe_headlines = [
        sanitize_headline(h) for h in headlines
        if is_spk_compliant(h) and not is_seo_clickbait_article(h)
    ]
    trading_day = is_bist_trading_day(ist_now.date())
    market_status = get_market_status(ist_now)

    # Yaklaşan resmi makro takvim (yarının beklentileri için doğrulanmış veri)
    upcoming_events = [
        ("2026-12-03", "TÜİK Kasım Enflasyonu (TÜFE)"),
        ("2026-12-10", "TCMB PPK Faiz Kararı"),
        ("2026-12-16", "Fed FOMC Faiz Kararı"),
        ("2027-01-04", "TÜİK Aralık Enflasyonu (TÜFE)"),
        ("2027-01-21", "TCMB PPK Faiz Kararı"),
        ("2027-02-03", "TÜİK Ocak Enflasyonu (TÜFE)"),
        ("2027-02-18", "TCMB PPK Faiz Kararı"),
        ("2027-03-03", "TÜİK Şubat Enflasyonu (TÜFE)"),
        ("2027-03-18", "TCMB PPK Faiz Kararı"),
    ]
    today_date = ist_now.date()
    next_event_line = ""
    for ev_iso, ev_name in upcoming_events:
        ev_d = datetime.strptime(ev_iso, "%Y-%m-%d").date()
        delta = (ev_d - today_date).days
        if delta == 0:
            next_event_line = f"Bugün takip edilecek kritik veri: {ev_name}."
            break
        if delta == 1:
            next_event_line = f"Yarının kritik verisi: {ev_name} ({ev_d.strftime('%d.%m.%Y')}) — açılış ve gün içi fiyatlamalarda belirleyici olacak."
            break
        if delta > 1:
            next_event_line = f"Yarın ve yaklaşan takvim: {ev_name} ({delta} gün kaldı, {ev_d.strftime('%d.%m.%Y')}) piyasanın ana odağında."
            break

    # 1) SABAH & GÜN İÇİ BÜLTENİ: Dünün Özeti + Bugünün Güncel Verileri (tekrarsız)
    morning_bullets = [
        f"Dünkü/son kapanış referansı: {xu100_str}.",
    ]
    if usd_str or gram_str:
        morning_bullets.append(
            f"Bugünün güncel döviz ve altın verileri: {' · '.join(x for x in (usd_str, gram_str) if x)}."
        )
    if top_g:
        g_txt = ", ".join(f"{x['symbol']} ({_fmt_pct(x['change_percent'])})" for x in top_g[:3])
        morning_bullets.append(f"Güncel seansta öne çıkan ilk hareketler: {g_txt}.")
    if safe_headlines:
        morning_bullets.append(f"Bugünün sıcak gündemi: {safe_headlines[0]}.")
    if len(safe_headlines) > 1:
        morning_bullets.append(f"İzlenen ikinci başlık: {safe_headlines[1]}.")

    # 2) AKŞAM (19:00+) BÜLTENİ: Bugünün Kapanış Özeti + Yarının Beklentileri (sabahla sıfır tekrar)
    evening_bullets = [
        (
            f"Bugünün kapanış tablosu: {xu100_str}; taranan {tot} BIST hissesinden {adv} hisse artıda, {dec} hisse ekside kapattı."
            if trading_day
            else f"Son işlem günü kapanışı: {xu100_str}; {tot} BIST hissesinden {adv} hisse artıda, {dec} hisse ekside yer aldı."
        ),
    ]
    if top_g or top_l:
        parts = []
        if top_g:
            parts.append("Yükselenler: " + ", ".join(f"{x['symbol']} ({_fmt_pct(x['change_percent'])})" for x in top_g[:2]))
        if top_l:
            parts.append("Baskı görenler: " + ", ".join(f"{x['symbol']} ({_fmt_pct(x['change_percent'])})" for x in top_l[:2]))
        evening_bullets.append("Günün öne çıkanları — " + " | ".join(parts) + ".")
    if next_event_line:
        evening_bullets.append(next_event_line)
    # Sabah bülteninde kullanılan ilk 2 başlıktan FARKLI başlık seç (sıfır tekrar!)
    evening_news = safe_headlines[2:4] if len(safe_headlines) > 2 else safe_headlines[-1:]
    for h in evening_news:
        evening_bullets.append(f"Yarına taşınan başlık: {h}.")

    if not trading_day:
        closed_label = "Hafta Sonu" if market_status == "weekend" else "Resmi Tatil"
        morning_title = f"📅 {closed_label} · Dünün Özeti & Güncel Kur ({date_tr})"
        morning_headline = f"Borsa İstanbul {closed_label.lower()} nedeniyle kapalı; son kapanış ve güncel döviz/altın ({date_tr})"
        evening_title = f"🌙 {closed_label} · Yeni Hafta Beklentileri ({date_tr})"
        evening_headline = f"Son seans kapanışı ({adv} yükselen, {dec} düşen) ve açılış öncesi takip edilecekler"
    else:
        morning_title = f"☀️ Dünün Özeti & Bugünün Verileri • {date_tr}"
        morning_headline = f"Dünkü kapanış referansı, bugünün canlı kur/altın verileri ve açılış gündemi ({date_tr})"
        evening_title = f"🌙 Bugünün Özeti & Yarının Beklentileri • {xu100_str}"
        evening_headline = f"Bugün {adv} yükselen / {dec} düşenle kapandı — yarın izlenecek kritik başlıklar ({date_tr})"

    morning = {
        "id": f"morning-{date_iso}",
        "type": "morning",
        "date": date_tr,
        "ready_at_tr": "09:30" if trading_day else "kapali",
        "title": morning_title,
        "headline": morning_headline,
        "notification_body": f"Son kapanış: {xu100_str}. {morning_bullets[1] if len(morning_bullets) > 1 else ''}".strip(),
        "bullets": morning_bullets[:5],
        "ai_generated": False,
    }
    evening = {
        "id": f"evening-{date_iso}",
        "type": "evening",
        "date": date_tr,
        "ready_at_tr": "18:25" if trading_day else "kapali",
        "title": evening_title,
        "headline": evening_headline,
        "notification_body": f"{xu100_str}. {tot} ana BIST hissesinden {dec} tanesi düşüşte, {adv} tanesi yükselişte kapattı.",
        "bullets": evening_bullets[:5],
        "ai_generated": False,
    }
    return morning, evening


def _call_gemini_briefings(
    movers: Dict[str, Any],
    economy_articles: List[Dict[str, Any]],
    agenda_headlines: List[str],
    ist_now: datetime,
    api_key: str,
) -> Optional[Dict[str, Any]]:
    date_tr = ist_now.strftime("%d.%m.%Y")
    breadth = movers.get("breadth") or {}
    idx = movers.get("indices") or {}
    p1 = (movers.get("periods") or {}).get("1") or {}
    top_g = (p1.get("gainers") or [])[:5]
    top_l = (p1.get("losers") or [])[:5]

    news_lines = []
    seen = set()
    for a in economy_articles[:14]:
        t = (a.get("title") or "").strip()
        if t and t not in seen:
            seen.add(t)
            news_lines.append(f"- [{a.get('category', 'Ekonomi')}] {t}")
    for h in agenda_headlines[:12]:
        if h not in seen:
            seen.add(h)
            news_lines.append(f"- [Gündem/Takvim] {h}")

    context_block = json.dumps(
        {
            "tarih_istanbul": date_tr,
            "saat_istanbul": ist_now.strftime("%H:%M"),
            "piyasa_genisligi": breadth,
            "endeksler": idx,
            "gunluk_en_cok_yukselenler_ilk5": [
                {"sembol": x["symbol"], "ad": x["name"], "fiyat": x["price"], "degisim_yuzde": x["change_percent"]}
                for x in top_g
            ],
            "gunluk_en_cok_dusenler_ilk5": [
                {"sembol": x["symbol"], "ad": x["name"], "fiyat": x["price"], "degisim_yuzde": x["change_percent"]}
                for x in top_l
            ],
        },
        ensure_ascii=False,
        indent=2,
    )

    prompt = (
        "Sen 'Borsa Özeti' finans uygulamasının kıdemli Türkçe piyasa editörüsün.\n"
        "Aşağıdaki DOĞRULANMIŞ gerçek piyasa verileri ve güncel ekonomi/KAP haber başlıklarını kullanarak "
        "iki ayrı bülten üret:\n"
        "1) `morning` (Sabah & Gün İçi — Dünün Özeti + Bugünün Güncel Verileri): "
        "Dünkü kapanışı 1 cümlede özetle, ardından BUGÜNÜN güncel Dolar/TL, Gram Altın, BIST açılış/gün içi verilerini ve "
        "bugün takip edilen sıcak başlıkları 3-4 net maddede ver.\n"
        "2) `evening` (Akşam 19:00+ — Bugünün Özeti + Yarının Beklentileri): "
        "Bugünün gün sonu BIST kapanışını (kaç hisse yükseldi/düştü, öne çıkan hisseler) özetle ve YARININ beklentilerini "
        "(yaklaşan TCMB/TÜFE/Fed verileri, yarına taşınan önemli KAP/ekonomi başlıkları) 3-4 net maddede ver. "
        "ÖNEMLİ: `morning` ve `evening` içinde AYNI cümleleri veya AYNI haber başlıklarını ASLA tekrar etme!\n\n"
        "KESİN KURALLAR:\n"
        "- SPK mevzuatına %100 uy: ASLA al/sat/tut tavsiyesi, hedef fiyat veya kesin getiri vaadi verme.\n"
        "- ASLA aşağıdaki verilerde olmayan bir sayı, hisse veya dava/karar uydurma.\n"
        "- Tüm sayıları Türkçe formatta yaz: binlik nokta, ondalık virgül (ör. 10.896,56 ve +%0,08).\n"
        "- Dilin sade, anlaşılır, haber bülteni gibi net ve profesyonel olsun.\n"
        "- Yalnızca geçerli JSON döndür:\n"
        "{\n"
        '  "morning": {\n'
        '    "title": "☀️ Piyasa Açılışına 30 dk: kısa çarpıcı başlık (max 60 karakter)",\n'
        '    "headline": "Tek cümlelik sabah özeti",\n'
        '    "notification_body": "Bildirim önizlemesi için 1-2 cümlelik net özet (max 180 karakter)",\n'
        '    "bullets": ["Madde 1", "Madde 2", "Madde 3", "Madde 4"]\n'
        "  },\n"
        '  "evening": {\n'
        '    "title": "🌙 Borsa Kapanış Özeti: kısa çarpıcı başlık (max 60 karakter)",\n'
        '    "headline": "Tek cümlelik akşam kapanış özeti",\n'
        '    "notification_body": "Bildirim önizlemesi için 1-2 cümlelik net özet (max 180 karakter)",\n'
        '    "bullets": ["Madde 1", "Madde 2", "Madde 3", "Madde 4"]\n'
        "  }\n"
        "}\n\n"
        f"DOĞRULANMIŞ PİYASA VERİSİ:\n{context_block}\n\n"
        "GÜNCEL EKONOMİ & KAP BAŞLIKLARI:\n" + "\n".join(news_lines)
    )

    for model in ("gemini-3.1-flash-lite", "gemini-flash-lite-latest", "gemini-2.5-flash"):
        endpoint = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        try:
            resp = requests.post(
                endpoint,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "temperature": 0.25,
                        "responseMimeType": "application/json",
                    },
                },
                timeout=35,
            )
            if resp.status_code != 200:
                print(f"[WARN] Gemini ({model}) HTTP {resp.status_code}")
                continue
            data = resp.json()
            text = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
            )
            parsed = json.loads(text)
            if isinstance(parsed.get("morning"), dict) and isinstance(parsed.get("evening"), dict):
                return parsed
        except Exception as exc:
            print(f"[WARN] Gemini ({model}) call failed: {exc}")
            continue
    return None


def generate_daily_briefing(output_dir: Path) -> Dict[str, Any]:
    ist_now = datetime.now(IST_TZ)
    date_iso = ist_now.strftime("%Y-%m-%d")
    date_tr = ist_now.strftime("%d.%m.%Y")

    movers_path = output_dir / "movers_feed.json"
    economy_path = output_dir / "economy_feed.json"
    briefing_path = output_dir / "daily_briefing.json"

    movers = json.loads(movers_path.read_text(encoding="utf-8")) if movers_path.exists() else {}
    economy = json.loads(economy_path.read_text(encoding="utf-8")) if economy_path.exists() else {}
    prev_briefing = json.loads(briefing_path.read_text(encoding="utf-8")) if briefing_path.exists() else {}

    prev_morning = prev_briefing.get("morning")
    prev_evening = prev_briefing.get("evening")
    has_frozen_morning = (
        isinstance(prev_morning, dict)
        and prev_morning.get("id") == f"morning-{date_iso}"
        and prev_morning.get("ai_generated") is True
        and ist_now.hour >= 10
    )
    # Freeze evening closing summary once generated after BIST closing settlement (18:20 TR)
    # so it stays stable all evening/night and avoids redundant Gemini API calls!
    prev_gen_raw = prev_briefing.get("istanbul_time") or ""
    evening_generated_after_close = False
    if prev_gen_raw.startswith(date_tr) and len(prev_gen_raw) >= 16:
        try:
            hh, mm = map(int, prev_gen_raw[11:16].split(":"))
            evening_generated_after_close = (hh * 60 + mm) >= (18 * 60 + 18)
        except ValueError:
            pass
    has_frozen_evening = (
        isinstance(prev_evening, dict)
        and prev_evening.get("id") == f"evening-{date_iso}"
        and prev_evening.get("ai_generated") is True
        and evening_generated_after_close
        and (ist_now.hour * 60 + ist_now.minute) >= (18 * 60 + 20)
    )

    articles = economy.get("articles") or []
    agenda_headlines = _fetch_agenda_headlines()
    all_headlines = [a.get("title", "") for a in articles[:8] if a.get("title")] + agenda_headlines

    morning, evening = _build_fallback_briefings(movers, all_headlines, ist_now)

    trading_day = is_bist_trading_day(ist_now.date())
    market_status = get_market_status(ist_now)

    # On weekends & official BIST holidays, NEVER call AI for fake "bugün borsa kapattı" or "açılışa 30 dk"!
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if trading_day and api_key and not (has_frozen_morning and has_frozen_evening):
        ai_result = _call_gemini_briefings(movers, articles, agenda_headlines, ist_now, api_key)
        if ai_result:
            for key, target in (("morning", morning), ("evening", evening)):
                src = ai_result.get(key) or {}
                bullets = [str(b).strip() for b in (src.get("bullets") or []) if str(b).strip()][:5]
                if bullets:
                    cand_title = str(src.get("title") or target["title"]).strip()
                    cand_headline = str(src.get("headline") or target["headline"]).strip()
                    cand_notif = str(
                        src.get("notification_body") or target["notification_body"]
                    ).strip()
                    all_texts = [cand_title, cand_headline, cand_notif, *bullets]
                    if is_section_spk_compliant(all_texts):
                        target["title"] = cand_title
                        target["headline"] = cand_headline
                        target["notification_body"] = cand_notif
                        target["bullets"] = bullets
                        target["ai_generated"] = True
                    else:
                        violations = find_spk_violations(" ".join(all_texts))
                        print(f"[WARN][SPK] {key} AI bulteni reddedildi (sifir tolerans): {violations}")
        else:
            print("::warning::Gemini gunluk bulten uretilemedi; fallback bulteni kullanildi.")

    if trading_day and has_frozen_morning:
        morning = prev_morning
    if trading_day and has_frozen_evening:
        evening = prev_evening

    # Morning/Intraday mode: 06:00 - 18:59 TR (Dünün özeti + bugünün güncel verileri)
    # Evening/Tomorrow mode: 19:00 - 05:59 TR (Bugünün özeti + yarının beklentileri)
    active_mode = "morning" if (trading_day and 6 <= ist_now.hour < 19) else "evening"

    payload = {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "istanbul_time": ist_now.strftime("%d.%m.%Y %H:%M"),
        "date": date_tr,
        "market_status": market_status,
        "active_mode": active_mode,
        "disclaimer": "Yatırım tavsiyesi değildir (YTD). Doğrulanmış piyasa verileri ve ekonomi başlıklarından üretilmiştir.",
        "breadth": movers.get("breadth") or {},
        "indices": movers.get("indices") or {},
        "morning": morning,
        "evening": evening,
    }

    atomic_write_validated_json(
        briefing_path,
        payload,
        validate_daily_briefing,
    )
    return payload


if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "output"
    res = generate_daily_briefing(out)
    print(
        f"Gunluk bulten uretildi ({res['istanbul_time']}): "
        f"morning_ai={res['morning']['ai_generated']} ({len(res['morning']['bullets'])} madde) | "
        f"evening_ai={res['evening']['ai_generated']} ({len(res['evening']['bullets'])} madde)"
    )
    print("  MORNING:", res["morning"]["title"])
    for b in res["morning"]["bullets"]:
        print("   •", b)
    print("  EVENING:", res["evening"]["title"])
    for b in res["evening"]["bullets"]:
        print("   •", b)
