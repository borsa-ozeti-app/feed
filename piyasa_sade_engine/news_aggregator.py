"""
Piyasa Sade — Saf Ekonomi & Gündem Haber Toplayıcı + AI Sentez Motoru
- Sadece ekonomi, borsa, KAP, TCMB, altın/döviz ve X/Twitter ekonomi gündemini tarar.
- Futbol, magazin, dizi, burç ve alakasız gürültüyü sert filtreyle eler.
- Telif koruması: Hiçbir haberin gövde metnini kopyalamaz; yalnızca başlık,
  kaynak adı, orijinal link ve Gemini API ile üretilmiş özgün 2-3 maddelik
  SPK uyumlu özet sunar.
"""
from __future__ import annotations

import email.utils
import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

import requests

try:
    from piyasa_sade_engine.feed_validator import atomic_write_validated_json, validate_economy_feed
    from piyasa_sade_engine.spk_guardrail import find_spk_violations, is_section_spk_compliant, is_spk_compliant
except ImportError:
    from feed_validator import atomic_write_validated_json, validate_economy_feed
    from spk_guardrail import find_spk_violations, is_section_spk_compliant, is_spk_compliant

USER_AGENT = "Mozilla/5.0 PiyasaSade/1.2"

# Futbol, magazin ve alakasız gürültü kelimeleri (tam kelime sınırı ile — "başkan"/"para transferi" etkilenmez!)
BLOCKED_KEYWORDS = {
    "futbol", "süper lig", "galatasaray", "fenerbahçe", "beşiktaş", "trabzonspor",
    "şampiyonlar ligi", "transfer dönemi", "transfer bombası", "maç sonucu",
    "teknik direktör", "hakem", "magazin", "survivor", "dizi", "fragman",
    "oyuncu", "şarkıcı", "ünlü isim", "boşandı", "evlendi", "aşk", "burç",
    "astroloji", "tarot", "reyting", "masterchef", "müge anlı", "esra erol",
    "cinayet", "trafik kazası",
}

_NOISE_REGEX = re.compile(
    r"(?<![a-zçğıöşü0-9])("
    + "|".join(re.escape(w) for w in sorted(BLOCKED_KEYWORDS, key=len, reverse=True))
    + r")(?![a-zçğıöşü0-9])",
    re.IGNORECASE,
)

BLOCKED_SEO_SOURCES = {
    "manşet izmir", "canlı gaste", "canligaste", "son dakika izmir",
    "haberler.com", "ege haber", "bursa hakimiyet", "antalya körfez",
    "nirvana haber", "tr724", "bölgenin sesi", "howl.link", "howl",
}

TIER1_ECONOMY_SOURCES = (
    "bloomberg", "ekonomim", "ekotürk", "ekoturk", "dünya", "foreks",
    "anadolu ajansı", "aa", "reuters", "kap", "investing", "habertürk",
    "ntv", "cnbc-e", "cnbc", "bigpara", "finans gündem", "borsa gündem",
    "borsa gundem", "borsagündem", "midas", "paratic", "finans hattı",
    "rota borsa", "ekonomi", "matriks", "gedik", "iş yatırım",
    "borsa istanbul", "tcmb", "spk", "a para", "cnn türk", "trt haber",
)

HIGH_IMPACT_REGEX = re.compile(
    r"(?<![a-zçğıöşü0-9])("
    r"tcmb|merkez bankası|faiz kararı|politika faizi|ppk|"
    r"fed|fomc|ecb|avrupa merkez bankası|"
    r"enflasyon|tüfe|üfe|tüik|"
    r"spk|kap|devre kesici|yakın izleme|işlem yasağı|tedbir kararı|"
    r"bedelsiz|temettü|bilanço|halka arz|rekor kırdı"
    r")(?![a-zçğıöşü0-9])",
    re.IGNORECASE,
)

MEDIUM_IMPACT_REGEX = re.compile(
    r"(?<![a-zçğıöşü0-9])("
    r"bist\s*100|borsa istanbul|dolar/tl|gram altın|ons altın|nasdaq|s&p\s*500|brent"
    r")(?![a-zçğıöşü0-9])",
    re.IGNORECASE,
)

