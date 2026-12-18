#!/usr/bin/env python3
"""lamela.lv pasūtījumu sync uz Google Sheet (#2608).

Avots: lamela.lv pasūtījumu API v1.0, GET ar Bearer tokenu (adrese un tokens
tikai vidē: LAMELA_API_URL, LAMELA_ORDERS_API_TOKEN).

Divas lapas ar vienādām kolonnām:
  Pasūtījumi   - tikai noformētie (settled, payment_on_spot, payment_by_invoice
                 un deleted = false; API dokumentācijas definīcija)
  Nenoformēti  - viss pārējais (neapmaksāti, neizdevušies, dzēsti mēģinājumi)
Slēpta lapa _sync: A1:B1 "Atjaunots" (sargs.py), A2:B2 updated_since kursors.

Cikls:
  1. Nolasa esošos ID abās lapās un kursoru.
  2. Bez kursora: pilns backfill (since_id=0). Ar kursoru: jaunie pēc since_id
     (lielākais ID tabulā) + mainītie pēc updated_since (kursors mīnus 15 min).
  3. Visu ielādē VISPIRMS, raksta tikai pēc tam. API kļūda = izeja 1, tabula
     netiek aiztikta.
  4. plan(): rindas pārraksta savā vietā, pārvieto starp lapām, jaunās ieliek.
  5. Kursoru pārbīda tikai pēc veiksmīga ieraksta - ja ieraksts pārtrūkst pusceļā,
     nākamais cikls tās pašas izmaiņas paņem vēlreiz.

Vērtības raksta RAW: tekstu Sheets nekad neizpilda kā formulu, un "Nr."/"Reģ. nr."
nezaudē nulles. Teksts, kas sākas ar = + - @, papildus saņem apostrofu - tas
sargā arī tad, ja tabulu lejupielādē kā CSV un atver Excel.
"""

import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote_plus, urlparse
from zoneinfo import ZoneInfo

# Adrese no vides (GitHub secret LAMELA_API_URL), lai publiskajā kodā tās nav.
API_URL = os.environ.get("LAMELA_API_URL", "")
RIGA = ZoneInfo("Europe/Riga")
PAGE_LIMIT = 500
OVERLAP = timedelta(minutes=15)
TIMEOUT = 60
# Īslaicīgas kļūdas, ko atkārto (gan Lamela API, gan Google Sheets):
# 3 atkārtojumi pēc pirmā mēģinājuma, kopā līdz 90 s gaidīšanas.
RETRY_CODES = {429, 500, 502, 503, 504}
RETRY_SLEEPS = (15, 30, 45)
MAX_PAGES = 2000

TAB_DONE = "Pasūtījumi"
TAB_OTHER = "Nenoformēti"
TAB_SYNC = "_sync"
TABS = (TAB_DONE, TAB_OTHER)

FINAL_STATUSES = {"settled", "payment_on_spot", "payment_by_invoice"}

# Vienīgais kolonnu avots: (galvene, platums px, tips). Tips nosaka formātu.
# Pirmās 12 kolonnas un platumi kā pārējās pasūtījumu tabulās (2026-12-18),
# tad Lamelas papildlauki, beigās slēptais ID.
COLUMNS = [
    ("Datums", 130, "datetime"),
    ("Vārds, uzvārds", 170, "text"),
    ("E-pasts", 210, "text"),
    ("Preces", 684, "text"),
    ("Daudzums", 84, "int"),
    ("Summa ar PVN", 90, "money"),
    ("Source", 118, "text"),
    ("Tips", 152, "text"),
    ("Pirmais avots", 237, "text"),
    ("Kampaņa", 279, "text"),
    ("Landing URL", 279, "text"),
    ("Dienas no pirmās vizītes", 201, "int"),
    ("Nr.", 95, "text"),
    ("Uzņēmums", 180, "text"),
    ("Reģ. nr.", 115, "text"),
    ("Summa bez PVN", 105, "money"),
    ("Piegāde (EUR)", 95, "money"),
    ("Atlaide (EUR)", 95, "money"),
    ("Kupons", 110, "text"),
    ("Statuss", 170, "text"),
    ("Piegādes veids", 200, "text"),
    ("Valsts", 95, "text"),
    ("Reklāmas ID", 180, "text"),
    ("Ierīce", 90, "text"),
    ("ID", 100, "int"),
]
HEADERS = [c[0] for c in COLUMNS]
NCOLS = len(COLUMNS)
COL = {name: i for i, name in enumerate(HEADERS)}  # 0-bāzēts indekss
ID_IDX = COL["ID"]


def col_letter(n):
    """1 -> A, 25 -> Y, 27 -> AA."""
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


LAST_COL = col_letter(NCOLS)
ID_COL = col_letter(ID_IDX + 1)

STATUS_LV = {
    "settled": "Apmaksāts (karte/banka)",
    "payment_on_spot": "Apmaksa saņemot",
    "payment_by_invoice": "Rēķins izrakstīts",
    "initial": "Nav apmaksāts",
    "failed": "Maksājums neizdevās",
    "abandoned": "Pamests (48 h)",
    "cancelled": "Atcelts",
    "voided": "Anulēts",
    "refunded": "Atmaksāts",
    "sent_for_processing": "Apstrādē (EveryPay)",
    "waiting_for_3ds_response": "Apstrādē (EveryPay)",
    "waiting_for_sca": "Apstrādē (EveryPay)",
}
DELETED_SUFFIX = ", dzēsts"

# Piegādes veids pasūtījuma valodā ir dažāds (arī ar drukas kļūdu), tāpēc pēc ID.
SHIPPING_LV = {2073: "Piegāde", 2063: "Izņemšana noliktavā", 2583: "BOX Storage"}

