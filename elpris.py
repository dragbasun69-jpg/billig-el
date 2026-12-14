"""Elprisnotis: skickar notiser om dygnets billigaste kvartar via ntfy.

Körs av GitHub Actions. Hämtar morgondagens kvartspriser från elprisetjustnu.se
när de har publicerats (cirka kl 13), skickar en plan direkt och schemalägger
en påminnelse strax innan varje billig period börjar.

Bara standardbiblioteket används, så inget behöver installeras.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Stockholm")
STATEFIL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skickat.txt")
VECKODAGAR = ["mån", "tis", "ons", "tor", "fre", "lör", "sön"]
MANADER = ["jan", "feb", "mar", "apr", "maj", "jun",
           "jul", "aug", "sep", "okt", "nov", "dec"]


def config():
    def tal(namn, standard):
        varde = os.environ.get(namn, "").strip()
        return int(varde) if varde else standard

    return {
        "elomrade": os.environ.get("ELOMRADE", "").strip() or "SE4",
        "antal": tal("ANTAL_KVARTAR", 8),
        "fore": tal("PAMINN_MINUTER_FORE", 5),
        "tyst_fran": tal("TYST_FRAN", 22),
        "tyst_till": tal("TYST_TILL", 7),
        "topic": os.environ.get("NTFY_TOPIC", "").strip(),
        "server": (os.environ.get("NTFY_SERVER", "").strip() or "https://ntfy.sh").rstrip("/"),
        "sida": os.environ.get("SIDA_URL", "").strip(),
        "torrkorning": os.environ.get("TORRKORNING", "") == "1",
    }


# ---------- Hämta och räkna ----------

KALLOR = [
    "https://www.elprisetjustnu.se/api/v1/prices",
    "https://se.elpris.eu/api/v1/prices",  # reserv med samma format
]
WEBBLASARE = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 billig-el")


def hamta_json(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": WEBBLASARE,
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=30) as svar:
        return json.load(svar)


def hamta_priser(dag, elomrade):
    """Returnerar lista med (start, slut, öre/kWh) eller None om priserna saknas.

    Saknade priser kan ge 404 eller 403. För att skilja det från en blockering
    kontrolleras dagens priser hos samma källa: finns de, är morgondagens bara
    inte publicerade än. Annars provas nästa källa.
    """
    idag = dag - timedelta(days=1)
    fel_lista = []
    for bas in KALLOR:
        url = f"{bas}/{dag:%Y}/{dag:%m-%d}_{elomrade}.json"
        try:
            return tolka_priser(hamta_json(url))
        except urllib.error.HTTPError as fel:
            fel_lista.append(f"{url}: HTTP {fel.code}")
            if fel.code not in (403, 404):
                continue
        except (urllib.error.URLError, TimeoutError, ValueError) as fel:
            fel_lista.append(f"{url}: {fel}")
            continue
        try:
            hamta_json(f"{bas}/{idag:%Y}/{idag:%m-%d}_{elomrade}.json")
            return None  # dagens finns, morgondagens inte än
        except Exception as fel:  # noqa: BLE001
            fel_lista.append(f"{bas} (kontroll av dagens priser): {fel}")
    raise RuntimeError("Kunde inte hämta priser:\n" + "\n".join(fel_lista))


def tolka_priser(data):
    kvartar = []
    for rad in data:
        start = datetime.fromisoformat(rad["time_start"]).astimezone(TZ)
        slut = datetime.fromisoformat(rad["time_end"]).astimezone(TZ)
        kvartar.append((start, slut, rad["SEK_per_kWh"] * 100))
    kvartar.sort(key=lambda k: k[0])
    return kvartar


def billigaste_perioder(kvartar, antal):
    """Väljer de billigaste kvartarna och slår ihop dem som ligger i följd."""
    valda = sorted(kvartar, key=lambda k: (k[2], k[0]))[:antal]
    valda.sort(key=lambda k: k[0])
    perioder = []
    for kvart in valda:
        if perioder and perioder[-1][-1][1] == kvart[0]:
            perioder[-1].append(kvart)
        else:
            perioder.append([kvart])
    return [
        {
            "start": p[0][0],
            "slut": p[-1][1],
            "snitt": sum(k[2] for k in p) / len(p),
        }
        for p in perioder
    ]


# ---------- Formatering ----------

def ore(varde):
    """Öre med decimalkomma, t.ex. 41,3."""
    return f"{varde:.1f}".replace(".", ",").replace("-", "−")


def klocka(t):
    return f"{t:%H:%M}"


def slutklocka(p):
    # En period som slutar vid midnatt visas som 24:00, inte 00:00.
    if p["slut"].date() > p["start"].date() and p["slut"].hour == 0 and p["slut"].minute == 0:
        return "24:00"
    return klocka(p["slut"])


def dagnamn(dag):
    return f"{VECKODAGAR[dag.weekday()]} {dag.day} {MANADER[dag.month - 1]}"


def i_tyst_tid(t, fran, till):
    if fran == till:
        return False
    if fran < till:
        return fran <= t.hour < till
    return t.hour >= fran or t.hour < till


def bygg_plan(dag, kvartar, perioder, cfg):
    dygnssnitt = sum(k[2] for k in kvartar) / len(kvartar)
    rader = [f"{klocka(p['start'])}–{slutklocka(p)}   {ore(p['snitt'])} öre"
             for p in perioder]
    minuter = cfg["antal"] * 15
    tid = f"{minuter // 60} h" if minuter % 60 == 0 else f"{minuter} min"
    text = (
        "\n".join(rader)
        + f"\n\nDygnets snitt: {ore(dygnssnitt)} öre/kWh"
        + f"\nDe {cfg['antal']} billigaste kvartarna ({tid}). Spotpris utan moms."
    )
    titel = f"Billigast el i morgon, {dagnamn(dag)}"
    return titel, text, dygnssnitt


def bygg_paminnelse(p, dygnssnitt):
    titel = f"Billig el kl {klocka(p['start'])}–{slutklocka(p)}"
    text = f"Snitt {ore(p['snitt'])} öre/kWh, att jämföra med dygnets {ore(dygnssnitt)}."
    return titel, text


# ---------- Skicka ----------

def skicka(cfg, titel, text, nar=None, prioritet="default", taggar="zap"):
    if cfg["torrkorning"] or not cfg["topic"]:
        tidpunkt = f" (schemalagd {nar:%Y-%m-%d %H:%M})" if nar else ""
        print(f"--- {titel}{tidpunkt}\n{text}\n")
        return
    rubriker = {
        "Title": titel.encode("utf-8"),
        "Priority": prioritet,
        "Tags": taggar,
        "Content-Type": "text/plain; charset=utf-8",
    }
    if nar is not None:
        rubriker["At"] = str(int(nar.timestamp()))
    if cfg["sida"]:
        rubriker["Click"] = cfg["sida"]
    req = urllib.request.Request(
        f"{cfg['server']}/{cfg['topic']}",
        data=text.encode("utf-8"),
        headers=rubriker,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as svar:
        svar.read()


def redan_skickat(dag):
    try:
        with open(STATEFIL, encoding="utf-8") as f:
            return f.read().strip() == dag.isoformat()
    except FileNotFoundError:
        return False


def markera_skickat(dag):
    with open(STATEFIL, "w", encoding="utf-8") as f:
        f.write(dag.isoformat() + "\n")


# ---------- Huvudflöde ----------

def kor(cfg, nu=None, kvartar=None):
    nu = nu or datetime.now(TZ)
    imorgon = (nu + timedelta(days=1)).date()

    if kvartar is None:
        if not cfg["torrkorning"] and redan_skickat(imorgon):
            print(f"Redan skickat för {imorgon}.")
            return "klart"
        kvartar = hamta_priser(imorgon, cfg["elomrade"])
        if not kvartar:
            print(f"Priserna för {imorgon} är inte publicerade än.")
            return "vanta"

    perioder = billigaste_perioder(kvartar, cfg["antal"])
    titel, text, dygnssnitt = bygg_plan(imorgon, kvartar, perioder, cfg)
    skicka(cfg, titel, text, taggar="calendar")

    for p in perioder:
        nar = p["start"] - timedelta(minutes=cfg["fore"])
        if i_tyst_tid(p["start"], cfg["tyst_fran"], cfg["tyst_till"]):
            print(f"Ingen påminnelse kl {klocka(p['start'])} (tyst tid).")
            continue
        if nar <= nu + timedelta(seconds=30):
            continue
        ptitel, ptext = bygg_paminnelse(p, dygnssnitt)
        skicka(cfg, ptitel, ptext, nar=nar, prioritet="high", taggar="zap")

    if not cfg["torrkorning"]:
        markera_skickat(imorgon)
    print(f"Klart: {len(perioder)} billiga perioder för {imorgon}.")
    return "skickat"


# ---------- Vänta in priserna ----------
#
# GitHubs schemalagda körningar kan komma många timmar för sent eller inte alls.
# Därför väntar varje körning själv tills morgondagens priser finns. Räcker inte
# tiden (en körning får gå högst 6 timmar) startar workflowet en ny körning som
# fortsätter vänta. Så räcker det att GitHub startar en enda körning per dygn.

BORJA_FRAGA = (12, 30)              # klockslag då vi börjar fråga efter priserna
FRAGA_VAR_MINUT = 10                # hur ofta vi frågar därefter
MAX_KORTID = timedelta(hours=5, minutes=30)


def vanta_och_kor(cfg):
    deadline = datetime.now(TZ) + MAX_KORTID
    senaste_fel = None
    while True:
        nu = datetime.now(TZ)
        imorgon = (nu + timedelta(days=1)).date()
        if redan_skickat(imorgon):
            print(f"Redan skickat för {imorgon}.")
            return "klart"
        borja = nu.replace(hour=BORJA_FRAGA[0], minute=BORJA_FRAGA[1],
                           second=0, microsecond=0)
        if nu < borja:
            vakna = borja
        else:
            try:
                if kor(cfg, nu=nu) == "skickat":
                    return "skickat"
                senaste_fel = None
            except Exception as fel:  # noqa: BLE001  tillfälligt fel, försök igen
                print(f"Fel, försöker igen om {FRAGA_VAR_MINUT} min: {fel}", flush=True)
                senaste_fel = fel
            vakna = nu + timedelta(minutes=FRAGA_VAR_MINUT)
        vakna = min(vakna, deadline)
        print(f"Väntar till {vakna:%H:%M}.", flush=True)
        time.sleep(max(0, (vakna - datetime.now(TZ)).total_seconds()))
        if datetime.now(TZ) >= deadline:
            if senaste_fel:
                raise RuntimeError(f"Gav upp efter upprepade fel: {senaste_fel}")
            print("Körtiden är slut, en ny körning tar över.")
            return "fortsatt"


def spara_resultat(resultat):
    utfil = os.environ.get("GITHUB_OUTPUT")
    if utfil:
        with open(utfil, "a", encoding="utf-8") as f:
            f.write(f"resultat={resultat}\n")


if __name__ == "__main__":
    installningar = config()
    if installningar["torrkorning"]:
        kor(installningar)
        sys.exit()
    if not installningar["topic"]:
        sys.exit("NTFY_TOPIC saknas. Lägg in den som secret i GitHub.")
    spara_resultat(vanta_och_kor(installningar))
