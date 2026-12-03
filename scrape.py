#!/usr/bin/env python3
"""
Hlídač čepů – sleduje „Dnes na čepu“ ve více podnicích.

Pro každý podnik ukládá do data/<id>/:
  log.jsonl      – každý stav čepů přesně jak byl na webu (základ všeho)
  historie.csv   – každé pivo s datem naražení a dočepování (odvozeno z logu)
  aktualne.json  – aktuální nabídka
  stav.json      – kdy hlídač naposled běžel, chyby, nečinnost
a do data/podniky.json seznam podniků pro přehledovou stránku.

`python scrape.py --rebuild` přepočítá historie.csv všech podniků z logu.

Zásada: data se neztrácí kvůli parsování. Každá položka má vždy pole `raw`
s celým textem; pivovar/stupeň/% se doplní jen tam, kde to jde.
"""

import csv
import json
import os
import re
import shutil
import sys
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

# ---------- podniky ----------
# id = název složky v data/ (neměnit, jinak se historie rozdělí)
# polozky/pole = volitelný přesný výběr prvků; když selže, použijí se obecné metody
PODNIKY = [
    # interval_min = jak často podnik stahovat (výchozí 120); workflow běží každých 30 min
    {"id": "galerie", "nazev": "Galerie piva", "url": "https://www.galeriepiva.cz/", "interval_min": 30},
    # web předělaný 3. 12. 2026: <article class="tap"> – pivovar (.eyebrow), název (h3),
    # „Lager · 4,2 % ABV“ (p), stupně zvlášť (.gravity)
    {"id": "sedm", "nazev": "sedm°", "url": "https://www.sedmstupnu.cz/",
     "polozky": "#piva article.tap", "pole": [".eyebrow", "h3", "p", ".gravity"],
     "format": "pivovar|nazev|styl stupne, alc", "jen_selektor": True},
    # pivovarská pivnice – na čepu jen vlastní piva, pivovar se v textu neuvádí
    {"id": "clock", "nazev": "Pivnice Clock", "url": "https://www.pivniceclock.cz/nabidka/",
     "pivovar": "Clock"},
    # Klub malých pivovarů České Budějovice – sloupec „ČEPUJEME“, jedna položka s řádky
    # oddělenými <br>: „1. Popelín HOŘKÁ 10° sv.nef.“ (pivovar = první slovo / známý víceslovný)
    {"id": "kmpcb", "nazev": "KMP České Budějovice", "url": "https://www.kmpcb.cz/",
     "polozky": "ul.pricing:has(.price:-soup-contains('ČEPUJEME')) ul.editContent > li",
     "radky_br": True, "format": "pivovar nazev", "jen_selektor": True},
    # Klub malých pivovarů Plzeň – „Pivovar - Název, styl, 12° sv. nef., 4, 8% vol. Alc, 35 IBU“
    {"id": "kmp", "nazev": "KMP Plzeň", "url": "https://www.klubmalychpivovaru.cz/",
     "polozky": "#BeersNaCepu .name-beer:not(#BeerSlot0)"},
    # Zlatá kráva Bandaska – TV menu: pivovar | „12 PLNOTUČNÁ“ (číslo = stupně) | popis
    {"id": "zlatakrava", "nazev": "Zlatá kráva Bandaska", "url": "https://zk.vhost.cz/",
     "polozky": "tr.polozka", "pole": [".pivovar", ".nazev", ".popis"],
     "format": "pivovar|nazev|popis", "jen_selektor": True},
    # „NÁZEV – Styl (Pivovar) · abv 4,9 %“, pod nabídkou „Připraveno k naražení“
    {"id": "beerandfriends", "nazev": "Beer and Friends", "url": "https://www.beerandfriends.eu/beer-and-friends",
     "polozky": ".field-name-field-nacepu p", "format": "nazev-styl-(pivovar)"},
    # očíslované bloky „5) Název 14° styl – piv.Pivovar (Město)  0,4l  94Kč“ + odstavec s popisem
    # (obecná záloha podle obsahu by tu brala popisy jako piva, proto jen_selektor)
    {"id": "vratnice", "nazev": "Vrátnice", "url": "https://vratnice.cz/",
     "bloky": "#na-cepu p", "format": "nazev-stupen-styl-pivovar", "jen_selektor": True},
    # Webflow, záložka „Pivo“: „GLEE 11°, GLUTEN REDUCED PALE ALE“ + pivovar zvlášť
    # (na stránce jsou i zbytky šablony „FUSCE ALI“, proto jen přesný výběr)
    # Polepšovna vyřazena 29. 10. 2026 – data zůstávají v data/polepsovna/, na stránce se
    # neukazuje. Pro návrat stačí řádek odkomentovat.
    # {"id": "polepsovna", "nazev": "Polepšovna", "url": "https://www.pivnicepolepsovna.cz/",
    #  "polozky": '.w-tab-pane[data-w-tab="Pivo"] .home_2_career_item',
    #  "pole": [".heading-style-h5", ".home_2_career_top-wrapper > div:last-child"],
    #  "format": "nazev-styl|pivovar", "jen_selektor": True},
    # Automat Matuška – tabulka čepů je Google Apps Script vložený do stránky (Readymag).
    # Stahuje se přímo adresa skriptu; v odpovědi je HTML tabulky jako zakódovaný text.
    # Řádek = dvě piva vedle sebe (název, styl, °, ABV, IBU, cena + prázdný sloupec mezi).
    # Cizí piva: „PREISLER - NELSONA PILS?“ / „CLOCK: KRYSTUS“, vlastní bez pivovaru.
    {"id": "matuska-dejvice", "nazev": "Automat Matuška Dejvice",
     "url": "https://script.google.com/macros/s/AKfycbxr-NJuTt9ujr3HV01EbTPsczwLapK1ej_BzNaODyn9Jotj3iE_LzBcKvrsjbzV0kI/exec",
     "apps_script": True, "pulky": 6, "format": "matuska", "pivovar": "Matuška",
     "cesta": "hlavicky", "jen_selektor": True},
    {"id": "matuska-jzp", "nazev": "Automat Matuška JZP",
     "url": "https://script.google.com/macros/s/AKfycbwjbw54JsFO2Vt_HA8qMqidmMJyxUVEwJyGm_aVaUxD1BQdGj9gWBogD4i3ZZL8ZxBo/exec",
     "apps_script": True, "pulky": 6, "format": "matuska", "pivovar": "Matuška",
     "cesta": "hlavicky", "jen_selektor": True},
    # Pivovar Falkenštejn (Krásná Lípa) – nápojový lístek, tabulka pod nadpisem „Piva na čepu“:
    # jen vlastní piva, název + stupně + ceny za 0,5/0,3 l. Objemy a ceny se zahazují.
    {"id": "falkenstejn", "nazev": "Falkenštejn",
     "url": "https://www.pivofalkenstejn.cz/restaurace/napojovy-listek.html",
     "pivovar": "Falkenštejn", "bez_objemu": True},

    # ---- Praha, přidáno 30. 10. 2026 podle hromadného průzkumu ----
    # BeerGeek: tabulka #ONTAP, „Fehér Nyúl Good Omen“ + „Imperial Pastry Stout, 8.2% ABV, HU“
    {"id": "beergeek", "nazev": "BeerGeek Bar", "url": "https://beergeek.cz/menu/",
     "polozky": "#ONTAP tr", "pole": ["h3", "h3 + div"],
     "format": "pivovar nazev|popis", "jen_selektor": True},
    # Craft House: 27 kohoutů z Untappdu, „Unicorn Milk“ | „IPA - Milkshake“ | „Pivovar Raven / CZ“
    {"id": "crafthouse", "nazev": "Craft House", "url": "https://www.crafthouse.cz/en/",
     "polozky": ".tap-column .table-row",
     "pole": [".title-line h1", ".title-line span", ".abv", ".brewed-by"],
     "format": "nazev|styl|…|pivovar", "jen_selektor": True},
    # Nubeerbar: ChoiceQR, sekce „Dnes na čepu“, „VIK GROOVY STORM 15°“ | „NEW ZELAND NEIPA“ | „5.6%“
    {"id": "nubeerbar", "nazev": "Nubeerbar", "url": "https://nubeerbar.cz/online-menu",
     "polozky": '[data-url^="section:pivni-listek/dnes-na-cepu/"]',
     "pole": ['[class*="menuItemTitle"]', '[class*="CollapsedText_text"]', '[class*="menuLabel__"]'],
     "format": "pivovar nazev|popis", "jen_selektor": True},
    # Beer Knír: obyčejné stažení odmítá (401), proto prohlížeč; první záložka menu = na čepu
    {"id": "beerknir", "nazev": "Beer Knír", "url": "https://beerknir.cz/",
     "polozky": "#menu .bt_bb_tab_item:first-child .bt_bb_menu_item",
     "pole": [".bt_bb_menu_item_title", ".bt_bb_menu_item_description"],
     "format": "nazev|styl|…|pivovar", "cesta": "prohlizec", "jen_selektor": True},
    # Decentní dýně: „0,5L Session NEIPA 12° (Čestmír)“ – pivovar v závorce, objem na začátku
    {"id": "dcdyne", "nazev": "Decentní dýně", "url": "https://dcdyne.com/",
     "polozky": "#dnes-na-vycepu table tr", "pole": ["td:first-child"],
     "jen_s_objemem": True, "bez_duplicit": True, "format": "nazev (pivovar)", "jen_selektor": True},
    # The Beer Spot a Drinkøtéka: Untappd menu vkládané skriptem → prohlížeč, jen sekce s čepy
    {"id": "beerspot", "nazev": "The Beer Spot", "url": "https://beerspotprague.cz/beer-list/",
     "polozky": 'div.section:has(.section-name:-soup-contains("na čepu")) .menu-item',
     "pole": [".item-name span[id]", ".item-category", ".item-abv", ".brewery"],
     "format": "nazev|styl|…|pivovar", "cesta": "prohlizec", "cekat_ms": 6000, "jen_piva": True,
     "jen_selektor": True},
    {"id": "drinkoteka", "nazev": "Drinkøtéka", "url": "https://drinkoteka.cz/",
     # web předělaný 14. 11. 2026: vlastní tabule „Na čepu“ (data z Untappd), styl a % v jednom poli
     # „Pastry Gose · 8.0%“, pivovar „FR Piggy“ (vlajka jako text ve span.flag)
     "polozky": "#dk-tap-board .brow",
     "pole": [".brow__name", ".brow__style", ".brow__brewery span:not(.flag)"],
     "format": "nazev|styl|…|pivovar", "cesta": "prohlizec", "cekat_ms": 6000, "bez_duplicit": True,
     "jen_piva": True, "jen_selektor": True},

    # ---- Zlý časy a Bad Flash (ChoiceQR, obsah vzniká až v prohlížeči), přidáno 3. 11. 2026 ----
    # „Bad Flash Torpid Mind 24° Imperial Stout“ | popis | štítky („0,3l“, „9.3%“); spodní pivnice je zavřená
    {"id": "zlycasy-horni", "nazev": "Zlý časy – horní bar", "url": "https://zlycasy.eu/section:horni-bar",
     "polozky": '[data-url^="section:horni-bar/cepovana-piva"]', "pole": ['[class*="menuItemTitle"]', '[class*="CollapsedText_text"]', '[class*="menuLabelList"]'],
     "format": "pivovar nazev|popis", "cesta": "prohlizec", "cekat_ms": 4000, "jen_selektor": True},
    {"id": "zlycasy-prostredni", "nazev": "Zlý časy – prostřední bar", "url": "https://zlycasy.eu/section:prostredni-bar",
     "polozky": '[data-url^="section:prostredni-bar/cepovana-piva"]', "pole": ['[class*="menuItemTitle"]', '[class*="CollapsedText_text"]', '[class*="menuLabelList"]'],
     "format": "pivovar nazev|popis", "cesta": "prohlizec", "cekat_ms": 4000, "jen_selektor": True},
    # Bad Flash: vlastní piva jsou občas bez značky („Mini Boss“, „PODÉL PLOTU 10°“) → doplní se „Bad Flash“
    {"id": "badflash-karlin", "nazev": "Bad Flash Karlín", "url": "https://badflash-karlin.cz/section:na-cepu",
     "polozky": '[data-url^="section:na-cepu/"]', "pole": ['[class*="menuItemTitle"]', '[class*="CollapsedText_text"]', '[class*="menuLabelList"]'],
     "format": "pivovar nazev|popis", "cesta": "prohlizec", "cekat_ms": 4000, "bez_duplicit": True,
     "vlastni": {"pivovar": "Bad Flash", "piva": ["Mini Boss", "Podél plotu", "Summer Sadness", "Torpid Mind", "Fanatic", "Bikini Ale",
                          "Prostě ležák", "Citra IPL", "Mango Chilli", "Mango & Chilli", "Desítka", "Namrdávák"]}, "jen_selektor": True},
    {"id": "badflash-krymska", "nazev": "Bad Flash Krymská", "url": "https://badflash-krymska.cz/section:pivni-listek",
     "polozky": '[data-url^="section:pivni-listek/"]', "pole": ['[class*="menuItemTitle"]', '[class*="CollapsedText_text"]', '[class*="menuLabelList"]'],
     "format": "pivovar nazev|popis", "cesta": "prohlizec", "cekat_ms": 4000,
     "vlastni": {"pivovar": "Bad Flash", "piva": ["Mini Boss", "Podél plotu", "Summer Sadness", "Torpid Mind", "Fanatic", "Bikini Ale",
                          "Prostě ležák", "Citra IPL", "Mango Chilli", "Mango & Chilli", "Desítka", "Namrdávák"]}, "jen_selektor": True},
    # ---- ručně doplňované (nabídka jen na Facebooku) ----
    # Bar Na Palmě píše každý den příspěvek „Dnes na čepu“. Nestahuje se – piva se přepisují
    # ze screenshotů do napalme_rucne.txt (blok = datum + piva). „Mazák Halloween Amber Ale 9“:
    # pivovar první slovo, číslo na konci = stupně.
    {"id": "napalme", "nazev": "Bar Na Palmě", "url": "https://www.facebook.com/barnapalme/",
     "rucne": "napalme_rucne.txt", "format": "pivovar nazev stupne", "bez_duplicit": True,
     # Příspěvky z jejich Facebooku přes Apify (actor bez přihlášení, platí se za příspěvek,
     # vejde se do bezplatného kreditu). Token je v secrets jako APIFY_TOKEN; bez něj se nestahuje.
     # Volá se jen jednou za pár hodin a jen dokud dnešní příspěvek chybí – viz fb_posts().
     # Každý stažený příspěvek se ukládá do data/napalme/rss_archiv.jsonl (název z dob RSS.app)
     # a už se neztratí. Den, který je v archivu, má přednost před ručním zápisem.
     "facebook": "alfalfa~facebook-posts-scraper"},

    # ---- Vinohradský pivovar – Korunní, přidáno 17. 11. 2026 ----
    # Jen vlastní piva. Záložka „Na čepu“ v #beer: <dt>Káranská 9</dt><dt class="sub">SVĚTLÝ LEŽÁK</dt>
    # + objem a cena v <dd> (zahazují se). Stupně jen jako číslo v názvu („Vinohradská 11“).
    {"id": "vinohradsky", "nazev": "Vinohradský pivovar", "url": "https://www.vinohradskypivovar.cz/cs/korunni/",
     "polozky": '#beer .tab:has(> h3:-soup-contains("Na čepu")) dl > div', "pole": ["dt:not(.sub)", "dt.sub"],
     "format": "nazev stupne|styl", "pivovar": "Vinohradský", "jen_selektor": True},

    # ---- Beertime Pub, přidáno 17. 11. 2026 ----
    # Tabulka „BEERTIME Menu“: „KAMENICE Jedenáctka“ + „Světlý Ležák 11°, Alc. 4,7%, IBU 25“, ceny 0,3/0,5 l.
    # <tr class="polozka">: span.pivovar + span.nazev + span.popis. Degustační set (bez ° a %) vypadne.
    {"id": "beertime", "nazev": "Beertime Pub", "url": "https://www.beertime.pub/",
     "polozky": "tr.polozka", "pole": [".pivovar", ".nazev", ".popis"],
     "format": "pivovar|nazev|styl stupne, alc", "jen_piva": True, "jen_selektor": True},

    # ---- Malt Worm (Brno), přidáno 21. 11. 2026 ----
    # Elementor, jeden <article class="ecs-post-loop"> na kohout: nadpis „Nieczajna Black Swan“,
    # seznam styl / stupně / % / IBU a seznam pivovar / místo („Nieczajna/Golem“). Pivovar je
    # v nadpisu i zvlášť – z názvu se odřízne. Limonáda bez ° a % vypadne.
    {"id": "maltworm", "nazev": "Malt Worm", "url": "https://maltworm.cz/dnes-na-cepu/",
     "polozky": "article.ecs-post-loop",
     "pole": [".elementor-widget-heading", ".elementor-element-84c7c3f li:nth-of-type(1)",
              ".elementor-element-84c7c3f li:nth-of-type(2)", ".elementor-element-84c7c3f li:nth-of-type(3)",
              ".elementor-element-273d7e0 li:nth-of-type(1)"],
     "format": "nazev|styl|°|%|pivovar", "jen_piva": True, "jen_selektor": True},

    # ---- Pivovarský dům Poupě (Brno), přidáno 21. 11. 2026 ----
    # Webflow, sekce #pivo „AKTUÁLNĚ NA ČEPU“: „IPA 14% (Poupě)“ – procenta jsou tu stupně
    # (staré značení), skutečný alkohol neuvádějí. Popis piva a ceny se nečtou.
    {"id": "poupe", "nazev": "Pivovarský dům Poupě", "url": "https://www.pivovar-poupe.cz/",
     "polozky": "#pivo .piva_wrap .w-dyn-item", "pole": [".jidlo_name"],
     "format": "nazev (pivovar) %=°", "jen_selektor": True},
]

