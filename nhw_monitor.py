#!/usr/bin/env python3
"""NHW-Wohnungsmonitor: meldet neue Inserate per Telegram.

Filter (ODER-verknüpft): Frankfurt-Umkreis ODER WBS ODER Mittelstandsprogramm.

Aufruf:
  python nhw_monitor.py          # normaler Lauf (für Cron / GitHub Actions)
  python nhw_monitor.py --test   # schickt bis zu 5 aktuell passende Inserate als Test
"""
import html
import json
import math
import os
import re
import sys
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# ----------------------------- Einstellungen ------------------------------
URL = "https://www.nhw.de/wohnungsangebote"
STATE_FILE = Path(__file__).with_name("seen.json")

FRANKFURT = (50.1109, 8.6821)   # Frankfurt Zentrum
RADIUS_KM = 20                  # Luftlinie
MATCH_UMKREIS = True
MATCH_WBS = True
MATCH_MITTELSTAND = True
# True = WBS-Wohnungen nur melden, wenn sie auch im Umkreis liegen
# (False = WBS-Wohnungen aus ganz Hessen, z. B. Marburg, Rotenburg)
WBS_NUR_IM_UMKREIS = False
# --------------------------------------------------------------------------

# Koordinaten der NHW-Standorte (Luftlinie zum Umkreisfilter).
# Unbekannte Orte gelten als "außerhalb" und werden im Log gemeldet.
CITY_COORDS = {
    "Frankfurt am Main": (50.1109, 8.6821),
    "Offenbach am Main": (50.1006, 8.7647),
    "Offenbach": (50.1006, 8.7647),
    "Maintal": (50.1486, 8.8000),
    "Dreieich": (50.0206, 8.6937),
    "Neu-Isenburg": (50.0517, 8.6945),
    "Langen": (49.9906, 8.6561),
    "Kelsterbach": (50.0661, 8.5314),
    "Raunheim": (50.0000, 8.4586),
    "Schwalbach": (50.1439, 8.5336),
    "Hanau": (50.1264, 8.9283),
    "Großkrotzenburg": (50.0644, 8.9689),
    "Seligenstadt": (50.0436, 8.9771),
    "Friedberg": (50.3347, 8.7545),
    "Darmstadt": (49.8728, 8.6512),
    "Wiesbaden": (50.0826, 8.2400),
    "Wetzlar": (50.5560, 8.5010),
    "Marburg": (50.8019, 8.7667),
    "Michelstadt": (49.6800, 9.0020),
    "Kassel": (51.3127, 9.4797),
    "Bad Hersfeld": (50.8686, 9.7078),
    "Rotenburg a. d. Fulda": (50.9950, 9.7300),
    "Eschwege": (51.1860, 10.0550),
    "Hessisch Lichtenau": (51.1930, 9.7200),
    "Helsa": (51.2800, 9.6200),
    "Homberg": (50.9870, 9.4000),
    "Schwalmstadt": (50.9200, 9.2000),
    "Wolfhagen": (51.3270, 9.1700),
    "Fulda": (50.5558, 9.6808),
    "Baunatal": (51.2570, 9.4170),
    "Kaufungen": (51.2800, 9.6100),
    "Stadtallendorf": (50.8280, 9.0100),
}

ID_RE = re.compile(r"/zuhause-finden/immobilie/([^/?#]+)")
UA = "Mozilla/5.0 (compatible; nhw-monitor/1.0; privater Wohnungs-Alarm)"


