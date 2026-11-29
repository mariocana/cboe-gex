#!/usr/bin/env python3
"""Servizio GEX: scatta da solo la catena SPX agli orari del piano e ne espone i numeri in JSON (api.py).
In sessione la riscarica ogni 5 minuti per il live (come si spostano flip e gamma massimo).
Non ha pagine: l'interfaccia e' la scheda GEX di Mario Desk (../mario-desk), che passa dal suo proxy.

Un solo processo: il server web e, in un thread, lo scheduler. Stanno insieme perche'
leggono e scrivono gli stessi file: su Railway un cron separato non vedrebbe il volume.

    python3 app.py                       # in locale su http://127.0.0.1:8000/api/stato
    GEX_PASSWORD=... python3 app.py      # con password, ascolta su tutte le interfacce

Variabili: GEX_PASSWORD (su Railway serve o questa o GEX_PUBBLICO=1), GEX_PUBBLICO=1 (API
aperta a tutti ma di sola lettura: senza password, niente scatti manuali), PORT, GEX_DATI (cartella dei dati; su
Railway basta montare un volume), GEX_SCHEDULER=0 per spegnere gli scatti automatici,
GEX_LIVE=0 per spegnere
il live ogni 5 minuti.
"""
import base64
import hmac
import json
import os
import re
import sys
import threading
import time as tempo
import traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import scarica_gex as g
import storico

# Orari di New York, cosi' i cambi di ora legale non richiedono modifiche.
SLOT = [("0230", "mattina, piano di giornata (8:30 a Roma)"),
        ("0920", "prima dell'apertura cash: EM 0DTE della giornata (15:20 a Roma)"),
        ("0947", "primo dato dopo l'apertura (15:47 a Roma)"),
        ("1540", "prima della chiusura (21:40 a Roma)"),
        ("1620", "barre a 1 minuto della sessione (22:20 a Roma)")]
AUTOMATICI = ["SPX"]                 # solo SPX dal 28/11/2026 (NDX tolto)
LIVE = [] if os.getenv("GEX_LIVE", "1") == "0" else ["SPX"]
LIVE_OGNI = 300                      # secondi fra due scatti live
LIVE_REFRESH = 60                    # secondi fra due aggiornamenti della vista live di Mario Desk
STABILE_DA = 10 * 60                 # prima delle 10:00 NY il volume e' minimo e il flip salta
LIVE_ORARIO = (9 * 60 + 45, 16 * 60 + 15)   # minuti a New York: il dato CBOE e' indietro di 15
FINESTRA = timedelta(minutes=30)     # se uno scatto fallisce, riprova per mezz'ora
PAUSA_RIPROVA = 180                  # secondi fra due tentativi
NOME_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{4}_SPX\.json\.gz$")
PASSWORD = os.getenv("GEX_PASSWORD", "")
SU_RAILWAY = bool(os.getenv("RAILWAY_SERVICE_ID"))
PUBBLICO = os.getenv("GEX_PUBBLICO") == "1"
SOLA_LETTURA = PUBBLICO and not PASSWORD   # aperto a tutti: nessuno puo' far partire scarichi

blocco = threading.Lock()


# --- controllo dei feed -----------------------------------------------------------------
# Ogni scarico segna se il CBOE ha risposto. Dopo SOGLIA_ERRORI errori di fila (circa 5-10 minuti
# in sessione) c'e' un problema: banner rosso su tutte le pagine e /stato risponde 503 (per un
# monitor esterno come UptimeRobot).
# /health resta sempre 200: lo usa Railway per riavviare il servizio, e riavviare non sistema un feed bloccato.

SOGLIA_ERRORI = 3
STALE_MIN = 20                       # in sessione, minuti senza nessun dato nuovo
blocco_feed = threading.Lock()


def leggi_feed() -> dict:
    p = g.DATI / "feed.json"
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except ValueError:
        return {}