NO_DATA = "nav datu"
PAID_MEDIUMS = {
    "cpc", "ppc", "paid", "paid_social", "paidsocial", "cpm", "cpv", "display",
    "banner", "retargeting", "remarketing", "pmax", "performance_max",
    "paid_search", "paidsearch", "ads", "sm",
}
AD_CLICK_IDS = ("gclid", "gbraid", "wbraid", "ttclid", "msclkid")
SOURCE_MAP = {
    "fb": "facebook", "ig": "instagram", "l.facebook.com": "facebook",
    "lm.facebook.com": "facebook", "m.facebook.com": "facebook",
    "l.instagram.com": "instagram",
}
SEARCH_ENGINES = {"google", "bing", "duckduckgo", "yandex", "ecosia", "seznam"}
SOCIAL = {"facebook", "instagram", "tiktok", "twitter", "pinterest", "youtube", "linkedin", "threads"}
OWN_HOST = "lamela"


class ApiError(Exception):
    """API kļūda. Ziņojumā nekad nav tokena (tikai kods un servera 'error')."""


class ApiUnavailable(ApiError):
    """Lamela API nav sasniedzams: tīkla kļūda, taimauts vai HTTP 5xx pēc visiem atkārtojumiem.

    Tikai šī kļūdu klase var būt "mīksta" (sk. decide_exit); 4xx, slikti dati un
    konfigurācijas kļūdas paliek parastais ApiError.
    """


# ---------------------------------------------------------------- API

class LamelaApi:
    def __init__(self, token, opener=None, sleep=time.sleep, url=API_URL):
        if not token:
            raise ApiError("LAMELA_ORDERS_API_TOKEN nav iestatīts")
        if not url:
            raise ApiError("LAMELA_API_URL nav iestatīts")
        self._token = token
        self._open = opener or urllib.request.urlopen
        self._sleep = sleep
        self._url = url
        self.requests = 0

    def _get(self, params):
        url = f"{self._url}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "User-Agent": "lamela-orders-sync/1.0",
        })
        last = ""
        unavailable = False
        for attempt in range(len(RETRY_SLEEPS) + 1):
            self.requests += 1
            try:
                with self._open(req, timeout=TIMEOUT) as resp:
                    body = resp.read()
                try:
                    data = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as e:
                    raise ApiError(f"API atbilde nav JSON ({e.__class__.__name__})")
                if not isinstance(data, dict) or not isinstance(data.get("orders"), list):
                    raise ApiError("API atbildē nav 'orders' saraksta")
                return data
            except urllib.error.HTTPError as e:
                msg = _error_text(e)
                if e.code not in RETRY_CODES:
                    raise ApiError(f"API {e.code}: {msg}") from None
                last = f"API {e.code}: {msg}"
                unavailable = e.code >= 500
            except ApiError:
                raise
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError,
                    ConnectionError, OSError) as e:
                reason = getattr(e, "reason", e)
                last = f"tīkla kļūda: {reason.__class__.__name__}: {str(reason)[:120]}"
                unavailable = True
            if attempt < len(RETRY_SLEEPS):
                print(f"{last} - atkārtoju pēc {RETRY_SLEEPS[attempt]} s", file=sys.stderr)
                self._sleep(RETRY_SLEEPS[attempt])
        exhausted = f"{last} (pēc {len(RETRY_SLEEPS) + 1} mēģinājumiem)"
        raise (ApiUnavailable if unavailable else ApiError)(exhausted)

    def since(self, since_id=0):
        """Visi pasūtījumi ar id > since_id (augošā secībā, visas lapas)."""
        out, cur = [], int(since_id)
        for _ in range(MAX_PAGES):
            data = self._get({"since_id": cur, "limit": PAGE_LIMIT})
            out.extend(data["orders"])
            if not data.get("has_more"):
                return out
            nxt = (data.get("next") or {}).get("since_id")
            if nxt is None or int(nxt) <= cur:
                raise ApiError(f"API has_more=true, bet next.since_id nevirzās ({nxt!r})")
            cur = int(nxt)
        raise ApiError(f"vairāk nekā {MAX_PAGES} lapas - apstājos")

    def updated(self, since_iso):
        """Pasūtījumi, kas izveidoti vai mainīti kopš since_iso (visas lapas)."""
        out = []
        params = {"updated_since": since_iso, "limit": PAGE_LIMIT}
        seen = set()
        for _ in range(MAX_PAGES):
            data = self._get(params)
            out.extend(data["orders"])
            if not data.get("has_more"):
                return out
            nxt = data.get("next") or {}
            key = (nxt.get("updated_since"), nxt.get("after_id"))
            if not key[0] or key[1] is None or key in seen:
                raise ApiError(f"API has_more=true, bet next kursors nederīgs ({nxt!r})")
            seen.add(key)
            params = {"updated_since": key[0], "after_id": key[1], "limit": PAGE_LIMIT}
        raise ApiError(f"vairāk nekā {MAX_PAGES} lapas - apstājos")


def _error_text(e):
    try:
        raw = e.read().decode("utf-8", "replace")
        return str(json.loads(raw).get("error", ""))[:200] or e.reason
    except Exception:
        return str(getattr(e, "reason", ""))[:200]


# ---------------------------------------------------------------- rindas