_AMBIGUOUS_TICKER_WORDS = {
    "ALTIN", "ARTI", "AYEN", "BAGFS", "BIST", "BORSA", "CEMA", "DOLAR", "ECB",
    "EURO", "FED", "GUNDEM", "HEPS", "ISFIN", "KAP", "KASA", "LIDER", "NET",
    "OTTO", "OZAT", "PARA", "SEKTOR", "SMART", "SON", "SPK", "TCMB", "TUKAS",
    "UFUK", "USD", "EUR", "TRY", "YIL", "ABD", "ETF", "TL", "GSRAY", "FENER",
    "BJKAS", "TSPOR", "BIR", "IKI", "GUN", "KUR", "KAR", "SAT", "TUT", "UFE",
    "DIS", "ICI", "CAN", "VAN", "YON", "YAP",
}

_BRAND_TICKER_ALIASES = {
    "türk hava yolları": "THYAO",
    "thy": "THYAO",
    "aselsan": "ASELS",
    "tüpraş": "TUPRS",
    "garanti": "GARAN",
    "akbank": "AKBNK",
    "iş bankası": "ISCTR",
    "yapı kredi": "YKBNK",
    "koç holding": "KCHOL",
    "sabancı holding": "SAHOL",
    "bim": "BIMAS",
    "ford otosan": "FROTO",
    "şişecam": "SISE",
    "ereğli": "EREGL",
    "pegasus": "PGSUS",
    "astor": "ASTOR",
    "halk bankası": "HALKB",
    "vakıfbank": "VAKBN",
    "nvidia": "NVDA",
    "apple": "AAPL",
    "microsoft": "MSFT",
    "tesla": "TSLA",
    "amazon": "AMZN",
    "alphabet": "GOOGL",
    "palantir": "PLTR",
}

_GENERIC_COMPANY_WORDS: frozenset[str] = frozenset({
    # Genel sektörel, kurumsal ve coğrafi kelimeler
    "türk", "anadolu", "holding", "bankası", "yatırım", "enerji", "inşaat",
    "sanayi", "sanayii", "ticaret", "gıda", "teknoloji", "teknolojileri",
    "sigorta", "gayrimenkul", "finans", "fınans", "finansal", "hizmet",
    "hizmetleri", "turizm", "tekstil", "otomotiv", "elektrik", "maden",
    "madencilik", "petrol", "demir", "çelik", "çimento", "plastik", "kimya",
    "ilaç", "sağlık", "eğitim", "medya", "bilişim", "lojistik", "ulaşım",
    "havacılık", "haberleşme", "perakende", "pazarlama", "üretim", "grup",
    "grubu", "girişim", "sermaye", "varlık", "yönetim", "menkul", "değerler",
    "değer", "ortaklık", "ortaklığı", "anonim", "şirketi", "türkiye",
    "istanbul", "ıstanbul", "ankara", "izmir", "bursa", "antalya", "afyon",
    "kayseri", "trabzon", "marmara", "marmaris", "boğaziçi", "iskenderun",
    "etiler", "galata", "gediz", "menderes", "ulusal", "avrupa", "küresel",
    "birleşik", "doğu", "batı", "kuzey", "güney", "yeni", "genel", "özel",
    "milli", "devlet", "kamu", "halk", "ekonomi", "piyasa", "borsa", "hisse",
    # Yaygın Türkçe / finansal / medya / spor kelimeleri (sıfır yanlış eşleşme için)
    "altın", "gümüş", "dolar", "euro", "büyük", "bizim", "beyaz", "birlik",
    "doğru", "hayat", "huzur", "indeks", "lider", "makina", "makine", "marka",
    "misyon", "gübre", "gözde", "kervan", "körfez", "saray", "servet",
    "smart", "trend", "yaprak", "bayrak", "formül", "başkent", "bereket",
    "birikim", "darphane", "dinamik", "federal", "gelecek", "goldman",
    "hareket", "hürriyet", "idealist", "kalkınma", "kapital", "katılım",
    "koleksiyon", "kristal", "matriks", "platform", "politeknik", "rainbow",
    "rönesans", "yükselen", "ışıklar", "akademi", "anatolia", "atlantis",
    "naturel", "tacirler", "midas", "gedik", "arena", "atlas", "atılım",
    "arzum", "golden", "quick", "quıck", "elite", "seker", "şeker", "doğan",
    "güler", "selçuk", "timur", "yiğit", "fikret", "lokman", "koray",
    "mercan", "vişne", "horoz", "kafein", "volkswagen", "beşiktaş",
    "fenerbahçe", "galatasaray", "trabzonspor", "ınvest", "djıst", "goldıst",
    "banka", "bank", "taahhüt", "mühendislik", "elektronik", "dağıtım",
    "doğal", "doğalgaz", "tarım", "orman", "kağıt", "ambalaj", "mobilya",
    "savunma", "yazılım", "telekom", "iletişim", "liman", "deniz",
    "denizcilik", "hava", "yolları", "otel", "hastane", "endüstri",
    "faktoring", "kiralama", "portföy", "işletmeleri", "sistemleri",
    "ürünleri", "yapı", "proje", "global", "capital", "group", "energy",
    "power", "solar", "credit", "finansman", "emeklilik", "mağazalar",
    "fabrikaları", "rafinerileri", "taşımacılığı", "ticari", "sınai",
})

