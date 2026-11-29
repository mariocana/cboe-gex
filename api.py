"""L'API JSON di cboe-gex: i dati delle pagine, senza la grafica.

La disegna la scheda GEX di Mario Desk (mario-desk/web/src/components/gex/), che passa dal
proxy di mario-desk sotto /gex/api/... Tutti i prezzi sono gia' in prezzi del future (ES):
strike SPX + offset dello stesso scatto. Le pagine HTML di app.py restano per il sito da solo.

    GET  /api/stato              feed, avvisi, scatti automatici di oggi, live acceso o no
    GET  /api/livelli?f=&scad=&offset=&alta=1&c1=..&p3=     uno scarico: profilo, livelli, struttura
    POST /api/scatta?i=SPX       scatto manuale (al massimo uno al minuto)
    GET  /api/storico            gli ultimi scatti in prezzi ES
    GET  /api/contesto           la scheda di contesto (contesto.scheda)
    GET  /api/live?d=            gli scatti live di un giorno, cosa e' cambiato, profilo adesso e prima
    GET  /api/replay?d=          scatti live e barre a 1 minuto di un giorno
"""
from __future__ import annotations

import os
from datetime import date, datetime

import app as a
import contesto as ctx
import scarica_gex as g
import storico
import struttura as st

PUNTI_CURVA = 500            # la curva della struttura, ricampionata per il browser


def _roma(t: datetime) -> str:
    return t.astimezone(g.ROMA).isoformat(timespec="minutes")