def scrivi_feed(f: dict) -> None:
    g.DATI.mkdir(parents=True, exist_ok=True)
    tmp = g.DATI / "feed.tmp"
    tmp.write_text(json.dumps(f, indent=1))
    tmp.replace(g.DATI / "feed.json")


def segna_feed(quale: str, ok: bool, msg: str = "") -> None:
    ora = tempo.time()
    with blocco_feed:
        f = leggi_feed()
        v = f.get(quale, {})
        if ok:
            v.update(ok_t=ora, fails=0, primo_errore=None)
        else:
            v["fails"] = v.get("fails", 0) + 1
            v["primo_errore"] = v.get("primo_errore") or ora
            v["err_t"], v["errore"] = ora, msg[:200]
        f[quale] = v
        scrivi_feed(f)


def segna_nuovo_dato() -> None:
    with blocco_feed:
        f = leggi_feed()
        f.setdefault("live", {})["nuovo_t"] = tempo.time()
        scrivi_feed(f)


def problema_feed(adesso: datetime | None = None) -> str | None:
    """Il testo del problema attuale, o None se i feed vanno."""
    adesso = adesso or datetime.now(g.ROMA)
    f = leggi_feed()
    testi = []
    for quale in ("opzioni", "barre"):
        v = f.get(quale, {})
        if v.get("fails", 0) >= SOGLIA_ERRORI:
            da = datetime.fromtimestamp(v["primo_errore"], g.ROMA)
            buono = f" Ultimo dato buono alle {datetime.fromtimestamp(v['ok_t'], g.ROMA):%H:%M} del {datetime.fromtimestamp(v['ok_t'], g.ROMA):%d/%m}." \
                if v.get("ok_t") else ""
            testi.append(f"Feed CBOE ({quale}) in errore dalle {da:%H:%M} del {da:%d/%m} (Roma), {v['fails']} tentativi di fila: "
                         f"{v.get('errore', '')}.{buono}")
    ny = adesso.astimezone(g.NY)
    m = ny.hour * 60 + ny.minute
    nuovo = f.get("live", {}).get("nuovo_t")
    if (LIVE and not testi and nuovo and ny.weekday() < 5 and LIVE_ORARIO[0] + STALE_MIN <= m < LIVE_ORARIO[1]
            and tempo.time() - nuovo > STALE_MIN * 60):
        testi.append(f"Nessun dato live nuovo da {round((tempo.time() - nuovo) / 60)} minuti, anche se i feed rispondono: "
                     "il CBOE potrebbe non aggiornare, o lo scheduler essersi fermato.")
    return " ".join(testi) or None


g.ESITO = segna_feed


# --- scatti ---------------------------------------------------------------------------

def leggi_stato() -> dict:
    p = g.DATI / "stato.json"
    return json.loads(p.read_text()) if p.exists() else {}


def scrivi_stato(chiave: str, voce: dict) -> None:
    g.DATI.mkdir(parents=True, exist_ok=True)
    stato = leggi_stato()
    stato[chiave] = voce
    tmp = g.DATI / "stato.tmp"
    tmp.write_text(json.dumps(dict(sorted(stato.items())[-60:]), indent=1))
    tmp.replace(g.DATI / "stato.json")


def scatta(sym: str) -> str:
    """Scarica e salva la catena; a mercato aperto aggiorna anche l'offset."""
    with blocco:
        g.DATI.mkdir(parents=True, exist_ok=True)
        payload = g.scarica(sym)
        p = g.salva_json(payload, datetime.now(g.ROMA), sym)
        an = None
        try:
            an = g.analizza(payload, salva=True)
        except (g.OffsetMancante, ValueError) as e:
            print(f"offset non aggiornato: {e}", flush=True)
        if an and sym in LIVE and g.in_sessione(an["ts_ny"]):
            try:
                storico.registra_live(an, payload)
            except Exception as e:
                print(f"live non aggiornato: {e}", flush=True)
        try:
            storico.registra(p.name, payload)
        except Exception as e:   # il JSON e' salvato: all'avvio successivo viene recuperato
            print(f"storico non aggiornato per {p.name}: {e}", flush=True)
        return p.name


