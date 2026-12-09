# GEX SPX

Scatta la catena SPX dal CBOE e ne calcola profilo, livelli e struttura montata, in prezzi ES. Un solo servizio: API JSON e scheduler nello stesso processo, solo Python standard. Solo SPX: NDX/NQ è stato tolto il 28/11/2026.

Non ha pagine (dal 29/11/2026): l'interfaccia è la scheda GEX di Mario Desk (`../mario-desk`), che disegna
livelli, live, replay, storico e contesto dall'API di `api.py`. L'elenco degli endpoint è in testa a quel file.

| Scatto (New York) | Di solito a Roma | Serve per |
|---|---|---|
| 02:30 | 8:30 | piano di giornata |
| 09:20 | 15:20 | prima dell'apertura cash: EM 0DTE della giornata |
| 09:47 | 15:47 | primo dato dopo l'apertura; salva l'offset ES−SPX |
| 15:40 | 21:40 | gamma massimo verso la chiusura |
| 16:20 | 22:20 | barre a 1 minuto della sessione, per il test |

Solo dal lunedì al venerdì. Se uno scatto fallisce riprova ogni 3 minuti
per mezz'ora; le barre mancate si recuperano allo scatto del mattino dopo.
L'esito di ogni scatto è in Mario Desk, scheda GEX, sotto "Scatti automatici di oggi" (`/api/stato`). Nei giorni di borsa USA
chiusa gli scatti girano lo stesso e salvano la catena invariata.

## Fonte dei dati

Dal 20/11/2026 il feed `cdn.cboe.com` rimanda a `cdn-api.cboe.com`, e sia `cdn-api.cboe.com` che
`www-api.cboe.com` (dietro Cloudflare) rispondono 403 se manca l'header `Referer: https://www.cboe.com/`.
`scarica_gex.py` invia gli header completi (con compressione gzip) e prova prima `cdn-api.cboe.com`
(dove il `timestamp` è quello reale dello snapshot) e passa automaticamente a `www-api.cboe.com` anche quando
`cdn-api` risponde `200 OK` ma con dati congelati/vecchi (scegliendo il feed più fresco per opzioni e barre),
controllando `last_trade_time` dello spot per evitare finti scatti live nei giorni festivi.

## Controllo dei feed

Ogni scarico segna se il CBOE ha risposto (file `feed.json` nella cartella dati). Dopo 3 errori di fila
(5-10 minuti in sessione), oppure se in sessione non arriva nessun dato nuovo da 20 minuti:
- in **tutte le viste** della scheda GEX compare un riquadro rosso con l'ora di inizio, l'errore e l'ultimo dato buono (`problema` in `/api/stato`);
- `/stato` risponde **503** con il testo del problema (200 "ok" altrimenti). `/health` resta sempre 200,
  perché lo usa Railway per riavviare il servizio e un riavvio non sistema un feed bloccato.

Per i fine settimana e la notte (quando lo scheduler non lavora) l'avviso resta finché non arriva un dato buono.
cboe-gex non ha un dominio pubblico, quindi un monitor esterno (UptimeRobot) non può chiamare `/stato`:
il problema si vede solo aprendo la scheda GEX.

## Live ogni 5 minuti

In sessione (9:45–16:15 a New York, di solito 15:45–22:15 a Roma) la catena SPX si riscarica
ogni 5 minuti. La vista Live di Mario Desk (`/api/live`) mostra:
- prezzo, flip, gamma massimo e put più forte durante la giornata, in prezzi ES;
- la fascia del movimento atteso: lo straddle ATM 0DTE del primo scatto attorno al prezzo di allora;
- il profilo adesso contro quello di 30 minuti prima;
- cosa è cambiato: il prezzo che passa dall'altra parte del flip, flip o gamma massimo che si spostano.

Il dato CBOE resta ritardato di 15 minuti. Il live serve a vedere come si muovono i livelli;
quelli da mettere su Deepcharts restano gli scatti del mattino e delle 15:47.
Del live si tengono solo i numeri (tabelle `live` e `live_profilo`, CSV su `/live.csv`), non il
JSON grezzo: sarebbero 2 MB ogni 5 minuti. `GEX_LIVE=0` lo spegne.