# Průzkum nových webů, které odsud nejde stáhnout ručně: hlidač jednou uloží stránku
# (obyčejně i přes prohlížeč) do data/_pruzkum/<id>/, nic nesbírá a na stránce se neukáže.
# Až bude podnik nastavený v PODNIKY, řádek odsud smaž.
PRUZKUM = [
    # {"id": "novy-podnik", "url": "https://…"},
]

ROOT = Path(__file__).parent / "data"
TZ = ZoneInfo("Europe/Prague")
HIST_COLS = ["klic", "pivovar", "nazev", "stupen", "alkohol", "styl",
             "raw", "narazeno", "docepovano", "dalsi", "odhad"]
# Zvýšit při každé změně parsování/párování → historie se při příštím běhu
# sama přepočítá z logu (log se nikdy nemění).
PARSER_VERSION = 15
FAILS_BEFORE_ERROR = 3            # tolik neúspěšných stažení po sobě se toleruje
DEFAULT_INTERVAL_MIN = 120        # podniky bez interval_min se stahují po 2 h
STALE_DAYS = 10                   # tak dlouho beze změny = podezřelé


# ---------- pomocné ----------

def norm(text: str) -> str:
    """Normalizace pro porovnání: bez diakritiky, malá písmena, jen alfanum."""
    t = unicodedata.normalize("NFKD", text)
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def warn(msg: str):
    # GitHub Actions ho zobrazí jako žlutou anotaci, lokálně jen vypíše
    print(f"::warning::{msg}")


# ---------- stažení ----------

OWN_HEADERS = {"User-Agent": "hlidac-cepu (GitHub Actions; osobní archiv)"}
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "cs-CZ,cs;q=0.9,en;q=0.8",
}
BLOCKED = {401, 403, 406, 429, 503}


def _get(url: str, headers: dict) -> requests.Response:
    r = requests.get(url, timeout=30, headers=headers)
    # platné UTF-8 je skoro jistě UTF-8; odhad podle obsahu (apparent_encoding) se u krátkých
    # českých stránek občas splete (KMPČB 13.11. jako MacRoman → „ńĆEPUJEME“)
    try:
        r.content.decode("utf-8")
        r.encoding = "utf-8"
    except UnicodeDecodeError:
        r.encoding = r.apparent_encoding or "utf-8"
    return r


