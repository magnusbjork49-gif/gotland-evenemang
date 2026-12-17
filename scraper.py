import os
import re
import json
import time
import hashlib
from urllib.parse import urljoin, urlparse
from difflib import SequenceMatcher
from datetime import datetime, timezone
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "")
client = genai.Client(api_key=GEMINI_API_KEY)


def should_run_today(frequency: str) -> bool:
    """Styr körfrekvens så Apifys gratiskvot räcker hela månaden."""
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True
    weekday = datetime.now(timezone.utc).weekday()  # 0=mån ... 6=sön
    if frequency == "daily":
        return True
    if frequency == "twice_weekly":
        return weekday in (2, 4)  # Onsdag & Fredag
    if frequency == "weekly":
        return weekday == 3  # Torsdag
    return True


def is_blocked_or_generic_url(url: str, base_source_url: str) -> bool:
    """Returnerar True om URL:en är en egen GitHub-länk, startsida eller allmän listningssida."""
    if not url:
        return True
    u_clean = url.strip().rstrip("/").lower()
    b_clean = (base_source_url or "").strip().rstrip("/").lower()

    # Blockera er egen app/GitHub
    if "github.io" in u_clean or "github.com" in u_clean:
        return True

    # Blockera exakt samma URL som källans huvudsida
    if b_clean and u_clean == b_clean:
        return True

    parsed = urlparse(u_clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return True

    path = parsed.path.rstrip("/")
    query = parsed.query.strip()

    # Rene startsidor utan sökväg eller ID-parametrar
    if not path and not query:
        return True

    # Allmänna listningssidor utan specifik undersida/query-param
    generic_suffixes = (
        "/alla-evenemang",
        "/evenemang",
        "/kalender",
        "/events",
        "/nyheter",
        "/uppleva",
        "/marknader",
    )
    if not query and any(path.endswith(s) for s in generic_suffixes):
        return True

    return False


def sanitize_event_url(candidate_url: str, source_url: str) -> str:
    """Godkänner bara riktiga externa djuplänkar till ett enskilt evenemang/inlägg."""
    if not candidate_url:
        return ""
    cand = candidate_url.strip()
    if cand.startswith(("#", "mailto:", "tel:", "javascript:")):
        return ""
    if not cand.startswith(("http://", "https://")):
        if not source_url:
            return ""
        cand = urljoin(source_url, cand)
    if is_blocked_or_generic_url(cand, source_url):
        return ""
    return cand


def fetch_webpage_content(url: str) -> str:
    """Hämtar sidtext med eventuella enskilda evenemangslänkar inbakade direkt på rätt rad."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"
    }
    try:
        resp = requests.get(url, headers=headers, timeout=25)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
            tag.decompose()

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue
            full_url = urljoin(url, href)
            if is_blocked_or_generic_url(full_url, url):
                continue
            label = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            if label:
                a.replace_with(f"{label} [Länk: {full_url}]")

        lines = [line.strip() for line in soup.get_text(separator="\n").splitlines() if line.strip()]
        return "\n".join(lines)[:20000]
    except Exception as e:
        print(f"Kunde inte läsa {url}: {e}")
        return ""


def fetch_apify_facebook(pages: list) -> list:
    if not APIFY_TOKEN or not pages:
        return []
    active_pages = [p for p in pages if should_run_today(p.get("frequency", "weekly"))]
    if not active_pages:
        print("Inga Facebook-sidor schemalagda idag.")
        return []

    print(f"Hämtar {len(active_pages)} Facebook-sidor via Apify...")
    endpoint = f"https://api.apify.com/v2/acts/apify~facebook-posts-scraper/run-sync-get-dataset-items?token={APIFY_TOKEN}"
    payload = {
        "startUrls": [{"url": p["url"]} for p in active_pages],
        "resultsLimit": 4
    }
    try:
        resp = requests.post(endpoint, json=payload, timeout=180)
        resp.raise_for_status()
        posts = resp.json()
        grouped = {}
        for post in posts:
            page_url = (post.get("facebookUrl") or post.get("pageUrl") or "").rstrip("/")
            text = post.get("text") or ""
            post_time = post.get("time") or ""
            post_link = post.get("url") or post.get("postUrl") or ""
            if text:
                entry = f"[Publicerat: {post_time}]"
                if post_link:
                    entry += f" [Inläggslänk: {post_link}]"
                entry += f"\n{text}"
                grouped.setdefault(page_url, []).append(entry)

        results = []
        for p in active_pages:
            clean_u = p["url"].rstrip("/")
            matched_texts = []
            for k, v in grouped.items():
                if clean_u.lower() in k.lower() or k.lower() in clean_u.lower():
                    matched_texts.extend(v)
            if matched_texts:
                results.append({**p, "raw_text": "\n---\n".join(matched_texts)[:16000]})
        return results
    except Exception as e:
        print(f"Apify Facebook-fel: {e}")
        return []


def fetch_apify_instagram(profiles: list) -> list:
    if not APIFY_TOKEN or not profiles:
        return []
    active = [p for p in profiles if should_run_today(p.get("frequency", "weekly"))]
    if not active:
        print("Inga Instagram-konton schemalagda idag.")
        return []

    print(f"Hämtar {len(active)} Instagram-konton via Apify...")
    endpoint = f"https://api.apify.com/v2/acts/apify~instagram-post-scraper/run-sync-get-dataset-items?token={APIFY_TOKEN}"
    payload = {
        "username": [p["username"] for p in active],
        "resultsLimit": 4
    }
    try:
        resp = requests.post(endpoint, json=payload, timeout=180)
        resp.raise_for_status()
        posts = resp.json()
        grouped = {}
        for post in posts:
            owner = (post.get("ownerUsername") or "").lower()
            caption = post.get("caption") or ""
            ts = post.get("timestamp") or ""
            post_url = post.get("url") or ""
            if owner and caption:
                entry = f"[Publicerat: {ts}]"
                if post_url:
                    entry += f" [Inläggslänk: {post_url}]"
                entry += f"\n{caption}"
                grouped.setdefault(owner, []).append(entry)

        results = []
        for p in active:
            uname = p["username"].lower()
            if uname in grouped:
                results.append({
                    "name": p.get("name", f"@{p['username']}"),
                    "url": f"https://www.instagram.com/{p['username']}/",
                    "region": p.get("region", "visby"),
                    "lat": p.get("lat", 57.6348),
                    "lng": p.get("lng", 18.2948),
                    "source_type": "instagram",
                    "raw_text": "\n---\n".join(grouped[uname])[:16000]
                })
        return results
    except Exception as e:
        print(f"Apify Instagram-fel: {e}")
        return []


def normalize_text(txt: str) -> str:
    txt = txt.lower().strip()
    txt = re.sub(r"[^a-zåäö0-9\s]", "", txt)
    txt = re.sub(r"\s+", " ", txt)
    return txt


def are_events_duplicate(ev1: dict, ev2: dict) -> bool:
    """Avgör om två evenemang är samma händelse trots olika titelformulering."""
    date1 = str(ev1.get("start_time", ""))[:10]
    date2 = str(ev2.get("start_time", ""))[:10]
    if date1 != date2:
        return False

    t1 = normalize_text(ev1.get("title", ""))
    t2 = normalize_text(ev2.get("title", ""))
    if not t1 or not t2:
        return False

    if t1 == t2 or (len(t1) > 10 and t1 in t2) or (len(t2) > 10 and t2 in t1):
        return True

    title_sim = SequenceMatcher(None, t1, t2).ratio()
    if title_sim >= 0.72:
        return True

    time1 = str(ev1.get("start_time", ""))[11:16]
    time2 = str(ev2.get("start_time", ""))[11:16]
    loc1 = normalize_text(ev1.get("location_name", ""))
    loc2 = normalize_text(ev2.get("location_name", ""))
    loc_sim = SequenceMatcher(None, loc1, loc2).ratio() if (loc1 and loc2) else 0

    if time1 == time2 and (title_sim >= 0.55 or (loc_sim >= 0.75 and title_sim >= 0.42)):
        return True

    return False


def deduplicate_events(events: list) -> list:
    """Slår ihop dubbletter och behåller den mest informativa beskrivningen samt bästa länk."""
    unique_events = []
    source_priority = {"church": 1, "calendar": 2, "sport": 2, "facebook": 3, "instagram": 4}

    for ev in events:
        matched_idx = None
        for idx, existing in enumerate(unique_events):
            if are_events_duplicate(ev, existing):
                matched_idx = idx
                break

        if matched_idx is None:
            unique_events.append(ev)
        else:
            existing = unique_events[matched_idx]
            best_url = ev.get("source_url") or existing.get("source_url") or ""
            existing_prio = source_priority.get(existing.get("source_type"), 5)
            new_prio = source_priority.get(ev.get("source_type"), 5)
            if len(ev.get("ai_summary", "")) > len(existing.get("ai_summary", "")) + 25 or new_prio < existing_prio:
                ev["dedupe_key"] = existing["dedupe_key"]
                ev["source_url"] = best_url
                unique_events[matched_idx] = ev
            else:
                existing["source_url"] = best_url

    return unique_events


def extract_events_with_gemini(source: dict, raw_text: str) -> list:
    if not raw_text.strip():
        return []

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    default_lat = source.get("lat", 57.6348)
    default_lng = source.get("lng", 18.2948)

    prompt = f"""
Du är en redaktör för "Vad händer på Gotland?". Dagens datum är {today_str}.
Analysera texten nedan från "{source['name']}" ({source['url']}) och extrahera ALLA kommande publika evenemang på Gotland från och med {today_str}.

VIKTIGA REGLER:
1. TA MED: Konserter, trubadurer, liveband, pubquiz, standup, teater, loppisar, bakluckeloppisar, auktioner, marknader, utställningar, gudstjänster/musik i kyrkan, föreläsningar, samt publik idrott (senior- och ungdomsmatcher, Gotland Floorball League/GFL, poolspel/sammandrag och cuper).
2. IDROTT & LAGET.SE:
  - Ta ENDAST med hemmamatcher, sammandrag eller cuper som spelas PÅ GOTLAND. Ignorera bortamatcher på fastlandet.
  - IGNORERA vanlig veckoträning ("Träning", "Fys", "Extraträning", "Ledarmöte").
  - Om det är flera ungdomsmatcher samma dag i samma hall/idrottsplats (t.ex. sammandrag i Södervärnshallen eller ICA Maxi Arena), slå gärna ihop dem till ett tydligt samlingsevent (t.ex. "Ungdomsinnebandy – Matcher i Södervärnshallen") med målgrupp ["barn_6_12", "ungdom"].
  - Matcher i Gotland Floorball League (GFL) och seniormatcher ska alltid tas med som egna matcher.
3. IGNORERA: Vanliga lunchmenyer, rabatter, öppettider utan program och händelser före {today_str}.
4. LÄNK TILL EVENEMANGET (event_url):
  - Om en specifik länk/URL står DIREKT vid just detta evenemangs text (t.ex. "[Länk: ...]" eller "[Inläggslänk: ...]"), ange den i "event_url".
  - Gissa eller låna ALDRIG en länk från ett annat evenemang, en grannrad eller en generell startsida/listningssida.
  - Om ingen specifik länk finns direkt vid just detta evenemang, sätt "event_url" till null.
5. PLATS & KOORDINATER: Om exakt gatuadress/hall saknas, använd arrangörens standardplats "{source['name']}" och koordinaterna lat={default_lat}, lng={default_lng}.
6. PRIS: Om gratis/fri entré eller pris saknas, sätt price_adult=0.
7. KATEGORI (välj exakt en): "Musik & Scen", "Marknad & Loppis", "Sport & Motion", "Kultur & Utställning", "Mat & Dryck", "Familj & Barn", "Kyrka & Tradition".
8. REGION (välj exakt en): "visby", "norra", "mellersta", "sodra" (standard för denna källa: "{source.get('region', 'visby')}").
9. MÅLGRUPP (target_ages): lista med passande värden ur ["alla_aldrar", "barn_0_5", "barn_6_12", "ungdom", "vuxna", "senior"].
10. SLUTTID: Om sluttid saknas, sätt end_time = start_time + 2 timmar i ISO-format (+01:00).

Svara ENDAST med en giltig JSON-lista (eller [] om inga evenemang finns) med fälten:
title, category, region, location_name, lat, lng, start_time, end_time, price_adult, price_child, free_under_age, target_ages, is_indoor, prebooking_required, ai_summary, event_url.

TEXT ATT ANALYSERA:
{raw_text}
"""

    for attempt in range(3):
        try:
            response = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.1,
                ),
            )
            data = json.loads(response.text)
            if not isinstance(data, list):
                return []

            cleaned = []
            for ev in data:
                if not ev.get("title") or not ev.get("start_time"):
                    continue
                date_part = str(ev["start_time"])[:10]
                hour_part = str(ev["start_time"])[11:13]
                title_norm = normalize_text(str(ev["title"]))[:16]
                dedupe_raw = f"{date_part}|{hour_part}|{title_norm}"
                dedupe_key = hashlib.sha256(dedupe_raw.encode("utf-8")).hexdigest()[:32]

                specific_url = sanitize_event_url(ev.get("event_url") or "", source.get("url", ""))

                cleaned.append({
                    "dedupe_key": dedupe_key,
                    "title": str(ev["title"])[:200],
                    "category": ev.get("category", "Kultur & Utställning"),
                    "region": ev.get("region", source.get("region", "visby")),
                    "location_name": ev.get("location_name") or source["name"],
                    "lat": float(ev.get("lat") or default_lat),
                    "lng": float(ev.get("lng") or default_lng),
                    "start_time": ev["start_time"],
                    "end_time": ev.get("end_time"),
                    "price_adult": int(ev.get("price_adult") or 0),
                    "price_child": int(ev.get("price_child") or 0),
                    "free_under_age": int(ev.get("free_under_age") or 0),
                    "target_ages": ev.get("target_ages") or ["alla_aldrar"],
                    "is_indoor": bool(ev.get("is_indoor", True)),
                    "prebooking_required": bool(ev.get("prebooking_required", False)),
                    "ai_summary": str(ev.get("ai_summary") or "")[:500],
                    "source_type": source.get("source_type", source.get("type", "calendar")),
                    "source_name": source["name"],
                    "source_url": specific_url,
                })
            return cleaned
        except Exception as e:
            print(f"Gemini-försök {attempt + 1} misslyckades för {source['name']}: {e}")
            time.sleep(4)
    return []


def upsert_to_supabase(events: list):
    if not events:
        return

    before_count = len(events)
    unique_events = deduplicate_events(events)
    print(f"Dubblettkontroll: {before_count} -> {len(unique_events)} unika evenemang")

    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates",
    }
    url = f"{SUPABASE_URL}/rest/v1/events?on_conflict=dedupe_key"
    resp = requests.post(url, headers=headers, json=unique_events, timeout=30)
    if not resp.ok:
        raise RuntimeError(f"Supabase-fel {resp.status_code}: {resp.text}")


def main():
    with open("sources.json", "r", encoding="utf-8") as f:
        sources = json.load(f)

    all_extracted = []

    for src in sources.get("open_calendars", []):
        print(f"Läser öppen källa: {src['name']}...")
        text = fetch_webpage_content(src["url"])
        events = extract_events_with_gemini({**src, "source_type": src.get("type", "calendar")}, text)
        print(f"  -> Hittade {len(events)} evenemang")
        all_extracted.extend(events)
        time.sleep(2)

    fb_items = fetch_apify_facebook(sources.get("facebook_pages", []))
    for item in fb_items:
        print(f"Analyserar Facebook: {item['name']}...")
        events = extract_events_with_gemini({**item, "source_type": "facebook"}, item["raw_text"])
        print(f"  -> Hittade {len(events)} evenemang")
        all_extracted.extend(events)
        time.sleep(2)

    ig_items = fetch_apify_instagram(sources.get("instagram_profiles", []))
    for item in ig_items:
        print(f"Analyserar Instagram: {item['name']}...")
        events = extract_events_with_gemini(item, item["raw_text"])
        print(f"  -> Hittade {len(events)} evenemang")
        all_extracted.extend(events)
        time.sleep(2)

    upsert_to_supabase(all_extracted)
    print(f"KLART! Totalt unika evenemang sparade: {len(deduplicate_events(all_extracted))}")


if __name__ == "__main__":
    main()
