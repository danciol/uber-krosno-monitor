# -*- coding: utf-8 -*-
"""
Uber Eats -> Google Sheets (arkusz "delivery")
Pobiera listę lokali i czasy dostawy z Uber Eats przez Twoje domowe łącze
i wysyła je do arkusza przez aplikację internetową Apps Script.

Instalacja (Windows):
  1. Python 3.10+ z python.org (zaznacz "Add python.exe to PATH").
  2. W wierszu poleceń:  pip install requests curl_cffi
  3. Wpisz poniżej WEBAPP_URL i TOKEN (z arkusza "Ustawienia").
  4. Test:  python uber_do_arkusza.py --test
  5. Harmonogram co 10 min – patrz INSTRUKCJA.txt

Skrypt sam pilnuje godzin i dni z arkusza "Ustawienia" (poza nimi nic nie robi).
"""

import base64
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path

# ======================= KONFIGURACJA =======================
WEBAPP_URL = ""   # https://script.google.com/macros/s/.../exec
TOKEN = ""
# ============================================================
# Na GitHub Actions adres i token przychodzą z sekretów repozytorium:
WEBAPP_URL = os.environ.get("WEBAPP_URL") or WEBAPP_URL
TOKEN = os.environ.get("SHEET_TOKEN") or TOKEN
try:
    from zoneinfo import ZoneInfo
    STREFA = ZoneInfo("Europe/Warsaw")
except Exception:  # brak bazy stref (np. starszy Windows bez tzdata) – czas lokalny komputera
    STREFA = None

LOG_PLIK = Path(__file__).with_name("uber_do_arkusza.log")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
FEED_BODY = {
    "cacheKey": "", "feedSessionCount": {"announcementCount": 0, "announcementLabel": ""},
    "userQuery": "", "date": "", "startTime": 0, "endTime": 0, "carouselId": "",
    "sortAndFilters": [], "billboardUuid": "", "feedProvider": "", "promotionUuid": "",
    "targetingStoreTag": "", "venueUuid": "", "selectedSectionUuid": "", "favorites": "",
    "vertical": "", "searchSource": "", "keyName": "",
}

# curl_cffi udaje prawdziwego Chrome'a (Cloudflare rzadziej blokuje); bez niego – zwykłe requests.
try:
    from curl_cffi import requests as http
    SESJA_KW = {"impersonate": "chrome"}
    SILNIK = "curl_cffi"
except ImportError:
    import requests as http
    SESJA_KW = {}
    SILNIK = "requests"

import requests  # do komunikacji z Google (zawsze zwykłe requests)


def log(msg):
    linia = f"{dt.datetime.now(STREFA):%Y-%m-%d %H:%M:%S}  {msg}"
    print(linia)
    try:
        with open(LOG_PLIK, "a", encoding="utf-8") as f:
            f.write(linia + "\n")
        # plik logu max ~1 MB
        if LOG_PLIK.stat().st_size > 1_000_000:
            LOG_PLIK.write_text("\n".join(LOG_PLIK.read_text(encoding="utf-8").splitlines()[-2000:]), encoding="utf-8")
    except OSError:
        pass


# ----------------------- Google (Apps Script) -----------------------
def pobierz_ustawienia():
    r = requests.get(WEBAPP_URL, params={"token": TOKEN}, timeout=60)
    try:
        u = r.json()
    except ValueError:
        tytul = re.search(r"<title>(.*?)</title>", r.text, re.S | re.I)
        raise RuntimeError(
            f"Apps Script nie zwrócił JSON-a (HTTP {r.status_code}, adres końcowy: {r.url[:80]}, "
            f"tytuł strony: {tytul.group(1).strip()[:80] if tytul else '-'}). "
            f"Początek: {re.sub(r'\s+', ' ', r.text)[:200]}")
    if not u.get("ok"):
        raise RuntimeError("Apps Script: " + str(u.get("blad")))
    return u


def wyslij(lokale, blad=""):
    # Arkusz bywa chwilowo zajęty (w tej samej minucie zapisuje Glovo) i wtedy zwraca stronę
    # błędu zamiast JSON-a – ponawiamy do 4 razy z przerwą.
    ostatni = None
    for proba in range(4):
        if proba:
            time.sleep(25 * proba)
        try:
            r = requests.post(WEBAPP_URL, data=json.dumps({
                "token": TOKEN, "platforma": "Uber Eats", "lokale": lokale, "blad": blad,
            }), headers={"Content-Type": "text/plain;charset=utf-8"}, timeout=120)
            r.raise_for_status()
            odp = r.json()
            if not odp.get("ok"):
                raise RuntimeError("Apps Script: " + str(odp.get("blad")))
            return odp
        except Exception as e:
            ostatni = e
            log(f"Wysyłka do arkusza – próba {proba + 1} nieudana: {str(e)[:80]}")
    raise ostatni


