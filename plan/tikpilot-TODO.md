# TODO — Tikpilot

Legenda priorità:
**Alta** = sicurezza, stabilità o dipendenze critiche;
**Media** = miglioramento pianificato con impatto operativo;
**Bassa** = rifinitura o valutazione da fare con calma.

## Esiti della revisione applicativa — dicembre 2026

La roadmap delle evoluzioni è in [ROADMAP.md](ROADMAP.md). Qui sono raccolti i
bugfix emersi dall'analisi statica e dalle prove con dati e servizi sintetici.

### Priorità alta — affidabilità operativa

- [x] **Archivio pannello: includere i backup nelle sottocartelle**
  - I backup nelle sottocartelle sono inclusi mantenendo i percorsi; il manifest
    ne riporta il numero. Gli archivi precedenti del pannello sono esclusi.
  - **Verifica:** il contenuto sintetico nella directory principale e in più
    sottocartelle è presente nell'archivio con i percorsi originali.
- [x] **Archivio pannello: pubblicazione atomica**
  - L'archivio è scritto in un file temporaneo con permessi `600`, verificato e
    rinominato atomicamente; in caso di errore il temporaneo viene rimosso.
  - **Verifica:** errori simulati in scrittura o verifica non pubblicano
    archivi incompleti; è controllato anche il checksum gzip.
- [x] **Risultato finale delle regole pianificate**
  - Aggiornare il risultato al termine del job, distinguendo completamento,
    fallimento, esito parziale e annullamento; includere il riepilogo dei
    dispositivi riusciti, falliti e saltati.
  - **Verifica:** test d'integrazione per esito parziale e annullamento prima
    dell'avvio; il riepilogo sostituisce l'indicazione iniziale della coda.
- [x] **Creazione asincrona degli archivi pannello**
  - Accodare la creazione manuale nel dispatcher, mostrare le fasi di
    avanzamento e mantenere lo stato disponibile dopo un ricaricamento.
    Limitare la consultazione al permesso `panel.backup`.
  - **Verifica:** la richiesta restituisce il job senza eseguire la build;
    progressi, completamento, errore e annullamento sono verificabili via API.
- [x] **Accodamento job atomico**
  - Inserire il job e tutti i relativi `job_items` nella stessa transazione,
    così il dispatcher non può prelevare un job ancora privo di dispositivi.
  - **Verifica:** una prova concorrente non completa job con elementi ancora
    pendenti e contatori a zero.
- [x] **Rivalidazione dei dispositivi all'avvio del job**
  - Saltare con motivazione esplicita i dispositivi disabilitati dopo
    l'accodamento; non aprire sessioni RouterOS per questi elementi.
  - **Verifica:** disabilitando il dispositivo prima dell'esecuzione, l'azione
    non viene invocata e il job registra l'elemento come saltato.
- [x] **Stati job coerenti con annullamento e riavvio**
  - Rendere atomica la presa in carico rispetto all'annullamento. Al riavvio,
    riconciliare job ed elementi interrotti senza lasciare elementi pendenti o
    progressi superiori al totale.
  - **Verifica:** testare annullamento simultaneo all'avvio e riavvio con job in
    esecuzione; stato, risultato e contatori devono essere coerenti.
- [x] **Pianificazioni: ora legale e input non valido**
  - Calcolare l'orario locale con regole di fuso orario che gestiscano i
    passaggi DST. Rifiutare con HTTP 400 una data esplicitamente fornita ma non
    valida; mantenere il campo vuoto come richiesta di avvio immediato.
  - **Verifica:** le regole alle 03:00 restano alle 03:00 nei cambi d'ora;
    date impossibili e formati non supportati non avviano job immediati.
- [x] **Validazione delle regole di backup**
  - Rifiutare la creazione di regole che non selezionano né `.backup` né `.rsc`.
  - **Verifica:** validazione sia lato API sia nell'interfaccia; nessuna regola
    inutilizzabile viene salvata.
