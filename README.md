# modscraper

Modularer Web-Scraper in Python. Ein **Job-Schema** (JSON) beschreibt jeden Auftrag:
welche URLs, wie geholt wird, was extrahiert wird und wohin die Daten gehen.
Derselbe Job läuft über die CLI, eine Konfigurationsdatei oder die REST-API.

```
Clients (CLI, Lead-Finder, andere Programme)
        │  Job (JSON)
        ▼
REST-API (FastAPI) ──► Job-Queue (PostgreSQL)
                              │
                              ▼
Worker:  Crawler/Fetcher (Crawlee) ──► Extractor-Plugins ──► Exporter-Plugins ──► Ziele
         http | browser | auto        emails, phones, …      json, csv, postgres, webhook …
```

- **Kern:** [Crawlee für Python](https://crawlee.dev/python) übernimmt Laden, Link-Verfolgung,
  Wiederholungen, robots.txt, Rate-Limits und Proxys.
- **Fetcher:** `http` (schnell, ohne JavaScript), `browser` (Chromium über Playwright),
  `auto` (erst HTTP; nur Seiten, die offensichtlich JavaScript brauchen, werden mit Chromium
  nachgeladen. Ohne Browser im Image wird die HTTP-Version verwendet).
- **Extractors:** `emails`, `phones`, `names`, `images`, `links`, `meta`, `css` – oder `all`.
- **Exporter:** `json`, `jsonl`, `csv`, `sqlite`, `postgres`, `webhook`, `stdout`.
- **API:** Jobs einreichen, Status abfragen, Ergebnisse seitenweise abholen.

## Schnellstart mit Docker

```bash
cp .env.example .env          # API_KEY setzen!
docker compose up -d --build  # Postgres + API + 2 Worker
curl localhost:8000/health
```

Job einreichen:

```bash
curl -X POST localhost:8000/jobs \
  -H "X-API-Key: $API_KEY" -H "content-type: application/json" \
  -d '{
        "urls": ["https://www.beispiel-firma.at"],
        "fetcher": "auto",
        "crawl": {"max_depth": 1, "max_pages": 10, "include": ["re:(?i)(impressum|kontakt)"]},
        "extract": ["emails", "phones", "names"]
      }'
# -> {"id": "4f1c…", "status": "queued", ...}

curl -H "X-API-Key: $API_KEY" localhost:8000/jobs/4f1c…            # Status
curl -H "X-API-Key: $API_KEY" localhost:8000/jobs/4f1c…/results    # Ergebnisse
```

Die interaktive API-Doku liegt unter <http://localhost:8000/docs>.

Mehr Worker: `docker compose up -d --scale worker=4`.
Image ohne Browser (kleiner, nur `fetcher: "http"`): `docker compose build --build-arg INSTALL_BROWSERS=0`.

Die API ist standardmäßig nur auf diesem Rechner erreichbar (`API_BIND=127.0.0.1`). Wenn du sie
öffnest, setze unbedingt `API_KEY` und stell sie am besten hinter einen Reverse-Proxy mit HTTPS.

## Lokal ohne Docker

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[server,dev]"
playwright install chromium        # nur für fetcher browser/auto

# Einzelner Job direkt, ohne Datenbank:
modscraper run --url https://example.com --fetcher http --extract meta,links
modscraper run examples/job_contacts.json --output csv:kontakte.csv
modscraper plugins                 # alle Extractors/Exporter
pytest
```

## Das Job-Schema

```jsonc
{
  "urls": ["https://…"],                 // Pflicht, 1–10.000 Start-URLs
  "fetcher": "auto",                      // http | browser | auto (HTTP, Browser nur wo nötig)
  "crawl": {
    "max_depth": 1,                       // 0 = nur Start-URLs
    "max_pages": 50,                      // harte Obergrenze pro Job
    "strategy": "same-domain",            // same-domain | same-hostname | same-origin | all
    "include": ["re:(?i)kontakt"],        // nur diese Links folgen; Glob oder "re:<Regex>"
    "exclude": ["**/*.pdf"],
    "respect_robots_txt": true,
    "max_concurrency": 5,
    "max_requests_per_minute": 120,
    "max_retries": 2,
    "page_timeout_s": 60,
    "timeout_s": 900                      // danach endet der Job als "partial"
  },
  "extract": [                            // Name, "all" oder {name, options}
    "emails",
    {"name": "images", "options": {"min_size": 200}}
  ],
  "output": [                             // Kurzform "typ:wert" oder {type, options}
    "csv:kontakte-{job_id}.csv",
    {"type": "webhook", "options": {"url": "https://meine.app/hook"}}
  ],
  "proxy_urls": ["http://user:pass@proxy:8000"],
  "tags": {"kampagne": "tischler-wien"}  // wird an Exporter/Webhooks weitergegeben
}
```

Regex-Muster in `include`/`exclude` (`re:…`) treffen irgendwo in der URL. Globs (ohne `re:`)
werden wie bei Crawlee auf die ganze URL angewendet.

Jobs, die über die API laufen, werden immer zusätzlich in PostgreSQL gespeichert
(`GET /jobs/{id}/results`). `output` ist dort also optional.

### Extractors

| Name | Liefert | Optionen |
|---|---|---|
| `emails` | `email`, `source` (mailto/text/cloudflare) | `deobfuscate`, `ignore_domains`, `same_domain_only` |
| `phones` | `phone` (normalisiert), `raw`, `label` | `include_fax` |
| `names` | `name`, `role`, `source` | `use_structured_data`, `use_role_labels`, `use_author_meta`, `extra_roles` |
| `images` | `src`, `alt`, `width`, `height`, `origin` | `include_srcset`, `include_og`, `include_svg`, `include_data_uri`, `min_size` |
| `links` | `href`, `text`, `rel`, `internal` | `internal_only`, `external_only`, `pattern` |
| `meta` | Titel, Beschreibung, Sprache, Canonical, OG, JSON-LD-Typen | – |
| `css` | eigene Felder | `fields`, `item_selector`, `skip_empty` (nicht in `all`) |

Jeder Wert wird pro Job nur einmal geliefert, mit der URL, auf der er zuerst gefunden wurde.

`names` ist eine Heuristik: schema.org-Personen, `<meta name="author">` und Rollen wie
„Geschäftsführer:“, „Inhaber:“, „Vertreten durch“. Bei Impressum-Seiten klappt das gut,
auf Fließtext ohne Rollenangabe findet es wenig. Für mehr Treffer kannst du ein zweites
Plugin mit spaCy-NER bauen (siehe unten).

### Exporter

| Typ | Kurzform | Hinweise |
|---|---|---|
| `jsonl` | `jsonl:pfad` | streamend, gut für große Jobs |
| `json` | `json:pfad` | ein JSON-Array |
| `csv` | `csv:pfad` | Spalten `kind, url, scraped_at` + alle Datenfelder; Excel-tauglich (UTF-8 mit BOM) |
| `sqlite` | `sqlite:pfad` | Tabelle `records` |
| `postgres` | `postgres:tabelle` | legt die Tabelle an; Standard-DB = `DATABASE_URL`, eigene `dsn` nur mit `ALLOW_CUSTOM_DSN=true` |
| `webhook` | `webhook:url` | POST in Batches, Wiederholungen bei 5xx/429, am Ende `{"event": "finished"}` |
| `stdout` | `stdout` | JSON-Zeilen, Standard in der CLI |

`{job_id}` im Pfad wird ersetzt. Bei API-Jobs liegen Dateien unter `OUTPUT_DIR` (im Container
`/data`, Docker-Volume `data`). Herausholen z. B. mit
`docker compose cp worker:/data/kontakte-<id>.csv .`.

## REST-API

| Methode | Pfad | Zweck |
|---|---|---|
| POST | `/jobs` | Job einreichen (Body = Job-Schema, optional `"priority": -100…100`) |
| GET | `/jobs?status=&limit=&offset=` | Jobs auflisten |
| GET | `/jobs/{id}` | Status, Statistik, Fehler, `result_count` |
| GET | `/jobs/{id}/results?kind=&after_id=&limit=` | Ergebnisse seitenweise (`next_after_id`) |
| POST | `/jobs/{id}/cancel` | wartenden Job abbrechen / laufenden stoppen |
| DELETE | `/jobs/{id}` | fertigen Job samt Ergebnissen löschen |
| GET | `/plugins` | alle Plugins mit JSON-Schema ihrer Optionen |
| GET | `/health` | Healthcheck |

Status: `queued` → `running` → `done` | `partial` (Timeout oder einzelne Seiten fehlgeschlagen) |
`failed` | `cancelled`.

Ein abgestürzter Worker hört auf, Heartbeats zu senden. Nach `JOB_STALE_SECONDS` übernimmt ein
anderer Worker den Job, höchstens `JOB_MAX_ATTEMPTS`-mal. Bei `docker compose stop` gibt ein
Worker seinen laufenden Job an die Queue zurück.

## Daten auf einen anderen Rechner holen

**Download über die API** (am einfachsten):

```bash
curl -H "X-API-Key: $API_KEY" -o kontakte.csv \
  "http://192.168.1.50:8000/jobs/<job-id>/export?format=csv"
# nur eine Art:            ...&kind=emails
# andere Formate:          format=jsonl | json
```

Im Browser geht das auch über `/docs` → „Authorize“ → `GET /jobs/{job_id}/export` → „Download file“.

**Direkt in die Datenbank:** In `docker-compose.yml` beim Dienst `db` die `ports`-Zeilen
einkommentieren, ein starkes `POSTGRES_PASSWORD` setzen und `DB_BIND` auf die Server-IP stellen.
Dann z. B. mit DBeaver auf `<server-ip>:5432`, Datenbank `scraper`, Benutzer `scraper` verbinden.
Die Ergebnisse stehen in `scraper_results` (bzw. in der Tabelle, die du bei `postgres:` angegeben hast).

**Dateien aus `output`** (z. B. `csv:…`) liegen auf dem Server im Docker-Volume:

```bash
docker compose cp worker:/data/kontakte-<id>.csv .     # auf dem Server
scp server:~/modscraper/kontakte-<id>.csv .            # dann vom Laptop
```

## Klicken, scrollen, warten (Aktionen)

Mit `"fetcher": "browser"` kann ein Job vor dem Auslesen jeder Seite Schritte ausführen,
z. B. „Mehr laden“-Buttons klicken oder für Lazy-Loading nach unten scrollen:

```json
"actions": [
  {"type": "click", "selector": "button.btn-show-more", "repeat": 20, "wait_ms": 1500},
  {"type": "scroll", "repeat": 3, "wait_ms": 800},
  {"type": "wait_for", "selector": ".gallery img", "wait_ms": 5000},
  {"type": "wait", "wait_ms": 1000}
],
"actions_url_pattern": "/bildergalerien"
```

- `click` klickt bis zu `repeat`-mal und hört auf, sobald der Button verschwindet.
- `scroll` scrollt `repeat`-mal ans Seitenende.
- `wait_for` wartet, bis ein Element sichtbar ist; `wait` wartet fest.
- `optional` (Standard `true`): Fehlt das Element, ist das kein Fehler.
- `actions_url_pattern` (Regex) beschränkt die Aktionen auf passende Seiten.

Viele Klicks brauchen Zeit: `crawl.page_timeout_s` entsprechend erhöhen (z. B. 300).
Beispiel: `examples/job_load_more.json`.

## Eigener Proxy-Rotator

`PROXY_URLS` in der `.env` gilt für alle Jobs (kommagetrennt). Ein Job kann eigene `proxy_urls`
mitbringen oder mit `"use_default_proxy": false` ohne Proxy laufen. `PROXY_URLS` setzt der Admin,
daher darf es auf interne Adressen zeigen; `proxy_urls` aus API-Jobs dürfen das nicht.

Erreichbarkeit aus dem Worker-Container:

- **Rotator-Port auf dem Server veröffentlicht:** `PROXY_URLS=http://host.docker.internal:8080`
- **Gemeinsames Docker-Netz:** `docker network create proxynet`,
  `docker network connect proxynet <rotator-container>`, die `networks`-Blöcke in
  `docker-compose.yml` einkommentieren, `PROXY_URLS=http://<rotator-container>:8080`
- **Andere Maschine:** `PROXY_URLS=http://user:pass@10.0.0.5:8080`

Der Rotator muss als normaler HTTP-Proxy arbeiten (für HTTPS-Seiten mit `CONNECT`).

## Lead-Finder (Beispiel für ein Discovery-Script)

`examples/lead_finder.py` nutzt nur die API und die Python-Standardbibliothek:

```bash
export SCRAPER_API_KEY=…
# aus einer Liste von Domains
python examples/lead_finder.py --domains firmen.txt --out leads.csv
# oder Firmen-Websites aus einer Verzeichnisseite sammeln
python examples/lead_finder.py \
  --directory-url "https://verzeichnis.example/tischler-wien" \
  --directory-depth 3 --directory-follow "re:[?&]page=\d+" \
  --out leads.csv
```

1. Sammelt Websites (Datei oder externe Links einer Verzeichnisseite, Social Media wird übersprungen).
2. Schickt Jobs, die pro Website Start-, Impressum-, Kontakt- und Team-Seiten besuchen.
3. Schreibt `leads.csv` mit einer Zeile pro Website: E-Mails, Telefonnummern, Namen mit Rolle.

Weitere Anwendungen funktionieren genauso: ein kleines Script, das URLs findet und Jobs schickt.

## Eigene Plugins

```python
# myplugins/prices.py
from pydantic import BaseModel
from modscraper.extractors.base import Extractor
from modscraper.registry import extractors

@extractors.register
class Prices(Extractor):
    name = "prices"
    in_all = False
    description = "Preise aus schema.org-Markup"

    class Options(BaseModel):
        currency: str = "EUR"

    def extract(self, page):          # page.url, page.html, page.soup, page.text
        for el in page.soup.select("[itemprop=price]"):
            yield {"price": el.get("content") or el.get_text(strip=True),
                   "currency": self.options.currency}

    def key(self, record):            # Duplikat-Schlüssel innerhalb eines Jobs
        return record["price"]
```

Laden mit `SCRAPER_PLUGINS=myplugins.prices`. Das Modul muss im Image importierbar sein,
z. B. per `COPY myplugins /app/myplugins` und `ENV PYTHONPATH=/app` im Dockerfile.
Exporter funktionieren gleich: von `modscraper.exporters.base.Exporter` erben und
`open`/`write`/`close` implementieren, registrieren mit `@exporters.register`.

## Sicherheit und Recht

- **API-Jobs sind „nicht vertrauenswürdig“:** Start-URLs, Webhooks und Proxys dürfen nicht auf
  interne Adressen zeigen (`BLOCK_PRIVATE_NETWORKS`). Dateipfade bleiben in `OUTPUT_DIR`, fremde
  Datenbanken sind gesperrt. Weiterleitungen und beim Crawlen gefundene Links werden nicht
  geprüft. Wer das strikt braucht, betreibt die Worker in einem Netz ohne Zugriff auf interne Dienste.
- **robots.txt** wird standardmäßig beachtet. Setze vernünftige Rate-Limits.
- **Personenbezogene Daten:** E-Mails, Telefonnummern und Namen fallen unter die DSGVO. Kläre
  die Rechtsgrundlage, speichere nur, was du brauchst, und lösche alte Jobs (`DELETE /jobs/{id}`).
  Werbe-E-Mails an gesammelte Adressen brauchen in Österreich in der Regel eine vorherige
  Einwilligung (§ 174 TKG 2021), auch bei Firmen.

## Projektstruktur

```
src/modscraper/
  schema.py        Job-Schema (pydantic)
  fetchers.py      einzige Stelle, die Crawlee importiert
  pipeline.py      Seite → Extractors → Dedupe → Exporter
  runner.py        einen Job komplett ausführen
  extractors/      emails, phones, names, images, links, meta, css
  exporters/       json, jsonl, csv, sqlite, stdout, postgres, webhook
  store.py         PostgreSQL: Queue, Status, Ergebnisse
  worker.py        Queue-Worker
  api.py           FastAPI
  cli.py           modscraper run | api | worker | plugins
examples/          Job-Dateien und lead_finder.py
tests/             pytest
```

## Ältere Prozessoren

Das Image enthält bewusst kein NumPy/scikit-learn: NumPy ab 2.4 setzt eine CPU mit SSE4.2
(x86-64-v2, etwa ab 2009) voraus und stürzt sonst mit Exit-Code 132 („Illegal instruction“) ab.
Der Build prüft am Ende, ob alle Module auf dem Rechner laden. Schlägt dieser Schritt fehl, nutzt
ein Paket Befehle, die die CPU nicht kennt. Eigene Plugins mit NumPy, pandas oder spaCy brauchen
auf solchen Rechnern `numpy<2.4`.