def scatto_live(sym: str) -> str:
    """Scarica la catena e registra solo i numeri della 0DTE: il JSON grezzo non si salva."""
    with blocco:
        payload = g.scarica(sym)
        an = g.analizza(payload, salva=True)
        if not g.in_sessione(an["ts_ny"]):
            return f"dato CBOE fuori sessione ({an['ts_ny']:%Y-%m-%d %H:%M} NY)"
        nuovo = storico.registra_live(an, payload)
        if nuovo:
            segna_nuovo_dato()
        return f"{an['ts_ny']:%H:%M} NY {'registrato' if nuovo else 'gia presente, CBOE non aggiornata'}"


ultimo_live = {"t": 0.0}


def controlla_live(ora_ny: datetime) -> None:
    m = ora_ny.hour * 60 + ora_ny.minute
    if not LIVE or ora_ny.weekday() >= 5 or not LIVE_ORARIO[0] <= m < LIVE_ORARIO[1]:
        return
    if tempo.time() - ultimo_live["t"] < LIVE_OGNI - 20:
        return
    ultimo_live["t"] = tempo.time()
    for sym in LIVE:
        try:
            print(f"live {sym}: {scatto_live(sym)}", flush=True)
        except Exception as e:
            ultimo_live["t"] = tempo.time() - LIVE_OGNI + 60   # riprova fra un minuto
            print(f"live {sym}: ERRORE {e}", flush=True)


def barre_del_giorno(sym: str, ora_ny: datetime) -> str:
    with blocco:
        giorno, n = storico.salva_barre(sym)
    if giorno != f"{ora_ny:%Y-%m-%d}":
        return f"nessuna sessione oggi (ultime barre {giorno})"   # festivita' USA
    return f"{n} barre del {giorno}"


def esegui(hhmm: str, sym: str, ora_ny: datetime) -> str:
    if hhmm == "1620":
        return barre_del_giorno(sym, ora_ny)
    nome = scatta(sym)
    if hhmm == "0230":   # recupera le barre di ieri se la sera lo scatto e' saltato
        try:
            with blocco:
                storico.salva_barre(sym)
        except Exception as e:
            print(f"barre {sym} non recuperate: {e}", flush=True)
    return nome


def controlla_slot(ora_ny: datetime) -> None:
    if ora_ny.weekday() >= 5:
        return
    for hhmm, _ in SLOT:
        inizio = ora_ny.replace(hour=int(hhmm[:2]), minute=int(hhmm[2:]), second=0, microsecond=0)
        if not inizio <= ora_ny < inizio + FINESTRA:
            continue
        for sym in AUTOMATICI:
            chiave = f"{ora_ny:%Y-%m-%d}_{hhmm}_{sym}"
            voce = leggi_stato().get(chiave, {})
            if voce.get("esito") == "ok" or tempo.time() - voce.get("t", 0) < PAUSA_RIPROVA:
                continue
            tentativi = voce.get("tentativi", 0) + 1
            try:
                nome = esegui(hhmm, sym, ora_ny)
                scrivi_stato(chiave, {"esito": "ok", "file": nome, "t": tempo.time(), "tentativi": tentativi})
                print(f"slot {chiave}: {nome}", flush=True)
            except Exception as e:
                scrivi_stato(chiave, {"esito": "errore", "errore": str(e)[:200], "t": tempo.time(), "tentativi": tentativi})
                print(f"slot {chiave}: ERRORE {e}", flush=True)


def scheduler() -> None:
    while True:
        for controllo in (controlla_slot, controlla_live):
            try:
                controllo(datetime.now(g.NY))
            except Exception:
                traceback.print_exc()
        tempo.sleep(30)


def prossimo_slot(ora_ny: datetime) -> datetime:
    for giorni in range(8):
        d = ora_ny + timedelta(days=giorni)
        if d.weekday() >= 5:
            continue
        for hhmm, _ in SLOT:
            t = d.replace(hour=int(hhmm[:2]), minute=int(hhmm[2:]), second=0, microsecond=0)
            if t > ora_ny:
                return t
    raise RuntimeError("nessuno slot")


