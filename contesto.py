#!/usr/bin/env python3
"""Contesto di sessione per il playbook Stucchi: volatilita', GEX ed EM, per ES e NQ.

Era la scheda di datalake (context_card.py + gold/daily_context); dal 28/11/2026 vive qui, senza
la parte di prezzo che veniva dalle barre MultiCharts (Asia, Londra, gap, prev high/low/close).

    python3 contesto.py            # stampa la scheda in JSON

Fonti, tutte pubbliche e giornaliere (chiusura del giorno prima):
    VIX VIX9D VIX1D VIX3M VXN   CBOE, us_indices/daily_prices/<SIMBOLO>_History.csv (serve il Referer)
    gex dix, chiusura SPX       SqueezeMetrics, DIX.csv
    chiusura NDX                Nasdaq, api.nasdaq.com
L'EM 0DTE viene dagli scatti della catena di questo stesso sito (storico.em_del_giorno).
I file scaricati restano in DATI/contesto/ per un giorno: un ricaricamento della pagina non riscarica.

Le regole sono quelle di datalake:
    iv, iv_pct    VIX per ES, VXN per NQ; percentile sui 252 giorni prima (almeno 60)
    em            movimento atteso giornaliero in punti = chiusura indice x iv / 100 / sqrt(252)
    term_9d       vix9d / vix (> 1: stress a breve); term_3m = vix / vix3m (> 1: backwardation)
    trend20       chiusura di ieri contro la media delle ultime 20 chiusure (ieri compresa), su SPX cash
    vol_regime    alta se iv_pct >= 0,5; quadrante = vol_regime x trend20
    gex_pct       percentile del GEX sui 252 giorni prima; GEX basso sotto il 30%
"""
import csv
import io
import json
import math
import urllib.request
from datetime import date, datetime, timedelta

import scarica_gex as g
import storico

SQRT252 = math.sqrt(252)
PCT_LOOKBACK, PCT_MIN = 252, 60
GEX_LOW = 0.3
EM_0DTE_MIN = 360            # minuti alla chiusura: scatti fino alle 10:00 NY, poi lo straddle si sgonfia
VOL = ["VIX", "VIX9D", "VIX1D", "VIX3M", "VXN"]
SIMBOLI = {"ES": ("VIX", "SPX"), "NQ": ("VXN", "NDX")}
STATS_STUCCHI = {"tocca_1": 0.75, "oltre_2": 0.21, "chiude_entro_2": 0.90}
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 (KHTML, like Gecko) "
                    "Version/17.0 Safari/605.1.15", "Accept": "*/*"}


def _scarica(url: str, extra: dict | None = None) -> str:
    req = urllib.request.Request(url, headers=UA | (extra or {}))
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def _cache(nome: str, url: str, extra: dict | None = None) -> str:
    """Il file del giorno da DATI/contesto/, scaricato solo se manca o e' di ieri."""
    cart = g.DATI / "contesto"
    cart.mkdir(parents=True, exist_ok=True)
    p = cart / nome
    oggi = datetime.now(g.NY).date()
    if p.exists() and date.fromtimestamp(p.stat().st_mtime) >= oggi:
        return p.read_text()
    testo = _scarica(url, extra)
    p.write_text(testo)
    return testo


def serie_cboe(sym: str) -> dict[date, float]:
    """Chiusure giornaliere di un indice CBOE: {data: close}."""
    t = _cache(f"{sym}.csv", f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{sym}_History.csv",
               {"Referer": "https://www.cboe.com/", "Origin": "https://www.cboe.com"})
    out = {}
    for r in csv.DictReader(io.StringIO(t)):
        try:
            out[datetime.strptime(r["DATE"], "%m/%d/%Y").date()] = float(r["CLOSE"])
        except (KeyError, ValueError):
            continue
    return out


def serie_dix() -> tuple[dict[date, float], dict[date, float], dict[date, float]]:
    """SqueezeMetrics: chiusura SPX, GEX e DIX per data."""
    t = _cache("DIX.csv", "https://squeezemetrics.com/monitor/static/DIX.csv")
    spx, gex, dix = {}, {}, {}
    for r in csv.DictReader(io.StringIO(t)):
        try:
            d = date.fromisoformat(r["date"])
            spx[d], gex[d], dix[d] = float(r["price"]), float(r["gex"]), float(r["dix"])
        except (KeyError, ValueError):
            continue
    return spx, gex, dix


def serie_ndx() -> dict[date, float]:
    oggi = datetime.now(g.NY).date()
    url = ("https://api.nasdaq.com/api/quote/NDX/historical?assetclass=index"
           f"&fromdate={oggi - timedelta(days=60):%Y-%m-%d}&todate={oggi:%Y-%m-%d}&limit=60")
    righe = json.loads(_cache("NDX.json", url, {"Accept": "application/json"}))["data"]["tradesTable"]["rows"]
    out = {}
    for r in righe:
        try:
            out[datetime.strptime(r["date"], "%m/%d/%Y").date()] = float(r["close"].replace(",", ""))
        except (KeyError, ValueError):
            continue
    return out