def haversine_km(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * 6371 * math.asin(math.sqrt(h))


def fetch_html():
    r = requests.get(URL, headers={"User-Agent": UA}, timeout=30)
    r.raise_for_status()
    return r.text


def _listing_id(href):
    m = ID_RE.search(href or "")
    return m.group(1) if m else None


def parse(page_html):
    """Gibt (Liste der Inserate, von der Seite genannte Gesamtzahl) zurück."""
    soup = BeautifulSoup(page_html, "html.parser")

    first_anchor = {}
    for a in soup.select('a[href*="/zuhause-finden/immobilie/"]'):
        lid = _listing_id(a.get("href"))
        if lid:
            first_anchor.setdefault(lid, a)

    listings = []
    for lid, a in first_anchor.items():
        # Karte = höchster Vorfahre, der nur dieses eine Inserat enthält
        card = a
        while card.parent is not None and card.parent.name not in ("body", "html", "[document]"):
            ids = {_listing_id(x.get("href"))
                   for x in card.parent.select('a[href*="/zuhause-finden/immobilie/"]')}
            ids.discard(None)
            if len(ids) > 1:
                break
            card = card.parent

        text = " ".join(card.get_text(" ", strip=True).split())

        # Titel = längster Link-Text dieses Inserats (ohne Buttons)
        titles = [x.get_text(" ", strip=True) for x in card.select('a[href*="/zuhause-finden/immobilie/"]')
                  if _listing_id(x.get("href")) == lid]
        titles = [t for t in titles if t and t.lower() not in ("jetzt anfragen", "mehr informationen")]
        title = max(titles, key=len) if titles else "(ohne Titel)"
        title = re.sub(r"^Neu\s+", "", title)

        # Adresse steht kursiv: "Dreieich, Oisterwijker Straße 13"
        em = card.find(["em", "i"])
        address = em.get_text(" ", strip=True) if em else ""
        city = address.split(",")[0].strip() if address else ""
        if not city:
            for name in sorted(CITY_COORDS, key=len, reverse=True):
                if name in text:
                    city = name
                    break

        rooms = re.search(r"(\d+)\s*Zimmer", text)
        area = re.search(r"([\d.,]+)\s*m²", text)
        rent = re.search(r"([\d.]+,\d{2})\s*€", text)

        listings.append({
            "id": lid,
            "url": urljoin(URL, a["href"]),
            "title": title,
            "address": address or city,
            "city": city,
            "rooms": rooms.group(1) if rooms else "?",
            "area": area.group(1) if area else "?",
            "rent": rent.group(1) if rent else None,
            "text": text,
        })

    total = None
    m = re.search(r"Wir haben\s+(\d+)\s+Objekte", soup.get_text(" ", strip=True))
    if m:
        total = int(m.group(1))
    return listings, total


def check_filter(l):
    """Gibt Liste der Treffergründe zurück (leer = kein Treffer)."""
    reasons = []

    dist = None
    coords = CITY_COORDS.get(l["city"])
    if coords:
        dist = haversine_km(FRANKFURT, coords)
    elif l["city"]:
        print(f"[hinweis] Unbekannter Ort '{l['city']}' - nicht im Umkreis-Filter", file=sys.stderr)
    in_radius = dist is not None and dist <= RADIUS_KM

    haystack = f"{l['title']} {l['text']}".lower()
    is_wbs = "wbs" in haystack or "wohnberechtigungsschein" in haystack
    is_mittelstand = "mittelstandsprogramm" in haystack

    if MATCH_UMKREIS and in_radius:
        reasons.append(f"ca. {dist:.0f} km um Frankfurt")
    if MATCH_WBS and is_wbs and (in_radius or not WBS_NUR_IM_UMKREIS):
        reasons.append("WBS")
    if MATCH_MITTELSTAND and is_mittelstand:
        reasons.append("Mittelstandsprogramm")
    return reasons


def format_message(l, reasons):
    e = html.escape
    rent = f"{l['rent']} € kalt" if l["rent"] else "Miete n/a"
    return (
        f"🏠 <b>Neue NHW-Wohnung</b>\n"
        f"{e(l['title'])}\n"
        f"📍 {e(l['address'])}\n"
        f"🛏 {e(l['rooms'])} Zi · {e(l['area'])} m² · {e(rent)}\n"
        f"✅ {e(', '.join(reasons))}\n"
        f"🔗 {e(l['url'])}"
    )


def send_telegram(text):
    token = os.environ["TELEGRAM_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
        timeout=30,
    )
    r.raise_for_status()


def load_state():
    if STATE_FILE.exists():
        return set(json.loads(STATE_FILE.read_text(encoding="utf-8")))
    return None


def save_state(seen):
    STATE_FILE.write_text(json.dumps(sorted(seen), indent=1), encoding="utf-8")


def main():
    test_mode = "--test" in sys.argv

    listings, total = parse(fetch_html())
    if not listings:
        sys.exit("Keine Inserate gefunden - Seitenstruktur geändert? Abbruch (State bleibt unverändert).")
    if total is not None and total != len(listings):
        print(f"[warnung] Seite nennt {total} Objekte, geparst: {len(listings)}", file=sys.stderr)

    matches = [(l, r) for l in listings if (r := check_filter(l))]
    print(f"{len(listings)} Inserate, {len(matches)} passen zum Filter")

    if test_mode:
        send_telegram(f"🧪 Test: {len(listings)} Inserate gefunden, {len(matches)} passen zum Filter.")
        for l, r in matches[:5]:
            send_telegram(format_message(l, r))
        return

    seen = load_state()
    if seen is None:  # allererster Lauf: Bestand merken, nicht alles melden
        save_state({l["id"] for l in listings})
        send_telegram(
            f"✅ NHW-Monitor läuft. Aktuell {len(listings)} Inserate, davon {len(matches)} passend "
            f"(Umkreis {RADIUS_KM} km um Frankfurt / WBS / Mittelstandsprogramm). "
            f"Ab jetzt bekommst du nur neue."
        )
        return

    new = [l for l in listings if l["id"] not in seen]
    match_by_id = {l["id"]: r for l, r in matches}
    try:
        for l in new:
            reasons = match_by_id.get(l["id"])
            if reasons:
                send_telegram(format_message(l, reasons))
            seen.add(l["id"])  # erst nach erfolgreichem Senden merken
    finally:
        save_state(seen)
    print(f"{len(new)} neu, davon gemeldet: {sum(1 for l in new if l['id'] in match_by_id)}")


if __name__ == "__main__":
    main()