- [x] **Nuovo dispositivo disabilitato**
  - Inviare esplicitamente il valore della checkbox anche quando è deselezionata,
    senza applicare il valore predefinito attivo.
  - **Verifica:** la creazione con “Site in service” deselezionato salva il
    dispositivo come disabilitato.

Per priorità e fasi successive, vedere [ROADMAP.md](ROADMAP.md).

## Concorrenza e orchestrazione

### Priorità alta

- [ ] **Processi simultanei**
  - Consentire l'esecuzione concorrente di più attività nel singolo processo
    applicativo, mantenendo un limite globale alle operazioni sui dispositivi
    per non moltiplicare i pool di thread e il carico.
  - Preservare l'ordine della coda e la gestione delle attività pianificate e
    annullate.
  - Impedire sovrapposizioni di operazioni sullo stesso router e rispettare la
    serializzazione globale delle azioni dichiarate `serial`.
  - Mostrare chiaramente nell'interfaccia le attività in esecuzione e quelle in
    attesa.
  - Non abilitare più processi Uvicorn: i worker, il monitor e i lock sono
    attualmente locali al processo.
  - **Verifiche di accettazione:** testare attività concorrenti su router
    distinti, esclusione sullo stesso router, limite globale di concorrenza,
    azioni `serial`, annullamento, pianificazione e interazione con il monitor.
- [ ] **Sequenziamento degli aggiornamenti in reti PoE**
  - I batch generici attuali non considerano le dipendenze di alimentazione:
    aggiornare il firmware PoE di un PSE può togliere alimentazione ai PD
    collegati mentre si stanno aggiornando. Consentire gruppi/fasi ordinate e
    associare i PD al rispettivo PSE, aggiornando i PD prima dei PSE.
  - Non presumere che i gruppi amministrativi descrivano la topologia PoE:
    rilevare le dipendenze solo quando il rilevamento è affidabile, altrimenti
    permettere di configurarle esplicitamente. Avanzare alla fase PSE solo dopo
    che i PD dipendenti hanno completato l'aggiornamento, sono tornati online e
    la versione è stata verificata. Su errore o timeout, fermare le fasi PSE
    interessate e indicare quali dispositivi sono rimasti sospesi.
  - **Verifiche di accettazione:** un PSE non aggiorna firmware mentre i suoi
    PD sono in aggiornamento; il PSE attende il completamento e la verifica dei
    PD; errore o timeout di un PD blocca il relativo PSE; dispositivi senza
    dipendenze PoE possono seguire un flusso indipendente.

## Sicurezza e ripristino

### Priorità alta

- [ ] **Setup iniziale sicuro**
  - Per una nuova installazione, richiedere la creazione della prima password
    amministrativa e la configurazione di `ADMIN_NETWORKS` prima di abilitare
    le funzioni amministrative. Rifiutare reti non valide senza ripiegare
    sull’accesso illimitato.
  - Rilevare le installazioni esistenti senza modificare utenti o accessi;
    mostrare un avviso e offrire la configurazione della rete amministrativa
    senza imporre un lockout.
  - Decidere il flusso di bootstrap: configurazione da terminale, procedura web
    autorizzata da un token monouso generato sul server, o combinazione dei
    due. Non esporre un endpoint di setup aperto sulla rete.
  - **Verifiche di accettazione:** una nuova installazione non espone le
    funzioni amministrative prima del setup; password e reti valide sono
    applicate; configurazioni invalide non aprono l’accesso; installazioni
    esistenti conservano accessi e dati.
- [x] **Regole pianificate: includere o escludere i backup nell'archivio pannello**
  - Salvare la scelta nella regola, mostrarla nell'elenco e applicarla durante la
    creazione dell'archivio. Le regole esistenti mantengono l'inclusione attiva.
  - **Verifica:** copertura per migrazione, API, riepilogo e invocazione del
    worker; test mirati superati.