def parse_ts(s):
    """ISO 8601 ('...+02:00' vai '...Z') -> aware datetime; None, ja nav."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=RIGA)  # API: bez joslas = Rīgas laiks
    return dt


def sheet_serial(dt):
    """Datums kā Sheets sērijas skaitlis Rīgas laikā (formāts dd.mm.yyyy hh:mm)."""
    local = dt.astimezone(RIGA).replace(tzinfo=None)
    return round((local - datetime(1899, 12, 30)).total_seconds() / 86400, 8)


def safe(s):
    """Teksts tabulai. Sākums ar = + - @ (vai tab/CR) saņem apostrofu."""
    s = "" if s is None else str(s).strip()
    if s and s[0] in "=+-@\t\r":
        return "'" + s
    return s


def num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return ""
    return int(v) if v.is_integer() else round(v, 2)


def url_params(url):
    out = {}
    if url and "?" in url:
        for k, v in parse_qs(urlparse(url).query, keep_blank_values=False).items():
            out.setdefault(k.lower(), v[0])
    return out


def ext_host(url):
    host = (urlparse(url or "").hostname or "").lower().removeprefix("www.")
    return "" if OWN_HOST in host else host


def classify(touch):
    """(source, tips, kampaņa, reklāmas_id, landing) vienam avota pieskārienam.

    touch = {"url": ieejas adrese, "ref": referrer, "ts": laiks UTC}.
    Klikšķa ID vai maksas utm_medium = Reklāma.
    """
    url = (touch or {}).get("url") or ""
    ref = (touch or {}).get("ref") or ""
    p = url_params(url)
    for k, v in url_params(ref).items():  # in-app pārlūkiem pēdas paliek referrer
        p.setdefault(k, v)
    utm_source = (p.get("utm_source") or "").lower()
    utm_medium = (p.get("utm_medium") or "").lower()
    has_fbclid = "fbclid" in p
    has_click_id = any(k in p for k in AD_CLICK_IDS)
    host = ext_host(ref)
    base = host.split(".")[-2] if host.count(".") >= 1 else host

    if utm_source:
        source = SOURCE_MAP.get(utm_source, utm_source)
    elif has_click_id:
        source = "microsoft" if "msclkid" in p else ("tiktok" if "ttclid" in p else "google")
    elif has_fbclid:
        source = "facebook"
    elif host:
        source = SOURCE_MAP.get(host, SOURCE_MAP.get(base, base or host))
    else:
        source = "tiešā"

    if utm_medium in PAID_MEDIUMS or has_click_id:
        tips = "Reklāma"
    elif utm_source or has_fbclid or base in SEARCH_ENGINES or base in SOCIAL or source in SOCIAL:
        tips = "Organiski"
    elif host:
        tips = "Cits"
    else:
        tips = "Tiešā"

    campaign = unquote_plus(p.get("utm_campaign", ""))
    content = unquote_plus(p.get("utm_content", ""))
    if content:
        campaign = f"{campaign} | {content}" if campaign else content
    ad_ids = " / ".join(x for x in (p.get("utm_id"), p.get("utm_term")) if x)
    landing = url.split("?")[0].split("#")[0] if url.startswith("http") else ""
    return source, tips, campaign, ad_ids, landing


def source_label(source, tips):
    if tips == "Reklāma":
        return f"{source} (reklāma)"
    if tips == "Organiski" and source in SEARCH_ENGINES:
        return f"{source} (SEO)"
    return source


def device(ua):
    if not ua:
        return ""
    if "iPad" in ua or "Tablet" in ua:
        return "Planšete"
    if "Mobi" in ua or "Android" in ua or "iPhone" in ua:
        return "Mobilais"
    return "Dators"


def is_final(o):
    return o.get("status") in FINAL_STATUSES and not o.get("deleted")


def tab_for(o):
    return TAB_DONE if is_final(o) else TAB_OTHER


def shipping_label(sh):
    sh = sh or {}
    mid = sh.get("method_id")
    label = SHIPPING_LV.get(mid) or (sh.get("method") or "")
    if sh.get("parcel_machine"):
        label = f"Pakomāts: {sh['parcel_machine']}"
    elif sh.get("box_storage"):
        label = f"BOX Storage: {sh['box_storage']}"
    return label


def order_row(o):
    created = parse_ts(o.get("created_at"))
    cust = o.get("customer") or {}
    totals = o.get("totals") or {}
    items = o.get("items") or []
    src = o.get("source") or {}
    first, last = src.get("first"), src.get("last")

    if first or last:
        source, tips, campaign, ad_ids, landing = classify(last or first)
        f_src, f_tips, *_ = classify(first or last)
        first_label = source_label(f_src, f_tips) if first else NO_DATA
        ft = parse_ts((first or {}).get("ts"))
        days = max((created - ft).days, 0) if (ft and created) else ""
    else:
        source = tips = first_label = NO_DATA
        campaign = ad_ids = landing = ""
        days = ""

    status = STATUS_LV.get(o.get("status"), o.get("status") or "")
    if o.get("deleted"):
        status += DELETED_SUFFIX
    name = " ".join(x for x in ((cust.get("name") or "").strip(), (cust.get("surname") or "").strip()) if x)
    company = cust.get("company_name") if cust.get("is_company") else ""
    reg_no = cust.get("reg_no") if cust.get("is_company") else ""
    qty = sum(num(i.get("quantity")) or 0 for i in items)
    products = "; ".join(f"{num(i.get('quantity'))}× {(i.get('name') or '').strip()}" for i in items)

    by_name = {
        "Datums": sheet_serial(created) if created else "",
        "Vārds, uzvārds": safe(name),
        "E-pasts": safe(cust.get("email")),
        "Preces": safe(products),
        "Daudzums": qty,
        "Summa ar PVN": num(totals.get("with_vat")),
        "Source": safe(source),
        "Tips": tips,
        "Pirmais avots": safe(first_label),
        "Kampaņa": safe(campaign),
        "Landing URL": safe(landing),
        "Dienas no pirmās vizītes": days,
        "Nr.": safe(o.get("order_nr")),
        "Uzņēmums": safe(company),
        "Reģ. nr.": safe(reg_no),
        "Summa bez PVN": num(totals.get("without_vat")),
        "Piegāde (EUR)": num(totals.get("shipping")),
        "Atlaide (EUR)": num(totals.get("discount")),
        "Kupons": safe(o.get("coupon")),
        "Statuss": status,
        "Piegādes veids": safe(shipping_label(o.get("shipping"))),
        "Valsts": safe((o.get("shipping") or {}).get("country_name")),
        "Reklāmas ID": safe(ad_ids),
        "Ierīce": device(src.get("user_agent")),
        "ID": int(o["id"]),
    }
    assert set(by_name) == set(HEADERS)
    row = [by_name[h] for h in HEADERS]
    assert len(row) == NCOLS
    return row


# ---------------------------------------------------------------- plāns

def merge(*batches):
    """Apvieno pēc id; uzvar jaunākais updated_at (vienādam - pēdējais)."""
    out = {}
    for batch in batches:
        for o in batch:
            oid = int(o["id"])
            prev = out.get(oid)
            if prev is None:
                out[oid] = o
                continue
            a, b = parse_ts(prev.get("updated_at")), parse_ts(o.get("updated_at"))
            if a is None or b is None or b >= a:
                out[oid] = o
    return out


def plan(existing, orders, prune=False):
    """Tīra funkcija: ko darīt ar tabulu.

    existing: {tab: [id vai None katrai datu rindai, sākot ar 2. rindu]}
    orders:   {id: order}
    Atgriež {"update": {tab: [(rinda, order)]}, "delete": {tab: [rinda, ...]},
             "insert": {tab: [order, ...]}}. Rindas ir 1-bāzētas (galvene = 1).
    Dublikāti (tas pats ID vairākkārt) tiek izdzēsti, paliek pirmais.
    prune=True (kolonnu pārkārtošana): rindas, kuru ID nav orders, tiek izdzēstas.
    """
    where = {}
    upd = {t: [] for t in TABS}
    dele = {t: [] for t in TABS}
    ins = {t: [] for t in TABS}
    for tab in TABS:
        for i, oid in enumerate(existing.get(tab, [])):
            if oid is None:
                continue
            row = i + 2
            if oid in where:
                dele[tab].append(row)
            else:
                where[oid] = (tab, row)
    if prune:
        for oid, (tab, row) in where.items():
            if oid not in orders:
                dele[tab].append(row)
    for oid in sorted(orders):
        o = orders[oid]
        target = tab_for(o)
        if oid in where:
            tab, row = where[oid]
            if tab == target:
                upd[tab].append((row, o))
            else:
                dele[tab].append(row)
                ins[target].append(o)
        else:
            ins[target].append(o)
    for t in TABS:
        dele[t] = sorted(set(dele[t]), reverse=True)
        ins[t].sort(key=lambda o: int(o["id"]), reverse=True)
    return {"update": upd, "delete": dele, "insert": ins}


def max_updated(orders, start=None):
    best = start
    for o in orders:
        t = parse_ts(o.get("updated_at")) or parse_ts(o.get("created_at"))
        if t and (best is None or t > best):
            best = t
    return best


# ---------------------------------------------------------------- Sheets

# Izskats kā paraugtabulai (2026-12-18): galvene #EDEFF2, trekna, 10 pt, pa kreisi,
# bez pārnešanas, parasts augstums; fiksēta 1. rinda, filtrs redzamajām kolonnām,
# bez joslām un lapu krāsām; "Reklāma" iekrāsota oranža.
HEADER_BG = {"red": 0.92941177, "green": 0.9372549, "blue": 0.9490196}  # #EDEFF2
AD_BG = {"red": 1, "green": 0.8980392, "blue": 0.8}                    # #FFE5CC
HEADER_PX = 21
FORMATS = {
    "datetime": {"type": "DATE_TIME", "pattern": "dd.mm.yyyy hh:mm"},
    "money": {"type": "NUMBER", "pattern": "#,##0.00"},
    "int": {"type": "NUMBER", "pattern": "0"},
    "text": {"type": "TEXT"},
}
# Noformējuma versija lapā _sync A3:B3. Mainot noformējumu, palielini - nākamais
# cikls noformējumu uzliks no jauna (galvenes maiņa to izdara arī bez šī).
LAYOUT_VERSION = "2"
PROTECT_HEADER = "Galvene: to uztur sync"
PROTECT_SYNC = "Sync tehniskā lapa: nemainīt"

_gs_sleep = time.sleep  # testi aizstāj


def _net_errors():
    errs = [ConnectionError, TimeoutError, http.client.HTTPException]
    try:
        import requests
        errs += [requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                 requests.exceptions.ChunkedEncodingError]
    except ImportError:
        pass
    try:
        from google.auth.exceptions import TransportError
        errs.append(TransportError)
    except ImportError:
        pass
    return tuple(errs)


def _gs_status(e):
    """HTTP kods no gspread APIError (response.status_code, code vai '[503]' tekstā)."""
    code = getattr(getattr(e, "response", None), "status_code", None)
    if code is None:
        code = getattr(e, "code", None)
    if code is None:
        m = re.search(r"\[(\d{3})\]", str(e))
        code = m.group(1) if m else None
    try:
        return int(code)
    except (TypeError, ValueError):
        return None


def _transient(e):
    """Īss iemesls, ja kļūda ir īslaicīga (vērts atkārtot); citādi None."""
    try:
        from gspread.exceptions import APIError
    except ImportError:
        APIError = ()
    if APIError and isinstance(e, APIError):
        code = _gs_status(e)
        return f"Sheets {code}" if code in RETRY_CODES else None
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}" if e.code in RETRY_CODES else None
    if isinstance(e, (urllib.error.URLError, *_net_errors())):
        return f"tīkla kļūda {e.__class__.__name__}"
    return None


def gs(fn, *a, **kw):
    """Sheets izsaukums ar atkārtojumiem tikai lasīšanai un idempotentiem ierakstiem."""
    for attempt in range(len(RETRY_SLEEPS) + 1):
        try:
            return fn(*a, **kw)
        except Exception as e:
            why = _transient(e)
            if why is None or attempt == len(RETRY_SLEEPS):
                raise
        print(f"{why} - atkārtoju pēc {RETRY_SLEEPS[attempt]} s", file=sys.stderr)
        _gs_sleep(RETRY_SLEEPS[attempt])


def verified(do, read, before, after):
    """Neidempotents ieraksts ar pārbaudītu atkārtojumu.

    Pēc īslaicīgas kļūdas nolasa tabulu: ja tā jau ir 'after', ieraksts notika un
    pazuda tikai atbilde; ja tā vēl ir 'before', atkārto; citādi apstājas, un
    nākamais cikls plāno no jauna (kursors netiek pārbīdīts). Ja ID neatšķiras
    (tikai pārrakstīšana savās vietās), ieraksts ir idempotents un tiek atkārtots.
    """
    for attempt in range(len(RETRY_SLEEPS) + 1):
        try:
            return do()
        except Exception as e:
            why = _transient(e)
            if why is None or attempt == len(RETRY_SLEEPS):
                raise
        print(f"{why} - pārbaudu tabulu pēc {RETRY_SLEEPS[attempt]} s", file=sys.stderr)
        _gs_sleep(RETRY_SLEEPS[attempt])
        now = read()
        if before != after and now == after:
            return None  # ieraksts notika, pazuda tikai atbilde
        if now != before:
            raise RuntimeError("tabula mainījās ieraksta laikā - nākamais cikls plānos no jauna")
    return None


def cond_rules(sid):
    def rule(name, ctype, text):
        i = COL[name]
        return {"addConditionalFormatRule": {"rule": {
            "ranges": [{"sheetId": sid, "startRowIndex": 1,
                        "startColumnIndex": i, "endColumnIndex": i + 1}],
            "booleanRule": {
                "condition": {"type": ctype, "values": [{"userEnteredValue": text}]},
                "format": {"backgroundColor": AD_BG, "textFormat": {"bold": True}}}},
            "index": 0}}
    return [rule("Tips", "TEXT_EQ", "Reklāma"),
            rule("Pirmais avots", "TEXT_CONTAINS", "(reklāma)")]


def setup_requests(s, index):
    """Pilns datu lapas noformējums. s = lapas metadati (vecās joslas un krāsošanas
    noteikumi tiek izdzēsti, lai nekas neuzkrājas)."""
    sid = s["properties"]["sheetId"]
    reqs = [{"deleteBanding": {"bandedRangeId": b["bandedRangeId"]}}
            for b in s.get("bandedRanges", [])]
    reqs += [{"deleteConditionalFormatRule": {"sheetId": sid, "index": 0}}
             for _ in s.get("conditionalFormats", [])]
    reqs += [
        {"updateSheetProperties": {
            "properties": {"sheetId": sid, "index": index,
                           "gridProperties": {"frozenRowCount": 1}},
            "fields": "index,gridProperties.frozenRowCount,tabColorStyle"}},
        {"repeatCell": {
            "range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": 1},
            "cell": {"userEnteredFormat": {
                "backgroundColor": HEADER_BG,
                "textFormat": {"bold": True, "fontSize": 10},
                "horizontalAlignment": "LEFT", "wrapStrategy": "OVERFLOW_CELL"}},
            "fields": "userEnteredFormat"}},
        {"updateDimensionProperties": {
            "range": {"sheetId": sid, "dimension": "ROWS", "startIndex": 0, "endIndex": 1},
            "properties": {"pixelSize": HEADER_PX}, "fields": "pixelSize"}},
        {"updateDimensionProperties": {
            "range": {"sheetId": sid, "dimension": "COLUMNS",
                      "startIndex": ID_IDX, "endIndex": ID_IDX + 1},
            "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}},
        {"setBasicFilter": {"filter": {"range": {
            "sheetId": sid, "startRowIndex": 0, "startColumnIndex": 0,
            "endColumnIndex": ID_IDX}}}},
    ]
    for i, (name, width, kind) in enumerate(COLUMNS):
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
            "properties": {"pixelSize": width}, "fields": "pixelSize"}})
        fmt = {"numberFormat": FORMATS[kind],
               "wrapStrategy": "CLIP" if name == "Landing URL" else "OVERFLOW_CELL"}
        reqs.append({"repeatCell": {
            "range": {"sheetId": sid, "startRowIndex": 1, "startColumnIndex": i, "endColumnIndex": i + 1},
            "cell": {"userEnteredFormat": fmt},
            "fields": "userEnteredFormat.numberFormat,userEnteredFormat.wrapStrategy"}})
    reqs.extend(cond_rules(sid))
    return reqs


def protect_requests(sheet_meta, sid, desc, header_only):
    """Brīdinājuma aizsardzība (warningOnly), ja tādas ar šo aprakstu vēl nav."""
    if any(pr.get("description") == desc for pr in sheet_meta.get("protectedRanges", [])):
        return []
    rng = {"sheetId": sid}
    if header_only:
        rng.update({"startRowIndex": 0, "endRowIndex": 1})
    return [{"addProtectedRange": {"protectedRange": {
        "range": rng, "description": desc, "warningOnly": True}}}]


def open_sheet(sheet_id):
    import gspread
    if "GSA_JSON" in os.environ:
        gc = gspread.service_account_from_dict(json.loads(os.environ["GSA_JSON"]))
    else:
        gc = gspread.service_account(filename=os.environ.get(
            "GSA_FILE", os.path.expanduser("~/.config/gspread/service_account.json")))
    return gs(gc.open_by_key, sheet_id)


def ensure_tabs(sh, headers, layout):
    """Izveido un noformē Pasūtījumi, Nenoformēti un slēpto _sync.

    headers: {lapa: 1. rindas vērtības} no read_state; layout: _sync A3:B3 versija.
    Noformējumu liek no jauna tikai, ja galvene atšķiras vai mainījusies versija;
    aizsardzību un _sync paslēpšanu pārbauda katru reizi.
    """
    import gspread
    meta = gs(sh.fetch_sheet_metadata)
    sheets = {x["properties"]["title"]: x for x in meta["sheets"]}
    reqs = []
    if TAB_DONE not in sheets and len(sheets) == 1:
        only = next(iter(sheets.values()))
        if only["properties"]["title"] not in (TAB_OTHER, TAB_SYNC):
            reqs.append({"updateSheetProperties": {
                "properties": {"sheetId": only["properties"]["sheetId"], "title": TAB_DONE},
                "fields": "title"}})
    props = meta.get("properties", {})
    if props.get("locale") != "lv_LV" or props.get("timeZone") != "Europe/Riga":
        reqs.append({"updateSpreadsheetProperties": {
            "properties": {"locale": "lv_LV", "timeZone": "Europe/Riga"},
            "fields": "locale,timeZone"}})
    if reqs:
        gs(sh.batch_update, {"requests": reqs})

    wss = {}
    for title in TABS:
        try:
            ws = gs(sh.worksheet, title)
        except gspread.WorksheetNotFound:
            ws = gs(sh.add_worksheet, title=title, rows=100, cols=NCOLS)
        if ws.col_count < NCOLS:
            gs(ws.resize, cols=NCOLS)
        wss[title] = ws
    try:
        sync_ws = gs(sh.worksheet, TAB_SYNC)
    except gspread.WorksheetNotFound:
        sync_ws = gs(sh.add_worksheet, title=TAB_SYNC, rows=5, cols=2)

    by_id = {x["properties"]["sheetId"]: x for x in gs(sh.fetch_sheet_metadata)["sheets"]}
    setup = []
    for idx, title in enumerate(TABS):
        ws = wss[title]
        header = headers.get(title) or []
        if header[:NCOLS] != HEADERS:
            gs(ws.update, range_name=f"A1:{LAST_COL}1", values=[HEADERS], value_input_option="RAW")
        if header[:NCOLS] != HEADERS or layout != LAYOUT_VERSION:
            setup.extend(setup_requests(by_id[ws.id], idx))
        setup.extend(protect_requests(by_id[ws.id], ws.id, PROTECT_HEADER, True))
    sync_meta = by_id[sync_ws.id]
    if not sync_meta["properties"].get("hidden"):
        setup.append({"updateSheetProperties": {
            "properties": {"sheetId": sync_ws.id, "hidden": True, "index": len(TABS)},
            "fields": "hidden,index"}})
    setup.extend(protect_requests(sync_meta, sync_ws.id, PROTECT_SYNC, False))
    if setup:
        gs(sh.batch_update, {"requests": setup})
    if layout != LAYOUT_VERSION:
        gs(sync_ws.update, range_name="A3:B3", values=[["noformējums", LAYOUT_VERSION]],
           value_input_option="RAW")
    return wss, sync_ws


def read_ids(ws):
    """ID kolonnas vērtības (bez formatējuma) katrai datu rindai, sākot ar 2. rindu."""
    vals = gs(ws.get, f"{ID_COL}2:{ID_COL}", value_render_option="UNFORMATTED_VALUE")
    out = []
    for r in vals:
        v = r[0] if r else ""
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            out.append(None)
    # get() nogriež beigu tukšās rindas; tās nav datu rindas
    return out


def write_sync(sync_ws, cursor):
    vals = [["Atjaunots", datetime.now(RIGA).strftime("%d.%m.%Y %H:%M") + " (Rīgas laiks)"]]
    if cursor is not None:
        vals.append(["updated_since", cursor.isoformat()])
    gs(sync_ws.update, range_name=f"A1:B{len(vals)}", values=vals, value_input_option="RAW")


def cell(v):
    """Vērtība updateCells pieprasījumam. Teksts vienmēr stringValue (kā RAW)."""
    if v is None or v == "":
        return {}
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return {"userEnteredValue": {"numberValue": v}}
    return {"userEnteredValue": {"stringValue": str(v)}}


def row_data(o):
    return {"values": [cell(v) for v in order_row(o)]}


def id_counts(ids):
    return Counter(i for i in ids if i is not None)


def expected_ids(existing, p):
    """Kādi ID (ar skaitu) būs katrā lapā pēc plāna izpildes."""
    out = {}
    for tab in TABS:
        gone = set(p["delete"][tab])
        c = Counter(oid for i, oid in enumerate(existing.get(tab, []))
                    if oid is not None and i + 2 not in gone)
        c.update(int(o["id"]) for o in p["insert"][tab])
        out[tab] = c
    return out


def apply_requests(wss, p):
    """Viss cikla ieraksts vienā batchUpdate (Sheets to izpilda atomāri):
    1. pārrakstīšana savās vietās (pirms dzēšanas, rindu numuri vēl derīgi),
    2. dzēšana dilstošā secībā, 3. jaunās rindas zem galvenes, 4. kārtošana pēc ID."""
    reqs = []
    for tab in TABS:
        sid = wss[tab].id
        for row, o in p["update"][tab]:
            reqs.append({"updateCells": {
                "start": {"sheetId": sid, "rowIndex": row - 1, "columnIndex": 0},
                "rows": [row_data(o)], "fields": "userEnteredValue"}})
    for tab in TABS:
        for row in p["delete"][tab]:
            reqs.append({"deleteDimension": {"range": {
                "sheetId": wss[tab].id, "dimension": "ROWS",
                "startIndex": row - 1, "endIndex": row}}})
    for tab in TABS:
        sid = wss[tab].id
        ins = p["insert"][tab]
        if ins:
            reqs.append({"insertDimension": {
                "range": {"sheetId": sid, "dimension": "ROWS",
                          "startIndex": 1, "endIndex": 1 + len(ins)},
                "inheritFromBefore": False}})
            reqs.append({"updateCells": {
                "start": {"sheetId": sid, "rowIndex": 1, "columnIndex": 0},
                "rows": [row_data(o) for o in ins], "fields": "userEnteredValue"}})
        if ins or p["delete"][tab]:
            # Visa rindas platumā: lietotāja kolonnas pa labi no ID paliek pie savas rindas.
            reqs.append({"sortRange": {
                "range": {"sheetId": sid, "startRowIndex": 1},
                "sortSpecs": [{"dimensionIndex": ID_IDX, "sortOrder": "DESCENDING"}]}})
    return reqs


def apply(sh, wss, p, existing):
    stats = {"update": sum(len(p["update"][t]) for t in TABS),
             "delete": sum(len(p["delete"][t]) for t in TABS),
             "insert": sum(len(p["insert"][t]) for t in TABS)}
    reqs = apply_requests(wss, p)
    if reqs:
        before = {tab: id_counts(existing.get(tab, [])) for tab in TABS}
        after = expected_ids(existing, p)
        verified(lambda: sh.batch_update({"requests": reqs}),
                 lambda: {tab: id_counts(read_ids(wss[tab])) for tab in TABS},
                 before, after)
    return stats


def read_state(sh):
    """Tikai lasīšana: esošie ID un galvenes abās lapās, kursors un noformējuma
    versija no _sync (trūkstoša lapa = tukša)."""
    titles = {ws.title: ws for ws in gs(sh.worksheets)}
    existing, headers = {}, {}
    for tab in TABS:
        ws = titles.get(tab)
        existing[tab] = read_ids(ws) if ws else []
        headers[tab] = gs(ws.row_values, 1) if ws else []
    cursor, layout = None, None
    if TAB_SYNC in titles:
        for row in gs(titles[TAB_SYNC].get, "A2:B3"):
            if len(row) > 1 and row[0] == "updated_since":
                cursor = parse_ts(row[1])
            elif len(row) > 1 and row[0] == "noformējums":
                layout = row[1]
    return {"existing": existing, "headers": headers, "cursor": cursor, "layout": layout}


def run(token, sheet_id, opener=None, sleep=time.sleep, sheet=None, url=None):
    api = LamelaApi(token, opener=opener, sleep=sleep, url=url or API_URL)
    sh = sheet or open_sheet(sheet_id)
    st = read_state(sh)
    existing = st["existing"]
    # Ja kāda lapa ir ar citu galveni (citā kolonnu secībā), visas rindas jāpārraksta:
    # pilna ielāde, katra esošā rinda tiek pārrakstīta, rindas bez pasūtījuma - dzēstas.
    relayout = any(h and h[:NCOLS] != HEADERS for h in st["headers"].values())
    cursor = None if relayout else st["cursor"]

    # --- visa ielāde pirms jebkāda ieraksta (arī pirms lapu noformēšanas)
    if cursor is None:
        fetched_new = api.since(0)
        fetched_upd = []
    else:
        max_id = max((i for ids in existing.values() for i in ids if i is not None), default=0)
        fetched_new = api.since(max_id)
        fetched_upd = api.updated((cursor - OVERLAP).isoformat())
    orders = merge(fetched_new, fetched_upd)

    wss, sync_ws = ensure_tabs(sh, st["headers"], st["layout"])
    p = plan(existing, orders, prune=relayout)
    stats = apply(sh, wss, p, existing)
    new_cursor = max_updated(orders.values(), cursor)
    write_sync(sync_ws, new_cursor)
    final = sum(1 for o in orders.values() if is_final(o))
    # Žurnālā tikai skaitļi un laiks - nekādu vārdu, e-pastu vai pasūtījumu numuru
    # (publiska repozitorija darbplūsmas žurnālu var redzēt jebkurš).
    print(f"Ielādēti {len(orders)} (jauni {len(fetched_new)}, mainīti {len(fetched_upd)}, "
          f"noformēti {final}){'; kolonnas pārkārtotas' if relayout else ''}; "
          f"ievietoti {stats['insert']}, pārrakstīti {stats['update']}, "
          f"izdzēsti/pārvietoti {stats['delete']}; API pieprasījumi {api.requests}; "
          f"kursors {new_cursor.isoformat() if new_cursor else '-'}")
    return stats


def brief_error(e):
    """Kļūdas apraksts žurnālam bez datiem: Google kļūdām tikai kods un statuss."""
    try:
        from gspread.exceptions import APIError
    except ImportError:
        APIError = ()
    if APIError and isinstance(e, APIError):
        status = ""
        try:
            status = e.response.json().get("error", {}).get("status", "")
        except Exception:
            pass
        return f"Google Sheets {_gs_status(e) or '?'} {status}".strip()
    if isinstance(e, (ApiError, RuntimeError)):
        return str(e)[:200]
    return e.__class__.__name__


# ---------------------------------------------------------------- kļūmju sērija

# Viena Lamela API kļūme nav sarkans cikls; trešā pēc kārtas (~45 min) ir.
# Sērija ir "ik 15 min cikls bez nevienas veiksmes", tāpēc 3 = ~45 min kā Workera sargam.
FAIL_AFTER = 3
MARKER = "lamela-api-down"  # anotācijas virsraksts, ko nākamie cikli nolasa atpakaļ
GH_API = "https://api.github.com"


def decide_exit(previous_streak, this_run):
    """(izejas kods, jaunā sērija, ziņojums). this_run: 'ok' | 'api_fail' | 'other_error'.

    previous_streak - cik API kļūmes pēc kārtas bija pirms šī cikla.
    Sarkans (1) ir: jebkura cita kļūda uzreiz; API kļūme, ja tā ir FAIL_AFTER. vai vēlāka
    (dīkstāve turpinās - paliek sarkans). Veiksme sēriju nonullē.
    """
    if this_run == "ok":
        return 0, 0, ""
    if this_run == "other_error":
        return 1, 0, ""
    if this_run != "api_fail":
        raise ValueError(this_run)
    streak = max(0, int(previous_streak)) + 1
    if streak >= FAIL_AFTER:
        return 1, streak, f"Lamela API nav pieejams {streak}. ciklu pēc kārtas"
    return 0, streak, f"Lamela API nav pieejams ({streak}. reize pēc kārtas; sarkans no {FAIL_AFTER}.)"


def _gh_get(url, token):
    req = urllib.request.Request(url, headers={
        "authorization": f"Bearer {token}",
        "accept": "application/vnd.github+json",
        "x-github-api-version": "2022-11-28",
        "user-agent": "lamela-orders-sync",
    })
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def read_api_fail_streak(env=os.environ, get=_gh_get):
    """Cik pēdējie pabeigtie cikli (bez šī) pēc kārtas bija API kļūmes; 0..FAIL_AFTER-1.

    Cikls ir API kļūme, ja tā darba anotācijās ir virsraksts MARKER (to raksta main()).
    Atceltie cikli netiek skaitīti. Jebkura kļūda te ir izņēmums - izsaucējs izlemj.
    """
    token, repo = env.get("GITHUB_TOKEN"), env.get("GITHUB_REPOSITORY")
    wf_ref, current = env.get("GITHUB_WORKFLOW_REF", ""), str(env.get("GITHUB_RUN_ID", ""))
    if not (token and repo and wf_ref):
        raise RuntimeError("nav GitHub vides - sēriju nevar nolasīt")
    wf = wf_ref.split("@")[0].rsplit("/", 1)[-1]
    base = f"{GH_API}/repos/{repo}/actions"
    runs = get(f"{base}/workflows/{urllib.parse.quote(wf)}/runs?status=completed&per_page=10", token)
    previous = [r for r in runs.get("workflow_runs", [])
                if str(r["id"]) != current and r.get("conclusion") not in ("cancelled", "skipped")]
    streak = 0
    for r in previous[:FAIL_AFTER - 1]:
        jobs = get(f"{base}/runs/{r['id']}/jobs?per_page=10", token).get("jobs", [])
        marked = False
        for j in jobs:
            notes = get(f"{j['check_run_url']}/annotations?per_page=100", token)
            marked = marked or any(_has_marker(a) for a in notes)
        if not marked:
            break
        streak += 1
    return streak


def _has_marker(a):
    """MARKER virsrakstā vai ziņā: ja GitHub virsrakstu nesaglabātu, ziņa to vēl nes."""
    return MARKER in str(a.get("title") or "") or MARKER in str(a.get("message") or "")


def _annotation(level, text):
    """GitHub darbplūsmas komanda; MARKER virsrakstā un ziņā ļauj nākamajam ciklam to atrast."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::{level} title={MARKER}::[{MARKER}] {text}"


