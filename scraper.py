import os
import json
import time
import hashlib
import datetime
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

SUPABASE_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SUPABASE_SERVICE_KEY = os.environ["SUPABASE_SERVICE_KEY"].strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "").strip()

client = genai.Client(api_key=GEMINI_API_KEY)

class CleanedEvent(BaseModel):
    is_valid_event: bool = Field(description="True endast om det är ett publikt evenemang med datum. False för reklam, öppettider, ordinarie gudstjänster eller efterlysningar.")
    title: str = Field(description="Kort, tydlig rubrik på svenska")
    category: str = Field(description="En av: Musik & Scen, Marknad & Loppis, Sport & Motion, Kultur & Utställning, Mat & Dryck, Familj & Barn, Kyrka & Tradition")
    region: str = Field(description="En av: visby, norra, mellersta, sodra")
    location_name: str = Field(description="Specifik plats/lokal och ort på Gotland")
    lat: float = Field(description="Ungefärlig latitud på Gotland (mellan 56.9 och 57.95)")
    lng: float = Field(description="Ungefärlig longitud på Gotland (mellan 18.1 och 19.35)")
    start_time: str = Field(description="ISO 8601 starttid med svensk tidszon, t.ex. 2026-12-19T14:00:00+01:00")
    end_time: str | None = Field(description="ISO 8601 sluttid om känd, annars null")
    price_adult: int = Field(description="Pris per vuxen i SEK. 0 om gratis eller okänt.")
    price_child: int = Field(description="Pris per barn i SEK. 0 om gratis.")
    free_under_age: int = Field(description="Ålder under vilken barn går gratis (t.ex. 12), annars 0.")
    target_ages: list[str] = Field(description="Lista med passande målgrupper: alla_aldrar, barn_0_5, barn_6_12, ungdom, vuxna, senior")
    is_indoor: bool
    prebooking_required: bool
    ai_summary: str = Field(description="Max två korta, informativa meningar utan säljfloskler.")

def fetch_open_calendar_text(url: str) -> str:
    """Hämtar ren text från öppna webbsidor."""
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.8"
        }
        resp = requests.get(url, headers=headers, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        lines = [line.strip() for line in soup.get_text("\n").splitlines() if len(line.strip()) > 12]
        return "\n".join(lines[:250])
    except Exception as e:
        print(f"VARNING - Kunde inte hämta {url}: {e}")
        return ""

def fetch_apify_facebook(urls: list[str]) -> list[dict]:
    """Hämtar senaste 2 inläggen per FB-sida via Apify."""
    if not APIFY_TOKEN or not urls:
        return []
    endpoint = f"https://api.apify.com/v2/acts/apify~facebook-posts-scraper/run-sync-get-dataset-items?token={APIFY_TOKEN}"
    payload = {
        "startUrls": [{"url": u} for u in urls],
        "resultsLimit": 2
    }
    try:
        resp = requests.post(endpoint, json=payload, timeout=120)
        return resp.json() if resp.status_code in (200, 201) else []
    except Exception as e:
        print(f"Apify FB-fel: {e}")
        return []

def clean_with_gemini(raw_text: str, source_name: str, default_region: str) -> list[CleanedEvent]:
    """Extraherar evenemang med automatisk retry vid tillfällig överbelastning (503)."""
    today = datetime.date.today().isoformat()
    prompt = f"""
    Dagens datum är {today}. Analysera följande text från källan '{source_name}' (standardregion: {default_region}) på Gotland.
    Extrahera alla kommande publika evenemang (konserter, marknader, loppisar, matcher, föreläsningar, barnaktiviteter, musikgudstjänster).
    VIKTIGT:
    - Ignorera ordinarie söndagsgudstjänster utan särskilt program, vanliga öppettider, efterlysningar eller ren reklam.
    - Om pris saknas, sätt 0. Om det är en nattklubb/sen pubkväll efter kl 21, inkludera INTE barn i target_ages.
    - Ange rimliga koordinater på Gotland för platsen.

    RÅTEXT:
    {raw_text[:9000]}
    """
    models_to_try = ["gemini-3.5-flash-lite", "gemini-2.5-flash-lite", "gemini-3.5-flash-lite"]

    for attempt, model_name in enumerate(models_to_try, start=1):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=list[CleanedEvent],
                    temperature=0.1,
                ),
            )
            raw_list = json.loads(response.text)
            valid = [CleanedEvent(**item) for item in raw_list if item.get("is_valid_event")]
            print(f"  -> {source_name}: AI hittade {len(valid)} giltiga evenemang (med {model_name})")
            return valid
        except Exception as e:
            print(f"  -> Försök {attempt} ({model_name}) misslyckades för {source_name}: {e}")
            if attempt < len(models_to_try):
                time.sleep(8)
    return []

def save_to_supabase(event: CleanedEvent, source_type: str, source_name: str, source_url: str) -> bool:
    """Sparar eller uppdaterar evenemanget i Supabase."""
    date_part = event.start_time[:10]
    dedupe_raw = f"{event.title.lower().strip()}_{date_part}_{event.region}"
    dedupe_key = hashlib.md5(dedupe_raw.encode("utf-8")).hexdigest()

    data = {
        "dedupe_key": dedupe_key,
        "title": event.title,
        "category": event.category,
        "region": event.region,
        "location_name": event.location_name,
        "lat": event.lat,
        "lng": event.lng,
        "start_time": event.start_time,
        "end_time": event.end_time,
        "price_adult": event.price_adult,
        "price_child": event.price_child,
        "free_under_age": event.free_under_age,
        "target_ages": event.target_ages,
        "is_indoor": event.is_indoor,
        "prebooking_required": event.prebooking_required,
        "ai_summary": event.ai_summary,
        "source_type": source_type,
        "source_name": source_name,
        "source_url": source_url,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat()
    }

    headers = {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal"
    }
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/events?on_conflict=dedupe_key",
        headers=headers,
        json=data,
        timeout=15
    )
    if resp.status_code not in (200, 201, 204):
        raise RuntimeError(f"Supabase nekade skrivning ({resp.status_code}): {resp.text}")
    return True

def main():
    with open("sources.json", "r", encoding="utf-8") as f:
        sources = json.load(f)

    total_saved = 0

    for cal in sources.get("open_calendars", []):
        print(f"Läser källa: {cal['name']} ({cal['url']})")
        text = fetch_open_calendar_text(cal["url"])
        if text:
            print(f"  -> Hämtade {len(text)} tecken text")
            events = clean_with_gemini(text, cal["name"], cal["region"])
            for ev in events:
                if save_to_supabase(ev, cal["type"], cal["name"], cal["url"]):
                    total_saved += 1

    weekday = datetime.date.today().weekday()
    fb_to_run = [
        p for p in sources.get("facebook_pages", [])
        if p.get("frequency") == "daily" or (p.get("frequency") == "twice_weekly" and weekday in (0, 3))
    ]
    if fb_to_run:
        posts = fetch_apify_facebook([p["url"] for p in fb_to_run])
        for post in posts:
            text = post.get("text", "")
            page_url = post.get("pageUrl", "")
            if len(text) > 30:
                events = clean_with_gemini(text, page_url, "visby")
                for ev in events:
                    if save_to_supabase(ev, "facebook", ev.location_name, post.get("url", page_url)):
                        total_saved += 1

    print(f"KLART! Totalt sparade/uppdaterade evenemang i Supabase: {total_saved}")

if __name__ == "__main__":
    main()
