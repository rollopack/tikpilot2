# Tikpilot² — Roadmap da revisione applicativa

**Aggiornata:** dicembre 2026
**Base:** analisi statica, riproduzioni controllate con dati sintetici e suite
rapida. Nessun dato di produzione o router fisico è stato coinvolto. I bugfix
verificati sono descritti nel
[TODO](tikpilot-TODO.md).

## Fase 1 — Stabilità e affidabilità

**Stato: completata.** Verificata con `./check.sh --all`:
577 test superati; nessun dato di produzione o router fisico coinvolto.

Priorità: risolvere i difetti che possono causare job saltati o dichiarati
completati senza lavoro, operazioni su router disabilitati e archivi di backup
incompleti.

- Rendere atomico l'accodamento e correggere le transizioni di stato dei job.
- Rivalidare lo stato dei dispositivi quando il worker avvia l'operazione.
- Riconciliare job e contatori dopo annullamento o riavvio.
- Correggere le pianificazioni attraverso i passaggi dell'ora legale e
  rifiutare input data/ora non validi.
- Correggere validazione delle regole di backup e checkbox dei nuovi dispositivi.

**Criteri verificati:** regressioni per accodamento e claim atomici,
annullamento e riavvio, dispositivi disabilitati, ora legale, input API e
formati di backup; `./check.sh --all` completato.

## Fase 2 — Backup e ripristino

**Completato:** le regole pianificate per l'archivio del pannello consentono
di includere o escludere i backup dei router. Le regole esistenti continuano
a includerli per impostazione predefinita. Gli archivi includono i backup
nelle sottocartelle e sono verificati prima della pubblicazione atomica, con
permessi `600`. Le regole pianificate aggiornano il risultato alla conclusione
del job, distinguendo completamento, errore, esito parziale e annullamento.
La creazione manuale avviene nel dispatcher in background, con avanzamento
consultabile e protetto dal permesso `panel.backup`.

- Completare il ripristino web Docker pianificato nel TODO, con validazione,
  staging, backup dei dati correnti e rollback. Per i backup dei router,
  consentire di aggiungere le copie dell'archivio o sostituire quelle esistenti,
  anche su un volume NAS separato, preservando gli archivi del pannello.
- Aggiungere indicatori per ultimo backup riuscito, backup mancanti e integrità.
- Proteggere copie selezionate dalla retention.
- Aggiungere notifiche per backup mancanti o falliti e valutare destinazioni
  secondarie, come NAS o SFTP.

**Completamento:** prove end-to-end su ambiente usa-e-getta e soli dati
sintetici; verificare esplicitamente percorsi, checksum, permessi e rollback.

## Fase 3 — Orchestrazione e aggiornamenti

- Introdurre concorrenza limitata globalmente, mantenendo l'esclusione per router
  e la serializzazione delle azioni che la richiedono.
- Aggiungere ripetizione sui soli dispositivi falliti e visibilità di coda,
  attesa e progresso.
- Mostrare stato e progresso affidabili per job, includendo tempo residuo e
  motivi di attesa.
- Pianificare aggiornamenti progressivi con dispositivo pilota, backup
  preliminare e verifica dopo il riavvio.
- Fermare la progressione quando errori o timeout superano la soglia configurata.
- Implementare il sequenziamento delle dipendenze PoE, senza dedurle dai gruppi
  amministrativi quando la topologia non è affidabile.
- Aggiungere finestre di manutenzione e soppressione temporanea degli avvisi.

**Completamento:** prove con router simulati distinti e sullo stesso router;
verificare limiti, annullamento, timeout, errori e interazione col monitor.

## Fase 4 — Operatività e gestione del parco

- Dashboard con router offline da oltre 24 ore, aggiornamenti disponibili,
  backup assenti o falliti nelle ultime 24 ore, job interrotti e spazio disco
  residuo; ogni indicatore apre il filtro pertinente.
- Tag, filtri salvabili e viste per sede, cliente, modello e versione RouterOS.
- Estendere la ricerca inventario a IP, MAC address, seriale e modello.
- Migliorare inventario ed esportazione senza modificare dati inseriti
  dall'utente o informazioni provenienti dai dispositivi.
- Mostrare la conferma di un job pianificato solo dopo l'accettazione dell'API.
- Mostrare stato e ultimo ciclo di worker, monitor e scheduler, insieme agli
  errori operativi e allo spazio disco disponibile.

## Migliorie trasversali

- Usare modelli tipizzati per la validazione delle richieste API più delicate,
  mantenendo stabili le risposte esistenti.
- Suddividere progressivamente la suite per area funzionale senza eliminare test
  di regressione né aumentare i tempi del ciclo rapido.
- Completare le traduzioni applicative e la documentazione operativa mantenendo
  l'inglese come lingua sorgente e l'italiano come lingua selezionabile.
- Verificare i permessi e la compatibilità con i dati esistenti per ogni nuova
  vista, filtro o funzione di inventario.

**Completamento:** verificare i flussi e i permessi dei ruoli esistenti,
accessibilità dell'interfaccia e compatibilità con i dati già salvati.

## Sequenza suggerita

1. Fase 1, iniziando da job atomici e coerenza degli stati.
2. Correzione dell'archivio e verifica di backup/ripristino.
3. Orchestrazione concorrente e aggiornamenti progressivi.
4. Dashboard, diagnostica e miglioramenti di inventario.

Non abilitare più processi Uvicorn finché worker, monitor e lock restano locali
al processo; non usare database live o router di produzione per le prove.