def stato() -> dict:
    ora_ny = datetime.now(g.NY)
    s = a.leggi_stato()
    slot = []
    for hhmm, nome in a.SLOT:
        inizio = ora_ny.replace(hour=int(hhmm[:2]), minute=int(hhmm[2:]), second=0, microsecond=0)
        for sym in a.AUTOMATICI:
            v = s.get(f"{ora_ny:%Y-%m-%d}_{hhmm}_{sym}")
            if ora_ny.weekday() >= 5:
                esito = "weekend"
            elif v:
                esito = v["esito"]
            elif ora_ny >= inizio + a.FINESTRA:
                esito = "saltato"
            else:
                esito = "in attesa"
            slot.append({"ora_ny": f"{hhmm[:2]}:{hhmm[2:]}", "nome": nome, "indice": sym, "esito": esito,
                         "file": (v or {}).get("file"), "errore": (v or {}).get("errore"),
                         "tentativi": (v or {}).get("tentativi")})
    avvisi = []
    if a.SU_RAILWAY and not (os.getenv("GEX_DATI") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH")):
        avvisi.append("Nessun volume montato: a ogni deploy gli scarichi vanno persi.")
    if any(x["esito"] == "errore" for x in slot):
        avvisi.append("L'ultimo scatto automatico e' fallito: vedi gli scatti di oggi.")
    m = ora_ny.hour * 60 + ora_ny.minute
    inizio = ora_ny.replace(hour=a.LIVE_ORARIO[0] // 60, minute=a.LIVE_ORARIO[0] % 60)
    fine = ora_ny.replace(hour=a.LIVE_ORARIO[1] // 60, minute=a.LIVE_ORARIO[1] % 60)
    return {"problema": a.problema_feed(), "avvisi": avvisi, "sola_lettura": a.SOLA_LETTURA,
            "slot": slot, "prossimo": _roma(a.prossimo_slot(ora_ny)),
            "live": {"acceso": bool(a.LIVE), "ogni_s": a.LIVE_OGNI, "refresh_s": a.LIVE_REFRESH,
                     "inizio": _roma(inizio), "fine": _roma(fine),
                     "attivo": bool(a.LIVE) and ora_ny.weekday() < 5 and a.LIVE_ORARIO[0] <= m < a.LIVE_ORARIO[1]}}


def _curva(s: dict, off: float) -> list[list[float]]:
    xs, y1, y2 = s["griglia"], s["scad_pnl"], s["ora_pnl"]
    passo = max(1, len(xs) // PUNTI_CURVA)
    idx = list(range(0, len(xs), passo))
    if idx[-1] != len(xs) - 1:
        idx.append(len(xs) - 1)
    return [[round(xs[i] + off, 2), round(y1[i], 3), round(y2[i], 3)] for i in idx]


def livelli(q: dict) -> dict:
    """Uno scarico, come la pagina dei livelli. q come parse_qs: {nome: [valore]}."""
    sym = q.get("i", ["SPX"])[0]
    sym = sym if sym in g.INDICI else "SPX"
    files = a.scarichi(sym)
    out = {"indice": sym, "future": g.INDICI[sym]["future"], "distanze": list(g.INDICI[sym]["distanze"]),
           "files": [{"nome": n, "etichetta": f"{n[:10]} {n[11:13]}:{n[13:15]}"} for n in files[:60]],
           "f": None, "avvisi": [], "an": None}
    if not files:
        out["avvisi"].append("Nessuno scarico ancora: aspetta il prossimo orario." if a.SOLA_LETTURA
                             else "Nessuno scarico ancora: premi «Scatta ora» o aspetta il prossimo orario.")
        return out
    f = q.get("f", [files[0]])[0]
    f = f if f in files else files[0]
    out["f"] = f
    try:
        scad = date.fromisoformat(q.get("scad", [""])[0])
    except ValueError:
        scad = None
    offset, alta = a.float_o_none(q, "offset"), q.get("alta", [""])[0] == "1"
    payload = g.leggi_json(g.DATI / f)
    senza_offset, fut = False, out["future"]
    try:
        try:
            an = g.analizza(payload, scad, offset, alta)
        except g.OffsetMancante as err:          # i dati ci sono: si mostrano in strike dell'indice
            an = g.analizza(payload, scad, 0.0, alta)
            an["nota_off"] = "mancante"
            senza_offset, fut = True, sym
            out["avvisi"].append(f"{err} Finche' manca, i prezzi sono strike {sym}, non del future.")
    except ValueError as err:
        out["avvisi"].append(str(err))
        return out

    off = an["off"]
    tag: dict[float, list[str]] = {}
    for k, nome in [(an["flip"], "FLIP"), (an["gmax"], "GAMMA MAX")]:
        if k is not None:
            tag.setdefault(k, []).append(nome)
    for pre, lista in (("C", an["c"]), ("P", an["p"])):
        for i, k in enumerate(lista):
            tag.setdefault(k, []).append(f"{pre}{i + 1}")
    vivo = g.in_sessione(an["ts_ny"])
    out["future"] = fut
    out["an"] = {
        "prezzo": an["spot"] + off, "spot": an["spot"], "vivo": vivo, "offset": off, "nota_offset": an["nota_off"],
        "senza_offset": senza_offset, "regime": an["regime"], "dist": an["dist"], "alta": alta,
        "scadenza": an["scad"].isoformat(), "ts_roma": _roma(an["ts_ny"]),
        "scadenze": [d.isoformat() for d in an["scadenze"] if d >= an["ts_ny"].date()][:15],
        "profilo": [{"prezzo": k + off, "netto": n, "tag": tag.get(k, [])} for k, n, _, _ in reversed(an["prof"])],
        "livelli": [{"prezzo": p, "nome": n} for p, n in an["livelli"]],
        "deepcharts": None if senza_offset else g.riga_deepcharts(an),
        "struttura": None, "errore_struttura": None,
    }
    gambe_es = {n: v for n in st.ORDINE if (v := a.float_o_none(q, n.lower())) is not None}
    try:
        s = st.costruisci(an, gambe_es)
    except ValueError as err:
        out["an"]["errore_struttura"] = str(err)
    else:
        out["an"]["struttura"] = {
            "gambe": [{"nome": x["nome"], "lato": "compra" if x["q"] > 0 else "vende", "tipo": x["tipo"], "q": x["q"],
                       "strike": x["k"], "prezzo_future": x["k"] + off, "prezzo": x["prezzo"], "iv": x["iv"]}
                      for x in s["gambe"]],
            "pareggi": [{"prezzo": b + off, "distanza": b - v["k"], "da": v["nome"]}
                        for b in s["pareggi"] for v in [min(s["gambe"], key=lambda x: abs(x["k"] - b))]],
            "credito": s["credito"], "saltate": s["saltate"], "curva": _curva(s, off),
            "gamma_max": an["gmax"] + off, "distanze": list(an["ind"]["distanze"]),
            "gambe_es": {k.lower(): v for k, v in gambe_es.items()},
        }
    return out


def scatta(sym: str) -> tuple[int, dict]:
    if a.SOLA_LETTURA:
        return 403, {"errore": "sito di sola lettura"}
    if sym not in g.INDICI:
        return 404, {"errore": "indice sconosciuto"}
    if datetime.now().timestamp() - a.Gestore.ultimo_manuale.get(sym, 0) < 60:
        return 429, {"errore": "uno scatto manuale al minuto: riprova tra poco"}
    a.Gestore.ultimo_manuale[sym] = datetime.now().timestamp()
    try:
        nome = a.scatta(sym)
    except Exception as err:
        return 502, {"errore": f"scarico CBOE non riuscito: {err}"}
    print(f"scatto manuale: {nome}", flush=True)
    return 200, {"file": nome}


def storico_json() -> dict:
    colonne = ["indice", "scatto_roma", "scadenza", "tipo", "regime", "offset", "flip", "gamma_max", "c1", "c3", "p1", "p3"]
    return {"colonne": colonne, "righe": [dict(zip(colonne, r)) for r in storico.ultimi()]}


def contesto_json() -> dict:
    return ctx.scheda()


def _riga_live(r: dict) -> dict:
    t = a.ora_ny_di(r)
    out = {"ts_utc": r["ts_utc"], "ora_roma": f"{t.astimezone(g.ROMA):%H:%M}", "ora_ny": f"{t:%H:%M}",
           "instabile": a.instabile(r), "spot_indice": r["spot"], "offset": r["offset"] or 0,
           "regime": r["regime"], "straddle": r.get("straddle")}
    out.update({c: a.fut(r, c) for c in ("spot", "flip", "gamma_max", "put_max", "c1", "p1")})
    return out


def live(q: dict) -> dict:
    ora_ny = datetime.now(g.NY)
    giorni = storico.live_giorni()
    giorno = q.get("d", [giorni[0] if giorni else ""])[0]
    giorno = giorno if giorno in giorni else (giorni[0] if giorni else "")
    oggi = giorno == f"{ora_ny:%Y-%m-%d}"
    out = {"giorni": giorni[:60], "giorno": giorno or None, "oggi": oggi, "righe": [], "novita": [],
           "prima": None, "confronto": [], "fascia": None}
    righe = storico.live_del_giorno(giorno) if giorno else []
    if not righe:
        return out
    ult = righe[-1]
    prima = a.scatto_di_prima([r for r in righe if not a.instabile(r)] or righe)
    rif = next((r for r in righe if not a.instabile(r)), righe[0])
    out.update(righe=[_riga_live(r) for r in righe], novita=a.novita(righe), prima=_riga_live(prima),
               minuti_prima=round((a.ora_ny_di(ult) - a.ora_ny_di(prima)).total_seconds() / 60))
    if rif.get("straddle"):
        out["fascia"] = {"basso": a.fut(rif, "spot") - rif["straddle"], "alto": a.fut(rif, "spot") + rif["straddle"],
                         "straddle": rif["straddle"]}
    off = ult["offset"] or 0
    adesso, prec = dict(ult["prof"]), dict(prima["prof"])
    for k in sorted(set(adesso) | set(prec), reverse=True):
        tag = [n for c, n in (("flip", "FLIP"), ("gamma_max", "GAMMA MAX")) if ult.get(c) == k]
        tag += [f"{n.lower()} prima" for c, n in (("flip", "FLIP"), ("gamma_max", "GAMMA MAX"))
                if prima.get(c) == k and ult.get(c) != k]
        out["confronto"].append({"prezzo": k + off, "adesso": adesso.get(k), "prima": prec.get(k), "tag": tag})
    out["spot_confronto"] = ult["spot"] + off
    return out


def replay(q: dict) -> dict:
    giorni = storico.live_giorni()
    giorno = q.get("d", [giorni[0] if giorni else ""])[0]
    giorno = giorno if giorno in giorni else (giorni[0] if giorni else "")
    if not giorno:
        return {"giorni": [], "giorno": None, "avviso": "Nessuna giornata live salvata."}
    d = storico.replay_giorno(giorno)
    mezzo = datetime.fromisoformat(giorno + "T12:00:00").replace(tzinfo=g.NY)
    diff = int((mezzo.astimezone(g.ROMA).replace(tzinfo=None) - mezzo.replace(tzinfo=None)).total_seconds() // 60)
    avviso = None if d["barre"] and d["live"] else \
        f"Il {giorno} manca di barre a 1 minuto o di scatti live: non si puo' rivedere."
    return {"giorni": giorni[:60], "giorno": giorno, "diff_roma_min": diff, "avviso": avviso,
            "live": d["live"], "barre": d["barre"]}
