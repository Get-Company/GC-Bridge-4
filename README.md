# GC-Bridge-4

Django integration bridge between Microtech and Shopware 6.

The supported deployment target is an Ubuntu Linux server running Docker Compose. Windows Scheduled Tasks, Caddy/Uvicorn service deployment, and direct local Microtech COM workers are obsolete for this repository.

## Contents

- [Project Rules](#project-rules)
- [Local Development](#local-development)
- [Ubuntu Deployment](#ubuntu-deployment)
- [Runtime Commands](#runtime-commands)
- [Environment](#environment)
- [Celery Tasks](#celery-tasks)
- [Adminer](#adminer)

## Project Rules

- Keep secrets out of git. Use `.env` locally and on the server.
- New models must inherit `BaseModel`.
- New admin classes must inherit `BaseAdmin`.
- New services must inherit `BaseService`.
- Local Python commands must use `.venv/bin/python`.
- Do not run local database operations unless a local database was intentionally started.

## Local Development

Install dependencies:

```bash
uv sync
```

Start the local Docker services:

```bash
docker compose up -d db redis
```

Run Django commands through the virtualenv:

```bash
.venv/bin/python manage.py check
.venv/bin/python manage.py migrate
.venv/bin/python manage.py createsuperuser
.venv/bin/python manage.py runserver
```

Build the Sphinx handbook:

```bash
make -C docs inventory
make -C docs html
```

## Ubuntu Deployment

Install Docker Engine and the Docker Compose plugin on the Ubuntu server, then clone the repository to:

```bash
/opt/GC-Bridge-4
```

Create `/opt/GC-Bridge-4/.env` with the required environment variables. Then build and start the full stack:

```bash
cd /opt/GC-Bridge-4
docker compose build
docker compose up -d
```

The Compose stack contains:

- `web`: Gunicorn/Django. The entrypoint waits for Postgres and runs `check`, `collectstatic`, and `migrate` before Gunicorn starts.
- `nginx`: HTTP reverse proxy and static/media file serving.
- `db`: PostgreSQL.
- `redis`: Celery broker/result backend.
- `celery`: Celery worker.
- `celery-beat`: Celery scheduler.
- `adminer`: optional database UI behind the `tools` profile.

Install the systemd unit if the stack should start on boot:

```bash
sudo cp deploy/linux/gc-bridge.service /etc/systemd/system/gc-bridge.service
sudo systemctl daemon-reload
sudo systemctl enable gc-bridge
sudo systemctl start gc-bridge
```

Check status and logs:

```bash
sudo systemctl status gc-bridge
docker compose ps
docker compose logs -f web nginx celery celery-beat
```

Deploy a new version:

```bash
cd /opt/GC-Bridge-4
git fetch --tags origin
git pull --ff-only
docker compose build
docker compose up -d --remove-orphans
```

## Runtime Commands

Run Django management commands inside the web container:

```bash
docker compose exec web python manage.py check
docker compose exec web python manage.py createsuperuser
docker compose exec web python manage.py sync_status
```

Product sync:

```bash
docker compose exec web python manage.py scheduled_product_sync --limit 100
docker compose exec web python manage.py microtech_sync_products --all --limit 100
docker compose exec web python manage.py shopware_sync_products --all --limit 100 --batch-size 50
```

Order sync:

```bash
docker compose exec web python manage.py shopware_sync_open_orders
docker compose exec web python manage.py microtech_order_upsert <BESTELLNUMMER>
```

## Environment

Minimal server variables:

```bash
DJANGO_SECRET_KEY=
DJANGO_DEBUG=false
DJANGO_ALLOWED_HOSTS=example.com,localhost,127.0.0.1
DJANGO_CSRF_TRUSTED_ORIGINS=https://example.com,http://localhost

POSTGRES_DB=gc_bridge_4
POSTGRES_USER=gc_bridge_4
POSTGRES_PASSWORD=

SHOPWARE6_SHOP_URL=
SHOPWARE6_ADMIN_API_URL=
SHOPWARE6_ID=
SHOPWARE6_SECRET=

MICROTECH_GRAPHQL_HOST=10.0.0.5
MICROTECH_GRAPHQL_URL=http://10.0.0.5:8888/graphql/
MICROTECH_GRAPHQL_CIRCUIT_FAILURE_THRESHOLD=3
MICROTECH_GRAPHQL_CIRCUIT_RESET_SECONDS=300
```

`MICROTECH_GRAPHQL_URL` has priority. If it is empty, GC-Bridge builds the endpoint from `MICROTECH_GRAPHQL_HOST`, optional `MICROTECH_GRAPHQL_PORT` defaulting to `8888`, optional `MICROTECH_GRAPHQL_SCHEME` defaulting to `http`, and optional `MICROTECH_GRAPHQL_PATH` defaulting to `graphql`.

Entrypoint flags:

```bash
RUN_DJANGO_CHECK=true
RUN_COLLECTSTATIC=true
RUN_MIGRATIONS=true
CELERY_MICROTECH_POLL_WORKER_CONCURRENCY=2
CELERY_MICROTECH_SUBMIT_WORKER_CONCURRENCY=2
CELERY_MICROTECH_MAINTENANCE_WORKER_CONCURRENCY=1
```

The web service enables these by default. Celery worker and beat disable them.
Polling, GraphQL submissions and maintenance use separate Celery workers, so a
stalled wrapper cannot exhaust the other queues. The circuit breaker opens
after the configured number of transport errors and retries after its cooldown.
For safe retries, the GraphQL wrapper must treat the `X-Idempotency-Key` request
header as stable per mutation and return the originally accepted wrapper job.

## Celery Tasks

The admin sidebar contains `System > Celery Tasks` for superusers. It can enqueue these tasks:

- `products.scheduled_product_sync`
- `products.microtech_sync_products`
- `products.shopware_sync_products`
- `products.shopware_force_product_image_uploads`
- `mappei.scrape_daily_prices`
- `orders.shopware_sync_open_orders`
- `orders.microtech_order_upsert`
- `customer.microtech_customer_upsert`
- `customer.microtech_customer_lookup`
- `emails.queue_due_campaigns_before_send`
- `hr.sync_holidays`
- `hr.year_transition`
- `ai.queue_translation_scan`

`System > Celery Scheduler` uses `django-celery-beat` and stores schedules in the database.
After migrations are applied, create `CrontabSchedule` or `IntervalSchedule` entries and attach them to `PeriodicTask` records.
The registered Celery task dropdown includes the tasks above.
Tasks in `CELERY_BEAT_SCHEDULE` are installed or updated when Beat starts.
Additional schedules can be managed explicitly in the database.

### Newsletter-Serienversand

`emails.queue_due_campaigns_before_send` wählt zum Versandtermin alle aktiven
Newsletter-Empfänger aus und erstellt gerenderte Queue-Einträge, sobald die
Shopware-Aktionspreise synchronisiert sind. Der Task läuft alle fünf Minuten auf
`bulk`; verspätete Läufe holen höchstens eine Stunde nach. Vorhandene Einträge
werden nie automatisch zurückgesetzt. `emails.send_due_campaign_queue` läuft
minütlich auf dem eigenen `celery-newsletter`-Worker und reserviert höchstens
zehn Versuche pro gleitender Minute. Er sendet nur, wenn die Kampagne `ready`,
der Termin erreicht, die globale SMTP-Konfiguration aktiviert und
`NEWSLETTER_SERIES_SEND_ENABLED=1` gesetzt ist. Zusätzlich muss
`NEWSLETTER_SERIES_CAMPAIGN_ID` genau die freigegebene Kampagnen-ID enthalten.
Ohne beide Einstellungen sendet der Worker keine Serienkampagne.

Vor jeder Mail prüft der Worker den Empfänger erneut in Shopware und rendert
den aktuellen Kampagneninhalt. Abgemeldete oder geänderte Empfänger werden
storniert. Fehler vor SMTP werden mit Wartezeit bis zu fünfmal versucht.
Unklare SMTP-Ergebnisse bleiben `failed` und werden nicht automatisch erneut
gesendet. `sending`-Einträge, die über zehn Minuten hängen, erscheinen als
Fehler im Task-Log und brauchen manuelle Prüfung. Der Queue-Status ist im Admin
schreibgeschützt, damit ein versendeter Eintrag nicht versehentlich erneut in
die Warteschlange gestellt wird.

Im Admin unter **E-Mails → Newsletter-Empfänger** kann jeder Kontakt mit
**Testempfänger** markiert und die Liste danach gefiltert werden. Die
Detailaktion **Test-E-Mails an markierte Empfänger einreihen** an einer
Entwurfs-Kampagne legt nach Bestätigung höchstens 20 markierte Kontakte als
eigenen Testlauf in dieselbe Warteschlange wie den Serienversand. Der gemeinsame
Worker verarbeitet sie mit
Statusprüfung, Drosselung und Wiederholungen. Die Aktion aktiviert weder SMTP
für die Serie noch die Kampagne für den Serienversand. Vor einer späteren Freigabe
des Serienversands müssen Testzustellung und Zielkreis geprüft werden; der
SMTP-Schalter wirkt anschließend auf **alle** fälligen Kampagnen.

## KI-Uebersetzungen mit Ollama im LAN

Die automatische Uebersetzung verarbeitet alle in `django-modeltranslation` registrierten Textfelder. Sie vergleicht den deutschen Quellwert mit einem SHA-256-Hash und uebersetzt nur neue oder geaenderte Inhalte. HTML-Markup, Attribute, Klassen und Styles bleiben unveraendert; das Modell erhaelt ausschliesslich Textsegmente und liefert ein JSON-Ergebnis zurueck.

Auf dem Server wird unter `AI > Provider` ein Ollama-Provider mit `http://<IP-DES-ARBEITS-PC>:11434/v1` als Base-URL und `translategemma:12b` als Modell hinterlegt. Ein API-Key ist fuer eine lokale Ollama-Instanz nicht erforderlich. Unter `AI > Uebersetzungen` wird genau eine aktive Konfiguration angelegt; dort sind System-Prompt, Benutzer-Prompt und Sprachvarianten-Hinweise editierbar.

Der taegliche Lauf wird im Admin unter `System > Celery Scheduler` als `PeriodicTask` mit dem Task-Namen `ai.queue_translation_scan` angelegt. Die vollstaendige und sicherheitsrelevante LAN-Einrichtung steht in [docs/source/ki_uebersetzungen.rst](docs/source/ki_uebersetzungen.rst).

## Adminer

Adminer is optional and only starts with the `tools` profile:

```bash
docker compose --profile tools up -d adminer
```

Connection values:

- Server: `db`
- User: value of `POSTGRES_USER`
- Password: value of `POSTGRES_PASSWORD`
- Database: value of `POSTGRES_DB`


#: 1
Task-Name (Code): mappei.scrape_daily_prices
Empfohlener Titel: Mappei Tagespreise scrapen
Zeitplan: manuell in der PeriodicTask-Verwaltung anlegen
Beschreibung: Ruft aktuelle Preise von der Mappei-Website ab und speichert sie als Snapshot in der Datenbank.
────────────────────────────────────────
#: 2
Task-Name (Code): products.scheduled_product_sync
Empfohlener Titel: Produkt-Vollsync (Microtech → Shopware)
Zeitplan: manuell in der PeriodicTask-Verwaltung anlegen
Beschreibung: Führt alle 4 Sync-Stufen durch: Microtech Import → Django → Shopware Export.
────────────────────────────────────────
#: 3
Task-Name (Code): orders.shopware_sync_open_orders
Empfohlener Titel: Offene Bestellungen aus Shopware importieren
Zeitplan: manuell in der PeriodicTask-Verwaltung anlegen
Beschreibung: Holt neue offene Bestellungen aus Shopware und legt sie in Django an.
────────────────────────────────────────
#: 4
Task-Name (Code): hr.sync_holidays
Empfohlener Titel: Feiertage synchronisieren (OpenHolidays API)
Zeitplan: manuell in der PeriodicTask-Verwaltung anlegen
Beschreibung: Lädt öffentliche und Schulferien für alle aktiven Urlaubskalender aus der OpenHolidays-API und aktualisiert die Datenbank.
  
---
Manuelle / event-getriggerte Tasks (kein Beat-Schedule)

#: 5
Task-Name (Code): products.microtech_sync_products
Empfohlener Titel: Produkte von Microtech importieren
Beschreibung: Lädt einzelne oder alle Produkte aus dem Microtech ERP via GraphQL und aktualisiert die lokale Datenbank. Wird auch aus der Admin-Action aufgerufen.
────────────────────────────────────────
#: 6
Task-Name (Code): products.shopware_sync_products
Empfohlener Titel: Produkte nach Shopware exportieren
Beschreibung: Überträgt ausgewählte oder alle Produkte aus Django in den Shopware-Shop.
────────────────────────────────────────
#: 7
Task-Name (Code): products.shopware_force_product_image_uploads
Empfohlener Titel: Produktbilder neu zu Shopware hochladen
Beschreibung: Löscht Shopware-Bilder und Produkt-Zuordnungen in 10er-Batches, lädt die Bilder neu hoch und setzt die Zuordnung erneut.
────────────────────────────────────────
#: 8
Task-Name (Code): orders.microtech_order_upsert
Empfohlener Titel: Bestellung in Microtech anlegen/aktualisieren
Beschreibung: Überträgt eine einzelne Shopware-Bestellung per Belegnummer oder ID als Vorgang nach Microtech ERP.                                        
────────────────────────────────────────
#: 9
Task-Name (Code): customer.microtech_customer_upsert
Empfohlener Titel: Kunden in Microtech anlegen/aktualisieren
Beschreibung: Synchronisiert einen einzelnen Kunden (per ERP-Nummer oder Django-ID) von Django nach Microtech ERP.                                       
────────────────────────────────────────
#: 10
Task-Name (Code): customer.microtech_customer_lookup
Empfohlener Titel: Kundendaten von Microtech abrufen
Beschreibung: Lädt die aktuellen Stammdaten eines Kunden aus Microtech ERP und aktualisiert den lokalen Datensatz.                                       
────────────────────────────────────────
#: 11
Task-Name (Code): hr.year_transition
Empfohlener Titel: Jahreswechsel Urlaubskonto verarbeiten
Beschreibung: Führt den Jahresabschluss der Urlaubskonten durch: Resturlaub wird nach Konfiguration übertragen oder verfällt. Unterstützt Dry-Run-Modus.
  
---
Tipp: Periodische Tasks werden nicht automatisch erzeugt. Wenn ein Task regelmäßig laufen soll, lege den Zeitplan bewusst in der PeriodicTask-Verwaltung an.

Beispiel-Befehle:

1 # Bereich inkl. Suffixe (automatisch via DB)
2 docker exec -it gc_bridge_4_web python manage.py microtech_update_prices --from 204045 --to 204046
3
4 # Alle Produkte synchronisieren
5 docker exec -it gc_bridge_4_web python manage.py microtech_update_prices --all