_NON_ALIAS_PREFIX_WORDS: frozenset[str] = frozenset({
    "türkiye", "türk", "anadolu", "avrupa", "ulusal", "küresel", "birleşik",
    "doğu", "batı", "kuzey", "güney", "yeni", "genel", "özel", "milli",
    "devlet", "kamu", "istanbul", "ıstanbul", "ankara", "izmir", "bursa",
    "antalya", "ekonomi", "piyasa", "borsa", "hisse",
})

_LEGAL_SHORT_TOKENS: frozenset[str] = frozenset({
    "a", "s", "ş", "t", "o", "ve", "ile", "as", "aş", "ao", "tas", "taş", "ltd", "inc",
})

_KNOWN_TICKERS_CACHE: Optional[set[str]] = None
_COMPANY_ALIAS_INDEX_CACHE: Optional[tuple[Dict[str, str], Optional[re.Pattern[str]]]] = None


def _tr_lower(text: str) -> str:
    return (text or "").replace("İ", "i").replace("I", "ı").lower()


def _load_known_tickers() -> set[str]:
    global _KNOWN_TICKERS_CACHE
    if _KNOWN_TICKERS_CACHE is not None:
        return _KNOWN_TICKERS_CACHE
    tickers = {
        "NVDA", "AAPL", "MSFT", "TSLA", "GOOGL", "AMZN", "META", "AMD",
        "AVGO", "ARM", "PLTR", "INTC", "NFLX", "UBER", "COIN", "SPCX",
        "QQQ", "SPY", "VOO",
    }
    catalog_file = Path(__file__).resolve().parent / "data" / "bist_companies_v1.json"
    if catalog_file.exists():
        try:
            data = json.loads(catalog_file.read_text(encoding="utf-8"))
            for c in data.get("companies", []):
                sym = str(c.get("symbol", "")).strip().upper()
                if 3 <= len(sym) <= 6 and sym not in _AMBIGUOUS_TICKER_WORDS:
                    tickers.add(sym)
        except Exception:
            pass
    _KNOWN_TICKERS_CACHE = tickers
    return tickers


def _load_company_alias_index() -> tuple[Dict[str, str], Optional[re.Pattern[str]]]:
    global _COMPANY_ALIAS_INDEX_CACHE
    if _COMPANY_ALIAS_INDEX_CACHE is not None:
        return _COMPANY_ALIAS_INDEX_CACHE

    alias_map: Dict[str, str] = {
        _tr_lower(k).strip(): v
        for k, v in _BRAND_TICKER_ALIASES.items()
        if k.strip()
    }

    catalog_file = Path(__file__).resolve().parent / "data" / "bist_companies_v1.json"
    if catalog_file.exists():
        try:
            data = json.loads(catalog_file.read_text(encoding="utf-8"))
            single_candidates: Dict[str, set[str]] = {}
            bigram_candidates: Dict[str, set[str]] = {}

            for c in data.get("companies", []):
                sym = str(c.get("symbol", "")).strip().upper()
                if not (3 <= len(sym) <= 6) or sym in _AMBIGUOUS_TICKER_WORDS:
                    continue
                raw_name = str(c.get("companyName", "")).strip()
                if not raw_name:
                    continue
                tokens = re.findall(r"[a-zçğıöşü0-9]+", _tr_lower(raw_name))
                if not tokens:
                    continue

                w0 = tokens[0]
                if (
                    len(w0) >= 5
                    and any(ch.isalpha() for ch in w0)
                    and w0 not in _GENERIC_COMPANY_WORDS
                    and w0 not in _LEGAL_SHORT_TOKENS
                ):
                    single_candidates.setdefault(w0, set()).add(sym)

                if len(tokens) >= 2:
                    w1 = tokens[1]
                    if (
                        len(w0) >= 2
                        and len(w1) >= 4
                        and any(ch.isalpha() for ch in w0)
                        and any(ch.isalpha() for ch in w1)
                        and w0 not in _LEGAL_SHORT_TOKENS
                        and w1 not in _LEGAL_SHORT_TOKENS
                    ):
                        distinctive_pair = (
                            (w0 not in _GENERIC_COMPANY_WORDS)
                            or (w0 not in _NON_ALIAS_PREFIX_WORDS and w1 not in _GENERIC_COMPANY_WORDS)
                            or (w0 in _NON_ALIAS_PREFIX_WORDS and w1 not in _GENERIC_COMPANY_WORDS and len(w1) >= 4)
                        )
                        if distinctive_pair:
                            bigram = f"{w0} {w1}"
                            if len(bigram) >= 8:
                                bigram_candidates.setdefault(bigram, set()).add(sym)

            for root, syms in single_candidates.items():
                if len(syms) == 1 and root not in alias_map:
                    alias_map[root] = next(iter(syms))

            for bigram, syms in bigram_candidates.items():
                if len(syms) == 1 and bigram not in alias_map:
                    alias_map[bigram] = next(iter(syms))
        except Exception:
            pass

    if alias_map:
        pattern = re.compile(
            r"(?<![a-zçğıöşü0-9])("
            + "|".join(re.escape(k) for k in sorted(alias_map, key=len, reverse=True))
            + r")(?![a-zçğıöşü0-9])"
        )
    else:
        pattern = None

    _COMPANY_ALIAS_INDEX_CACHE = (alias_map, pattern)
    return _COMPANY_ALIAS_INDEX_CACHE


