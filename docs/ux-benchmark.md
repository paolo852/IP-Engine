# Benchmark UX — come altri strumenti risolvono i problemi di FORGE

Dicembre 2026. Base per la revisione dell'interfaccia (mockup:
https://claude.ai/artifact/JgdiJamWCe4TQC4hH1ra6Z).

**Limiti delle fonti.** Solo fonti pubbliche. La rete di questa sessione bloccava
diversi siti (linear.app, support.affinity.co, support.pipedrive.com, wellspring.com,
g2.com, capterra.com): molte affermazioni vengono dai riassunti dei motori di ricerca
delle pagine citate, non dalla lettura diretta. I gestionali IP pubblicano pochissimo
sull'interfaccia (nessuno screenshot ufficiale o help center aperto trovato) e hanno
poche recensioni (2–29 per prodotto). Va verificato con una demo o con chi li usa.

## 1. Che cosa vede l'utente appena entra

| Prodotto | Soluzione | Fonte |
|---|---|---|
| Linear | Due code separate: **Inbox** (notifiche) e **My Issues** (lavoro assegnato, ordinato per priorità, iniziati prima). Una notifica si può **rimandare** e torna da sola alla data o se c'è attività nuova. | [inbox](https://linear.app/docs/inbox), [my issues](https://linear.app/docs/my-issues), [snooze](https://linear.app/changelog/2021-06-17-inbox-snooze-and-easier-issue-merge) |
| Pipedrive | App mobile con schermata "Focus": scaduto e oggi. | [focus](https://support.pipedrive.com/en/article/focus-view-in-the-mobile-app) |
| Anaqua | Dashboard del carico di lavoro: chi ha più compiti scaduti, per ridistribuirli. | [dashboard](https://www.anaqua.com/resource/intellectual-property-management-dashboards-for-ip-docketing-managers/) |
| Inteum | Lamentela ricorrente: la schermata iniziale e l'ordine dei menu non si possono scegliere. | [G2](https://www.g2.com/products/inteum/reviews) |

**Per FORGE:** home personale divisa in *richiede la tua azione* / *per conoscenza*;
**rimanda fino a** (torna alla data o con evidenza nuova); ogni ruolo atterra sulla
propria coda; vista "carico del team" per chi coordina.

## 2. Scadenze, rischio e "nessuna prossima mossa"

| Prodotto | Soluzione | Fonte |
|---|---|---|
| Pipedrive | Icona di stato su ogni card: **scaduto / oggi / nessuna attività programmata / futura**; il kanban ordina per questo stato. "Rotting": dopo N giorni fermo (per fase) la card diventa rossa. | [icone](https://support.pipedrive.com/hc/en-us/articles/115001107229), [ordine](https://support.pipedrive.com/en/article/how-are-deals-ordered-in-the-pipeline-view), [rotting](https://support.pipedrive.com/en/article/the-rotting-feature) |
| Linear | Scadenza rossa se oggi/scaduta, arancione entro una settimana; SLA con rischio basso/medio/alto → violato, avviso 24 h prima. | [due dates](https://linear.app/docs/due-dates), [SLA](https://linear.app/docs/sla) |
| Linear | Progetti con stato *in linea / a rischio / fuori strada*; un aggiornamento mancante diventa visibile (bordo tratteggiato, poi icona grigia). | [updates](https://linear.app/docs/initiative-and-project-updates) |

**Per FORGE:** in ogni riga lo **stato della prossima azione** (scaduta, oggi,
programmata, *nessuna*), separato dal segnale **"fermo da N giorni"** (un rosso che
significa due cose è un errore di Pipedrive da non copiare); rischio scadenza a
livelli; "nessun aggiornamento" degli sprint come stato visibile.

## 3. Rinnovi

| Prodotto | Soluzione | Fonte |
|---|---|---|
| Anaqua | **Annuities Decision Workspace**: rinnova / lascia decadere / trasferisci con un clic, senza esportare; report decisionale per brevetto con metriche. | [annuities](https://www.anaqua.com/resource/anaqua-integrated-approach-to-patent-annuities-and-trademark-renewals/), [report](https://www.anaqua.com/annuity-decision-report-sample/) |
| Inteum (Minuet) | Con Dennemeyer: **Paga / Sospendi / Annulla / Salta** dentro il gestionale. | [Dennemeyer](https://inteum.com/news/inteum-announces-strategic-partnership-with-dennemeyer-for-enhanced-patent-renewal-management-in-minuet) |
| Wellspring | Vista complessiva delle annualità per budget e decisione. | [case study](https://www.wellspring.com/case-study/multiple-attorneys) |

**Per FORGE:** uno **spazio decisionale dei rinnovi** a livello di portafoglio
(tabella delle scadenze con suggerimento dell'Engine, evidenze e azione nella stessa
riga), oltre alla card nella pagina asset. Nessuno documenta pubblicamente chi decide né
l'input di inventori o licenziatari: è uno spazio dove FORGE può distinguersi
(motivazione obbligatoria, approvazione per la cessione — già nel codice).

## 4. Viste del portafoglio

| Prodotto | Soluzione | Fonte |
|---|---|---|
| Affinity | Ogni lista ha vista **tabella**, **bacheca** e **dashboard**; viste salvate con filtri, ordinamento e colonne. | [board](https://support.affinity.co/s/article/How-to-use-board-views-in-Affinity), [saved views](https://support.affinity.co/s/article/Saved-views-in-new-lists-reference) |
| Pipedrive | Lista con scelta colonne, modifica nella cella, **modifica multipla** delle righe selezionate. | [bulk edit](https://support.pipedrive.com/en/article/bulk-editing-and-filtering) |
| Linear | Stessa vista in lista o bacheca; filtri nell'URL; viste di default dello spazio + personalizzazioni personali. | [display](https://linear.app/docs/display-options), [views](https://linear.app/docs/custom-views) |
| Inteum / Anaqua | Lamentele: report che richiedono tabelle speciali; interfaccia complessa per i nuovi. | [G2 Inteum](https://www.g2.com/products/inteum/reviews), [G2 AQX](https://www.g2.com/products/aqx/reviews) |

**Per FORGE:** tabella e bacheca sulle stesse viste salvate; viste **predefinite per
ruolo** (utenti occasionali: niente configurazione pesante); selezione multipla con
azioni di gruppo; esportazione semplice.

## 5. La pagina del singolo asset

| Prodotto | Soluzione | Fonte |
|---|---|---|
| Pipedrive | Riepilogo fisso in alto nella colonna laterale; sezione **Focus** (azioni aperte, note fissate) sopra lo **Storico** a schede. | [deal detail](https://support.pipedrive.com/en/article/deal-detail-view) |
| Affinity | Blocco di campi scelti dall'amministratore sopra le schede (Panoramica, Connessioni, Note, Promemoria, File); timeline filtrabile per tipo. | [profile pages](https://support.affinity.co/s/article/Navigating-profile-pages-in-Affinity) |
| Linear | Contenuto al centro, proprietà nella colonna laterale; **storico compresso** (eventi simili raggruppati). | [collapsed history](https://linear.app/changelog/2025-04-03-collapsed-issue-history) |
| Inteum | Il record Technology è la "casa" di tutto; attributi in alto, record collegati in basso. | [G2](https://www.g2.com/products/Inteum/reviews) |

**Per FORGE:** la struttura del mockup è confermata (azione corrente al centro,
riepilogo fisso a lato); aggiungere lo storico compresso e una sezione Focus.

## 6. Aziende e relazioni

| Prodotto | Soluzione | Fonte |
|---|---|---|
| Affinity | Scheda **Connessioni**: colleghi ordinati per forza della relazione (10–100, da frequenza e recenza), barre colorate; connessioni *dedotte* segnalate come da verificare. Campi automatici *ultimo contatto / prossimo incontro*. Privacy per utente, blocklist. | [connections](https://support.affinity.co/s/article/Leveraging-your-Connections-and-Relationship-Strengths), [enriched fields](https://support.affinity.co/s/article/Enriched-Global-and-List-specific-Fields), [privacy](https://support.affinity.co/s/article/Setting-up-your-privacy-preferences-in-Affinity) |
| Wellspring | **Licensing Targets** mostrati direttamente sulla pagina della tecnologia; cliccando l'azienda si vedono le sue ricerche e collaborazioni. Classifica non documentata. | [licensing targets](https://www.wellspring.com/tech-transfer-autm-newsletter-licensing-targets) |
| Inteum | Modulo Marketing con "marketing target" stile CRM; plug-in Outlook. | [G2](https://www.g2.com/products/inteum/discuss) |

**Per FORGE:** per ogni azienda: **chi la conosce e perché** (tipo di legame, strato
0/1/2), ultimo contatto, prossimo passo; legami dedotti marcati come da verificare.
Da **non** copiare: il punteggio opaco di Affinity (non configurabile né esportabile) —
contrasta con la regola 2; la sincronizzazione dell'intera casella email per default.

## 7. Fasi, condizioni per avanzare, comitato

| Prodotto | Soluzione | Fonte |
|---|---|---|
| Affinity | **Status Triggers**: passando a una fase compare la richiesta dei campi obbligatori. | [status triggers](https://support.affinity.co/s/article/How-to-set-up-Status-Triggers) |
| Pipedrive | Campi **obbligatori** (bloccano) e **importanti** (segnalano soltanto) per fase. Ma importazioni, modifiche multiple, API e automazioni li aggirano. | [required](https://support.pipedrive.com/en/article/required-fields), [important](https://support.pipedrive.com/en/article/important-fields) |
| Linear | Categorie di stato fisse, nomi personalizzabili; **triage**: accetta / rifiuta con motivazione / duplicato / rimanda. Suggerimenti AI che una persona accetta. | [workflows](https://linear.app/docs/configuring-workflows), [triage](https://linear.app/docs/triage) |
| Affinity | Comitato come fase + memo e verbali generati dall'AI; **nessun registro strutturato della decisione** trovato. | [deal management](https://www.affinity.co/workflows/deal-management) |

**Per FORGE:** due livelli — condizioni che **bloccano** (fit gate) e mancanze che
**segnalano** (es. TRL non chiesto); i blocchi restano applicati lato server, senza
scorciatoie. Un **triage** per bisogni AI, bisogni dai partner e nuove disclosure.
Il registro della decisione del comitato (suggerimento dell'Engine accanto alla scelta)
non esiste negli strumenti guardati: tenerlo ben visibile, è un punto di forza.

## Cosa NON copiare
- **Tastiera come accesso principale** (Linear): comitato e Fellow sono utenti
  occasionali → pulsanti visibili con etichetta; scorciatoie solo come acceleratore.
- **Chiusura o archiviazione automatica** degli elementi fermi, **rinvio automatico**
  degli sprint: qui ogni mossa la fa una persona (cessione con approvazione).
- **Suggerimenti AI applicati in automatico**: regola 4.
- **Marketing separato dal registro** (Sophia + Flintbox).
- **Riscritture web che perdono funzioni** (lamentela degli utenti Inteum).

## Che cosa cambia nel mockup
1. Home: *richiede la tua azione* / *per conoscenza*, rischio scadenza a livelli,
   **Rimanda**, scelta della schermata iniziale per ruolo. (Linear, Pipedrive, Inteum)
2. Portafoglio: stato della prossima azione + "fermo da" come segnali distinti,
   selezione multipla, viste per ruolo. (Pipedrive, Affinity, Linear)
3. Nuova schermata **Rinnovi**: spazio decisionale di portafoglio. (Anaqua, Inteum)
4. Pagina asset: aziende con *chi le conosce e perché* + ultimo contatto; mancanze
   che segnalano vs condizioni che bloccano; storico compresso. (Affinity, Pipedrive, Linear)
5. Workspace: coda **Da smistare** (accetta / rifiuta con motivazione / rimanda) per
   bozze AI e bisogni dai partner. (Linear)
