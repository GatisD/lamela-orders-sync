#!/usr/bin/env python3
"""Sargs: vai Lamela pasūtījumu sync vēl ir dzīvs (#2608).

Klusi miris sync izskatās tieši kā "jaunu pasūtījumu nav". Tāpēc ir divi sargi,
katrs citā plānotājā, un katrs uzrauga otru:

  * Cloudflare Worker (ik 15 min) palaiž sync un ziņo, ja pēdējais veiksmīgais
    sync ir vecāks par 45 min - tas aptver gan sync kļūdas, gan GitHub dīkstāvi.
  * Šis skripts darbojas GitHub Actions katrā palaidienā (arī rezerves grafikā)
    un ziņo, ja vairāk nekā 45 min nav bijis neviena palaidiena no Workera
    (workflow_dispatch) - tātad nomiris pats Workeris. Ziņojumā ir arī _sync vecums.

Bez GitHub vides (lokāli) skripts tikai pārbauda _sync atzīmi un krīt ar izeju 1,
ja tā ir vecāka par slieksni.

Ziņo Telegram, ja ir TG_BOT_TOKEN un TG_CHAT_ID („čats” vai „čats:tēma”).
Atkārtoti ziņo ne biežāk kā reizi 6 stundās; pēdējās ziņas laiks _sync A4:B4.
Žurnālā tikai laiki un minūtes - tabulas saturu skripts nelasa.
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import sync

LAPA = os.environ.get("FRESHNESS_WS", "_sync")
# 15 min cikls + rezerve diviem izlaistiem: 45 min nozīmē "kaut kas tiešām nestrādā".
SLIEKSNIS_MIN = int(os.environ.get("SLIEKSNIS_MIN", "45"))
ATKARTOT = timedelta(hours=6)
RIGA = ZoneInfo("Europe/Riga")
ATZIME = "sargs ziņoja"


def vecums_min(teksts, tagad=None):
    """'18.12.2026 14:05 (Rīgas laiks)' -> minūtes kopš tā brīža. ValueError, ja nav laiks."""
    pedejais = datetime.strptime(teksts.split(" (")[0].strip(), "%d.%m.%Y %H:%M").replace(tzinfo=RIGA)
    return ((tagad or datetime.now(RIGA)) - pedejais).total_seconds() / 60


def jazino(problema, pedeja_zina, pedejais_labais, tagad):
    """Vai sūtīt ziņu: ir problēma un (vēl nav ziņots par šo gadījumu vai pagājušas 6 h)."""
    if not problema:
        return False
    if pedeja_zina is None:
        return True
    if pedejais_labais is not None and pedeja_zina < pedejais_labais:
        return True  # iepriekšējā ziņa bija par citu, jau beigušos gadījumu
    return tagad - pedeja_zina >= ATKARTOT


def _http_json(url, headers, data=None):
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def pedejais_dispatch(env=os.environ, get=_http_json):
    """Pēdējā workflow_dispatch palaidiena sākuma laiks (UTC) vai None.

    None arī tad, ja GitHub vides nav (lokāla palaišana) - tad Workeri nepārbauda.
    """
    token, repo = env.get("GITHUB_TOKEN"), env.get("GITHUB_REPOSITORY")
    ref = env.get("GITHUB_WORKFLOW_REF", "")  # owner/repo/.github/workflows/sync.yml@refs/...
    if not (token and repo and ref):
        return None
    wf = ref.split("@")[0].rsplit("/", 1)[-1]
    url = (f"https://api.github.com/repos/{repo}/actions/workflows/{urllib.parse.quote(wf)}"
           f"/runs?event=workflow_dispatch&per_page=1")
    data = sync.gs(get, url, {"authorization": f"Bearer {token}",
                              "accept": "application/vnd.github+json",
                              "x-github-api-version": "2022-11-28"})
    runs = data.get("workflow_runs") or []
    if not runs:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    return datetime.fromisoformat(runs[0]["created_at"].replace("Z", "+00:00"))


def telegram(teksts, env=os.environ, post=_http_json):
    token, chat = env.get("TG_BOT_TOKEN"), env.get("TG_CHAT_ID")
    if not (token and chat):
        print("Telegram nav iestatīts - ziņa tikai žurnālā.", file=sys.stderr)
        return False
    # Tēma tajā pašā noslēpumā: viena cipara noslēpumu GitHub maskētu visā žurnālā.
    chat, _, tema = chat.rpartition(":") if ":" in chat else (chat, "", "")
    body = {"chat_id": chat, "text": teksts}
    if tema:
        body["message_thread_id"] = int(tema)
    sync.gs(post, f"https://api.telegram.org/bot{token}/sendMessage",
            {"content-type": "application/json"}, json.dumps(body).encode("utf-8"))
    return True


def main():
    sheet_id = os.environ.get("SHEET_ID")
    if not sheet_id:
        print("KĻŪDA: SHEET_ID nav iestatīts", file=sys.stderr)
        return 1
    import gspread

    try:
        ws = sync.gs(sync.open_sheet(sheet_id).worksheet, LAPA)
    except gspread.exceptions.WorksheetNotFound:
        print(f"KĻŪDA: lapas '{LAPA}' nav - sync nav noskrējis nevienu reizi.", file=sys.stderr)
        return 1

    vals = {r[0]: r[1].strip() for r in sync.gs(ws.get, "A1:B4") if len(r) > 1}
    laiks = vals.get("Atjaunots", "")
    try:
        vecums = vecums_min(laiks) if laiks else None
    except ValueError:
        vecums = None
    svaigs = vecums is not None and vecums <= SLIEKSNIS_MIN
    apraksts = (f"pēdējais _sync pirms {vecums:.0f} min ({laiks})" if vecums is not None
                else "_sync atjaunināšanas atzīmes nav")
    print(("Sync dzīvs: " if svaigs else "Sync NAV svaigs: ") + apraksts + ".")

    tagad = datetime.now(timezone.utc)
    try:
        disp = pedejais_dispatch()
    except Exception as e:  # GitHub API kļūme nav iemesls trauksmei par Workeri
        print(f"Workera pārbaude neizdevās: {sync.brief_error(e)}", file=sys.stderr)
        disp = None
    if disp is not None:
        disp_min = (tagad - disp).total_seconds() / 60
        workeris_dzivs = disp_min <= SLIEKSNIS_MIN
        print(f"Pēdējais Workera palaidiens pirms {disp_min:.0f} min.")
        try:
            pedeja = datetime.fromisoformat(vals[ATZIME]) if vals.get(ATZIME) else None
        except ValueError:
            pedeja = None
        if jazino(not workeris_dzivs, pedeja, disp, tagad):
            teksts = (f"Lamela pasūtījumu sync: Cloudflare Workeris nav palaidis sync "
                      f"{disp_min:.0f} min (slieksnis {SLIEKSNIS_MIN}). Darbojas tikai GitHub "
                      f"rezerves grafiks; {apraksts}.")
            print("TRAUKSME: " + teksts)
            try:
                if telegram(teksts):
                    sync.gs(ws.update, range_name="A4:B4", values=[[ATZIME, tagad.isoformat()]],
                            value_input_option="RAW")
            except Exception as e:
                print(f"Telegram ziņa neizdevās: {sync.brief_error(e)}", file=sys.stderr)
    return 0 if svaigs else 1


if __name__ == "__main__":
    sys.exit(main())