def get_source_tier(source: str) -> int:
    low = _tr_lower(source).strip()
    if any(b in low for b in BLOCKED_SEO_SOURCES):
        return 0
    if any(t in low for t in TIER1_ECONOMY_SOURCES):
        return 2
    return 1


def classify_impact_level(title: str) -> str:
    if HIGH_IMPACT_REGEX.search(title):
        return "high"
    if MEDIUM_IMPACT_REGEX.search(title):
        return "medium"
    return "normal"


def extract_related_tickers(title: str, summary: str = "") -> List[str]:
    known = _load_known_tickers()
    found: List[str] = []
    combined_raw = f"{title} {summary}"
    for tok in re.findall(r"\b[A-Z]{3,6}\b", combined_raw):
        if tok in known and tok not in _AMBIGUOUS_TICKER_WORDS and tok not in found:
            found.append(tok)
    alias_map, alias_re = _load_company_alias_index()
    if alias_re is not None:
        low = _tr_lower(combined_raw)
        for m in alias_re.finditer(low):
            sym = alias_map.get(m.group(1))
            if sym and sym not in found:
                found.append(sym)
                if len(found) >= 4:
                    break
    return found[:4]

# Saf ekonomi & gündem RSS sorguları
ECONOMY_FEEDS = [
    ("Borsa & KAP", "Borsa İstanbul OR BIST 100 OR KAP bildirimi when:2d"),
    ("Makro & TCMB", "TCMB OR faiz kararı OR enflasyon OR ekonomi haberleri when:2d"),
    ("Altın & Döviz", "gram altın OR ons altın OR dolar TL OR euro TL when:2d"),
    ("Gündem & X", "fon mağdurları OR SPK OR COP31 ekonomi OR enerji piyasası OR kripto düzenleme when:3d"),
    ("Küresel", "Fed faiz OR Nasdaq OR S&P 500 OR küresel piyasalar when:2d"),
]

# Tam kelime sınırı ile gerçek son dakika filtrelemesi ("kapasite", "kapsam", "telefon" ve SEO soru başlıklarını eler)
BREAKING_REGEX = re.compile(
    r"(?<![a-zçğıöşü0-9])("
    r"son dakika|devre kesici|işlem yasağı|kap|"
    r"faiz kararı açıklandı|merkez bankası kararı|zorunlu karşılık|"
    r"spk bülteni|spk bülteninde|spk['’]dan (?:yeni|kritik)|"
    r"tcmb['’]den (?:yeni|tl|türk lirası|zorunlu)|"
    r"sert düşüş|sert yükseliş|rekor kırdı|"
    r"enflasyon verisi|enflasyon açıklandı"
    r")(?![a-zçğıöşü0-9])",
    re.IGNORECASE,
)