# ----------------------------- Uber -----------------------------
def minuty(txt):
    if not txt:
        return None
    m = re.search(r"(\d{1,3})\s*[–\-]\s*(\d{1,3})\s*min", txt, re.I)
    if m:
        return (int(m.group(1)) + int(m.group(2))) / 2
    m = re.search(r"(\d{1,3})\s*min", txt, re.I)
    return int(m.group(1)) if m else None


def kwota(txt):
    if not txt:
        return None
    if re.search(r"bezp[łl]atn|free", txt, re.I):
        return 0.0
    m = re.search(r"(\d+(?:[.,]\d+)?)", txt)
    return float(m.group(1).replace(",", ".")) if m else None


def ocena_uber(o):
    """Ocena i liczba ocen lokalu, np. ('4.7', '200+'). Szuka pola rating w obiekcie sklepu."""
    r = o.get("rating")
    teksty = []
    if isinstance(r, dict):
        teksty += [str(r.get("text") or ""), str(r.get("accessibilityText") or "")]
    elif r:
        teksty.append(str(r))
    for m in (o.get("meta") or []) + (o.get("signposts") or []):
        if isinstance(m, dict) and re.search(r"ocen|rating|★", str(m.get("accessibilityText") or m.get("text") or ""), re.I):
            teksty += [str(m.get("text") or ""), str(m.get("accessibilityText") or "")]
    caly = " ".join(teksty)
    ocena = re.search(r"\b([1-5][.,]\d)\b", caly)
    # np. "4.4 z 5 gwiazdek na podstawie ponad 200 recenzji" -> "200+"; "... 20 recenzji" -> "20"
    ile = re.search(r"(ponad\s+|over\s+)?(\d[\d\s]*)(\+?)\s*(?:ocen(?![a-ząę])|recenzj|ratings?\b|reviews?\b)", caly, re.I) \
        or re.search(r"\(()(\d[\d\s]*)(\+?)\)", caly)
    liczba = ""
    if ile:
        liczba = re.sub(r"\s", "", ile.group(2)) + ("+" if (ile.group(1) or ile.group(3)) else "")
    return (ocena.group(1).replace(",", ".") if ocena else "", liczba)


def parsuj_uber(j, wynik=None, kolejnosc=None):
    wynik = {} if wynik is None else wynik
    kolejnosc = [] if kolejnosc is None else kolejnosc

    def chodz(o):
        if isinstance(o, list):
            for x in o:
                chodz(x)
            return
        if not isinstance(o, dict):
            return
        uuid = o.get("storeUuid")
        if uuid and o.get("title") and uuid not in wynik:
            tytul = o["title"].get("text") if isinstance(o["title"], dict) else o["title"]
            meta = o.get("meta") if isinstance(o.get("meta"), list) else []
            etd = next((m for m in meta if isinstance(m, dict) and m.get("badgeType") == "ETD"), None)
            tekst = (etd.get("accessibilityText") or etd.get("text")) if etd else \
                " | ".join(m.get("text", "") for m in meta if isinstance(m, dict) and m.get("text"))
            eta = minuty(tekst) if etd else None
            if eta is not None:
                status = "otwarte"
            elif re.search(r"niedost|unavailable|zamkn|closed", tekst or "", re.I):
                status = "niedostępne"
            elif re.search(r"\d{1,2}:\d{2}", tekst or ""):
                status = "otwarte (dostawa o godzinie)"
            else:
                status = ""
            mm = o.get("mapMarker") or {}
            opl = next((m.get("text") for m in meta if isinstance(m, dict)
                        and re.search(r"zł|pln", m.get("text") or "", re.I)), None)
            ocena, oceny = ocena_uber(o)
            wynik[uuid] = {
                "ocena": ocena, "ocenyTekst": oceny,
                "oplata": kwota(opl),
                "nazwa": str(tytul).strip(), "etaTekst": tekst or "", "etaMin": eta,
                "status": status, "surge": False, "odleglosc": "",
                "lat": mm.get("latitude", ""), "lng": mm.get("longitude", ""),
            }
            kolejnosc.append(uuid)
        for v in o.values():
            chodz(v)

    chodz(j.get("data", j) if isinstance(j, dict) else j)
    return [wynik[k] for k in kolejnosc]


