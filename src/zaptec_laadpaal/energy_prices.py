"""Haal Nederlandse EPEX Spot uurprijzen op via de open EnergyZero API.

Slaat opgehaalde uurprijzen lokaal op in een JSON-cachebestand (bijv.
`output/energy_prices.json`) zodat historische dagen maar één keer hoeven
te worden opgehaald. Optioneel ook exporteerbaar naar een eigen CSV.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from zaptec_laadpaal.zaptec_export import (
    DEFAULT_TIMEZONE,
    format_number,
    get_field,
    parse_iso_datetime,
    resolve_decimal_separator,
)

ENERGYZERO_PRICES_URL = "https://public.api.energyzero.nl/public/v1/prices"
USER_AGENT = "zaptec-laadpaal-export/0.2.0"

PRICE_CSV_COLUMNS = [
    "utc_start",
    "utc_end",
    "local_start",
    "local_end",
    "epex_excl_vat_eur_kwh",
    "epex_incl_vat_eur_kwh",
]


def utc_hour_key(dt: datetime) -> str:
    """Normaliseer een datetime naar een UTC-uur-sleutel 'YYYY-MM-DDTHH:00:00Z'."""
    utc_dt = dt.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return utc_dt.strftime("%Y-%m-%dT%H:00:00Z")


def load_price_cache(cache_path: Path) -> dict[str, dict[str, Any]]:
    """Lees bestaande uurprijzen uit het JSON-cachebestand."""
    if not cache_path.exists():
        return {}
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    if isinstance(payload, dict) and isinstance(payload.get("prices"), dict):
        return dict(payload["prices"])
    return {}


def save_price_cache(
    cache_path: Path,
    prices: dict[str, dict[str, Any]],
    tz_name: str = DEFAULT_TIMEZONE,
) -> None:
    """Schrijf uurprijzen gesorteerd weg als JSON-cachebestand."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    sorted_prices = dict(sorted(prices.items(), key=lambda kv: kv[0]))
    payload = {
        "source": ENERGYZERO_PRICES_URL,
        "interval": "INTERVAL_HOUR",
        "currency": "EUR",
        "unit": "EUR/kWh",
        "timezone": tz_name,
        "updated_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(sorted_prices),
        "prices": sorted_prices,
    }
    cache_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def write_prices_csv(
    prices: dict[str, dict[str, Any]],
    csv_path: Path,
    delimiter: str = ";",
    decimal_sep: str = ",",
) -> None:
    """Exporteer de gecachte EPEX-uurprijzen als eigen CSV-bestand."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=PRICE_CSV_COLUMNS, delimiter=delimiter)
        writer.writeheader()
        for key in sorted(prices):
            entry = prices[key]
            writer.writerow(
                {
                    "utc_start": entry.get("utc_start", key),
                    "utc_end": entry.get("utc_end", ""),
                    "local_start": entry.get("local_start", ""),
                    "local_end": entry.get("local_end", ""),
                    "epex_excl_vat_eur_kwh": format_number(
                        entry.get("epex_excl_vat"), 6, decimal_sep
                    ),
                    "epex_incl_vat_eur_kwh": format_number(
                        entry.get("epex_incl_vat"), 6, decimal_sep
                    ),
                }
            )


def extract_dates_from_sessions(sessions_path: Path, tz: ZoneInfo) -> list[date]:
    """Bepaal alle lokale kalenderdagen waarop sessies plaatsvonden in een Zaptec JSON-dump."""
    raw = json.loads(sessions_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"{sessions_path} bevat geen JSON-lijst van sessies.")

    dates: set[date] = set()
    for session in raw:
        if not isinstance(session, dict):
            continue
        start_dt = parse_iso_datetime(
            get_field(session, "startDateTime", "sessionStart", "startedAt")
        )
        end_dt = parse_iso_datetime(
            get_field(session, "endDateTime", "sessionEnd", "endedAt", "commitEndDateTime")
        )
        if start_dt is not None and end_dt is not None:
            cur = start_dt.astimezone(tz).date()
            last = end_dt.astimezone(tz).date()
            while cur <= last:
                dates.add(cur)
                cur += timedelta(days=1)
        elif start_dt is not None:
            dates.add(start_dt.astimezone(tz).date())

        details = get_field(session, "energyDetails", default=[])
        if isinstance(details, list):
            for item in details:
                if not isinstance(item, dict):
                    continue
                ts = parse_iso_datetime(get_field(item, "timestamp", "time", "dateTime"))
                if ts is not None:
                    local_ts = ts.astimezone(tz)
                    dates.add(local_ts.date())
                    # Ook vorige dag meenemen als een tick op 00:00 valt (uur 23:00-00:00 ervoor)
                    if local_ts.hour == 0 and local_ts.minute == 0:
                        dates.add(local_ts.date() - timedelta(days=1))

    return sorted(dates)


def parse_energyzero_day_response(
    payload: dict[str, Any],
    tz: ZoneInfo,
) -> dict[str, dict[str, Any]]:
    """Parse de EnergyZero JSON-respons naar een dict per UTC-uur."""
    base_list = payload.get("base", [])
    vat_list = payload.get("base_with_vat", [])
    if not isinstance(base_list, list):
        return {}

    vat_by_start: dict[str, float] = {}
    if isinstance(vat_list, list):
        for item in vat_list:
            if not isinstance(item, dict):
                continue
            start_dt = parse_iso_datetime(item.get("start"))
            price_obj = item.get("price") or {}
            raw_val = price_obj.get("value") if isinstance(price_obj, dict) else None
            if start_dt is not None and raw_val is not None:
                try:
                    vat_by_start[utc_hour_key(start_dt)] = float(raw_val)
                except (TypeError, ValueError):
                    pass

    parsed: dict[str, dict[str, Any]] = {}
    for item in base_list:
        if not isinstance(item, dict):
            continue
        start_dt = parse_iso_datetime(item.get("start"))
        end_dt = parse_iso_datetime(item.get("end"))
        price_obj = item.get("price") or {}
        raw_val = price_obj.get("value") if isinstance(price_obj, dict) else None
        if start_dt is None or raw_val is None:
            continue
        try:
            epex_excl = float(raw_val)
        except (TypeError, ValueError):
            continue
        if end_dt is None:
            end_dt = start_dt + timedelta(hours=1)
        key = utc_hour_key(start_dt)
        epex_incl = vat_by_start.get(key, round(epex_excl * 1.21, 7))
        parsed[key] = {
            "utc_start": key,
            "utc_end": end_dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "local_start": start_dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S"),
            "local_end": end_dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S"),
            "epex_excl_vat": epex_excl,
            "epex_incl_vat": epex_incl,
        }
    return parsed


def _date_is_cached(target_date: date, prices: dict[str, dict[str, Any]], tz: ZoneInfo) -> bool:
    """Controleer of alle lokale uren van `target_date` al in de cache staan."""
    day_start_local = datetime(
        target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=tz
    )
    next_day = target_date + timedelta(days=1)
    day_end_local = datetime(next_day.year, next_day.month, next_day.day, 0, 0, 0, tzinfo=tz)

    cur_utc = day_start_local.astimezone(UTC)
    end_utc = day_end_local.astimezone(UTC)
    while cur_utc < end_utc:
        if utc_hour_key(cur_utc) not in prices:
            return False
        cur_utc += timedelta(hours=1)
    return True


def fetch_energyzero_day(
    client: httpx.Client,
    target_date: date,
    tz: ZoneInfo,
) -> dict[str, dict[str, Any]]:
    """Haal EPEX-uurprijzen op voor één Nederlandse kalenderdag bij EnergyZero."""
    response = client.get(
        ENERGYZERO_PRICES_URL,
        params={
            "energyType": "ENERGY_TYPE_ELECTRICITY",
            "date": target_date.strftime("%d-%m-%Y"),
            "interval": "INTERVAL_HOUR",
        },
    )
    response.raise_for_status()
    return parse_energyzero_day_response(response.json(), tz=tz)


def fetch_missing_dates(
    dates: list[date],
    cache: dict[str, dict[str, Any]],
    tz: ZoneInfo,
    refresh: bool = False,
    timeout: float = 20.0,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Vul de prijscache aan voor alle gevraagde datums die nog ontbreken."""
    updated = dict(cache)
    to_fetch = dates if refresh else [d for d in dates if not _date_is_cached(d, updated, tz)]
    if not to_fetch:
        return updated, 0

    fetched_days = 0
    with httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT}) as client:
        for target_date in to_fetch:
            day_prices = fetch_energyzero_day(client, target_date, tz=tz)
            updated.update(day_prices)
            fetched_days += 1

    return updated, fetched_days