SEO_CLICKBAIT_REGEX = re.compile(
    r"(ne zaman|saat kaçta|beklentisi|planı değişebilir|"
    r"canlı altın fiyatları|altın fiyatları canlı|güncel altın fiyatları|güncel tablo|anlık takip|"
    r"işte çeyrek|işte güncel|çeyrek,\s*yarım|çeyrek ve yarım|yarım,\s*tam|tam,\s*çeyrek|"
    r"kaç tl oldu|kaç tl\?|ne kadar,|ne kadar oldu|ne kadar\?|"
    r"en çok kaybettiren hisseler|en çok kazandıran hisseler|"
    r"bugün altın fiyatları|yükseliş sürecek mi|yükselecek mi\?|"
    r"neden düşüyor\?|neden yükseliyor\?|tarih verildi|"
    r"günlük\s*%\d+[.,]\d+\s*(?:artışla|yükselişle|düşüşle|gerilemeyle))",
    re.IGNORECASE,
)

_KAP_CIRCUIT_RE = re.compile(
    r"BISTECH\s+DEVRE\s+KESİCİ\s+UYGULAMASI\s*[—\-]+\s*([A-Z0-9]{3,6})",
    re.IGNORECASE,
)


def sanitize_headline(title: str) -> str:
    """Ham KAP *** yıldızlarını, ALL-CAPS devre kesicileri ve fazla boşlukları okunaklı hale getirir."""
    cleaned = re.sub(r"\s*\*{2,}\s*", " — ", title).strip(" —-")
    cleaned = " ".join(cleaned.split())
    m = _KAP_CIRCUIT_RE.search(cleaned)
    if m:
        sym = m.group(1).upper()
        return f"Borsa İstanbul: {sym} hissesinde devre kesici uygulandı"
    return cleaned


def is_seo_clickbait_article(title: str) -> bool:
    """Saf SEO / tık tuzağı tablo başlıklarını tamamen eler."""
    if len(title) > 135 or title.count("?") >= 2:
        return True
    return bool(SEO_CLICKBAIT_REGEX.search(title))


_ROUTINE_GOLD_FX_RE = re.compile(
    r"(gram altın|çeyrek altın|ons altın|dolar/tl|euro/tl)",
    re.IGNORECASE,
)

_ROUTINE_INDEX_OPEN_CLOSE_RE = re.compile(
    r"(?:güne\s+(?:yükselişle|düşüşle|yatay|artışla|kayıpla|pozitif|negatif)\s+başladı|"
    r"(?:günü|gününü|haftayı)\s+(?:yükselişle|düşüşle|yatay|artışla|kayıpla|ekside|artıda)\s+(?:tamamladı|kapattı))",
    re.IGNORECASE,
)

_HIGH_AUTHORITY_EVENT_RE = re.compile(
    r"(rekor kırdı|tcmb|merkez bankası|faiz kararı|fed|enflasyon|spk|kap|devre kesici)",
    re.IGNORECASE,
)


def is_breaking_headline(title: str, source_tier: int = 2) -> bool:
    if source_tier < 2 or is_seo_clickbait_article(title):
        return False
    if not BREAKING_REGEX.search(title):
        return False
    # Rutin günlük altın/döviz veya rutin borsa açılış/kapanış başlıkları son dakika sayılmaz
    if _ROUTINE_INDEX_OPEN_CLOSE_RE.search(title) and not _HIGH_AUTHORITY_EVENT_RE.search(title):
        return False
    if _ROUTINE_GOLD_FX_RE.search(title) and not _HIGH_AUTHORITY_EVENT_RE.search(title):
        return False
    return True


def _truncate_clean(text: str, limit: int = 95) -> str:
    clean = " ".join(text.split()).strip()
    if len(clean) <= limit:
        return clean
    cut = clean[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut}…"


def _dedupe_stories(
    articles: List[Dict[str, Any]],
    min_shared: int = 3,
) -> List[Dict[str, Any]]:
    """Olay bazlı tekilleştirme: aynı olayın 2-3 farklı kaynaktan tekrara düşmesini engeller."""
    kept: List[Dict[str, Any]] = []
    kept_tokens: List[set[str]] = []
    for art in articles:
        toks = _title_tokens(art.get("title", ""))
        duplicate = False
        for prev_toks in kept_tokens:
            if not toks or not prev_toks:
                continue
            shared = len(toks & prev_toks)
            min_len = min(len(toks), len(prev_toks))
            if shared >= min_shared or (min_len >= 2 and (shared / min_len) >= 0.6):
                duplicate = True
                break
        if not duplicate:
            kept.append(art)
            kept_tokens.append(toks)
    return kept


STOPWORDS = {
    "ve", "veya", "ile", "için", "son", "dakika", "göre", "bir", "bu", "da", "de",
    "ne", "nasıl", "neden", "kadar", "oldu", "olacak", "yeni", "açıklaması",
    "haberleri", "gündem", "türkiye", "ekonomi", "piyasa", "piyasalar",
    "borsa", "istanbul",
}


