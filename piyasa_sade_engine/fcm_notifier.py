"""
Borsa Özeti — Sunucu Taraflı Gerçek FCM Push Motoru ($0 Maliyet, GitHub Actions)

Xiaomi HyperOS / Samsung Doze pil kısıtlamalarını aşarak kullanıcılara:
1) 08:45–10:35 TR (BIST iş günleri): Sabah Bülteni (topic: borsa_morning)
2) 10:10–11:05 TR (BIST iş günleri): BIST Açılış Nabzı — yüksek mi/düşük mü açtı (topic: borsa_open)
3) 18:15–19:50 TR (BIST iş günleri): Akşam Kapanış Özeti (topic: borsa_evening)
4) Her zaman (4 saatten taze Tier-2 high-impact/flaş haber, olay bazlı tekilleştirmeli): Flaş Ekonomi (topic: borsa_breaking)

Gereksinim: GitHub Actions Secret `FIREBASE_SERVICE_ACCOUNT_JSON` (Firebase Service Account JSON).
Secret tanımlı değilse hata vermeden temiz biçimde çıkar.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from piyasa_sade_engine.bist_calendar import IST_TZ, is_bist_trading_day
from piyasa_sade_engine.news_aggregator import _title_tokens

OUT_DIR = Path(__file__).resolve().parent / "output"
STATE_FILE = OUT_DIR / "fcm_state.json"
AUDIT_FILE = OUT_DIR / "fcm_audit_log.jsonl"
MAX_AUDIT_LINES = 250

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


def _append_audit(
    *,
    now_utc: datetime,
    event: str,
    topic: str = "",
    title: str = "",
    news_id: str = "",
    detail: str = "",
) -> None:
    try:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        ist_now = now_utc.astimezone(IST_TZ)
        entry = {
            "ts_tr": ist_now.strftime("%d.%m.%Y %H:%M:%S"),
            "ts_utc": now_utc.isoformat(),
            "event": event,
            "topic": topic,
            "title": title[:120],
            "news_id": news_id,
            "detail": detail[:200],
        }
        lines: list[str] = []
        if AUDIT_FILE.exists():
            lines = [
                ln for ln in AUDIT_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()
            ]
        lines.append(json.dumps(entry, ensure_ascii=False))
        if len(lines) > MAX_AUDIT_LINES:
            lines = lines[-MAX_AUDIT_LINES:]
        tmp = AUDIT_FILE.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(AUDIT_FILE)
    except Exception:
        pass


def _load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict[str, Any]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def _get_fcm_access_token(sa_info: dict[str, Any]) -> tuple[str, str]:
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    project_id = str(sa_info.get("project_id", "")).strip()
    if not project_id:
        raise ValueError("Service account JSON içinde project_id eksik.")
    creds = service_account.Credentials.from_service_account_info(
        sa_info,
        scopes=[FCM_SCOPE],
    )
    creds.refresh(Request())
    if not creds.token:
        raise RuntimeError("FCM OAuth2 erişim jetonu alınamadı.")
    return project_id, creds.token


def send_topic_push(
    *,
    project_id: str,
    access_token: str,
    topic: str,
    title: str,
    body: str,
    channel_id: str = "piyasa_sade_briefing",
    tab: str = "home",
    news_id: str = "",
    briefing_id: str = "",
    now_utc: datetime | None = None,
) -> bool:
    url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
    ts_utc = now_utc or datetime.now(timezone.utc)
    payload = {
        "message": {
            "topic": topic,
            "notification": {
                "title": title[:100],
                "body": body[:240],
            },
            "data": {
                "title": title[:100],
                "body": body[:240],
                "topic": topic,
                "channel_id": channel_id,
                "tab": tab,
                "news_id": news_id,
                "briefing_id": briefing_id,
                "sent_at_utc": ts_utc.isoformat(),
            },
            "android": {
                "priority": "HIGH",
                "notification": {
                    "channel_id": channel_id,
                    "sound": "default",
                },
            },
        }
    }
    resp = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        json=payload,
        timeout=15,
    )
    if 200 <= resp.status_code < 300:
        print(f"[FCM] Sent topic={topic} title={title!r}")
        _append_audit(
            now_utc=ts_utc,
            event="sent",
            topic=topic,
            title=title,
            news_id=news_id or briefing_id,
            detail=f"HTTP {resp.status_code}",
        )
        return True
    print(f"[FCM] Failed topic={topic} HTTP {resp.status_code}: {resp.text[:200]}")
    _append_audit(
        now_utc=ts_utc,
        event="failed",
        topic=topic,
        title=title,
        news_id=news_id or briefing_id,
        detail=f"HTTP {resp.status_code}: {resp.text[:140]}",
    )
    return False


def _fetch_xu100_live_pct() -> tuple[float, float] | None:
    try:
        resp = requests.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/XU100.IS",
            params={"interval": "1d", "range": "5d"},
            headers={"User-Agent": "Mozilla/5.0 BorsaOzeti/1.8"},
            timeout=10,
        )
        if resp.status_code != 200:
            return None
        result = resp.json()["chart"]["result"][0]
        closes = [
            float(c)
            for c in (result["indicators"]["quote"][0].get("close") or [])
            if c is not None and float(c) > 0
        ]
        if len(closes) >= 2:
            price = closes[-1]
            prev = closes[-2]
            return price, ((price - prev) / prev) * 100.0
    except Exception:
        return None
    return None


def _fmt_pct(pct: float) -> str:
    s = f"{abs(pct):.2f}".replace(".", ",")
    if pct > 0:
        return f"+%{s}"
    if pct < 0:
        return f"-%{s}"
    return f"%{s}"


def build_open_pulse_message(
    xu100: tuple[float, float] | None,
    briefing: dict[str, Any],
    movers: dict[str, Any],
) -> tuple[str, str] | None:
    if xu100 is None:
        return None
    price, pct = xu100
    if pct >= 0.35:
        title = f"🟢 BIST 100 Güne Yükselişle Başladı ({_fmt_pct(pct)})"
    elif pct <= -0.35:
        title = f"🔴 BIST 100 Güne Düşüşle Başladı ({_fmt_pct(pct)})"
    else:
        title = f"⚪ BIST 100 Güne Yatay Başladı ({_fmt_pct(pct)})"

    parts = [f"Endeks {price:,.0f}".replace(",", ".")]
    breadth = briefing.get("breadth") or {}
    if breadth.get("total", 0) > 0:
        parts.append(
            f"{breadth.get('advancers', 0)} yükselen / {breadth.get('decliners', 0)} düşen"
        )
    p1 = (movers.get("periods") or {}).get("1") or {}
    gainers = p1.get("gainers") or []
    if gainers:
        top = gainers[0]
        parts.append(f"Lider: {top['symbol']} {_fmt_pct(float(top['change_percent']))}")
    return title, " • ".join(parts)


_GENERIC_MACRO_TOKENS = {
    "faiz", "kararı", "karar", "merkez", "bankası", "bankasının", "bankaları",
    "oranı", "oranını", "açıklandı", "açıkladı", "yükseldi", "düştü", "geriledi",
    "puan", "artış", "düşüş", "rekor", "seviye", "fiyat", "fiyatı",
    "sonrası", "öncesi", "bekleniyor", "beklentisi", "gözler", "küresel",
}

_SHORT_ENTITY_TOKENS = {
    "spk", "fed", "ecb", "boe", "kap", "aym", "ppk", "bist", "tcmb", "imf", "abd",
}


_TR_SUFFIXES = (
    "lerinde", "larında", "lerine", "larına", "lerden", "lardan",
    "leri", "ları", "inde", "ında", "unde", "ünde", "inden", "ından",
    "den", "dan", "ten", "tan", "ler", "lar", "nin", "nın", "nun", "nün",
    "ini", "ını", "unu", "ünü", "si", "sı", "su", "sü",
)


def _tr_stem(token: str) -> str:
    t = token.strip().lower()
    if len(t) <= 4 or t in _SHORT_ENTITY_TOKENS or t in _GENERIC_MACRO_TOKENS:
        return t
    for suf in _TR_SUFFIXES:
        if t.endswith(suf) and len(t) - len(suf) >= 4:
            return t[: -len(suf)]
    return t


def _story_tokens(title: str) -> set[str]:
    import re
    raw = set(_title_tokens(title))
    for w in re.findall(r"[a-zçğıöşü0-9]{3,}", title.replace("İ", "i").replace("I", "ı").lower()):
        if w in _SHORT_ENTITY_TOKENS:
            raw.add(w)
    return {_tr_stem(tok) for tok in raw}


def _is_duplicate_story(
    title: str,
    recent_stories: list[dict[str, Any]],
) -> str | None:
    """Son 24 saatte aynı olay farklı kaynaktan zaten FCM ile atıldıysa eşleşen başlığı döner.

    Türkçe ekleri (_tr_stem) normalize ederek 'rezervleri' / 'rezervlerinde' gibi aynı
    olayın farklı başlıklarını yakalar; farklı merkez bankalarının (ör. BoE vs Rusya MB)
    sırf 'faiz kararı' ortak kelimesiyle birbirini yanlış bastırmasını engeller.
    """
    toks = _story_tokens(title)
    if not toks:
        return None
    spec_toks = toks - _GENERIC_MACRO_TOKENS
    for prev in recent_stories:
        prev_title = str(prev.get("title") or "")
        prev_tokens = {_tr_stem(str(x)) for x in (prev.get("tokens") or []) if str(x).strip()}
        if prev_title:
            prev_tokens |= _story_tokens(prev_title)
        if not prev_tokens:
            continue
        shared_all = toks & prev_tokens
        if len(shared_all) < 2:
            continue
        prev_spec = prev_tokens - _GENERIC_MACRO_TOKENS
        shared_spec = spec_toks & prev_spec
        min_spec = min(len(spec_toks), len(prev_spec))
        if (
            len(shared_spec) >= 2
            or (len(shared_spec) >= 1 and len(shared_all) >= 3)
            or (min_spec >= 2 and (len(shared_spec) / min_spec) >= 0.5)
        ):
            return str(prev.get("title") or prev.get("id") or "prev_story")
    return None


def run_fcm_dispatch(now_utc: datetime | None = None) -> int:
    raw_sa = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw_sa:
        print("[FCM] FIREBASE_SERVICE_ACCOUNT_JSON tanımlı değil; push adımı atlandı.")
        return 0

    try:
        sa_info = json.loads(raw_sa)
        project_id, access_token = _get_fcm_access_token(sa_info)
    except Exception as exc:
        print(f"[FCM] Kimlik doğrulama hatası: {exc}")
        return 0

    now_utc = now_utc or datetime.now(timezone.utc)
    ist_now = now_utc.astimezone(IST_TZ)
    today_key = ist_now.date().isoformat()
    mins = ist_now.hour * 60 + ist_now.minute
    is_trading = is_bist_trading_day(ist_now.date())

    state = _load_state()
    briefing = (
        json.loads((OUT_DIR / "daily_briefing.json").read_text(encoding="utf-8"))
        if (OUT_DIR / "daily_briefing.json").exists()
        else {}
    )
    movers = (
        json.loads((OUT_DIR / "movers_feed.json").read_text(encoding="utf-8"))
        if (OUT_DIR / "movers_feed.json").exists()
        else {}
    )
    economy = (
        json.loads((OUT_DIR / "economy_feed.json").read_text(encoding="utf-8"))
        if (OUT_DIR / "economy_feed.json").exists()
        else {}
    )

    sent_count = 0
    force_test = os.environ.get("FORCE_FCM_TEST", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    if force_test:
        msg = build_open_pulse_message(_fetch_xu100_live_pct(), briefing, movers)
        if msg is not None:
            if send_topic_push(
                project_id=project_id,
                access_token=access_token,
                topic="borsa_open",
                title=msg[0],
                body=msg[1],
                channel_id="piyasa_sade_briefing",
                tab="home",
            ):
                sent_count += 1
        evening = briefing.get("evening") or {}
        if evening.get("notification_body"):
            if send_topic_push(
                project_id=project_id,
                access_token=access_token,
                topic="borsa_evening",
                title=str(evening.get("title") or "🌇 Günün Özeti • BIST Kapanış"),
                body=str(evening["notification_body"]),
                channel_id="piyasa_sade_briefing",
                tab="home",
            ):
                sent_count += 1
        print(f"[FCM] Force test push complete: sent={sent_count}")
        return sent_count

    # 1) 08:45 - 10:35 TR: Sabah Bülteni (sabah GitHub cron gecikmelerine tam dayanıklı + tarih doğrulamalı)
    if is_trading and (8 * 60 + 45) <= mins <= (10 * 60 + 35):
        morning = briefing.get("morning") or {}
        expected_morning_id = f"morning-{today_key}"
        actual_morning_id = str(morning.get("id") or "").strip()
        if state.get("last_morning_date") != today_key and morning.get("notification_body"):
            if actual_morning_id != expected_morning_id:
                _append_audit(
                    now_utc=now_utc,
                    event="suppressed_stale_briefing",
                    topic="borsa_morning",
                    news_id=actual_morning_id,
                    detail=f"expected={expected_morning_id}",
                )
            else:
                ok = send_topic_push(
                    project_id=project_id,
                    access_token=access_token,
                    topic="borsa_morning",
                    title="☀️ Sabah Bülteni • Borsa Özeti",
                    body=str(morning["notification_body"]),
                    channel_id="piyasa_sade_briefing",
                    tab="home",
                    briefing_id=actual_morning_id,
                    now_utc=now_utc,
                )
                if ok:
                    state["last_morning_date"] = today_key
                    sent_count += 1

    # 2) 10:10 - 11:05 TR: BIST 10:15 Açılış Nabzı
    if is_trading and (10 * 60 + 10) <= mins <= (11 * 60 + 5):
        if state.get("last_open_date") != today_key:
            msg = build_open_pulse_message(_fetch_xu100_live_pct(), briefing, movers)
            if msg is not None:
                ok = send_topic_push(
                    project_id=project_id,
                    access_token=access_token,
                    topic="borsa_open",
                    title=msg[0],
                    body=msg[1],
                    channel_id="piyasa_sade_briefing",
                    tab="home",
                    briefing_id=f"open-{today_key}",
                    now_utc=now_utc,
                )
                if ok:
                    state["last_open_date"] = today_key
                    sent_count += 1

    # 3) 18:15 - 19:50 TR: Akşam Kapanış Özeti (cron gecikmelerine dayanıklı geniş pencere + tarih doğrulamalı)
    if is_trading and (18 * 60 + 15) <= mins <= (19 * 60 + 50):
        evening = briefing.get("evening") or {}
        expected_evening_id = f"evening-{today_key}"
        actual_evening_id = str(evening.get("id") or "").strip()
        if state.get("last_evening_date") != today_key and evening.get("notification_body"):
            if actual_evening_id != expected_evening_id:
                _append_audit(
                    now_utc=now_utc,
                    event="suppressed_stale_briefing",
                    topic="borsa_evening",
                    news_id=actual_evening_id,
                    detail=f"expected={expected_evening_id}",
                )
            else:
                ok = send_topic_push(
                    project_id=project_id,
                    access_token=access_token,
                    topic="borsa_evening",
                    title="🌇 Günün Özeti • BIST Kapanış",
                    body=str(evening["notification_body"]),
                    channel_id="piyasa_sade_briefing",
                    tab="home",
                    briefing_id=actual_evening_id,
                    now_utc=now_utc,
                )
                if ok:
                    state["last_evening_date"] = today_key
                    sent_count += 1

    # 4) Her zaman: 4 saatten taze, güvenilir (tier >= 2) yüksek etkili veya son dakika flaş haber
    #    - ID + olay/başlık bazlı tekilleştirme (aynı olay farklı siteden 2-3 kez gitmez)
    #    - Spam önleme: her cron çalışmasında en fazla 1 flaş haber
    sent_ids_list = [str(x) for x in (state.get("sent_breaking_ids") or []) if str(x).strip()]
    last_breaking_id = str(state.get("last_breaking_id", "")).strip()
    if last_breaking_id and last_breaking_id not in sent_ids_list:
        sent_ids_list.append(last_breaking_id)
    sent_ids_set = set(sent_ids_list)

    cutoff_24h = now_utc - timedelta(hours=24)
    recent_stories: list[dict[str, Any]] = []
    for st in state.get("sent_breaking_stories") or []:
        if not isinstance(st, dict):
            continue
        ts_raw = str(st.get("ts_utc") or "")
        try:
            st_dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if st_dt >= cutoff_24h:
                recent_stories.append(st)
        except Exception:
            if st.get("date") == today_key:
                recent_stories.append(st)

    state_dirty = False
    breaking_sent_this_run = 0
    for art in economy.get("articles") or []:
        if breaking_sent_this_run >= 1:
            break
        if int(art.get("source_tier", 1)) < 2:
            continue
        if art.get("impact_level") != "high" and not art.get("is_breaking"):
            continue
        art_id = str(art.get("id", "")).strip()
        if not art_id or art_id in sent_ids_set:
            continue
        pub_raw = str(art.get("published_at", ""))
        try:
            pub_dt = datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
        except Exception:
            continue
        if (now_utc - pub_dt) > timedelta(hours=4):
            continue
        src = str(art.get("source", "Ekonomi")).strip()
        title_text = str(art.get("title", "")).strip()
        if not title_text:
            continue

        dup_match = _is_duplicate_story(title_text, recent_stories)
        if dup_match is not None:
            _append_audit(
                now_utc=now_utc,
                event="suppressed_story_dup",
                topic="borsa_breaking",
                title=title_text,
                news_id=art_id,
                detail=f"same_story_as={dup_match[:100]}",
            )
            sent_ids_list.append(art_id)
            sent_ids_set.add(art_id)
            state["sent_breaking_ids"] = sent_ids_list[-60:]
            state_dirty = True
            continue

        ok = send_topic_push(
            project_id=project_id,
            access_token=access_token,
            topic="borsa_breaking",
            title=f"🚨 Flaş Ekonomi • {src}",
            body=title_text,
            channel_id="piyasa_sade_economy",
            tab="news",
            news_id=art_id,
            now_utc=now_utc,
        )
        if ok:
            sent_ids_list.append(art_id)
            sent_ids_set.add(art_id)
            recent_stories.append(
                {
                    "id": art_id,
                    "title": title_text[:120],
                    "tokens": sorted(_story_tokens(title_text)),
                    "date": today_key,
                    "ts_utc": now_utc.isoformat(),
                }
            )
            state["last_breaking_id"] = art_id
            state["sent_breaking_ids"] = sent_ids_list[-60:]
            state["sent_breaking_stories"] = recent_stories[-40:]
            sent_count += 1
            breaking_sent_this_run += 1

    # 5) Opsiyonel yüksek güvenli Anomali Radar push (borsa_anomaly)
    #    - Hafta sonu ve tatilde çalışmaz
    #    - Sadece BIST seans saatlerinde (09:30–18:15 TR) gönderilir (akşam gürültüsü yok)
    #    - Günlük toplam en fazla 2 bildirim + sembol bazlı 24 saat bekleme
    #    - score >= 75 VE (rvol >= 1.5 VEYA is_unexplained == True)
    try:
        anomaly_path = OUT_DIR / "anomaly_feed.json"
        in_anomaly_window = (9, 30) <= (ist_now.hour, ist_now.minute) <= (18, 15)
        daily_anomaly_date = str(state.get("anomaly_daily_date") or "")
        daily_anomaly_count = (
            int(state.get("anomaly_daily_count") or 0)
            if daily_anomaly_date == today_key
            else 0
        )
        if anomaly_path.exists() and (in_anomaly_window or force_test) and daily_anomaly_count < 2:
            anomaly = json.loads(anomaly_path.read_text(encoding="utf-8"))
            market_status = str(anomaly.get("market_status") or "").strip().lower()
            if isinstance(anomaly, dict) and market_status not in ("weekend", "holiday"):
                raw_alerts = state.get("sent_anomaly_alerts")
                if not isinstance(raw_alerts, dict):
                    raw_alerts = {}

                cutoff_48h = now_utc - timedelta(hours=48)
                cutoff_24h = now_utc - timedelta(hours=24)
                pruned_alerts: dict[str, str] = {}
                for sym_key, ts_val in raw_alerts.items():
                    sym_norm = str(sym_key).strip().upper()
                    if not sym_norm:
                        continue
                    try:
                        ts_dt = datetime.fromisoformat(str(ts_val).replace("Z", "+00:00"))
                        if ts_dt.tzinfo is None:
                            ts_dt = ts_dt.replace(tzinfo=timezone.utc)
                        if ts_dt >= cutoff_48h:
                            pruned_alerts[sym_norm] = ts_dt.isoformat()
                        else:
                            state_dirty = True
                    except Exception:
                        state_dirty = True

                candidates: list[tuple[int, float, dict[str, Any]]] = []
                for item in anomaly.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    sym = str(item.get("symbol") or "").strip().upper()
                    if not sym:
                        continue
                    raw_score = item.get("score")
                    if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                        continue
                    score = int(round(raw_score))
                    if score < 75:
                        continue

                    raw_rvol = item.get("rvol")
                    rvol_val = (
                        float(raw_rvol)
                        if not isinstance(raw_rvol, bool) and isinstance(raw_rvol, (int, float))
                        else None
                    )
                    is_unexplained = item.get("is_unexplained") is True
                    if not ((rvol_val is not None and rvol_val >= 1.5) or is_unexplained):
                        continue

                    prev_ts_raw = pruned_alerts.get(sym)
                    if prev_ts_raw:
                        try:
                            prev_dt = datetime.fromisoformat(prev_ts_raw.replace("Z", "+00:00"))
                            if prev_dt >= cutoff_24h:
                                continue
                        except Exception:
                            pass

                    candidates.append((score, rvol_val or 0.0, item))

                if candidates:
                    candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)
                    best_score, _, best_item = candidates[0]
                    best_sym = str(best_item.get("symbol") or "").strip().upper()
                    evidences = [
                        str(ev).strip()
                        for ev in (best_item.get("evidences") or [])
                        if str(ev).strip()
                    ]
                    body_text = evidences[0] if evidences else "Güçlü teknik anomali sinyali tespit edildi."
                    ok = send_topic_push(
                        project_id=project_id,
                        access_token=access_token,
                        topic="borsa_anomaly",
                        title=f"⚡ Anomali Radar • {best_sym} • Skor {best_score}",
                        body=body_text,
                        channel_id="piyasa_sade_economy",
                        tab="radar",
                        news_id=f"anomaly_{best_sym}",
                        now_utc=now_utc,
                    )
                    if ok:
                        pruned_alerts[best_sym] = now_utc.isoformat()
                        state["sent_anomaly_alerts"] = pruned_alerts
                        state["anomaly_daily_date"] = today_key
                        state["anomaly_daily_count"] = daily_anomaly_count + 1
                        sent_count += 1
                        state_dirty = True
                elif raw_alerts and len(pruned_alerts) != len(raw_alerts):
                    state["sent_anomaly_alerts"] = pruned_alerts
    except Exception as exc:
        print(f"[FCM] Anomaly dispatch skipped: {exc}")

    if sent_count > 0 or state_dirty:
        _save_state(state)
    print(f"[FCM] Dispatch complete: sent={sent_count}")
    return sent_count


if __name__ == "__main__":
    run_fcm_dispatch()