def scarichi(sym: str) -> list[str]:
    if not g.DATI.exists():
        return []
    return sorted((p.name for p in g.DATI.glob(f"*_{sym}.json.gz") if NOME_FILE.match(p.name)), reverse=True)


def float_o_none(q: dict, nome: str) -> float | None:
    try:
        return float(q.get(nome, [""])[0].replace(",", "."))
    except ValueError:
        return None


# --- live (aiuti per api.py) ------------------------------------------------------------


def ora_ny_di(r: dict) -> datetime:
    return datetime.fromisoformat(r["ts_utc"]).replace(tzinfo=timezone.utc).astimezone(g.NY)


def instabile(r: dict) -> bool:
    t = ora_ny_di(r)
    return t.hour * 60 + t.minute < STABILE_DA


def fut(r: dict, campo: str) -> float | None:
    """Valore in prezzi ES: strike SPX + offset dello stesso scatto."""
    v = r.get(campo)
    return None if v is None else v + (r["offset"] or 0)


def scatto_di_prima(righe: list[dict], minuti: int = 30) -> dict:
    limite = ora_ny_di(righe[-1]) - timedelta(minutes=minuti)
    prima = [r for r in righe if ora_ny_di(r) <= limite]
    return prima[-1] if prima else righe[0]


def novita(righe: list[dict]) -> list[str]:
    """Cosa e' cambiato: lato del flip rispetto allo scatto prima, flip e gamma max in 30 minuti."""
    righe = [r for r in righe if not instabile(r)]
    if not righe:
        return []
    ult = righe[-1]
    out = []
    if len(righe) >= 2 and righe[-2]["regime"] != ult["regime"]:
        out.append(f"Alle {ora_ny_di(ult).astimezone(g.ROMA):%H:%M} il prezzo e' passato in {ult['regime']} "
                   f"(prima {righe[-2]['regime']}).")
    prima = scatto_di_prima(righe)
    if prima is not ult:
        mins = round((ora_ny_di(ult) - ora_ny_di(prima)).total_seconds() / 60)
        for campo, nome in (("flip", "Flip"), ("gamma_max", "Gamma massimo")):
            a, b = fut(prima, campo), fut(ult, campo)
            if a is not None and b is not None and prima[campo] != ult[campo]:
                out.append(f"{nome} spostato da {a:.2f} a {b:.2f} in {mins} minuti.")
    rif = righe[0]
    if rif.get("straddle") and abs(ult["spot"] - rif["spot"]) > rif["straddle"]:
        out.append(f"Prezzo oltre il movimento atteso del primo scatto (±{rif['straddle']:.1f}): "
                   "giornata piu' ampia di quanto prezzavano le opzioni.")
    return out


# --- server ---------------------------------------------------------------------------

