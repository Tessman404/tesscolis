#!/usr/bin/env python3
"""Tesscolis : les colis en cours, avec le nom de l'article et sa photo tirés du mail d'expédition.

- Home Assistant écrit « entry_id|uid|n°,n° » dans input_text.tesscolis_mail quand un mail d'expédition arrive
  (après avoir ajouté les numéros à 17TRACK).
- Tesscolis lit ce mail (imap.fetch / imap.fetch_part), garde le nom de l'article et la photo,
  suit le statut dans 17TRACK et publie sensor.tesscolis pour le tableau de bord.
Python standard uniquement.
"""
import base64
import datetime as dt
import html as htmlmod
import json
import os
import quopri
import re
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = "/data" if os.path.isdir("/data") else os.path.join(BASE, "data")
os.makedirs(DATA, exist_ok=True)
DB_PATH = os.path.join(DATA, "colis.json")
LOCK = threading.RLock()
HA_URL = "http://supervisor/core" if os.environ.get("SUPERVISOR_TOKEN") else os.environ.get("HA_URL", "")
HA_TOKEN = os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HA_TOKEN", "")
MAIL_ENT = "input_text.tesscolis_mail"

try:
    with open("/data/options.json", encoding="utf-8") as f:
        TRACK_ENTRY = (json.load(f).get("track_entry") or "").strip()
except (OSError, ValueError):
    TRACK_ENTRY = os.environ.get("TRACK_ENTRY", "")

IMG_SKIP = ("logo", "icon", "pixel", "spacer", "tracking", "facebook", "instagram", "twitter", "youtube", "tiktok",
            "pinterest", "linkedin", "badge", "appstore", "app-store", "google-play", "googleplay", "banner", "header",
            "footer", "social", "arrow", "picto", "/open", "beacon", "1x1", "blank", "gstatic", "star",
            "download-android", "download-ios", "android", "ios.png", "apple-store")
PRODUCT_HOSTS = ("media-amazon.com/images/i/", "images-amazon", "vinted.net", "cdiscount", "alicdn", "temu", "kwcdn",
                 "leroymerlin", "fnac-static", "boulanger", "decathlon", "shein", "ltwebstatic", "zalando", "ztat",
                 "leboncoin", "gemo", "bambulab")