- [ ] **Ripristino Docker dall’archivio del pannello**
  - Aggiungere una sezione Restore che accetti l’archivio `.tar.gz` e ripristini
    i soli dati nel bind mount `/data`, lasciando invariati `.env` e la
    configurazione Compose dell’host.
  - Validare manifest, checksum, percorsi e contenuti prima di applicare;
    estrarre in staging, conservare un backup dei dati correnti e prevedere
    rollback se health check o decifratura falliscono.
  - Per i backup dei router, offrire la scelta tra aggiungere le copie
    dell'archivio senza eliminare le altre e sostituire quelle esistenti.
    La sostituzione richiede una conferma esplicita aggiuntiva e una copia
    preventiva per il rollback; preservare gli archivi in `backups/panel`.
    Se l'archivio non contiene backup router, non offrire la sostituzione e
    conservare le copie esistenti.
  - Gestire anche `/data/backups` su un volume separato, ad esempio NAS,
    senza presumere che database e backup siano sullo stesso filesystem o
    possano essere sostituiti insieme atomicamente.
  - Applicare il restore solo dopo conferma esplicita e riavviare il processo
    senza montare il socket Docker. Conservare una procedura host-side per i
    casi in cui il pannello non si avvia.
  - Verificare aggiunta, sostituzione, archivio senza backup router, protezione
    degli archivi pannello e rollback con volumi separati su un ambiente
    usa-e-getta e dati sintetici; mai usare il database live o esporre
    l’archivio, che contiene la chiave di cifratura.

## Funzionalità

### Priorità media

- [ ] **Gruppi multipli per host** — già pianificato in
  [tikpilot-multi-gruppi-host.md](tikpilot-multi-gruppi-host.md).
  - Consentire di assegnare più gruppi a ogni host.

### Priorità bassa

- [] **Auto Export**
  - Valutare se implementare un export automatico alla modifica dei devices
    (formato e posizione)
- [] **Azioni**
  - Verifica se mantenerle tutte
  - Aggiorna routerOS - Aggiorna anche il bootloader RouterBOOT as default

## Interfaccia e localizzazione

### Priorità media

- [ ] **Conferma delle pianificazioni dopo la risposta API**
  - Non mostrare un messaggio di conferma prima che il server abbia accettato
    l'attività pericolosa pianificata. In caso di errore, mostrare l'errore e
    mantenere il modulo aperto.
  - **Verifica:** la conferma appare solo dopo una risposta valida; un rifiuto
    del server non viene annunciato come pianificazione riuscita.
- [ ] **Selezione lingue**
  - Aggiungere una select per lo switch, oppure mettere un'opzione nelle
    Impostazioni
- [ ] **Formato date**
  - Formattare le date nelle varie pagine nel formato `dd/mm/yyyy`.
  - Valutare se aggiungere un'opzione nelle preferenze per scegliere il formato
    e applicarla globalmente.

### Priorità bassa

- [] **Login**
  - Cambiare almeno il colore di sfondo

## Manutenzione

### Priorità bassa

- [ ] **Compatibilità dei messaggi storici**
  - Il 16 marzo 2027, rivalutare se `app/legacy_messages.json` può essere
    eliminato, verificando che database e backup non contengano più messaggi
    applicativi russi persistenti.
- [ ] **Diagnostica dei processi in background**
  - Mostrare stato e ultimo ciclo di worker, monitor, scheduler e spazio disco,
    con errori recenti comprensibili all'amministratore.
- [ ] **Protezione delle copie importanti**
  - Consentire di escludere copie selezionate dalla retention automatica e
    mostrare lo spazio occupato per router e per tipo di archivio.
- [ ] **Qualità e manutenzione del codice**
  - Valutare modelli di richiesta tipizzati per gli endpoint più delicati,
    suddivisione dei test per area e completamento della pulizia delle
    traduzioni/documentazione applicativa.