def _date_range(start: date, end: date) -> list[date]:
    days: list[date] = []
    cur = start
    while cur <= end:
        days.append(cur)
        cur += timedelta(days=1)
    return days


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Haal Nederlandse EPEX-uurprijzen op via de open EnergyZero API "
            "en sla ze op in een lokale JSON-cache (en optioneel CSV)."
        )
    )
    parser.add_argument(
        "--from-sessions",
        help=(
            "Lees de benodigde datums automatisch uit een Zaptec JSON-dump "
            "(bijv. output/raw_sessions.json)."
        ),
    )
    parser.add_argument(
        "--from",
        dest="from_date",
        help="Startdatum (YYYY-MM-DD). Gebruik samen met --to.",
    )
    parser.add_argument(
        "--to",
        dest="to_date",
        help="Einddatum (YYYY-MM-DD). Standaard: vandaag.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="output/energy_prices.json",
        help="Pad voor de lokale JSON-prijscache (standaard: output/energy_prices.json).",
    )
    parser.add_argument(
        "--csv",
        help="Optioneel: schrijf de gecachte uurprijzen ook weg als CSV-bestand.",
    )
    parser.add_argument(
        "--delimiter",
        default=";",
        help="CSV-scheidingsteken voor --csv (standaard ';').",
    )
    parser.add_argument(
        "--decimal",
        choices=("auto", ",", "."),
        default="auto",
        help="Decimaalteken voor --csv: 'auto' (',' bij ';'), ',' of '.'.",
    )
    parser.add_argument(
        "--timezone",
        default=DEFAULT_TIMEZONE,
        help=f"Tijdzone (standaard: {DEFAULT_TIMEZONE}).",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Haal alle gevraagde dagen opnieuw op (negeer bestaande cache).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        tz = ZoneInfo(args.timezone)
    except Exception as exc:
        print(f"Fout: onbekende tijdzone {args.timezone!r}: {exc}", file=sys.stderr)
        return 1

    target_dates: set[date] = set()
    if args.from_sessions:
        try:
            session_dates = extract_dates_from_sessions(Path(args.from_sessions), tz=tz)
        except Exception as exc:
            print(f"Fout bij lezen van sessies {args.from_sessions!r}: {exc}", file=sys.stderr)
            return 1
        target_dates.update(session_dates)

    if args.from_date or args.to_date:
        try:
            end_d = date.fromisoformat(args.to_date) if args.to_date else datetime.now(tz).date()
            start_d = (
                date.fromisoformat(args.from_date)
                if args.from_date
                else end_d - timedelta(days=30)
            )
        except ValueError as exc:
            print(f"Fout: ongeldige datum ({exc}). Gebruik YYYY-MM-DD.", file=sys.stderr)
            return 1
        if start_d > end_d:
            print("Fout: --from ligt na --to.", file=sys.stderr)
            return 1
        target_dates.update(_date_range(start_d, end_d))

    if not target_dates:
        default_sessions = Path("output/raw_sessions.json")
        if default_sessions.exists():
            print(f"Geen datums opgegeven; gebruik datums uit {default_sessions}...")
            target_dates.update(extract_dates_from_sessions(default_sessions, tz=tz))
        else:
            today = datetime.now(tz).date()
            target_dates.update(_date_range(today - timedelta(days=7), today))

    sorted_dates = sorted(target_dates)
    cache_path = Path(args.output)
    existing_cache = load_price_cache(cache_path)

    print(
        f"EPEX-uurprijzen controleren voor {len(sorted_dates)} dagen "
        f"({sorted_dates[0]} t/m {sorted_dates[-1]})..."
    )
    try:
        updated_cache, fetched_days = fetch_missing_dates(
            dates=sorted_dates,
            cache=existing_cache,
            tz=tz,
            refresh=args.refresh,
        )
    except httpx.HTTPStatusError as exc:
        print(
            f"API-fout (HTTP {exc.response.status_code}) bij {exc.request.url}: "
            f"{exc.response.text.strip()}",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(f"Fout bij ophalen van EPEX-prijzen: {exc}", file=sys.stderr)
        return 1

    save_price_cache(cache_path, updated_cache, tz_name=args.timezone)
    print(
        f"Klaar! {fetched_days} nieuwe dagen opgehaald bij EnergyZero; "
        f"totaal {len(updated_cache)} uurprijzen opgeslagen in {cache_path}."
    )

    if args.csv:
        decimal_sep = resolve_decimal_separator(args.decimal, args.delimiter)
        csv_path = Path(args.csv)
        write_prices_csv(
            updated_cache,
            csv_path=csv_path,
            delimiter=args.delimiter,
            decimal_sep=decimal_sep,
        )
        print(f"Uurprijzen ook geëxporteerd naar {csv_path}.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