def pobierz_uber(u):
    loc = {
        "address": u["adres"], "reference": u.get("placeId", ""),
        "referenceType": "google_places", "latitude": u["lat"], "longitude": u["lng"],
    }
    loc_json = json.dumps(loc, separators=(",", ":"), ensure_ascii=False)
    pl = base64.b64encode(urllib.parse.quote(loc_json, safe="").encode()).decode()

    s = http.Session(**SESJA_KW)
    s.headers.update({"Accept-Language": "pl-PL,pl;q=0.9"})
    if SILNIK == "requests":  # curl_cffi sam ustawia nagłówki Chrome'a
        s.headers.update({"User-Agent": UA})

    # krok 1: strona feed z adresem -> Uber ustawia ciasteczka (m.in. lokalizację)
    r1 = s.get("https://www.ubereats.com/pl/feed?diningMode=DELIVERY&pl=" + urllib.parse.quote(pl),
               headers={"Accept": "text/html"}, timeout=40)
    if "uev2.loc" not in s.cookies:
        s.cookies.set("uev2.loc", urllib.parse.quote(loc_json, safe=""), domain=".ubereats.com")

    # krok 2: lista lokali – Uber podaje ją stronami (data.meta: offset, hasMore)
    naglowki = {"Content-Type": "application/json", "x-csrf-token": "x",
                "Accept": "application/json", "Origin": "https://www.ubereats.com",
                "Referer": "https://www.ubereats.com/pl/feed?diningMode=DELIVERY"}
    wynik, kolejnosc, strony = {}, [], []
    body = dict(FEED_BODY)
    r2 = None
    for _ in range(6):
        r2 = s.post("https://www.ubereats.com/_p/api/getFeedV1?localeCode=pl",
                    data=json.dumps(body), headers=naglowki, timeout=40)
        if r2.status_code != 200:
            break
        j = r2.json()
        d = j.get("data") if isinstance(j.get("data"), dict) else {}
        if d.get("isInServiceArea") is False:
            raise RuntimeError("Uber: adres poza strefą dostaw")
        przed = len(kolejnosc)
        parsuj_uber(j, wynik, kolejnosc)
        strony.append(len(kolejnosc) - przed)
        meta = d.get("meta") or {}
        if not meta.get("hasMore") or len(kolejnosc) == przed:
            break
        body = dict(FEED_BODY, pageInfo={"offset": meta.get("offset", 0), "pageSize": 80})
    diag = (f"silnik {SILNIK}, krok1 HTTP {r1.status_code}, krok2 HTTP {r2.status_code if r2 is not None else '-'}, "
            f"strony: {'+'.join(map(str, strony)) or '0'}, "
            f"ciasteczka: {', '.join(sorted(set(c for c in s.cookies.keys())))}")
    if not kolejnosc:
        tekst = r2.text[:150] if r2 is not None else ""
        raise RuntimeError(f"Uber: brak lokali ({diag}) {tekst}")
    return [wynik[k] for k in kolejnosc], diag


def w_godzinach(u, teraz):
    if teraz.isoweekday() not in (u.get("dni") or list(range(1, 8))):
        return False
    return u["godzinaOd"] <= teraz.hour < u["godzinaDo"]


def main():
    test = "--test" in sys.argv
    if not WEBAPP_URL or not TOKEN or "WKLEJ_TU" in WEBAPP_URL or "WKLEJ_TU" in TOKEN:
        log("Uzupełnij WEBAPP_URL i TOKEN na górze pliku.")
        sys.exit(1)
    try:
        u = pobierz_ustawienia()
    except Exception as e:
        log(f"BŁĄD połączenia z arkuszem: {e}")
        sys.exit(2)

    if not test and not w_godzinach(u, dt.datetime.now(STREFA)):
        return  # poza godzinami pomiarów – cicho kończymy

    try:
        # Cloudflare czasem chwilowo blokuje serwery GitHuba – do 3 prób z przerwą
        for proba in range(3):
            try:
                lokale, diag = pobierz_uber(u)
                break
            except Exception as e:
                if proba == 2:
                    raise
                log(f"Próba {proba + 1} nieudana ({str(e)[:80]}), ponawiam za {20 * (proba + 1)} s")
                time.sleep(20 * (proba + 1))
        otwarte = [l for l in lokale if l["etaMin"] is not None]
        log(f"OK: {len(lokale)} lokali, {len(otwarte)} z czasem dostawy  [{diag}]")
        if test:
            for l in lokale:
                log(f"   {l['nazwa']:<32} {l['etaTekst']:<28} {l['status']}")
        odp = wyslij(lokale)
        log(f"Zapisano w arkuszu: {odp.get('zapisano')} wierszy")
    except Exception as e:
        log(f"BŁĄD Uber: {e}")
        try:
            wyslij([], blad=str(e)[:300])
        except Exception as e2:
            log(f"BŁĄD wysyłki do arkusza: {e2}")
        sys.exit(3)


if __name__ == "__main__":
    main()