STATUS_FR = {"Delivered": "Livré", "In Transit": "En route", "InTransit": "En route", "Ready to be Picked Up": "À retirer",
             "Not Found": "En attente d'infos", "NotFound": "En attente d'infos", "Expired": "Expiré",
             "Undelivered": "Non livré", "Alert": "Problème", "PickUp": "À retirer", "OutForDelivery": "En livraison"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def now():
    return dt.datetime.now()


def load():
    try:
        with open(DB_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    d.setdefault("parcels", [])
    d.setdefault("last_mail", "")
    for x in d["parcels"]:
        if x.get("tracking", "").startswith("AMZ-") and x.get("info") and not x.get("arrival"):
            x["arrival"], x["info"] = x["info"], ""
        if x.get("arrival") and x.get("arrival_for") != x["arrival"]:
            # date calculée une seule fois, le jour où le texte d'arrivée a été lu
            try:
                ref = dt.datetime.fromisoformat(x.get("arrival_seen") or x["added"])
            except ValueError:
                ref = now()
            x["arrival_date"], x["arrival_for"] = arrival_date(x["arrival"], ref), x["arrival"]
    return d


def save(d):
    tmp = DB_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DB_PATH)


def ha(method, path, payload=None, timeout=30):
    req = urllib.request.Request(HA_URL + path, method=method,
                                 data=json.dumps(payload).encode() if payload is not None else None,
                                 headers={"Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        b = r.read()
        return json.loads(b) if b else None


def service(domain, name, data):
    r = ha("POST", f"/api/services/{domain}/{name}?return_response", data)
    return (r or {}).get("service_response", r) or {}


# ---------------------------------------------------------------- lecture du mail
def decode_part(r):
    data = r.get("part_data") or ""
    enc = (r.get("content_transfer_encoding") or "").lower()
    try:
        raw = quopri.decodestring(data.encode("latin-1", "ignore")) if "quoted" in enc else \
            base64.b64decode(data) if "base64" in enc else data.encode("utf-8", "ignore")
    except Exception:
        raw = data.encode("utf-8", "ignore")
    for cs in ("utf-8", "latin-1"):
        try:
            return raw.decode(cs)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "ignore")


def photo_from_html(h):
    """Première vraie photo de produit du mail + son texte alternatif (les logos et pictos sont ignorés)."""
    best = None
    for m in re.finditer(r"<img\b[^>]*>", h, re.I):
        tag = m.group(0)
        src = re.search(r'src\s*=\s*["\']([^"\']+)', tag, re.I)
        if not src:
            continue
        url = htmlmod.unescape(src.group(1))
        low = url.lower()
        if not low.startswith("http") or any(k in low for k in IMG_SKIP):
            continue
        w = re.search(r'width\s*=\s*["\']?(\d+)', tag, re.I)
        hh = re.search(r'height\s*=\s*["\']?(\d+)', tag, re.I)
        if (w and int(w.group(1)) < 60) or (hh and int(hh.group(1)) < 60):
            continue
        alt = re.search(r'alt\s*=\s*["\']([^"\']*)', tag, re.I)
        alt = htmlmod.unescape(alt.group(1)).strip() if alt else ""
        score = (3 if any(k in low for k in PRODUCT_HOSTS) else 0) + (1 if len(alt) > 8 else 0)
        if best is None or score > best[0]:
            best = (score, url, alt)
            if score >= 4:
                break
    return (best[1], best[2]) if best else ("", "")


def description(subject, text, alt):
    if alt and len(alt) > 8 and not re.search(r"logo|amazon|vinted|colissimo|google play|app ?store|t[ée]l[ée]charg|download|"
                                               r"disponible sur|facebook|instagram|youtube|suivez|appli", alt, re.I):
        return alt[:90]
    for pat in (r"(?:SHIPMENT )?CONTENTS:\s*([^\n]{4,90})", r"Contenu(?: du colis)?\s*:\s*([^\n]{4,90})",
                r"«\s*([^»]{6,90})\s*»", r'"([^"]{6,90})"', r"\bpour (?:l'article )?([^\n.]{6,90})", r"Article\s*:\s*([^\n]{4,90})"):
        m = re.search(pat, subject + "\n" + (text or ""))
        if m:
            return m.group(1).strip()
    sub = re.sub(r"^(\s*(fwd?|tr|re|fw)\s*:\s*)+", "", subject, flags=re.I).strip()
    return sub[:90] or "Colis"


JOURS = "lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche"


def arrival_from_text(text):
    """Jour / créneau de livraison écrit dans un mail ou un message (« Arrive le mardi », « livré demain entre 9h et 13h »…)."""
    # les en-têtes des mails transférés (« Envoyé : vendredi 4 décembre… ») ne sont pas des dates de livraison
    t = re.sub(r"(?im)^\s*(envoy[ée]|date|sent|re[çc]u)\s*:.*$", " ", text or "")
    t = re.sub(r"\s+", " ", t)
    pats = (r"(?:arrive|arrivera|livraison prévue|sera livr[ée]e?|livr[ée]e?|livraison)\s+(?:le |ce |prévue )?"
            r"((?:aujourd'hui|demain|" + JOURS + r")(?: \d{1,2}(?: [a-zéû]+\.?)?)?(?:\.? entre \d{1,2}[h:]\d{0,2} et \d{1,2}[h:]?\d{0,2}| dans la tranche horaire suivante ?: ?\d{1,2}:\d{2} ?- ?\d{1,2}:\d{2}| avant \d{1,2}[h:]\d{0,2})?)",
            r"(?:livr|arriv|prévu|retrait|disponible)[^.]{0,40}?\b((?:" + JOURS + r") \d{1,2} [a-zéû]+\.?(?: \d{4})?)\b")
    for pat in pats:
        m = re.search(pat, t, re.I)
        if m:
            a = m.group(1).strip()
            a = re.sub(r" dans la tranche horaire suivante ?: ?", " entre ", a, flags=re.I)
            a = re.sub(r"(\d{1,2}:\d{2}) ?- ?(\d{1,2}:\d{2})", r"\1 et \2", a)
            return a[:1].upper() + a[1:]
    return ""


MOIS = {"janvier": 1, "février": 2, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6, "juillet": 7, "août": 8,
        "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11, "décembre": 12, "decembre": 12}


def arrival_date(arrival, ref=None):
    """Date réelle d'arrivée (AAAA-MM-JJ) à partir du texte, calculée par rapport au jour où le message a été reçu."""
    if not arrival:
        return ""
    ref = (ref or now()).date()
    a = arrival.lower()
    m = re.search(r"\b(\d{1,2}) (" + "|".join(MOIS) + r")\b", a)
    if m:
        y = ref.year + (1 if MOIS[m.group(2)] < ref.month - 6 else 0)
        try:
            return dt.date(y, MOIS[m.group(2)], int(m.group(1))).isoformat()
        except ValueError:
            pass
    if "aujourd" in a:
        return ref.isoformat()
    if "demain" in a:
        return (ref + dt.timedelta(days=1)).isoformat()
    for i, j in enumerate(JOURS.split("|")):
        if re.search(r"\b" + j + r"\b", a):
            return (ref + dt.timedelta(days=(i - ref.weekday()) % 7)).isoformat()
    return ""


def read_mail(entry, uid):
    r = service("imap", "fetch", {"entry": entry, "uid": uid})
    subject, text, sender = r.get("subject", ""), r.get("text", ""), r.get("sender", "")
    img = alt = ""
    for key, part in (r.get("parts") or {}).items():
        if (part.get("content_type") or "").lower() == "text/html":
            img, alt = photo_from_html(decode_part(service("imap", "fetch_part", {"entry": entry, "uid": uid, "part": key})))
            break
    shop = re.sub(r"\s*<.*>", "", sender).replace('"', "").strip() or sender
    # mail transféré par Outlook : la vraie boutique est dans « De : … »
    if re.search(r"tesson|live\.fr|laposte\.net|gu[ée]rif", shop, re.I):
        m = re.search(r"^\s*(?:De|From)\s*:\s*\"?([^<\n\"]+?)\"?\s*<([^>]+)>", text or "", re.M)
        if m:
            shop = m.group(1).strip()
            if re.match(r"(no-?reply|ne-pas-repondre)", shop, re.I):
                shop = m.group(2).split("@")[1].split(".")[0].upper()
    m = re.search(r"\bFROM:\s*([A-Za-z0-9 .&'-]{2,30})", text or "")
    if m and "dhl" in (sender + " " + subject + " " + shop).lower():
        shop = m.group(1).strip().title() + " (DHL)"
    elif shop.lower().startswith("noreply@") or shop.lower().startswith("no-reply@"):
        shop = shop.split("@")[1].split(".")[0].upper()
    return {"subject": subject, "desc": description(subject, text, alt), "image": img, "shop": shop[:40], "text": text,
            "arrival": arrival_from_text(subject + " " + text)}


def amazon_info(subject, text, sender=""):
    """Mails Amazon sans numéro de transporteur : on suit la commande avec son numéro et l'état écrit dans le mail."""
    t = subject + "\n" + (text or "")
    if "amazon" not in (t + " " + sender).lower():
        return None
    m = re.search(r"\b(\d{3}-\d{7}-\d{7})\b", t)
    # mail du transporteur (Colis Privé…) pour un colis Amazon : pas de n° de commande, on le rattache plus tard
    carrier = re.search(r"numColis=(\d{10,20})", t) or re.search(r"AMAZON\s+((?:\d[\s]?){10,20})\b", t)
    if not m and not carrier:
        return None
    low = re.sub(r"^(\s*(fwd?|tr|re|fw)\s*:\s*)+", "", subject, flags=re.I).lower()
    if low.startswith("livr") or "a été livré" in low:
        status = "Livré"
    elif "en cours de livraison" in low or "arrive aujourd" in low or re.search(r"livr[ée]e? aujourd", t, re.I):
        status = "En livraison"
    elif "expédié" in low or "expedie" in low or "envoyé" in low:
        status = "En route"
    else:
        return None
    w = re.search(r"(Livraison prévue [^\n.]{3,40}|Arrive [^\n.]{3,80}|Livraison [a-zé]+ (?:aujourd'hui|demain)[^\n.]{0,40})", text or "", re.I)
    return {"key": "AMZ-" + m.group(1) if m else None, "status": status, "info": "",
            "carrier": re.sub(r"\s", "", carrier.group(1)) if carrier else "",
            "arrival": arrival_from_text(t) or (re.sub(r"\s+", " ", w.group(1)).strip() if w else "")}


def amazon_match(d):
    """Colis Amazon pas encore livré auquel rattacher un mail de transporteur : celui attendu le plus tôt."""
    ps = [x for x in d["parcels"] if x["tracking"].startswith("AMZ-") and x.get("status") != "Livré"]
    return min(ps, key=lambda x: (x.get("arrival_date") or "9999", x["added"])) if ps else None


def track_add(num, name):
    try:
        if TRACK_ENTRY:
            service("seventeentrack", "add_package", {"config_entry_id": TRACK_ENTRY, "package_tracking_number": num,
                                                      "package_friendly_name": name[:60]})
    except Exception as e:
        log("17TRACK ajout :", e)  # déjà suivi : on continue


def set_arrival(x, text):
    x["arrival"], x["arrival_seen"], x["arrival_for"] = text, now().isoformat(timespec="minutes"), ""


def poll_mail():
    try:
        val = ha("GET", f"/api/states/{MAIL_ENT}", timeout=5)["state"]
    except Exception:
        return
    with LOCK:
        d = load()
    if not val or val.count("|") < 2 or val == d["last_mail"]:
        return
    entry, uid, nums = val.split("|", 2)
    nums = [n.strip() for n in nums.split(",") if n.strip()]
    if entry == "manual":
        low = uid.lower()
        carrier = next((c for c in ("Chronopost", "Colissimo", "DPD", "UPS", "DHL", "GLS", "Mondial Relay", "Amazon",
                                    "Colis Privé", "Relais Colis") if c.lower() in low), "")
        info = {"subject": "", "desc": f"Colis {carrier}".strip(), "image": "", "shop": carrier, "text": uid,
                "arrival": arrival_from_text(uid)}
    else:
        info = None
    try:
        info = info or read_mail(entry, uid)
    except Exception as e:
        log("mail :", e)
        info = {"subject": "", "desc": "Colis", "image": "", "shop": "", "text": ""}
    if not nums:
        a = amazon_info(info.get("subject", ""), info.get("text", ""), info.get("shop", ""))
        with LOCK:
            d = load()
            d["last_mail"] = val
            if a:
                old = next((x for x in d["parcels"] if x["tracking"] == a["key"]), None) if a["key"] else amazon_match(d)
                if old and a.get("carrier") and old.get("carrier") != a["carrier"]:
                    old["carrier"] = a["carrier"]  # suivi régulier par 17TRACK avec le n° du transporteur
                    track_add(a["carrier"], old.get("desc") or "Colis Amazon")
                if old:
                    old["status"] = a["status"]
                    if a["arrival"]:
                        set_arrival(old, a["arrival"])
                    if info["image"] and not old.get("image"):
                        old["image"] = info["image"]
                    if a["status"] == "Livré" and not old.get("delivered"):
                        old["delivered"] = now().isoformat(timespec="minutes")
                elif a["key"] and a["status"] != "Livré":
                    d["parcels"].append({"tracking": a["key"], "desc": info["desc"], "image": info["image"],
                                         "shop": "Amazon", "subject": info["subject"][:120],
                                         "added": now().isoformat(timespec="minutes"),
                                         "status": a["status"], "info": "", "arrival": a["arrival"]})
            save(d)
        log("colis Amazon :", a)
        publish()
        return
    with LOCK:
        d = load()
        d["last_mail"] = val
        for n in nums:
            old = next((x for x in d["parcels"] if x["tracking"] == n), None)
            if old:
                if info["image"] and not old.get("image"):
                    old["image"] = info["image"]
                if info.get("arrival"):
                    set_arrival(old, info["arrival"])
                continue
            d["parcels"].append(dict({k: v for k, v in info.items() if k != "text"}, tracking=n, added=now().isoformat(timespec="minutes"),
                                     status="En attente d'infos", info=""))
        save(d)
    log("colis :", nums, info["desc"])
    publish()


def refresh_status():
    with LOCK:
        d = load()
    if not d["parcels"] or not TRACK_ENTRY:
        return
    try:
        pk = {p["tracking_number"]: p for p in service("seventeentrack", "get_packages",
                                                       {"config_entry_id": TRACK_ENTRY}).get("packages", [])}
    except Exception as e:
        log("17TRACK :", e)
        return
    with LOCK:
        d = load()
        keep = []
        for x in d["parcels"]:
            p = None if x.get("manual_delivered") else (pk.get(x["tracking"]) or pk.get(x.get("carrier") or "-"))
            if p:
                x["status"] = STATUS_FR.get(p.get("status"), p.get("status") or x["status"])
                x["info"] = p.get("info_text") or ""
                il = x["info"].lower()
                # 17TRACK range « en livraison » et « en point relais » dans le même état : le texte tranche
                if x["status"] in ("À retirer", "En route") and re.search(r"en cours de livraison|livreur|out for delivery", il):
                    x["status"] = "En livraison"
                elif x["status"] == "À retirer" and not re.search(r"retir|relais|pickup|consigne|bureau|agence|point", il):
                    x["status"] = "En livraison"
                if x["status"] == "En livraison" and not (x.get("arrival", "").lower().startswith("aujourd")
                                                          and x.get("arrival_date") == now().date().isoformat()):
                    set_arrival(x, "Aujourd'hui")  # le livreur l'a : le jour d'arrivée devient aujourd'hui
                if x["status"] == "Livré" and not x.get("delivered"):
                    x["delivered"] = now().isoformat(timespec="minutes")
                    x["arrival"] = ""
            if x.get("delivered") and now() - dt.datetime.fromisoformat(x["delivered"]) > dt.timedelta(days=2):
                continue
            if now() - dt.datetime.fromisoformat(x["added"]) > dt.timedelta(days=60):
                continue
            keep.append(x)
        d["parcels"] = keep
        save(d)
    publish()


def publish():
    """sensor.tesscolis = nombre de colis pas encore livrés ; la liste complète est dans l'attribut « colis »."""
    with LOCK:
        d = load()
        save(d)
    ps = sorted(d["parcels"], key=lambda x: x["added"], reverse=True)
    try:
        ha("POST", "/api/states/sensor.tesscolis", {
            "state": len([x for x in ps if x.get("status") != "Livré"]),
            "attributes": {"friendly_name": "Colis en cours", "icon": "mdi:package-variant-closed",
                           "unit_of_measurement": "colis",
                           "colis": [{k: x.get(k, "") for k in ("desc", "image", "shop", "status", "info", "arrival", "arrival_date", "tracking", "added")}
                                     for x in ps]}}, timeout=10)
    except Exception as e:
        log("capteur :", e)


def loop():
    last_status, last_pub = 0, 0
    while True:
        try:
            poll_mail()
            if time.time() - last_status > 600:
                last_status = time.time()
                refresh_status()
            if time.time() - last_pub > 300:  # le capteur disparaît au redémarrage de HA : on le republie
                last_pub = time.time()
                publish()
        except Exception as e:
            log("boucle :", e)
        time.sleep(20)


# ---------------------------------------------------------------- page web (onglet Tesscolis)
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = urlparse(self.path).path.rstrip("/") or "/"
        if p in ("/", "/index.html"):
            with open(os.path.join(BASE, "web", "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if p == "/api/parcels":
            with LOCK:
                return self._send(200, sorted(load()["parcels"], key=lambda x: x["added"], reverse=True))
        self._send(404, {"ok": False})

    def do_POST(self):
        p = urlparse(self.path).path.rstrip("/")
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}") if n < 100000 else {}
        except ValueError:
            body = {}
        if p == "/api/remove":
            with LOCK:
                d = load()
                d["parcels"] = [x for x in d["parcels"] if x["tracking"] != body.get("tracking")]
                save(d)
            publish()
            return self._send(200, {"ok": True})
        if p == "/api/received":
            # colis reçu alors que 17TRACK ne suit pas le transporteur (DHL Express…) : marqué livré à la main
            with LOCK:
                d = load()
                for x in d["parcels"]:
                    if x["tracking"] == body.get("tracking"):
                        x["status"], x["info"] = "Livré", "Reçu"
                        x["delivered"] = x.get("delivered") or now().isoformat(timespec="minutes")
                        x["manual_delivered"] = True
                save(d)
            try:
                if TRACK_ENTRY and not str(body.get("tracking", "")).startswith("AMZ-"):
                    service("seventeentrack", "archive_package", {"config_entry_id": TRACK_ENTRY,
                                                                  "package_tracking_number": body.get("tracking")})
            except Exception as e:
                log("17TRACK archivage :", e)
            publish()
            return self._send(200, {"ok": True})
        if p == "/api/add":
            # colis annoncé par SMS / WhatsApp, sans mail : on l'ajoute à la main
            n = re.sub(r"\s+", "", str(body.get("tracking") or "")).upper()
            if not re.fullmatch(r"[A-Z0-9]{8,30}", n):
                return self._send(400, {"ok": False, "error": "Numéro de suivi invalide"})
            desc = (str(body.get("desc") or "").strip() or "Colis")[:90]
            try:
                if TRACK_ENTRY:
                    service("seventeentrack", "add_package", {"config_entry_id": TRACK_ENTRY, "package_tracking_number": n,
                                                              "package_friendly_name": desc})
            except Exception as e:
                log("17TRACK ajout :", e)  # déjà suivi : on continue
            with LOCK:
                d = load()
                if not any(x["tracking"] == n for x in d["parcels"]):
                    d["parcels"].append({"tracking": n, "desc": desc, "image": "", "shop": str(body.get("shop") or "")[:40],
                                         "subject": "", "added": now().isoformat(timespec="minutes"),
                                         "status": "En attente d'infos", "info": ""})
                save(d)
            threading.Thread(target=lambda: (time.sleep(20), refresh_status()), daemon=True).start()
            publish()
            return self._send(200, {"ok": True})
        if p == "/api/refresh":
            refresh_status()
            return self._send(200, {"ok": True})
        self._send(404, {"ok": False})


def main():
    threading.Thread(target=loop, daemon=True).start()
    log("Tesscolis démarré")
    ThreadingHTTPServer(("0.0.0.0", 8097), Handler).serve_forever()


if __name__ == "__main__":
    main()