def is_noise(title: str, source: str) -> bool:
    haystack = f"{title} {source}".replace("İ", "i").replace("I", "ı").lower()
    return bool(_NOISE_REGEX.search(haystack))


def clean_title_and_source(raw_title: str, explicit_source: str) -> tuple[str, str]:
    source = explicit_source.strip()
    title = raw_title.strip()
    if not source and " - " in title:
        parts = title.rsplit(" - ", 1)
        title, source = parts[0].strip(), parts[1].strip()
    elif source and title.endswith(f" - {source}"):
        title = title[: -(len(source) + 3)].strip()
    return title, source or "Ekonomi Kaynağı"


def parse_pub_date(raw: str) -> str:
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        # Tarihsiz veya bozuk tarihli eski haberin "şimdi" gibi taze push sayılmasını engelle
        from datetime import timedelta
        return (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()


def fetch_google_news_rss(category: str, query: str, timeout: int = 12) -> List[Dict[str, Any]]:
    url = (
        f"https://news.google.com/rss/search?q={quote_plus(query)}"
        "&hl=tr&gl=TR&ceid=TR:tr"
    )
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    items: List[Dict[str, Any]] = []
    for item in root.findall(".//item")[:15]:
        raw_title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        source_el = item.find("source")
        explicit_source = (source_el.text or "").strip() if source_el is not None else ""
        title, source = clean_title_and_source(raw_title, explicit_source)
        title = sanitize_headline(title)
        source_tier = get_source_tier(source)
        if (
            not title
            or not link.startswith("http")
            or is_noise(title, source)
            or is_seo_clickbait_article(title)
            or source_tier == 0
        ):
            continue
        item_id = hashlib.sha1(link.encode("utf-8")).hexdigest()[:12]
        items.append({
            "id": item_id,
            "title": title,
            "source": source,
            "source_tier": source_tier,
            "url": link,
            "category": category,
            "published_at": parse_pub_date(pub_date),
            "is_breaking": is_breaking_headline(title, source_tier=source_tier),
            "impact_level": classify_impact_level(title),
            "related_tickers": extract_related_tickers(title),
        })
    return items


def _title_tokens(title: str) -> set[str]:
    words = re.findall(r"[a-zçğıöşü0-9]{4,}", title.lower())
    return {w for w in words if w not in STOPWORDS}


def cluster_trending_topics(articles: List[Dict[str, Any]], max_clusters: int = 5) -> List[Dict[str, Any]]:
    clusters: List[Dict[str, Any]] = []
    used: set[str] = set()

    for article in articles:
        if article["id"] in used:
            continue
        tokens = _title_tokens(article["title"])
        if not tokens:
            continue
        group = [article]
        used.add(article["id"])
        for other in articles:
            if other["id"] in used:
                continue
            other_tokens = _title_tokens(other["title"])
            overlap = tokens & other_tokens
            if len(overlap) >= 2:
                group.append(other)
                used.add(other["id"])
        sources = []
        seen_src = set()
        for g in group:
            if g["source"] not in seen_src:
                seen_src.add(g["source"])
                sources.append({"name": g["source"], "url": g["url"]})
        max_tier = max(int(g.get("source_tier", 1)) for g in group)
        has_verified_breaking = any(
            g.get("is_breaking") and int(g.get("source_tier", 1)) >= 2
            for g in group
        )
        if len(sources) >= 2 or has_verified_breaking:
            clusters.append({
                "id": f"cluster-{article['id']}",
                "headline": article["title"],
                "category": article["category"],
                "is_breaking": has_verified_breaking,
                "source_count": len(sources),
                "sources": sources[:4],
                "published_at": group[0]["published_at"],
                "raw_headlines": [g["title"] for g in group[:5]],
                "bullets": [
                    f"{len(sources)} farklı ekonomi kaynağında öne çıkan başlık.",
                    "Detaylar için aşağıdaki orijinal kaynak bağlantılarına gidebilirsiniz.",
                ],
                "ai_synthesized": False,
                "_sort_tier": max_tier,
            })
    clusters.sort(
        key=lambda c: (
            1 if c["source_count"] >= 2 else 0,
            1 if c["is_breaking"] else 0,
            c.get("_sort_tier", 1),
            c.get("published_at", ""),
        ),
        reverse=True,
    )
    trimmed = clusters[:max_clusters]
    for c in trimmed:
        c.pop("_sort_tier", None)
    return trimmed


GEMINI_MODELS = (
    "gemini-3.1-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-2.5-flash",
)


def synthesize_clusters_with_gemini(
    clusters: List[Dict[str, Any]],
    api_key: Optional[str] = None,
) -> List[Dict[str, Any]]:
    key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
    if not key or not clusters:
        return clusters

    for cluster in clusters:
        headlines_text = "\n".join(f"- {h}" for h in cluster["raw_headlines"])
        prompt = (
            "Aşağıdaki ekonomi haber başlıklarını okuyarak telif hakkına saygılı, "
            "tamamen özgün, tarafsız ve SPK mevzuatına uygun (kesinlikle al/sat tavsiyesi "
            "vermeden) kısa bir Türkçe özet üret.\n"
            "Sadece geçerli JSON döndür: {\"headline\": \"kısa net başlık\", "
            "\"bullets\": [\"Ne oldu (1 cümle)\", \"Piyasaya olası etkisi (1 cümle)\"]}\n\n"
            f"Başlıklar:\n{headlines_text}"
        )
        for model in GEMINI_MODELS:
            endpoint = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent"
            )
            try:
                resp = requests.post(
                    endpoint,
                    headers={
                        "Content-Type": "application/json",
                        "x-goog-api-key": key,
                    },
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {
                            "temperature": 0.2,
                            "responseMimeType": "application/json",
                        },
                    },
                    timeout=18,
                )
                if resp.status_code != 200:
                    print(f"[WARN] Cluster Gemini ({model}) HTTP {resp.status_code}")
                    continue
                data = resp.json()
                text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
                parsed = json.loads(text)
                if isinstance(parsed.get("headline"), str) and isinstance(parsed.get("bullets"), list):
                    cand_headline = parsed["headline"].strip()
                    cand_bullets = [str(b).strip() for b in parsed["bullets"][:3] if str(b).strip()]
                    if cand_headline and cand_bullets and is_section_spk_compliant([cand_headline, *cand_bullets]):
                        cluster["headline"] = cand_headline
                        cluster["bullets"] = cand_bullets
                        cluster["ai_synthesized"] = True
                    else:
                        violations = find_spk_violations(" ".join([cand_headline, *cand_bullets]))
                        print(f"[WARN][SPK] Küme AI sentezi reddedildi ({cluster['id']}): {violations}")
                    break
            except Exception as exc:
                print(f"[WARN] Cluster Gemini ({model}) error: {exc}")
                continue
    return clusters