class Gestore(BaseHTTPRequestHandler):
    server_version = "gex"
    sys_version = ""
    ultimo_manuale: dict = {}

    def rispondi(self, codice: int, testo: str | bytes, tipo: str = "text/plain; charset=utf-8", extra: dict | None = None) -> None:
        dati = testo if isinstance(testo, bytes) else testo.encode()
        self.send_response(codice)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(dati)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(dati)

    def autorizzato(self) -> bool:
        if not PASSWORD:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(h[6:]).decode().partition(":")
            except ValueError:
                pw = ""
            if hmac.compare_digest(pw.encode(), PASSWORD.encode()):
                return True
        self.rispondi(401, "Serve la password", "text/plain; charset=utf-8", {"WWW-Authenticate": 'Basic realm="GEX"'})
        return False

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path == "/health":
            return self.rispondi(200, "ok", "text/plain")
        if url.path == "/stato":
            problema = problema_feed()
            return self.rispondi(503 if problema else 200, problema or "ok", "text/plain; charset=utf-8")
        if not self.autorizzato():
            return
        if url.path.startswith("/api/"):
            return self.rispondi_api(url)
        scarica = {"/live.csv": (storico.csv_live, "text/csv; charset=utf-8", "gex_live.csv"),
                   "/storico.csv": (storico.csv_livelli, "text/csv; charset=utf-8", "gex_livelli.csv"),
                   "/gex.db": (storico.copia_db, "application/vnd.sqlite3", "gex.db")}
        if url.path not in scarica:
            return self.rispondi(404, "Niente pagine qui: l'interfaccia e' la scheda GEX di Mario Desk (API in /api/)",
                                 "text/plain; charset=utf-8")
        fn, tipo, nome = scarica[url.path]
        try:
            self.rispondi(200, fn(), tipo, {"Content-Disposition": f'attachment; filename="{nome}"'})
        except Exception:
            traceback.print_exc()
            self.rispondi(500, "Errore interno: vedi i log", "text/plain; charset=utf-8")

    def rispondi_api(self, url, metodo: str = "GET") -> None:
        import api
        q = parse_qs(url.query, keep_blank_values=True)
        get = {"/api/stato": lambda: api.stato(), "/api/livelli": lambda: api.livelli(q),
               "/api/storico": lambda: api.storico_json(), "/api/contesto": lambda: api.contesto_json(),
               "/api/live": lambda: api.live(q), "/api/replay": lambda: api.replay(q)}
        try:
            if metodo == "POST" and url.path == "/api/scatta":
                if self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                    codice, corpo = 403, {"errore": "richiesta non ammessa"}
                else:
                    codice, corpo = api.scatta(q.get("i", ["SPX"])[0])
            elif metodo == "GET" and url.path in get:
                codice, corpo = 200, get[url.path]()
            else:
                codice, corpo = 404, {"errore": "non trovato"}
        except Exception:
            traceback.print_exc()
            codice, corpo = 500, {"errore": "errore interno: vedi i log"}
        self.rispondi(codice, json.dumps(corpo, default=str), "application/json; charset=utf-8")

    def do_POST(self) -> None:
        if not self.autorizzato():
            return
        self.rispondi_api(urlsplit(self.path), "POST")

    def log_message(self, formato, *args) -> None:
        if "/health" not in str(args[0] if args else ""):
            super().log_message(formato, *args)


class ServerDoppio(ThreadingHTTPServer):
    """IPv6 e IPv4 insieme: la rete privata di Railway (cboe-gex.railway.internal) passa da IPv6."""
    import socket as _s
    address_family = _s.AF_INET6

    def server_bind(self) -> None:
        self.socket.setsockopt(self._s.IPPROTO_IPV6, self._s.IPV6_V6ONLY, 0)
        super().server_bind()


def main() -> None:
    if SU_RAILWAY and not PASSWORD and not PUBBLICO:
        sys.exit("GEX_PASSWORD non impostata: su Railway il sito non parte senza password. "
                 "Per un sito aperto di sola lettura imposta GEX_PUBBLICO=1.")
    host = "0.0.0.0" if PASSWORD or PUBBLICO else "127.0.0.1"
    porta = int(os.getenv("PORT", "8000"))
    fatti, falliti = storico.ricostruisci()   # recupera gli scarichi non ancora nello storico
    print(f"storico: {fatti} scarichi recuperati, {len(falliti)} non riusciti", flush=True)
    if os.getenv("GEX_SCHEDULER", "1") != "0":
        threading.Thread(target=scheduler, daemon=True).start()
    print(f"GEX su {host}:{porta}, dati in {g.DATI}", flush=True)
    if host == "0.0.0.0":
        ServerDoppio(("::", porta), Gestore).serve_forever()
    else:
        ThreadingHTTPServer((host, porta), Gestore).serve_forever()


if __name__ == "__main__":
    sys.modules.setdefault("app", sys.modules["__main__"])   # api.py fa "import app": lo stesso modulo, non una copia
    main()