def handle_api_unavailable(e, read_streak=None):
    """Lamela API nav pieejams pēc atkārtojumiem: izejas kods pēc kļūmju sērijas."""
    try:
        previous = (read_streak or read_api_fail_streak)()
    except Exception as err:
        # Fail-safe: sēriju nevar nolasīt -> sarkans kā pirms šīs izmaiņas. Trokšņains, bet
        # klusi miris sync ir sliktāks (sk. README / sargs).
        print(_annotation("error", f"{e}. Sērijas nolasīšana neizdevās ({brief_error(err)}) - "
                                   f"cikls sarkans drošības dēļ. Tabula netika mainīta."))
        print(f"KĻŪDA (Lamela API): {e}. Tabula netika mainīta.", file=sys.stderr)
        return 1
    code, _streak, msg = decide_exit(previous, "api_fail")
    if code:
        print(_annotation("error", f"{msg}: {e}. Tabula netika mainīta."))
        print(f"KĻŪDA (Lamela API): {e}. Tabula netika mainīta.", file=sys.stderr)
    else:
        print(_annotation("warning", f"{msg}: {e}. Tabula netika mainīta."))
    return code


def main():
    sheet_id = os.environ.get("SHEET_ID")
    if not sheet_id:
        print("KĻŪDA: SHEET_ID nav iestatīts", file=sys.stderr)
        return 1
    try:
        run(os.environ.get("LAMELA_ORDERS_API_TOKEN", ""), sheet_id)
    except ApiUnavailable as e:
        return handle_api_unavailable(e)
    except ApiError as e:
        print(f"KĻŪDA (Lamela API): {e}. Tabula netika mainīta.", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"KĻŪDA: {brief_error(e)}. Kursors nav pārbīdīts - nākamais cikls "
              f"mēģinās vēlreiz.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