def batch_summarize_articles_with_gemini(
    articles: List[Dict[str, Any]],
    cached_summaries: Dict[str, str],
    api_key: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    10.000 kullanici icin 10.000 ayri cagri yerine:
    - Daha once ozetlenmis haberleri cache'ten alir (0 API cagrisi).
    - Yalnizca yeni haberleri TEK bir toplu Gemini istegiyle ozetler.
    """
    key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
    to_summarize: List[Dict[str, Any]] = []
    for article in articles:
        existing = cached_summaries.get(article["id"])
        if existing and is_spk_compliant(existing):
            article["ai_summary"] = existing
        else:
            to_summarize.append(article)

    if not key or not to_summarize:
        return articles

    # 40 haberin tamamını özetle (2x20 batch), kalıp cümleleri yasakla
    for offset in range(0, min(len(to_summarize), 40), 20):
        batch = to_summarize[offset : offset + 20]
        lines = "\n".join(
            f"{idx}. [{a['id']}] ({a['source']}) {a['title']}"
            for idx, a in enumerate(batch, start=1)
        )
        prompt = (
            "Aşağıdaki ekonomi haber başlıklarının her biri için telif hakkına saygılı, "
            "somut, tarafsız ve SPK mevzuatına tam uyumlu (kesinlikle al/sat/tut, ucuz/pahalı, "
            "hedef fiyat veya yönlendirme içermeyen) 2 kısa cümlelik Türkçe özet yaz.\n"
            "KURALLAR: Başlıkta olmayan hiçbir sayı/oran uydurma. 'Bu durum', 'göstermektedir', "
            "'yansıtabilir', 'izlemesinin önemi' gibi boş kalıp cümleler KULLANMA; doğrudan "
            "başlıktaki somut gelişmeyi ve hangi sektör/varlıkla ilişkili olduğunu yaz.\n"
            "Sadece geçerli JSON nesnesi döndür: {\"<id>\": \"2 cümlelik somut özet\"}\n\n"
            f"Haberler:\n{lines}"
        )
        for model in GEMINI_MODELS:
            endpoint = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent"
            )
            try:
                resp = requests.post(
                    endpoint,
                    headers={
                        "Content-Type": "application/json",
                        "x-goog-api-key": key,
                    },
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {
                            "temperature": 0.2,
                            "responseMimeType": "application/json",
                        },
                    },
                    timeout=35,
                )
                if resp.status_code != 200:
                    continue
                data = resp.json()
                text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    for a in batch:
                        summary = parsed.get(a["id"])
                        if isinstance(summary, str) and summary.strip():
                            clean_summary = summary.strip()
                            if is_spk_compliant(clean_summary):
                                a["ai_summary"] = clean_summary
                            else:
                                violations = find_spk_violations(clean_summary)
                                print(f"[WARN][SPK] Haber AI ozeti reddedildi ({a['id']}): {violations}")
                    break
            except Exception:
                continue
    summarized_new = sum(1 for a in to_summarize if a.get("ai_summary"))
    if to_summarize and summarized_new == 0:
        print("::warning::Gemini haber ozeti uretilemedi (fallback modu — API anahtari/kota kontrol edin).")
    return articles


def generate_economy_feed(output_dir: Optional[Path] = None) -> Dict[str, Any]:
    cached_summaries: Dict[str, str] = {}
    if output_dir is not None:
        existing_file = output_dir / "economy_feed.json"
        if existing_file.exists():
            try:
                old_data = json.loads(existing_file.read_text(encoding="utf-8"))
                for old_a in old_data.get("articles", []):
                    if old_a.get("id") and old_a.get("ai_summary"):
                        cached_summaries[old_a["id"]] = old_a["ai_summary"]
            except Exception:
                pass

    all_articles: List[Dict[str, Any]] = []
    seen_urls: set[str] = set()

    for category, query in ECONOMY_FEEDS:
        try:
            items = fetch_google_news_rss(category, query)
            for item in items:
                if item["url"] not in seen_urls:
                    seen_urls.add(item["url"])
                    all_articles.append(item)
        except Exception:
            continue

    all_articles.sort(
        key=lambda x: (x.get("published_at", ""), x.get("source_tier", 1)),
        reverse=True,
    )
    all_articles = _dedupe_stories(all_articles, min_shared=3)[:40]
    all_articles = batch_summarize_articles_with_gemini(all_articles, cached_summaries)
    for a in all_articles:
        a["related_tickers"] = extract_related_tickers(
            a.get("title", ""), a.get("ai_summary", "")
        )
        a.setdefault("impact_level", classify_impact_level(a.get("title", "")))
        a.setdefault("source_tier", get_source_tier(a.get("source", "")))
    trending = cluster_trending_topics(all_articles)
    trending = synthesize_clusters_with_gemini(trending)
    for c in trending:
        c.pop("raw_headlines", None)

    breaking_unique = _dedupe_stories(
        [
            a
            for a in all_articles
            if a["is_breaking"] and int(a.get("source_tier", 1)) >= 2
        ],
        min_shared=2,
    )[:5]
    notification_candidates = []
    for a in breaking_unique:
        short_head = _truncate_clean(a["title"], 95)
        sig_tokens = sorted(_title_tokens(a["title"]))[:8]
        notif_key = hashlib.sha1(" ".join(sig_tokens).encode("utf-8")).hexdigest()[:12] if sig_tokens else a["id"]
        notification_candidates.append({
            "id": a["id"],
            "notification_key": notif_key,
            "title": f"{a['category']} • {a['source']}",
            "headline": short_head,
            "body": short_head,
            "source": a["source"],
            "category": a["category"],
            "ai_summary": a.get("ai_summary", ""),
            "impact_level": a.get("impact_level", "normal"),
            "related_tickers": a.get("related_tickers", []),
            "url": a["url"],
            "published_at": a["published_at"],
        })

    feed = {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "disclaimer": "Haber başlıkları orijinal kaynaklara aittir; yatırım tavsiyesi değildir (YTD).",
        "trending_clusters": trending,
        "articles": all_articles[:40],
        "notification_candidates": notification_candidates,
    }

    if output_dir is not None:
        atomic_write_validated_json(
            output_dir / "economy_feed.json",
            feed,
            validate_economy_feed,
        )
    return feed


if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "output"
    result = generate_economy_feed(out)
    print(
        f"Ekonomi akışı üretildi: {len(result['articles'])} haber, "
        f"{len(result['trending_clusters'])} gündem kartı, "
        f"{len(result['notification_candidates'])} bildirim adayı."
    )