## Replay

La vista Replay di Mario Desk (`/api/replay`) rivede una giornata già salvata (dall'11/11 in poi), minuto per minuto: candele ES
(SPX a 1 minuto più l'offset) e livelli del dato live, con play a 1x-120x, cursore, tasti ±1/±5 minuti
e, di default, i livelli in ritardo di 15 minuti come nel live vero. Accanto al grafico, regime e
distanza dal prezzo di ogni livello.
Serve il giorno intero: scatti live e barre a 1 minuto, queste ultime salvate alle 22:20 Roma.
In locale: `GEX_DATI=cartella-con-gex.db ../mario-desk/avvia.sh`, poi la scheda GEX → Replay.

## Contesto di sessione

La vista Contesto di Mario Desk (`/api/contesto`) è la scheda del playbook Stucchi, che fino al 28/11/2026
stava in datalake. Per ES:
- **EM giornaliero** = chiusura SPX × VIX / 100 / √252, e il percentile del VIX sui 252 giorni prima;
- **regime**: volatilità alta o bassa (IV al 50% dell'anno), trend 20 giorni sulle chiusure SPX,
  quadrante, term structure VIX9D/VIX e VIX/VIX3M, GEX di SqueezeMetrics con il suo percentile
  (GEX basso sotto il 30%);
- **EM 0DTE**: lo straddle ATM della scadenza di oggi, centrato sul forward della parità put-call
  (prima dell'apertura lo spot del CBOE è ancora la chiusura di ieri). Vale lo scatto delle 09:20,
  l'ultimo prima dell'apertura; se manca, il primo dopo, fino alle 10:00. In punti ES: forward +
  offset ES−SPX.

Fonti giornaliere: il CSV degli indici CBOE (VIX, VIX9D, VIX1D, VIX3M, con il `Referer`) e
`DIX.csv` di SqueezeMetrics (GEX, DIX e chiusura SPX), scaricati una volta al giorno in `contesto/` dentro la cartella dati.
Range Asia e Londra, gap e prev high/low/close non ci sono: venivano dalle barre MultiCharts.
NQ non c'è più.

## Storico

Ogni scatto finisce in due posti, nella stessa cartella dati:
- `*_SPX.json.gz`, `*_barre.json.gz`: i dati grezzi, la fonte originale;
- `gex.db`: database SQLite con scatti, livelli e profilo per strike (0DTE e settimanale),
  barre a 1 minuto ed EM 0DTE di ogni scatto (tabella `em_0dte`). La vista `livelli_future` dà i
  livelli in prezzi ES. All'avvio gli scatti già salvati senza `em_0dte` vengono ricalcolati.

La tabella `oi_strike` (e la vista `oi_future`, in prezzi ES) tiene l'open interest grezzo di call
e put sugli stessi 51 strike: serve a provare dei livelli che non si spostano col prezzo (call e
put wall), da confrontare con i livelli gamma. Dopo il deploy, `python3 storico.py --tutto`
la riempie anche per gli scatti già salvati sul volume.

Il database si ricalcola dai JSON con `python3 storico.py --tutto`, per esempio se cambiano
le regole dei livelli. La vista Storico di Mario Desk mostra gli ultimi scatti e scarica il CSV
(`/storico.csv`, `/live.csv`) e il database completo (`/gex.db`). Il volume Railway non è un backup: ogni tanto
scarica `gex.db` sul Mac.

## Deepcharts

Deepchart non ammette file o rete negli indicatori, quindi i livelli si incollano. In Mario Desk,
scheda GEX → Livelli, "Riga per Deepcharts" dà il testo da copiare; l'indicatore
`deepcharts/GexLevels.cs` lo disegna. Si fa alle 8:30 e dopo le 15:47.

Una volta sola, sul PC con Deepchart:
1. Installa il .NET 10 SDK e chiedi al supporto Deepchart il developer id.
2. Copia su quel PC la cartella `deepcharts` e, da lì, compila con il tuo id:

   ```bash
   dotnet build GexIndicators.csproj -p:DeepchartDevId=IL-TUO-ID
   ```

   La DLL finisce da sola in `Documents\Deepchart\Indicators`. Se Deepchart non è in
   `C:\Program Files\Volumetrica Trading\Deepchart\`, aggiungi `-p:DeepchartDir="D:\percorso"`.
   Se Windows gira su Parallels, Documenti di Windows è quello del Mac: la cartella vera è
   `C:\Mac\Home\Documents\Deepchart\Indicators`, mentre il build di default scrive in
   `C:\Users\<nome>\Documents`, che Deepchart non legge. Aggiungi
   `-p:OutputPath="C:\Mac\Home\Documents\Deepchart\Indicators\"` e riavvia Deepchart.
3. Sul grafico apri la lista indicatori, sezione Personal, e aggiungi "GEX - Livelli".

Il progetto segue quello ufficiale: https://github.com/VolumetricaTrading/deepchart-indicators-api

Due modi, nelle impostazioni dell'indicatore (sezione Profilo):
- predefinito: una linea per livello, con la sua etichetta;
- "Modo profilo": una barra orizzontale per strike (verde gamma netto positivo, rosso negativo),
  come il profilo della scheda GEX, con le etichette dei livelli accanto. Larghezza e spessore si
  regolano; se le barre si toccano o sono troppo sottili, cambia lo spessore.
La riga contiene già il profilo (segmenti `prezzo;valore;B`), quindi vale per entrambi.

Ogni volta: incolla la riga nel parametro "Livelli". Se l'indicatore viene rifiutato, il log di
Deepchart indica la riga e il tipo non ammesso.

## In locale

```bash
../mario-desk/avvia.sh
```

Avvia cboe-gex su 8002 (senza scatti automatici), datalake e la shell: http://127.0.0.1:5173/#gex.
In locale cboe-gex ascolta solo su questo Mac. Gli script da terminale `scarica_gex.py` e
`struttura.py` funzionano ancora (`struttura.py` stampa la struttura, il grafico è in Mario Desk).

## Su Railway

1. Installa la CLI e collegati al tuo account:

   ```bash
   brew install railway
   ```

   ```bash
   railway login
   ```

2. Dalla cartella `gex_cboe`, crea il progetto e carica il codice:

   ```bash
   railway init
   ```

   ```bash
   railway up
   ```

3. Nel dashboard del servizio:
   - **Variables**: `PORT=8080` e `GEX_TOKEN` (una stringa lunga a caso: `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`).
     Con `GEX_TOKEN` ogni richiesta tranne `/health` deve portare `Authorization: Bearer <GEX_TOKEN>`.
   - **Volume**: collegane uno con mount path `/data`. Senza, ogni deploy cancella gli
     scarichi, e la scheda GEX lo segnala. Il percorso viene letto da solo.
   - **Settings → Networking**: un dominio pubblico (Generate Domain), per il desk in locale
     (`mario-desk/locale`: `GEX_REMOTO` è quel dominio, `GEX_TOKEN` lo stesso valore). **Mai un dominio
     pubblico senza `GEX_TOKEN`**: chiunque leggerebbe i livelli e scaricherebbe `gex.db`.
4. Apri Mario Desk, scheda GEX, e premi **Scatta ora** per provare subito.

### Chi lo chiama

- **Il desk in locale** (`mario-desk/locale`, dal 29/11/2026): chiama il dominio pubblico di cboe-gex con il
  token, togliendo il prefisso `/gex`.
- **mario-desk su Railway** (se torna lì): inoltra `/gex/*` sulla rete privata (`cboe-gex.railway.internal`),
  dietro la sua password; per questo su Railway il server ascolta su `::`, IPv6 e IPv4 insieme. Se cboe-gex ha
  `GEX_TOKEN`, anche quel proxy deve mandare il token.

Il primo offset ES−SPX arriva con il primo scarico a mercato aperto. Prima di allora la
vista Livelli chiede di inserirlo a mano.

Ogni scarico pesa circa 1,8 MB: con quattro scatti al giorno sono circa 1,8 GB l'anno.

