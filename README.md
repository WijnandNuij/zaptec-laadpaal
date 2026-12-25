# Zaptec Laadpaal Historie Exporter

Python-tool om de laadhistorie van een Zaptec-laadpaal op te halen via de [Zaptec API](https://docs.zaptec.com) en te exporteren naar een gedetailleerd CSV-bestand (**1 rij per laadsessie**).

## Doel & Achtergrond

De standaard CSV- en rapportage-export vanuit de Zaptec Portal toont alleen de **begin- en eindtijd van de sessie** (het moment van in- en uitpluggen). Wanneer **Eco-modus** (of uitgesteld/slim laden) actief is, kan de auto urenlang aangesloten staan voordat het laden daadwerkelijk start, of kan het laden in meerdere losse blokken plaatsvinden tijdens de goedkoopste uren.

Door via de Zaptec API de sessies op te halen met `DetailLevel=1` (`EnergyDetails`), krijgen we de onderliggende energie-intervallen per sessie terug. Daarmee kunnen we per laadsessie precies bepalen **wanneer er écht geladen is**.

---

## Werking via de Zaptec API

Documentatie: [docs.zaptec.com](https://docs.zaptec.com)

1. **Authenticatie (OAuth 2.0)**
   - `POST https://api.zaptec.com/oauth/token`
   - `grant_type=password` met Zaptec `username` en `password` *(Zaptec biedt geen statische `API_KEY` of Personal Access Token aan)*.
   - Vereist op elk verzoek een `User-Agent`-header (conform Zaptec API-richtlijnen).
   - Retourneert een Bearer `access_token`.
2. **Laadpaal / installatie opzoeken**
   - `GET https://api.zaptec.com/api/chargers` om automatisch de `ChargerId` / `InstallationId` op te halen (tenzij expliciet ingesteld in `.env`).
3. **Laadhistorie met energiedetails ophalen**
   - Primair endpoint: `GET https://api.zaptec.com/api/sessions/archived` *(vervangt het verouderde `GET /api/chargehistory`, dat door Zaptec wordt uitgefaseerd)*.
   - Queryparameters:
     - `From` en `To` (tijdspanne in UTC)
     - `ChargerId` en/of `InstallationId`
     - `DetailLevel=1` (vraagt de `EnergyDetails`-tijdreeks per sessie mee)
     - `Cursor` (paginering voor grotere periodes)
4. **Analyse van werkelijke laadtijden (Eco-modus)**
   - Uit de `energyDetails`-meetpunten (timestamp + kWh) van elke sessie bepalen we welke intervallen daadwerkelijk energie (`> 0 kWh`) hebben geleverd.
   - Tijdstempels uit de API (UTC) worden geconverteerd naar lokale tijd (`Europe/Amsterdam`).
   - Hiermee berekenen we onder andere: eerste werkelijke laadtijdstip, laatste werkelijke laadtijdstip, wachttijd tussen inpluggen en starten met laden, actieve laadduur en eventuele losse laadblokken.

> **Let op:** Bij de eerste testrun tegen de echte API controleren we het exacte formaat van `energyDetails` voor jouw laadpaal (bijv. intervalgrootte van 15/30/60 minuten en of de `energy`-waarden per interval of cumulatief worden gerapporteerd).

---

## CSV-output (Fase 1: 1 rij per laadsessie)

Het script genereert een CSV-bestand (UTF-8, geschikt voor Excel en verdere data-analyse) met **één rij per laadsessie** en onder andere de volgende kolommen:

| Kolom | Beschrijving |
| :--- | :--- |
| `session_id` | Unieke ID van de laadsessie |
| `device_id` | Serienummer / DeviceId van de laadpaal (bijv. `ZAP...`) |
| `device_name` | Naam van de laadpaal |
| `session_start` | Moment van aansluiten / sessie gestart (lokale tijd) |
| `session_end` | Moment van loskoppelen / sessie beëindigd (lokale tijd) |
| `connected_duration_min` | Totale aangesloten duur in minuten |
| `actual_charge_start` | Eerste tijdstip waarop daadwerkelijk energie is geladen |
| `actual_charge_end` | Laatste tijdstip waarop daadwerkelijk energie is geladen |
| `delay_before_charge_min` | Wachttijd tussen aansluiten en start laden in minuten (Eco-modus uitstel) |
| `active_charge_duration_min` | Totale tijd waarin daadwerkelijk stroom geleverd werd (minuten) |
| `charging_windows` | Overzicht van actieve laadblokken binnen de sessie (bijv. `01:00-03:00 \| 04:00-05:30`) |
| `active_intervals_count` | Aantal meetintervallen met energieafname `> 0` |
| `total_energy_kwh` | Totaal geladen energie in kWh |
| `avg_charge_power_kw` | Gemiddeld laadvermogen (kW) tijdens actief laden |
| `energy_details_summary` | Compact overzicht van de losse intervallen (`tijd: kWh`) voor snelle controle |

---

## Projectstructuur

```text
zaptec_laadpaal/
├── README.md
├── pyproject.toml               # Projectconfiguratie (Python 3.15+), dependencies & CLI-scripts
├── uv.lock                      # Lockfile voor reproduceerbare installs
├── .env.example                 # Voorbeeldconfiguratie (zonder wachtwoorden)
├── .gitignore
├── src/
│   └── zaptec_laadpaal/
│       ├── __init__.py
│       ├── zaptec_export.py     # 1. Haalt Zaptec-sessies op → raw_sessions.json + zaptec_sessies.csv
│       ├── energy_prices.py     # 2. Haalt EPEX-uurprijzen op (EnergyZero) → energy_prices.json (+ optioneel CSV)
│       └── calculate_costs.py   # 3. Combineert sessies + prijzen + ERE → zaptec_kosten.csv
├── tests/
│   ├── test_zaptec_export.py
│   └── test_costs.py
└── output/                      # Map voor JSON-caches en CSV-exports (staat in .gitignore)
```

---

## Authenticatie & Beveiliging (geen API_KEY mogelijk)

De Zaptec API ondersteunt momenteel **geen** statische `API_KEY` of Personal Access Token; inloggen verloopt verplicht via OAuth 2.0 Password Grant (`username` + `password`) om een tijdelijk Bearer-token op te halen.

Dit script slaat **geen wachtwoord op schijf** op:
- **Wachtwoord:** wordt bij elke run interactief gevraagd via `getpass` (verborgen invoer, niets opgeslagen).
- **E-mailadres (optioneel in `.env`):** kun je invullen als `ZAPTEC_USERNAME` in `.env` of meegeven via `--username`, anders wordt het ook interactief gevraagd.

> **Tip van Zaptec:** Wil je extra scheiding van rechten? Maak in de Zaptec Portal een apart service-/gebruikersaccount aan met alleen de benodigde rechten op jouw installatie/laadpaal in plaats van je hoofd-owner-account te gebruiken.

Optionele instellingen in `.env` (zonder wachtwoord):

```env
ZAPTEC_USERNAME=jouw@email.nl
# Optioneel (wordt anders automatisch opgehaald via GET /api/chargers):
ZAPTEC_CHARGER_ID=
ZAPTEC_INSTALLATION_ID=

# Voorbeeldtarieven dynamisch contract (incl. btw) & optionele ERE-vergoeding
# Vul in je lokale .env de bedragen uit jouw eigen energiecontract in:
ENERGY_MARKUP_INCL_VAT=0.02000
ENERGY_TAX_INCL_VAT=0.10000
ENERGY_VAT_RATE=0.21
ERE_RATE_EUR_KWH=0.10
PUBLIC_CHARGE_RATE_EUR_KWH=0.40
```

---

## Dynamische stroomprijzen (EPEX) & ERE-vergoeding

Nederlandse dynamische energiecontracten zijn gebaseerd op **EPEX Spot uurprijzen**. Met `energy-prices` worden die gratis (zonder API-key) opgehaald via de publieke EnergyZero API en lokaal gecachet in `output/energy_prices.json`.

Met `calculate-costs` wordt voor elke laadsessie de uur-voor-uur kostprijs berekend met de tarieven uit jouw `.env` (of via CLI-opties):

$$\text{All-in uurprijs} = (\text{EPEX}_{\text{excl. btw}} \times (1 + \text{btw})) + \text{Inkoopvergoeding}_{\text{incl. btw}} + \text{Energiebelasting}_{\text{incl. btw}}$$

Daarnaast kun je een geschatte **ERE-vergoeding** (instelbaar via `ERE_RATE_EUR_KWH` in `.env` of `--ere-rate`) meenemen in de extra kolommen van `output/zaptec_kosten.csv`:
- `avg_epex_excl_vat_eur_kwh` — gewogen gemiddelde kale EPEX-prijs tijdens jouw laaduren
- `avg_all_in_eur_kwh` — gewogen gemiddelde all-in kWh-tarief voor de sessie
- `gross_cost_eur` — bruto laadkosten (incl. btw)
- `ere_rate_eur_kwh` — gebruikte ERE-vergoeding per kWh
- `ere_rebate_eur` — geschatte ERE-vergoeding
- `net_cost_eur` — netto laadkosten na ERE-vergoeding
- `net_eur_kwh` — netto prijs per kWh na ERE-vergoeding
- `public_rate_eur_kwh` — ingesteld vast vergelijkingstarief voor openbaar laden (`PUBLIC_CHARGE_RATE_EUR_KWH` of `--public-rate`)
- `public_cost_eur` — totale sessiekosten tegen het vaste openbare laadtarief
- `savings_vs_public_eur` — besparing thuis (netto) t.o.v. openbaar laden (`public_cost_eur - net_cost_eur`)

---

## Gebruik (met `uv` & Python 3.15+)

```powershell
# 1. Environment synchroniseren via uv
uv sync

# 2. Zaptec-sessies ophalen (raw JSON + losse sessie-CSV)
uv run zaptec-export --from 2026-01-01 --to 2026-01-31 --dump-json output/raw_sessions.json

# 3. Bijbehorende EPEX-uurprijzen ophalen & cachen (optioneel met --csv voor losse prijzen-CSV)
uv run energy-prices --from-sessions output/raw_sessions.json --csv output/energy_prices.csv

# 4. Gecombineerde kosten-CSV berekenen (offline, met tarieven uit .env)
uv run calculate-costs

#    Of met afwijkende ERE-vergoeding via CLI:
uv run calculate-costs --ere-rate 0.10
```

### Tests draaien

```powershell
uv run pytest
```

---

## Vervolgstappen (Roadmap)

- [x] Projectopzet en ontwerp vastleggen in `README.md`
- [x] Project initialiseren met `uv` (`pyproject.toml`, `.gitignore`, `.env.example`)
- [x] `zaptec_export.py` bouwen met interactieve wachtwoordprompt (`getpass`), cursor-paginering en Eco-modus `EnergyDetails`-analyse
- [x] Eerste echte API-run uitgevoerd en Zaptec Go 2 OCMF-intervaltijden geverifieerd
- [x] Losse EPEX-prijzenmodule (`energy_prices.py` met JSON-cache) en kostenberekening (`calculate_costs.py` met configureerbare tarieven & ERE) gebouwd