def fetch_browser(url: str, p: dict | None = None) -> str:
    """Poslední možnost: skutečný prohlížeč (Playwright), když web odmítá skripty."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        if not os.getenv("GITHUB_ACTIONS"):
            raise
        # v GitHub Actions se prohlížeč doinstaluje jen tehdy, když je opravdu potřeba
        import subprocess
        print("Instaluji Playwright + Chromium (web odmítá běžné stažení)…")
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "playwright"], check=True)
        subprocess.run([sys.executable, "-m", "playwright", "install", "--with-deps", "chromium"],
                       check=True, stdout=subprocess.DEVNULL)
        from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        try:
            pg = b.new_page(locale="cs-CZ", user_agent=BROWSER_HEADERS["User-Agent"])
            wait = (p or {}).get("cekat_ms")   # menu vkládané skriptem (Untappd) se načítá déle
            try:
                resp = pg.goto(url, wait_until="networkidle" if wait else "domcontentloaded", timeout=60000)
            except Exception:
                # pomalý web (KMP Plzeň večer): stránka už často je, jen nedoběhly obrázky/skripty
                html = pg.content()
                if len(html) < 3000:
                    raise
                return html
            pg.wait_for_timeout(wait or 1500)
            if resp and resp.status >= 400:
                raise RuntimeError(f"prohlížeč dostal HTTP {resp.status}")
            return pg.content()
        finally:
            b.close()


def fetch(url: str, p: dict | None = None) -> str:
    """Stáhne stránku. Když web odmítne skript (401/403…), zkusí hlavičky prohlížeče
    a nakonec skutečný prohlížeč. Úspěšnou cestu si pamatuje v p['_cesta']."""
    p = p if p is not None else {}
    last, errs = None, []
    order = ["vlastni", "hlavicky", "prohlizec"]
    if p.get("_cesta") in ("hlavicky", "prohlizec"):  # minule vlastní hlavička neprošla
        order = order[1:]
    if p.get("cesta") == "prohlizec":                # obsah vzniká až v prohlížeči
        order = ["prohlizec"]
    for way in order:
        for _ in range(2 if way != "prohlizec" else 1):
            try:
                if way == "prohlizec":
                    html = fetch_browser(url, p)
                else:
                    r = _get(url, OWN_HEADERS if way == "vlastni" else BROWSER_HEADERS)
                    if r.status_code in BLOCKED:
                        last = f"HTTP {r.status_code} ({way})"
                        errs.append(last)
                        break                         # opakovat stejně nemá smysl → další způsob
                    r.raise_for_status()
                    html = r.text
                p["_cesta"] = way
                return html
            except ImportError:
                last = f"{last}; prohlížeč (Playwright) není nainstalovaný"
                break
            except Exception as e:                    # síť, timeout…
                last = f"{e} ({way})"
                errs.append(f"{str(e).splitlines()[0][:120]} ({way})")
    raise RuntimeError("Stránku se nepodařilo stáhnout: " + ("; ".join(errs) or str(last)))


# ---------- vytažení řádků (víc strategií, od nejpřesnější) ----------

BEER_HINT = re.compile(r"\d\s*°|\d\s*%")
PRICE = re.compile(r"^\s*\d+(?:[.,]\d+)?\s*(?:,-)?\s*(?:Kč|CZK|,-)\s*$", re.I)
NUMBERING = re.compile(r"^\s*\d{1,2}\s*[.)]\s*")
HEADING = re.compile(r"^h[1-6]$")


def strip_num(text: str) -> str:
    return NUMBERING.sub("", text).strip()


def is_junk(line: str) -> bool:
    """Prázdný kohout / oddělovač („---“, „–“, „volno“…) není pivo."""
    letters = re.findall(r"[^\W\d_]", line)
    if re.search(r"na\s+čepu|on\s+tap", line, re.I) and not re.search(r"\d", line):
        return True    # nadpis sekce („TENTO TÝDEN NA ČEPU / ON TAP THIS WEEK“)
    if re.search(r"\btap is empty\b|\bempty tap\b", line, re.I):
        return True    # „27 Tap is empty“ (Craft House)
    return len(letters) < 2 or bool(re.fullmatch(r"\s*(prázdn\w*|volno|empty|tbd)\s*", line, re.I))


UPCOMING = re.compile(r"připraveno|pripraveno|ready\s+to\s+tap|coming\s+soon|brzy\s+na\s+čepu|chystáme", re.I)


def split_upcoming(lines: list[str]) -> tuple[list[str], list[str]]:
    """Odřízne seznam „Připraveno k naražení“ – ten ještě neteče."""
    for i, l in enumerate(lines):
        if UPCOMING.search(l) and not re.search(r"\d\s*[°%]", l):
            return lines[:i], lines[i + 1:]
    return lines, []


def looks_like_beers(lines: list[str]) -> bool:
    """Pojistka proti nesmyslům (menu, sociální sítě): aspoň polovina řádků
    musí mít stupeň nebo procenta. Jedna položka bez čísel nevadí."""
    hits = sum(1 for l in lines if BEER_HINT.search(l))
    if any(len(re.findall(r"\d\s*°", l)) > 2 for l in lines):
        return False   # víc piv slepených do jednoho řádku – špatně vytaženo
    return hits >= 1 and hits >= len(lines) / 2


def lines_after_heading(h) -> list[str]:
    """Text všech bloků za nadpisem až po další nadpis (odstavce i seznamy)."""
    out = []
    for el in h.find_next_siblings():
        if HEADING.match(el.name or "") or el.find(HEADING):
            break
        lis = el.find_all("li")
        trs = [tr for tr in el.find_all("tr") if tr.find("td")]
        if trs:
            texts = [row_text(tr) for tr in trs]
        elif lis:
            texts = [li.get_text(" ") for li in lis]
        else:
            texts = [el.get_text(" ")]
        for t in texts:
            t = strip_num(clean(t))
            if t:
                out.append(t)
    return out


def row_text(tr) -> str:
    """Řádek tabulky bez buněk s cenou (změna ceny není změna piva)."""
    cells = [clean(td.get_text(" ")) for td in tr.find_all("td")]
    return " | ".join(c for c in cells if c and not PRICE.match(c))


def by_selector(soup, p) -> list[str]:
    if not p.get("polozky"):
        return []
    lines = []
    for el in soup.select(p["polozky"]):
        if p.get("radky_br"):                 # víc piv v jednom prvku, řádky odděluje <br>
            for br in el.find_all("br"):
                br.replace_with("\n")
            for t in el.get_text().split("\n"):
                t = strip_num(clean(t))
                if t:
                    lines.append(t)
            continue
        parts = []
        for sel in p.get("pole", []):
            f = el.select_one(sel)
            if f and clean(f.get_text(" ")):
                parts.append(clean(f.get_text(" ")))
        t = strip_num(" | ".join(parts) if parts else clean(el.get_text(" ")))
        if t:
            lines.append(t)
    return lines


BLOCK_HEAD = re.compile(r"^\s*\d{1,2}\s*\)\s*")
VOLUME_TAIL = re.compile(r"\s+\d+(?:[.,]\d+)?\s*l\b.*$", re.I)       # „0,5l / 0,3l 59Kč / 49Kč“
ABV_DESC = re.compile(r"(?:ABV|Alc|Alk|alkoholu)\.?\s*:?\s*(\d{1,2}(?:[.,]\d{1,2})?)\s*%", re.I)


def by_blocks(soup, sel: str) -> list[str]:
    """Očíslovaná hlavička piva + první odstavec pod ní (popis), z něj jen % alkoholu."""
    items, cur = [], None
    for el in soup.select(sel):
        t = clean(el.get_text(" "))
        if not t:
            continue
        if BLOCK_HEAD.match(t):
            cur = {"h": VOLUME_TAIL.sub("", BLOCK_HEAD.sub("", t)).strip(), "d": ""}
            items.append(cur)
        elif cur is not None and not cur["d"]:
            cur["d"] = t
    out = []
    for it in items:
        m = ABV_DESC.search(it["d"])
        out.append(it["h"] + (f" · ABV {m.group(1)} %" if m else ""))
    return out


def _js_unescape(s: str) -> str:
    def r(m):
        c = m.group(1)
        if c[0] in "xu" and len(c) > 1:
            return chr(int(c[1:], 16))
        return {"n": "\n", "t": "\t", "r": "\r"}.get(c, c)
    return re.sub(r"\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)", r, s, flags=re.S)


def apps_script_html(page: str) -> str:
    """Google Apps Script (…/exec) posílá HTML aplikace jako text v JavaScriptu
    („userHtml“), zakódovaný dvakrát (JS řetězec + JSON). Vrátí ho jako obyčejné HTML."""
    i = page.find("userHtml\\x22")
    if i < 0:
        i = page.find('userHtml"')
        if i < 0:
            return ""
        txt = page[i:]
    else:
        txt = _js_unescape(page[i:i + 500000])
    k = txt.find(":", len("userHtml")) + 1
    html, _ = json.JSONDecoder().raw_decode(txt[k:].lstrip())
    return html


def by_halves(soup, n: int) -> list[str]:
    """Řádek tabulky se dvěma pivy vedle sebe: skupiny po n buňkách oddělené prázdným sloupcem.
    Bere se název, styl, stupeň a ABV (cena a IBU ne – změna ceny není změna piva)."""
    out = []
    for tr in soup.select("table tr"):
        cells = [clean(td.get_text(" ")) for td in tr.find_all(["td", "th"])]
        i = 0
        while i + n <= len(cells):
            ch = cells[i:i + n]
            if ch[0]:                                     # prázdný kohout / záhlaví = bez názvu
                out.append(" | ".join(ch[:4]))
            i += n + 1
    return out


def extract_lines(html: str, p: dict) -> tuple[list[str], str]:
    lines, method = _extract(html, p)
    if p.get("bez_objemu"):          # „Světák 11° | 0,5 l | 0,3 l“ → „Světák 11°“
        lines = [clean(re.sub(r"\s*\|?\s*\b\d+(?:[.,]\d+)?\s*l\b\.?|\s*\|\s*(?=\||$)", " ", l)).strip(" |")
                 for l in lines]
    if p.get("bez_objemu") or p.get("bez_duplicit"):
        lines = list(dict.fromkeys(lines))   # stejné pivo vícekrát (0,5 l i 0,3 l, kopie menu) = jedno
    if p.get("vlastni"):             # vlastní pivo bez značky → doplnit pivovar podniku
        v = p["vlastni"]
        known = [norm(x) for x in v["piva"]]
        lines = [l if norm(l).startswith(norm(v["pivovar"])) or not any(norm(l).startswith(k) for k in known)
                 else f'{v["pivovar"]} {l}' for l in lines]
    if p.get("jen_piva"):            # „BEER TASTING SET“ apod. – bez stupňů i procent to není pivo
        lines = [l for l in lines if BEER_HINT.search(l)]
    if p.get("jen_s_objemem"):       # „0,5L Session NEIPA 12° (Čestmír)“ – jiné řádky tabulky nejsou piva
        lines = [re.sub(r"^\s*\d+[.,]\d+\s*l\b\s*", "", l, flags=re.I) for l in lines
                 if re.match(r"^\s*\d+[.,]\d+\s*l\b", l, re.I) and not re.search(r"pet|lahv", l, re.I)]
        if p.get("bez_duplicit"):
            lines = list(dict.fromkeys(lines))
    return [l for l in lines if not is_junk(l)], method


def _extract(html: str, p: dict) -> tuple[list[str], str]:
    if p.get("apps_script"):
        html = apps_script_html(html)
        if not html:
            return [], "nic"
    soup = BeautifulSoup(html, "html.parser")

    # 0) přesný výběr nastavený pro podnik
    if p.get("pulky"):
        lines = by_halves(soup, p["pulky"])
        if lines and looks_like_beers(lines):
            return lines, "selektor"
    if p.get("bloky"):
        for sel in (p["bloky"], "p"):
            lines = by_blocks(soup, sel)
            if lines and looks_like_beers(lines):
                return lines, "bloky"
    lines = by_selector(soup, p)
    if lines and (looks_like_beers(lines) or
                  (p.get("jen_selektor") and not any(len(l) > 300 for l in lines))):
        return lines, "selektor"
    if p.get("jen_selektor"):
        return [], "nic"

    # 1) nadpis obsahující „na čepu“ → bloky pod ním do dalšího nadpisu
    #    (nadpis bývá zabalený v divech, proto se hledá i o pár úrovní výš)
    for h in soup.find_all(re.compile(r"^h[1-6]$|^p$|^strong$")):
        if "na cepu" in norm(h.get_text()) and len(h.get_text()) < 40:
            anchor = h
            for _ in range(5):
                if anchor is None:
                    break
                if anchor.find_next_sibling():
                    lines = lines_after_heading(anchor)
                    if lines and looks_like_beers(lines):
                        return lines, "nadpis"
                anchor = anchor.parent

    # 2) celá stránka: odstavce/položky, které vypadají jako piva (°, %)
    lines = []
    for el in soup.find_all(["p", "li"]):
        if el.find(["p", "li"]):
            continue  # jen „listové“ bloky, ať se text nezdvojuje
        t = strip_num(clean(el.get_text(" ")))
        if t and BEER_HINT.search(t) and len(t) < 300 and t not in lines:
            lines.append(t)
    if lines:
        return lines, "podle-obsahu"

    return [], "nic"


# ---------- rozparsování jedné položky (vše volitelné) ----------

SEP = re.compile(r"\s+[–—-]\s+|\s*[–—]\s*|(?<=[^\W\d_])-\s+")   # „Obora- ale ne“ = pivovar Obora
COLON = re.compile(r"^([^\d:]{2,30}):\s+(.+)$")      # „PINTA: El Bandido 12°…“
# „… //NEXT// další pivo“ – poznámka, co poteče potom; do údajů piva nepatří
DEC_SPACE = re.compile(r"(\d),\s+(\d{1,2})(?=\s*%)")   # „4, 8%“ → „4,8%“
STYLE_NOISE = re.compile(r"\b\d+\s*IBU\b|\bvol\.?(?:\s*alc\.?)?|\b(?:sv|tm|pol|polotm|nef|filtr)\.(?=\s|,|$)", re.I)
NEXT_RE = re.compile(r"\s*/{1,3}\s*(?:next|další|dalsi|následuje|nasleduje|pak|potom)\s*:?\s*/{0,3}\s*", re.I)
NUM = r"(\d{1,2}(?:[.,]\d{1,2})?)"
DEG = re.compile(NUM + r"\s*°")
ABV_LABEL = re.compile(r"(?:ABV|alk\.?|alkohol)\s*:?\s*" + NUM + r"\s*%", re.I)
PCT = re.compile(NUM + r"\s*%")


PAREN = re.compile(r"^(.*?)\s*\(([^()]*)\)\s*$")


# pivovary o více slovech pro formát „Pivovar Název 12° styl“ (jinak = první slovo)
MULTI_BREWERIES = [
    "Zlatá kráva", "Černý potoka", "Nachmelená opice", "Hubertus Kácov", "Plzeňský bandita",
    "Kynšperský zajíc", "Hoppy Dog", "Němý medvěd", "The Barn", "Lucky Bastard", "Beer Geek",
    "Dva kohouti", "Černá hora", "Nová Paka", "Velké Popovice", "Pivovarský dvůr", "Bad Flash",
    "Hostomický ječmínek", "Magic Road", "Mad Scientist", "To Øl",
    "Svatý Norbert", "U Fleků", "Kamenice nad Lipou", "Starý Plzenec", "Velký Rybník",
    "Fehér Nyúl", "Pioneer Beer", "Vinohradský pivovar", "The Kernel", "Krkonošský medvěd",
    "Hradecký klenot", "Malt Worm", "Wild Creatures", "Vault City", "Garage Beer", "Tátův sad",
    "Opatovický poklad", "Lomnické pivo", "Orca Brau & Monnik",
]
_MULTI_N = sorted((norm(b) for b in MULTI_BREWERIES if " " in b), key=len, reverse=True)
KMP_NOISE = re.compile(r"\b(?:sv|svě?tl|tm|tmav|polotm|pol|nef|nefiltr|filtr)\.", re.I)


def _split_one(text: str) -> tuple[str, str]:
    words = text.split()
    if not words:
        return "", ""
    n = norm(text)
    for b in _MULTI_N:
        if n == b or n.startswith(b + " "):
            k = next(i for i in range(1, len(words) + 1) if norm(" ".join(words[:i])) == b)
            return " ".join(words[:k]), " ".join(words[k:])
    k = 2 if norm(words[0]) in ("pivovar", "minipivovar") and len(words) > 2 else 1
    return " ".join(words[:k]), " ".join(words[k:])


def split_brewery(text: str) -> tuple[str, str]:
    """„Zlatá kráva Farm APA 11°“ → („Zlatá kráva“, „Farm APA 11°“); jinak první slovo.
    „Pivovar X …“ bere i další slovo. Kolaborace přes lomítko („Barn/ Čestmír Angel of Haze“,
    „SQBRU/ Černý potoka/ Sibeeria No signal…“) → („Barn/Čestmír“, „Angel of Haze“)."""
    parts, rest = [], re.sub(r"\s*/\s*", " / ", text.strip())
    while len(parts) < 5:
        b, tail = _split_one(rest)
        parts.append(b)
        if not tail.startswith("/ "):
            break
        rest = tail[2:]
    if len(parts) == 1:
        return _split_one(text)
    return "/".join(parts), tail


FLAGS = re.compile("[\U0001F1E6-\U0001F1FF\U0001F3F4\U000E0020-\U000E007F]")
NSB = re.compile(r"^(?P<nazev>.+?)\s+[–—-]\s+(?P<styl>.*?)\s*\((?P<pivovar>[^()]+)\)\s*(?P<rest>.*)$")


# slova, ze kterých se skládá název stylu („Bezlepková Australská Session IPA“, „světlý ležák“)
STYLE_WORDS = set(norm("""ipa neipa dipa tipa ipl apa ale pale amber session sour gose imperial cold west coast
    double triple milkshake pastry pilsner pils lager ležák lezak světlý svetly tmavý polotmavý výčepní
    bezlepkový bezlepková bezlepkove australská american americká hazy juicy czech fresh hop dunkel stout
    porter weizen wheat saison brut red black rye nealko alkohol free fruit fruited smoothie bock
    india new england zealand belgian tripel dubbel quad barleywine radler berliner weisse
    california common""").split())


def parse_item(raw: str, quiet: bool = False, default_brewery: str = "", fmt: str = "") -> dict:
    out = {"raw": raw, "pivovar": "", "nazev": "", "stupen": "",
           "alkohol": "", "styl": "", "dalsi": ""}
    main = raw
    nx = NEXT_RE.split(raw, maxsplit=1)
    if len(nx) == 2:
        main, out["dalsi"] = nx[0].strip(), nx[1].strip()
    main = re.sub(r"^\s*(?:->|→|»|>)\s*", "", main)   # „-> Kamenice nad Lipou JANTAR“ (šipka = nově naraženo)
    styl_z_nazvu = fmt == "pivovar nazev stupne"
    if styl_z_nazvu:                                  # „Zichovec Pšenice 12“ – holé číslo na konci = stupně
        main = re.sub(r"\s(\d{1,2}(?:[.,]\d)?)\s*$", r" \1°", main)
        fmt = "pivovar nazev"
    main = re.sub(r"\s*(?:<-|[←⬅])\s*", " ", main).strip()  # „NOZIB <-, Oak Aged…“ (šipka = značka obsluhy)
    out["main"] = main
    main = DEC_SPACE.sub(r"\1,\2", main)
    rest = main

    if fmt == "pivovar|nazev|popis" and " | " in main:
        parts = [x.strip() for x in main.split(" | ")]
        out["pivovar"], out["nazev"] = parts[0], parts[1] if len(parts) > 1 else ""
        m = re.match(r"^(\d{1,2}(?:[.,]\d)?)\s*°?\s+(.+)$", out["nazev"])
        if m:                                   # „12 PLNOTUČNÁ“ → 12°, Plnotučná
            out["stupen"], out["nazev"] = m.group(1).replace(",", "."), m.group(2)
        popis = parts[2] if len(parts) > 2 else ""
        # styl = první věta popisu (ne „7. varianta…“), zkrácená na celé slovo
        st = re.split(r"(?<=\w{3}[.!?])\s", popis, maxsplit=1)[0].rstrip(".")
        out["styl"] = st if len(st) <= 90 else st[:90].rsplit(" ", 1)[0].rstrip(",") + "…"
        a = ABV_LABEL.search(popis)
        if a:
            out["alkohol"] = a.group(1).replace(",", ".")
        return out

    if fmt == "pivovar|nazev|styl stupne, alc" and " | " in main \
            and not re.match(r"^[^|]+ \| \d{1,2}(?:[.,]\d)?\s*%\s*\|", main):   # starý sedm°: „Blud - Černota | 11% | …“
        # „KAMENICE | Jedenáctka | Světlý Ležák 11°, Alc. 4,7%, IBU 25“ (Beertime)
        # „Preisler × Sedm° × CHIŽ | Problém trpaslíků v mlze | Hazy IPA · 6,2 % ABV | 13°“ (sedm°)
        parts = [x.strip() for x in main.split(" | ")] + ["", ""]
        out["pivovar"], out["nazev"], popis = parts[0].replace(" × ", " x "), parts[1], " ".join(parts[2:]).strip()
        d = DEG.search(popis)
        if d:
            out["stupen"] = d.group(1).replace(",", ".")
        a = re.search(r"\b(?:Alc|All)\.?\s*(\d+(?:[.,]\d+)?)\s*%", popis, re.I) or re.search(NUM + r"\s*%", popis)
        if a:
            out["alkohol"] = a.group(1).replace(",", ".")
        out["styl"] = clean(re.split(r"\s*\d+(?:[.,]\d+)?\s*[°%]|,\s*(?:Alc|All|IBU)\b", popis, flags=re.I)[0]).strip(" ,·")
        return out

    if fmt == "nazev|styl|°|%|pivovar" and " | " in main:
        # „Nieczajna Black Swan | Wild Imperial Stout | 24° | 10,5% | Nieczajna/Golem“ (Malt Worm)
        parts = [x.strip() for x in main.split(" | ")]
        name, rest = parts[0], parts[1:]
        brew = rest.pop() if rest and not re.search(r"\d\s*[°%]|^[°%]$", rest[-1]) else ""
        for x in rest:
            d, a = DEG.search(x), re.search(NUM + r"\s*%", x)
            if d and not out["stupen"]:
                out["stupen"] = d.group(1).replace(",", ".")
            elif a and not out["alkohol"]:
                out["alkohol"] = a.group(1).replace(",", ".")
            elif not re.search(r"\d|^[°%]$", x) and not out["styl"]:
                out["styl"] = clean(x)
        dn = DEG.search(name)                        # „Gosebumps … edition 14°“
        if dn:
            name = name[:dn.start()].strip()
        # pivovar je i na začátku názvu („Barn Gosebumps“ / „The Barn Beer Co.“) → odříznout
        w, bn = name.split(), " " + norm(brew.replace("/", " ")) + " "
        for k in range(min(3, len(w) - 1), 0, -1):
            if " " + norm(" ".join(w[:k])) + " " in bn:
                name = " ".join(w[k:])
                break
        out["pivovar"], out["nazev"] = brew or default_brewery, clean(name)
        return out

    if fmt == "matuska" and " | " in main:
        parts = [x.strip() for x in main.split(" | ")]
        name = parts[0]
        m = re.match(r"^(.+?)\s*(?::\s*|\s[-–]\s*|[-–]\s+)(.+)$", name)
        if m:                                   # „PREISLER - NELSONA PILS?“, „CLOCK: KRYSTUS“
            out["pivovar"], out["nazev"] = m.group(1).strip(), m.group(2).strip()
        else:
            out["pivovar"], out["nazev"] = default_brewery, name
        out["styl"] = parts[1] if len(parts) > 1 else ""
        d = DEG.search(parts[2]) if len(parts) > 2 else None
        a = PCT.search(parts[3]) if len(parts) > 3 else None
        if d:
            out["stupen"] = d.group(1).replace(",", ".")
        if a:
            out["alkohol"] = a.group(1).replace(",", ".")
        return out

    if fmt == "pivovar nazev|popis":
        # „Fehér Nyúl/Metalhead Down In A Hole | Double IPA, 8.5% ABV, HU“ (BeerGeek)
        # „VIK GROOVY STORM 15° | NEW ZELAND NEIPA | 5.6%“ (Nubeerbar)
        title, _, desc = main.partition(" | ")
        title = re.sub(r"(\d)\s*'(?=\s|$)", r"\1°", title)          # „STUPICKÁ 12'“ = 12°
        desc = re.sub(r"\b\d+[.,]\d+\s*l\b", " ", desc, flags=re.I)  # štítek „0,3l“ není údaj o pivu
        m = re.match(r"^([^\s/]+(?:\s[^\s/]+)?)/(.+)$", title)
        if m and len(m.group(1).split()) <= 2:              # kolaborace „A/B …“
            b2, rest = split_brewery(m.group(2))
            out["pivovar"], name = f"{m.group(1)} & {b2}", rest
        else:
            out["pivovar"], name = split_brewery(title)
        d = DEG.search(title) or DEG.search(desc)
        if d:
            out["stupen"] = d.group(1).replace(",", ".")
        dn = DEG.search(name)
        out["nazev"] = clean((name[:dn.start()] + name[dn.end():]) if dn else name).strip(" ,-–")
        a = ABV_LABEL.search(desc) or re.search(NUM + r"\s*%", desc)
        if a:
            out["alkohol"] = a.group(1).replace(",", ".")
        # „Imperial stout 10,5%“ – desetinná čárka není oddělovač, procenta do stylu nepatří
        bits = [re.sub(r"\s*\d+(?:[.,]\d+)?\s*%.*$", "", x).strip()
                for x in re.split(r"\s*\|\s*|,\s+", desc)]
        out["styl"] = next((x for x in bits if x and not re.search(r"\d\s*[%°]|ABV", x)
                            and not re.fullmatch(r"[A-Z]{2}", x)), "")
        if not out["pivovar"] and default_brewery:
            out["pivovar"] = default_brewery
        return out

    if fmt == "nazev|styl|…|pivovar":
        # „Unicorn Milk | IPA - Milkshake | 5.5% ABV | Pivovar Raven / CZ“ (Craft House, Untappd)
        # „Česká moucha 11° | Světlý ležák | 11° | 4.5% | Pivovar Moucha“ (Beer Knír)
        parts = [x.strip() for x in main.split(" | ") if x.strip()]
        name = parts[0] if parts else ""
        brew = parts[-1] if len(parts) > 2 and not re.search(r"\d\s*[°%]", parts[-1]) else ""
        mid = parts[1:-1] if brew else parts[1:]
        # „Pastry Gose · 8.0%“ (Drinkøtéka): oddělit jen % na konci, „Strata · Mosaic“ zůstává ve stylu
        split = []
        for x in mid:
            m = re.match(r"(.*?)\s+·\s+(\d+(?:[.,]\d+)?\s*%)$", x)
            split += [m.group(1), m.group(2)] if m else [x]
        mid = split
        brew = re.sub(r"\s*/\s*[A-Z]{0,3}\s*$", "", FLAGS.sub("", brew)).strip()   # „🇨🇿…“, „/ CZ“
        brew = re.sub(r"^(?:pivovar|minipivovar)\s+", "", brew, flags=re.I)
        brew = re.sub(r"\s+(?:brewery|brewing(?: co\.?| company)?)$", "", brew, flags=re.I)
        out["pivovar"] = brew or default_brewery
        rest = " ".join(mid)
        d = DEG.search(name) or DEG.search(rest)
        if d:
            out["stupen"] = d.group(1).replace(",", ".")
        dn = DEG.search(name)
        out["nazev"] = clean((name[:dn.start()] + name[dn.end():]) if dn else name).strip(" ,")
        a = ABV_LABEL.search(rest) or PCT.search(rest)
        if a:
            out["alkohol"] = a.group(1).replace(",", ".")
        out["styl"] = next((x for x in mid if not re.search(r"\d", x)), "")
        return out

    if fmt == "nazev stupne|styl":
        # „Vinohradská 11 | světlý ležák“, „Seaman | Gose“ (Vinohradský pivovar – jen vlastní piva)
        name, _, styl = main.partition(" | ")
        out["pivovar"] = default_brewery
        out["nazev"] = clean(name)
        d = re.search(r"\s(\d{1,2}(?:[.,]\d)?)\s*°?$", name)
        if d and 6 <= float(d.group(1).replace(",", ".")) <= 30:
            out["stupen"] = d.group(1).replace(",", ".")
        out["styl"] = clean(styl)
        return out

    if fmt == "nazev (pivovar) %=°":                 # „IPA 14% (Poupě)“ = 14°
        main = re.sub(r"(\d{1,2}(?:[.,]\d)?)\s*%", r"\1°", main)
        # text za stupni je příchuť, ne styl: „Gose 10% - Ostružina“ → název „Gose Ostružina“
        main = re.sub(r"^(.*?)\s*(\d{1,2}(?:[.,]\d)?°)\s*[,\-–]?\s*([^()]*?)\s*(\([^()]+\))\s*$", r"\1 \3 \2 \4", main)
        fmt = "nazev (pivovar)"

    if fmt == "nazev (pivovar)":
        # „Session NEIPA 12° (Čestmír)“, „300 Kurven 10° - výčepní (Jungberg)“
        m = re.match(r"^(.*?)\s*\(([^()]+)\)\s*$", main)
        body, brew = (m.group(1), m.group(2)) if m else (main, "")
        out["pivovar"] = re.sub(r"^(?:pivovar|minipivovar)\s+", "", brew.strip(), flags=re.I) or default_brewery
        d = DEG.search(body)
        if d:
            out["stupen"] = d.group(1).replace(",", ".")
            out["nazev"] = body[:d.start()].strip(" ,-")
            out["styl"] = body[d.end():].strip(" ,-–")
        else:
            out["nazev"] = re.sub(r"^nealko\s*-?\s*", "", body, flags=re.I).strip(" -")
            if re.match(r"^nealko", body, re.I):
                out["styl"] = "Nealko"
        a = PCT.search(body)
        if a:
            out["alkohol"] = a.group(1).replace(",", ".")
        return out

    if fmt == "nazev-styl|pivovar" and " | " in main:
        left, _, brew = main.rpartition(" | ")
        out["pivovar"] = brew.strip()
        d = DEG.search(left)
        if d:
            out["stupen"] = d.group(1).replace(",", ".")
            out["nazev"] = left[:d.start()].strip(" ,")
            out["styl"] = left[d.end():].strip(" ,")
        else:
            nm, _, st = left.partition(",")
            out["nazev"], out["styl"] = nm.strip(" ,"), st.strip(" ,")
        a = ABV_LABEL.search(left) or PCT.search(left)
        if a:
            out["alkohol"] = a.group(1).replace(",", ".")
        return out

    if fmt == "nazev-stupen-styl-pivovar":
        core, _, tail = main.partition(" · ")
        seps = list(re.finditer(r"\s*[–—]\s*|\s+-\s+", core))
        if seps:
            left, right = core[:seps[-1].start()], core[seps[-1].end():]
            brew = re.sub(r"^(?:pivovar|pivov\.|piv\.|p\.)\s*", "", right.strip(), flags=re.I)
            out["pivovar"] = re.sub(r"\s*\([^)]*\)\s*$", "", brew).strip()
            d = DEG.search(left)
            if d:
                out["stupen"] = d.group(1).replace(",", ".")
                out["nazev"] = left[:d.start()].strip(" ,")
                out["styl"] = left[d.end():].strip(" ,")
            else:
                out["nazev"] = left.strip()
            # „Vrátnice 10°“ a „Vrátnice 11°“ – stejný název jako pivovar, rozliší je stupeň
            if out["stupen"] and (not out["nazev"] or norm(out["nazev"]) == norm(out["pivovar"])):
                out["nazev"] = f"{out['nazev']} {out['stupen'].replace('.', ',')}°".strip()
            a = ABV_LABEL.search(tail) or PCT.search(tail)
            if a:
                out["alkohol"] = a.group(1).replace(",", ".")
            if not out["pivovar"] and default_brewery:
                out["pivovar"] = default_brewery
            return out

    if fmt == "nazev-styl-(pivovar)":
        m = NSB.match(main)
        if m:
            out["pivovar"], out["nazev"] = m["pivovar"].strip(), m["nazev"].strip()
            out["styl"] = m["styl"].strip(" ,·|")
            d, a = DEG.search(m["rest"]), ABV_LABEL.search(m["rest"]) or PCT.search(m["rest"])
            if d:
                out["stupen"] = d.group(1).replace(",", ".")
            if a:
                out["alkohol"] = a.group(1).replace(",", ".")
            if not out["pivovar"] and default_brewery:
                out["pivovar"] = default_brewery
            if not (out["stupen"] or out["alkohol"]) and not quiet:
                warn(f"Neúplně rozparsováno (stupeň i %): {main}")
            return out

    parts = SEP.split(main, maxsplit=1)
    if fmt == "pivovar nazev":
        out["pivovar"], rest = split_brewery(main)
        rest = re.sub(r"(?<=%)\s*(?:Alc|Alk|vol)\.?", " ", KMP_NOISE.sub(" ", rest), flags=re.I)
        rest = clean(rest)
        if not BEER_HINT.search(rest):
            m = re.match(r"^(.*?)\s+(nealko|alkohol free|0[,.]0)\s*$", rest, re.I)
            if m:                                  # „NYKOLA Grep NEALKO“
                out["nazev"], out["styl"] = m.group(1), "Nealko"
                return out
    elif len(parts) == 2:
        out["pivovar"], rest = parts[0].strip(" |"), parts[1].strip()
        # „CHROUST – SIBEERIA – Modus“ = kolaborace: druhý pivovar VELKÝMI před další pomlčkou
        more = SEP.split(rest, maxsplit=1)
        if (len(more) == 2 and out["pivovar"].isupper() and more[0].strip().isupper()
                and len(more[0].split()) <= 3 and not BEER_HINT.search(more[0])):
            out["pivovar"] = out["pivovar"] + " & " + more[0].strip()
            rest = more[1].strip()
    else:
        m = COLON.match(main)
        if m:
            out["pivovar"], rest = m.group(1).strip(), m.group(2).strip()

    d = DEG.search(rest)
    a = ABV_LABEL.search(rest)
    if a:
        # „11% | Lager, ABV 4,6%“ – procento bez ABV je ve skutečnosti stupeň
        if not d:
            d = next((m for m in PCT.finditer(rest)
                      if m.end() <= a.start() or m.start() >= a.end()), None)
            if d and float(d.group(1).replace(",", ".")) < 7:
                d = None
    else:
        a = PCT.search(rest)
    if d:
        out["stupen"] = d.group(1).replace(",", ".")
    if a:
        out["alkohol"] = a.group(1).replace(",", ".")

    marks = sorted((m for m in (d, a) if m), key=lambda m: m.start())
    if marks:
        out["nazev"] = rest[:marks[0].start()].strip(" |/,-")
        pieces, pos = [], marks[0].start()
        for m in marks:
            pieces.append(rest[pos:m.start()])
            pos = m.end()
        pieces.append(rest[pos:])
        out["styl"] = " ".join(x.strip(" |/,-") for x in pieces if x.strip(" |/,-"))
        if not out["nazev"] and out["styl"]:
            # „10° Hektor (Výčepní)“ – stupeň na začátku, styl v závorce
            m = PAREN.match(out["styl"])
            out["nazev"], out["styl"] = (m.group(1), m.group(2)) if m and m.group(1) \
                else (out["styl"], "")
    else:
        m = PAREN.match(rest.strip(" |"))
        if m and m.group(1):
            out["nazev"], out["styl"] = m.group(1).strip(" |"), m.group(2)
        else:
            out["nazev"] = rest.strip(" |")  # bez čísel – celý zbytek je název

    # „Název, styl, …“ – styl je za první čárkou názvu
    if ", " in out["nazev"]:
        out["nazev"], extra = out["nazev"].split(", ", 1)
        out["nazev"] = out["nazev"].strip()
        out["styl"] = ", ".join(x for x in (extra.strip(" ,"), out["styl"]) if x)
    if out["styl"]:
        st = STYLE_NOISE.sub(" ", out["styl"])
        st = re.sub(r"\s*,\s*(?:,\s*)+", ", ", re.sub(r"\s+", " ", st))
        out["styl"] = st.strip(" ,|/-")

    if fmt == "pivovar nazev" and not out["nazev"] and out["pivovar"]:
        # „Kynšperský ZAJÍC 12°“, „Únětice 10“ – značka je i název; stupně ho odliší (10 vs. 12)
        out["nazev"] = f'{out["pivovar"]} {out["stupen"].replace(".", ",")}°' if out["stupen"] else out["pivovar"]
    if fmt == "pivovar nazev" and not out["styl"]:
        m = re.search(r"ležák|výčepní|polotmav|tmav|pšeni", out["nazev"], re.I)
        if m:                                      # „Habakuk ležák 11° sv.nef.“
            out["styl"] = {"ležák": "Ležák", "výčepní": "Výčepní",
                           "polotmav": "Polotmavé", "tmav": "Tmavé", "pšeni": "Pšeničné"
                           }[m.group(0).lower()]

    if styl_z_nazvu:
        # „Halloween Amber Ale“ → název Halloween, styl Amber Ale: konec názvu ze slov stylu
        words = out["nazev"].split()
        k = len(words)
        while k > 1 and norm(words[k - 1]) in STYLE_WORDS:
            k -= 1
        if k < len(words):
            out["nazev"], out["styl"] = " ".join(words[:k]), " ".join(words[k:])

    if not out["pivovar"] and default_brewery:
        out["pivovar"] = default_brewery

    missing = [k for k in ("pivovar", "nazev") if not out[k]]
    if not (out["stupen"] or out["alkohol"]):
        missing.append("stupeň i %")
    if missing and not quiet:
        warn(f"Neúplně rozparsováno ({', '.join(missing)}): {main}")
    return out


# ---------- soubory ----------

def load_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_if_changed(p: Path, text: str):
    if not p.exists() or p.read_text(encoding="utf-8") != text:
        p.write_text(text, encoding="utf-8")


class Store:
    """Soubory jednoho podniku v data/<id>/."""

    def __init__(self, pid: str):
        self.dir = ROOT / pid
        self.hist = self.dir / "historie.csv"
        self.log = self.dir / "log.jsonl"
        self.stav = self.dir / "stav.json"

    def load_history(self) -> list[dict]:
        if not self.hist.exists():
            return []
        with self.hist.open(encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))

    def save_history(self, rows: list[dict]):
        with self.hist.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=HIST_COLS, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)

    def read_log(self) -> list[dict]:
        if not self.log.exists():
            return []
        out = []
        for line in self.log.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                warn(f"Poškozený řádek v logu přeskočen: {line[:80]}")
        return out

    def append_log(self, entry: dict):
        with self.log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def seed_log_from_history(self, hist: list[dict]):
        """Starší historie vznikla bez logu – zrekonstruuje z ní jednotlivé stavy."""
        times = sorted({t for r in hist for t in (r["narazeno"], r["docepovano"]) if t})
        for t in times:
            lines = [r["raw"] for r in hist
                     if r["narazeno"] <= t and (not r["docepovano"] or r["docepovano"] > t)]
            self.append_log({"cas": t, "radky": lines, "metoda": "rekonstrukce"})


def migrate_old_layout():
    """Původní verze ukládala Galerii přímo do data/ – přesune ji do data/galerie/."""
    target = ROOT / "galerie"
    old = [ROOT / n for n in ("historie.csv", "log.jsonl", "stav.json", "aktualne.json",
                              "posledni_chyba.html")]
    if any(p.exists() for p in old) and not (target / "historie.csv").exists():
        target.mkdir(parents=True, exist_ok=True)
        for p in old:
            if p.exists():
                shutil.move(str(p), target / p.name)
        print("Data Galerie piva přesunuta do data/galerie/.")
    (ROOT / "surove.txt").unlink(missing_ok=True)


# ---------- párování piv ----------

def beer_key(b: dict) -> str:
    if b["pivovar"] and b["nazev"]:
        return norm(b["pivovar"]) + "|" + norm(b["nazev"])
    return norm(b["raw"])


def ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def similar_brewery(a: str, b: str) -> bool:
    """„ONE HOPE“ = „HOPE“, „SKJUBRU & X“ = „SKJUBRU“, překlep v názvu."""
    if not a or not b or ratio(a, b) >= 0.7:
        return True
    ta, tb = set(a.split()), set(b.split())
    return ta <= tb or tb <= ta


def main_text(row: dict) -> str:
    return norm(NEXT_RE.split(row["raw"], maxsplit=1)[0])


def same_beer(row: dict, b: dict) -> bool:
    """Je nový řádek z webu totéž pivo jako řádek, který je v historii na čepu?"""
    if row["klic"] == b["klic"]:
        return True
    rs, bs = (row.get("stupen") or "").strip(), (b.get("stupen") or "").strip()
    if rs and bs and rs != bs:
        return False             # jiné stupně = jiné pivo („Premiér 11°“ ≠ „President 12°“)
    rn, bn = norm(row["nazev"]), norm(b["nazev"])
    rp, bp = norm(row["pivovar"]), norm(b["pivovar"])
    if rn and bn:
        if rn == bn and similar_brewery(rp, bp):
            return True          # stejný název, pivovar s překlepem / doplněný / zkrácený
        if rp and rp == bp and ratio(rn, bn) >= 0.85:
            return True          # stejný pivovar, překlep v názvu
    # jedna strana nejde rozparsovat (chybí čárka, stupeň…) → porovnat celý text
    if not (rp and bp and rn and bn):
        if ratio(main_text(row), norm(b["main"])) >= 0.85:
            return True
    return False


def parse_announced(beers: list[dict], upcoming: list[str], default_brewery="", fmt="") -> dict:
    """Ohlášená piva: „→ potom: …“ u piva na čepu a seznam „Připraveno k naražení“."""
    out = {}
    # (text, formát, nositel) – nositel = pivo na čepu, u kterého „→ potom“ stojí
    texts = [(b["dalsi"], "", b) for b in beers if b.get("dalsi")] + [(u, fmt, None) for u in upcoming]
    for raw, f, carrier in texts:
        if is_junk(raw):
            continue
        a = parse_item(raw, quiet=True, default_brewery=default_brewery, fmt=f)
        a["klic"] = beer_key(a)
        a["_nositel"] = ({"klic": carrier.get("klic") or beer_key(carrier), "nazev": carrier["nazev"],
                          "pivovar": carrier["pivovar"], "raw": carrier["raw"]} if carrier else None)
        out.setdefault(a["klic"], a)
    return out


def apply_state(hist: list[dict], lines: list[str], when: str, quiet=False,
                default_brewery: str = "", fmt: str = "",
                upcoming: list[str] | None = None, ann: dict | None = None, prev_when: str = ""):
    """Promítne jeden stav čepů do historie. Vrací (piva, nová, dočepovaná, upravená, odhadnutá).

    ann = stav ohlášených piv {klic: (pivo, od_kdy)} – mění se na místě.
    Ohlášené pivo, které z ohlášení zmizí a hlídač ho nikdy neviděl na čepu, se zapíše
    jako odhad (teklo někdy mezi předchozím a tímto stavem – mezi kontrolami se nestihlo zachytit)."""
    beers = []
    for i, raw in enumerate([l for l in lines if not is_junk(l)], 1):
        b = parse_item(raw, quiet=quiet, default_brewery=default_brewery, fmt=fmt)
        b["pozice"] = i
        b["klic"] = beer_key(b)
        beers.append(b)

    waiting = [r for r in hist if not r["docepovano"]]
    new, updated, pending = [], [], beers

    # 1. kolo: přesná shoda, 2. kolo: tolerantní – každý řádek historie max. jednou
    for exact in (True, False):
        left = []
        for b in pending:
            match = next((r for r in waiting
                          if (r["klic"] == b["klic"] if exact else same_beer(r, b))), None)
            if match:
                waiting.remove(match)
                if match["raw"] != b["raw"]:
                    # rozparsované údaje nepřepisovat prázdnými (obsluha smaže čárku…)
                    match["dalsi"] = b["dalsi"]
                    for k in ("pivovar", "nazev", "stupen", "alkohol", "styl"):
                        if b[k] and (b["pivovar"] or not match["pivovar"]):
                            match[k] = b[k]
                    if b["pivovar"] and b["nazev"]:
                        match["klic"] = b["klic"]
                    match["raw"] = b["raw"]
                    updated.append(b)
            else:
                left.append(b)
        pending = left

    for b in pending:
        hist.append({**{k: b.get(k, "") for k in HIST_COLS},
                     "narazeno": when, "docepovano": "", "odhad": ""})
        new.append(b)
    for r in waiting:
        r["docepovano"] = when

    guessed = []
    if ann is not None:
        now_ann = parse_announced(beers, upcoming or [], default_brewery, fmt)
        for key, (a, since) in list(ann.items()):
            if key in now_ann or any(same_beer(x, a) for x in now_ann.values()):
                continue                                   # pořád ohlášené
            del ann[key]
            row = {"klic": a["klic"], "nazev": a["nazev"], "pivovar": a["pivovar"], "raw": a["raw"]}
            if any(same_beer(row, b) for b in beers):
                continue                                   # teď teče – zapsané normálně
            nos = a.get("_nositel")
            if nos and any(same_beer(nos, b) for b in beers):
                continue                                   # předchůdce pořád teče → jen změna plánu
            if not nos and not waiting:
                continue                                   # nic nedoteklo → nemohlo nastoupit
            if any(r["narazeno"] >= since and same_beer(r, a) for r in hist):
                continue                                   # už teklo a hlídač ho viděl
            if not prev_when:
                continue
            hist.append({**{k: a.get(k, "") for k in HIST_COLS},
                         "narazeno": prev_when, "docepovano": when, "odhad": "1"})
            guessed.append(a)
        for key, a in now_ann.items():
            if key not in ann and not any(same_beer(
                    {"klic": a["klic"], "nazev": a["nazev"], "pivovar": a["pivovar"], "raw": a["raw"]}, b)
                    for b in beers):
                ann[key] = (a, when)
    return beers, new, waiting, updated, guessed


def replay(log: list[dict], p: dict):
    """Postaví historii z celého logu (stejně při běhu i při přepočtu).
    Vrací (historie, výsledek posledního kroku)."""
    hist, ann, prev, last = [], {}, "", None
    for e in log:
        # sedm° 3. 12. 2026: po změně webu se uložily jen řádky stylů („Lager · 4,2 % ABV“) –
        # takový záznam bez jediného „ | “ u podniku se stažením po polích je smetí, přeskočit
        if p.get("id") == "sedm" and e["cas"][:10] == "2026-12-03" and not any(" | " in r for r in e["radky"]):
            continue
        # stejný řádek dvakrát = jedno pivo, i když se liší jen velikostí písmen („Cannabis gose“ / „Gose“)
        radky = e["radky"]
        if p.get("bez_objemu") or p.get("bez_duplicit"):
            seen = set()
            radky = [r for r in radky if not (" ".join(r.lower().split()) in seen or seen.add(" ".join(r.lower().split())))]
        last = apply_state(hist, radky, e["cas"], quiet=True,
                           default_brewery=p.get("pivovar", ""), fmt=p.get("format", ""),
                           upcoming=e.get("pripraveno", []), ann=ann, prev_when=prev)
        prev = e["cas"]
    return hist, last


def rebuild() -> int:
    migrate_old_layout()
    for p in PODNIKY:
        st = Store(p["id"])
        log = st.read_log()
        if not log:
            print(f"{p['nazev']}: log je prázdný, přeskakuji.")
            continue
        hist, _ = replay(log, p)
        st.save_history(hist)
        print(f"{p['nazev']}: přepočítáno z {len(log)} stavů → {len(hist)} naražení.")
    return 0


# ---------- jeden podnik ----------

def tap_lines(txt: str) -> list[str]:
    """Nabídka z textu příspěvku = řádky začínající pomlčkou („- Únětice 10“). Úvod se mění
    („Dnes na čepu:“, „Dnes jsme pro Vás připravili…“), proto se podle něj nepozná.
    Jiný příspěvek (akce, zavřeno…) → prázdný seznam."""
    lines = [re.sub(r"^\s*[-–•*]\s*", "", l).strip() for l in txt.splitlines()
             if re.match(r"^\s*[-–•*]\s*\S", l)]
    lines = [l for l in lines if len(re.findall(r"[^\W\d_]", l)) >= 2]
    if len(lines) < 4 or sum(bool(re.search(r"\d", l)) for l in lines) < len(lines) / 2:
        return []
    return lines


FB_OD, FB_ROZESTUP_H = 10, 3      # Na Palmě píše kolem 10–11 h; pak nejvýš jednou za 3 h, dokud příspěvek nepřijde


def fb_posts(p: dict, st: "Store", have_days: set) -> list[dict] | None:
    """Poslední příspěvky z Facebooku přes Apify → [{cas, radky}]. None = tentokrát se nestahovalo."""
    token = os.environ.get("APIFY_TOKEN")
    now = datetime.now(TZ)
    if not token or now.strftime("%Y-%m-%d") in have_days or now.hour < FB_OD:
        return None
    pokus_f = st.dir / "fb_pokus.txt"
    try:
        last = datetime.strptime(pokus_f.read_text().strip(), "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        if (now - last).total_seconds() < FB_ROZESTUP_H * 3600:
            return None
    except (OSError, ValueError):
        pass
    pokus_f.write_text(now.strftime("%Y-%m-%d %H:%M") + "\n")
    r = requests.post(f"https://api.apify.com/v2/acts/{p['facebook']}/run-sync-get-dataset-items",
                      params={"token": token}, timeout=300,
                      json={"startUrls": [{"url": p["url"]}], "resultsLimit": 3})
    r.raise_for_status()
    out = []
    for it in r.json():
        lines = tap_lines(it.get("text") or "")
        try:
            when = datetime.fromisoformat((it.get("time") or "").replace("Z", "+00:00")).astimezone(TZ)
        except ValueError:
            continue
        if lines:
            out.append({"cas": when.strftime("%Y-%m-%d %H:%M"), "radky": lines, "metoda": "facebook"})
    return out


def run_manual(p: dict) -> str:
    """Ručně doplňovaný podnik: log se celý skládá ze souboru s přepsanými příspěvky.
    Vrací čas posledního příspěvku (pro stránku jako „doplněno ručně“)."""
    src = Path(__file__).parent / p["rucne"]
    st = Store(p["id"])
    st.dir.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        warn(f"{p['nazev']}: soubor {p['rucne']} chybí")
        return ""
    entries, cur = [], None
    for line in src.read_text(encoding="utf-8").splitlines():
        t = line.strip()
        if t.startswith("#"):
            continue
        if not t:
            cur = None
            continue
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:\s+(\d{1,2}:\d{2}))?", t)
        if m:
            cur = {"cas": f"{m.group(1)} {m.group(2) or '12:00'}", "radky": [], "metoda": "rucne"}
            entries.append(cur)
        elif cur is not None:
            cur["radky"].append(re.sub(r"^[-–•*]\s*", "", t))
    entries = [e for e in entries if e["radky"]]
    if p.get("facebook"):
        arch_f = st.dir / "rss_archiv.jsonl"
        arch = {}
        if arch_f.exists():
            for line in arch_f.read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line); arch[e["cas"]] = e
                except ValueError:
                    pass
        try:
            feed = fb_posts(p, st, {k[:10] for k in arch})
            for e in feed or []:
                arch[e["cas"]] = e                     # opravený příspěvek přepíše starší verzi
            if feed is not None:
                print(f"{p['nazev']}: Facebook {len(feed)} příspěvků s nabídkou, v archivu {len(arch)}")
        except Exception as e:                     # výpadek nevadí, zůstane archiv a ruční zápis
            warn(f"{p['nazev']}: Facebook se nepodařilo načíst: {e}")
        arch_list = sorted(arch.values(), key=lambda e: e["cas"])
        write_if_changed(arch_f, "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in arch_list))
        days = {e["cas"][:10] for e in arch_list}
        entries = [e for e in entries if e["cas"][:10] not in days] + arch_list   # RSS má přednost
    entries = sorted(entries, key=lambda e: e["cas"])
    log = [e for i, e in enumerate(entries) if i == 0 or e["radky"] != entries[i - 1]["radky"]]
    write_if_changed(st.log, "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in log))
    if not log:
        return ""
    hist, (beers, *_rest) = replay(log, p)
    st.save_history(hist)
    last = entries[-1]["cas"]
    write_if_changed(st.dir / "aktualne.json", json.dumps({
        "zdroj": p["url"], "zmeneno": log[-1]["cas"], "metoda": "rucne",
        "piva": [{k: b[k] for k in ("pozice", "pivovar", "nazev", "stupen", "alkohol", "styl", "dalsi", "raw")}
                 for b in beers]}, ensure_ascii=False, indent=2) + "\n")
    write_if_changed(st.dir / "pripraveno.json", "[]\n")
    write_if_changed(st.stav, json.dumps({"chyby_v_rade": 0, "posledni_kontrola": last[:10], "metoda": "rucne",
                                          "pocet_piv": len(beers), "posledni_zmena": log[-1]["cas"]},
                                         ensure_ascii=False, indent=2) + "\n")
    print(f"{p['nazev']}: ručně doplněno {len(entries)} příspěvků, poslední {last}.")
    return last


def run_venue(p: dict, now_dt: datetime) -> bool:
    """Vrací False, když podnik selhává déle, než je tolerance."""
    name = p["nazev"]
    st = Store(p["id"])
    st.dir.mkdir(parents=True, exist_ok=True)
    now = now_dt.strftime("%Y-%m-%d %H:%M")
    stav = load_json(st.stav, {})
    stav_before = json.dumps(stav, sort_keys=True)

    def save_stav():
        if json.dumps(stav, sort_keys=True) != stav_before:
            st.stav.write_text(json.dumps(stav, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")

    # --- stažení a vytažení; jakákoli chyba se jen započítá ---
    html, lines, upcoming, method, err = "", [], [], "nic", ""
    try:
        p["_cesta"] = stav.get("zpusob_stazeni", "") or p.get("cesta", "")
        html = fetch(p["url"], p)
        if p["_cesta"] == "vlastni":
            stav.pop("zpusob_stazeni", None)
        else:
            stav["zpusob_stazeni"] = p["_cesta"]
        lines, method = extract_lines(html, p)
        lines, upcoming = split_upcoming(lines)
        if not lines:
            err = "sekce „Dnes na čepu“ nenalezena"
    except Exception as e:  # výpadek webu, síť…
        err = str(e)

    if not lines:
        n = stav.get("chyby_v_rade", 0) + 1
        stav.update(chyby_v_rade=n, posledni_chyba=now, chyba=err[:300])
        if html:
            (st.dir / "posledni_chyba.html").write_text(html, encoding="utf-8")
        save_stav()
        if n < FAILS_BEFORE_ERROR:
            # Krátký výpadek – historie se nemění, běh zůstane zelený.
            warn(f"{name}: chyba {n}/{FAILS_BEFORE_ERROR - 1} tolerovaných: {err}")
            return True
        print(f"::error::{name}: hlídač selhává {n}× po sobě: {err} "
              "(historie ponechána beze změny)")
        return False

    # --- úspěch ---
    stav["chyby_v_rade"] = 0
    stav.pop("chyba", None)
    (st.dir / "posledni_chyba.html").unlink(missing_ok=True)
    # jen datum → maximálně jeden „heartbeat“ commit denně, repo zůstane aktivní
    stav["posledni_kontrola"] = now_dt.strftime("%Y-%m-%d")
    stav["metoda"] = method
    stav["pocet_piv"] = len(lines)
    if method not in ("selektor", "nadpis"):
        warn(f"{name}: použita záložní metoda vytažení: {method}")

    hist = st.load_history()
    log = st.read_log()
    if not log and hist:
        st.seed_log_from_history(hist)
        log = st.read_log()

    if not log or log[-1]["radky"] != lines or log[-1].get("pripraveno", []) != upcoming:
        entry = {"cas": now, "radky": lines, "metoda": method}
        if upcoming:
            entry["pripraveno"] = upcoming
        st.append_log(entry)
        log.append(entry)
        hist, (beers, new, gone, updated, guessed) = replay(log, p)
        st.save_history(hist)
        write_if_changed(st.dir / "aktualne.json", json.dumps({
            "zdroj": p["url"], "zmeneno": now, "metoda": method,
            "piva": [{k: b[k] for k in ("pozice", "pivovar", "nazev", "stupen",
                                         "alkohol", "styl", "dalsi", "raw")} for b in beers],
        }, ensure_ascii=False, indent=2) + "\n")
        if new or gone:
            stav["posledni_zmena"] = now
            stav.pop("upozorneno_necinnost", None)
        msg = [f"🍺 {name} – změna na čepu ({now})"]
        msg += [f"➕ {b['raw']}" for b in new]
        msg += [f"➖ {r['raw']}" for r in gone]
        msg += [f"✏️ upraveno: {b['raw']}" for b in updated]
        msg += [f"≈ odhad (teklo mezi kontrolami): {a['raw']}" for a in guessed]
        print("\n".join(msg))
    else:
        print(f"{name}: beze změny ({len(lines)} piv, metoda {method}).")
        beers = [dict(parse_item(l, quiet=True, default_brewery=p.get("pivovar", ""),
                                 fmt=p.get("format", ""))) for l in lines if not is_junk(l)]

    # připraveno k naražení (+ „→ potom“ poznámky) – jen aktuální stav pro stránku a deník
    on_tap = [{"klic": beer_key(b), "nazev": b["nazev"], "pivovar": b["pivovar"], "raw": b["raw"]} for b in beers]
    soon = [a for a in parse_announced(beers, upcoming, p.get("pivovar", ""), p.get("format", "")).values()
            if not any(same_beer(r, a) for r in on_tap)]
    write_if_changed(st.dir / "pripraveno.json", json.dumps(
        [{k: a[k] for k in ("pivovar", "nazev", "stupen", "alkohol", "styl", "raw")} for a in soon],
        ensure_ascii=False, indent=2) + "\n")

    stav.setdefault("posledni_zmena", now)
    last = datetime.strptime(stav["posledni_zmena"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    idle = (now_dt - last).days
    if idle >= STALE_DAYS and not stav.get("upozorneno_necinnost"):
        warn(f"{name}: nabídka se nezměnila {idle} dní.")
        stav["upozorneno_necinnost"] = now

    save_stav()
    return True


def pruzkum():
    """Jednorázově uloží stránky z PRUZKUM pro nastavení nového podniku."""
    for p in PRUZKUM:
        d = ROOT / "_pruzkum" / p["id"]
        kolo = p.get("kolo", 1)
        done = d / ("hotovo.txt" if kolo == 1 else f"hotovo{kolo}.txt")
        if done.exists():
            continue
        pre = "" if kolo == 1 else f"k{kolo}_"
        d.mkdir(parents=True, exist_ok=True)
        info = []
        try:
            r = _get(p["url"], BROWSER_HEADERS)
            (d / f"{pre}stazeno.html").write_text(r.text, encoding="utf-8")
            info.append(f"obyčejné stažení: HTTP {r.status_code}, {len(r.text)} znaků")
        except Exception as e:
            info.append(f"obyčejné stažení selhalo: {e}")
        try:
            fetch_browser("about:blank")            # jen kvůli případné instalaci Playwrightu
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                b = pw.chromium.launch()
                try:
                    pg = b.new_page(locale="cs-CZ", user_agent=BROWSER_HEADERS["User-Agent"],
                                    viewport={"width": 1400, "height": 2000})
                    reqs = []
                    pg.on("response", lambda resp: reqs.append(f"{resp.status} {resp.request.resource_type} {resp.url}"))
                    pg.goto(p["url"], wait_until="networkidle", timeout=60000)
                    pg.wait_for_timeout(5000)
                    (d / f"{pre}prohlizec.html").write_text(pg.content(), encoding="utf-8")
                    (d / f"{pre}prohlizec.txt").write_text(pg.inner_text("body"), encoding="utf-8")
                    (d / f"{pre}pozadavky.txt").write_text("\n".join(reqs) + "\n", encoding="utf-8")
                    pg.screenshot(path=str(d / f"{pre}snimek.jpg"), full_page=True, type="jpeg", quality=45)
                    # obsah vložených oken (iframe) – text v nich inner_text stránky nevidí
                    for i, fr in enumerate(pg.frames):
                        try:
                            (d / f"{pre}ramec{i}.html").write_text(
                                f"<!-- {fr.url} -->\n" + fr.content(), encoding="utf-8")
                        except Exception as e:
                            info.append(f"rámec {i} nejde přečíst: {e}")
                    info.append("prohlížeč: uloženo")
                finally:
                    b.close()
        except Exception as e:
            info.append(f"prohlížeč selhal: {e}")
        done.write_text("\n".join(info) + "\n", encoding="utf-8")
        print(f"Průzkum {p['id']}: " + "; ".join(info))


def main() -> int:
    ROOT.mkdir(exist_ok=True)
    try:
        pruzkum()
    except Exception as e:                      # průzkum nesmí shodit sběr dat
        warn(f"průzkum selhal: {e}")
    migrate_old_layout()
    ver = ROOT / "verze_parseru.txt"
    if not ver.exists() or ver.read_text().strip() != str(PARSER_VERSION):
        print(f"Nová verze parseru ({PARSER_VERSION}) – přepočítávám historii z logu.")
        rebuild()
        ver.write_text(f"{PARSER_VERSION}\n")
    write_if_changed(ROOT / "podniky.json", json.dumps(
        [{**{k: p[k] for k in ("id", "nazev", "url")}, **({"rucne": True} if p.get("rucne") else {})}
         for p in PODNIKY],
        ensure_ascii=False, indent=2) + "\n")
    now_dt = datetime.now(TZ)
    now = now_dt.strftime("%Y-%m-%d %H:%M")
    force = "--vse" in sys.argv               # ruční spuštění: stáhnout všechno hned
    beh_file = ROOT / "posledni_beh.json"
    prev = load_json(beh_file, {}).get("podniky", {})
    ok, vysledky = True, {}
    for p in PODNIKY:          # jeden rozbitý podnik neblokuje ostatní
        if p.get("rucne"):     # nic se nestahuje, jen se ze souboru postaví historie
            try:
                vysledky[p["id"]] = {"cas": run_manual(p), "stav": "rucne"}
            except Exception as e:
                print(f"::error::{p['nazev']}: neočekávaná chyba: {e}")
                vysledky[p["id"]] = {"cas": "", "stav": "chyba"}
            continue
        last = prev.get(p["id"]) if isinstance(prev.get(p["id"]), dict) else {}
        interval = p.get("interval_min", DEFAULT_INTERVAL_MIN)
        if not force and last.get("cas"):
            age = (now_dt - datetime.strptime(last["cas"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)).total_seconds() / 60
            if age < interval - 10:            # 10 min rezerva na zpoždění cronu
                vysledky[p["id"]] = last        # ještě není na řadě
                continue
        try:
            r = run_venue(p, now_dt)
        except Exception as e:
            print(f"::error::{p['nazev']}: neočekávaná chyba: {e}")
            r = False
        vysledky[p["id"]] = {"cas": now, "stav": "ok" if r else "chyba"}
        ok = ok and r
    # časy kontrol pro stránku (malý soubor)
    beh_file.write_text(json.dumps({"cas": now, "podniky": vysledky}, ensure_ascii=False) + "\n",
                        encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(rebuild() if "--rebuild" in sys.argv else main())