def percentile_prima(serie: dict[date, float], d: date) -> float | None:
    """Quota dei PCT_LOOKBACK valori prima di d che stanno sotto il valore di d."""
    prima = [v for k, v in sorted(serie.items()) if k < d][-PCT_LOOKBACK:]
    if d not in serie or len(prima) < PCT_MIN:
        return None
    return sum(v < serie[d] for v in prima) / len(prima)


def ultima(serie: dict[date, float], prima_di: date) -> date | None:
    giorni = [k for k in serie if k < prima_di]
    return max(giorni) if giorni else None


def scheda(adesso: datetime | None = None) -> dict:
    ny = (adesso or datetime.now(g.NY)).astimezone(g.NY)
    oggi = ny.date()
    avvisi = []
    vol = {}
    for s in VOL:
        try:
            vol[s] = serie_cboe(s)
        except Exception as e:
            vol[s] = {}
            avvisi.append(f"{s} dal CBOE non scaricato: {e}")
    try:
        spx, gex, dix = serie_dix()
    except Exception as e:
        spx, gex, dix = {}, {}, {}
        avvisi.append(f"SqueezeMetrics non scaricato: {e}")
    try:
        ndx = serie_ndx()
    except Exception as e:
        ndx = {}
        avvisi.append(f"NDX da Nasdaq non scaricato: {e}")

    ieri = ultima(vol["VIX"], oggi)              # la chiusura del giorno prima, come in datalake
    v = {s: vol[s].get(ieri) for s in VOL}
    strumenti = {}
    for fut, (iv_nome, cash) in SIMBOLI.items():
        serie_cash = spx if cash == "SPX" else ndx
        dc = ultima(serie_cash, oggi)
        chiusura = serie_cash.get(dc) if dc else None
        iv = v[iv_nome]
        strumenti[fut] = {"iv": iv, "iv_pct": percentile_prima(vol[iv_nome], ieri) if ieri else None,
                          "chiusura_indice": chiusura, "data_chiusura": dc,
                          "em": chiusura * iv / 100 / SQRT252 if chiusura and iv else None}

    trend20 = None
    chiusure = [c for d, c in sorted(spx.items()) if d < oggi][-20:]
    if len(chiusure) == 20:
        trend20 = "up" if chiusure[-1] >= sum(chiusure) / 20 else "down"
    iv_pct = strumenti["ES"]["iv_pct"]
    vol_regime = None if iv_pct is None else ("high" if iv_pct >= 0.5 else "low")
    dg = ultima(gex, oggi)
    gex_pct = percentile_prima(gex, dg) if dg else None
    regime = {
        "vol_regime": vol_regime, "iv_pct": iv_pct, "trend20": trend20,
        "quadrante": f"{vol_regime}_{trend20}" if vol_regime and trend20 else None,
        "term_9d": v["VIX9D"] / v["VIX"] if v["VIX9D"] and v["VIX"] else None,
        "term_3m": v["VIX"] / v["VIX3M"] if v["VIX"] and v["VIX3M"] else None,
        "gex": gex.get(dg), "dix": dix.get(dg), "data_gex": dg, "gex_pct": gex_pct,
        "gex_regime": None if dg is None else ("positive" if gex[dg] >= 0 else "negative"),
        "gex_basso": gex_pct is not None and gex_pct < GEX_LOW,
    }

    em = storico.em_del_giorno(oggi.isoformat(), "SPX", EM_0DTE_MIN)
    if em is None:
        avvisi.append("nessuno scatto 0DTE di oggi fino alle 10:00 NY (16:00 a Roma): EM 0DTE non disponibile. "
                      "Lo straddle si sgonfia durante la giornata, gli scatti piu' tardi non valgono come EM")
    else:
        # ES: forward SPX + offset ES-SPX dello scatto; NQ: NDX di ieri x VXN/VIX, una stima
        es = em["forward"] + (em["offset"] or 0)
        strumenti["ES"]["em_0dte"] = em["em_pct"] * es
        nq = strumenti["NQ"]["chiusura_indice"]
        strumenti["NQ"]["em_0dte"] = (em["em_pct"] * nq * (v["VXN"] or 0) / (v["VIX"] or 1)) if nq else None
    for s in strumenti.values():
        s.setdefault("em_0dte", None)

    return {"generato": ny.isoformat(timespec="minutes"), "sessione": oggi.isoformat(),
            "chiusura_vol": ieri.isoformat() if ieri else None, "vol": v, "avvisi": avvisi,
            "strumenti": strumenti, "regime": regime, "em_0dte": em, "stats_stucchi": STATS_STUCCHI}


def in_json(c: dict) -> str:
    return json.dumps(c, default=str, indent=1)


if __name__ == "__main__":
    print(in_json(scheda()))
