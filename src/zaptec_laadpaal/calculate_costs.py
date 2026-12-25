"""Combineer Zaptec-laadsessies met dynamische EPEX-uurprijzen en ERE-vergoeding.

Leest de ruwe Zaptec-sessies (`output/raw_sessions.json`) en de lokale EPEX-
uurprijzencache (`output/energy_prices.json`), berekent de all-in stroomkosten op basis
van de ingestelde tarieven (uit `.env` of CLI) plus eventuele ERE-vergoeding,
en schrijft een aparte gecombineerde CSV (`output/zaptec_kosten.csv`).
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from zaptec_laadpaal.energy_prices import load_price_cache, utc_hour_key
from zaptec_laadpaal.zaptec_export import (
    CSV_COLUMNS as SESSION_CSV_COLUMNS,
    DEFAULT_MIN_KWH,
    DEFAULT_TIMEZONE,
    EnergyInterval,
    build_energy_intervals,
    format_number,
    get_field,
    parse_iso_datetime,
    resolve_decimal_separator,
    session_to_csv_row,
)

# Neutrale defaults (overschrijf via .env of CLI-parameters met je eigen contracttarieven)
DEFAULT_MARKUP_INCL_VAT = 0.0
DEFAULT_ENERGY_TAX_INCL_VAT = 0.0
DEFAULT_VAT_RATE = 0.21
DEFAULT_ERE_RATE_EUR_KWH = 0.0
DEFAULT_PUBLIC_CHARGE_RATE_EUR_KWH = 0.0

COST_EXTRA_COLUMNS = [
    "avg_epex_excl_vat_eur_kwh",
    "avg_all_in_eur_kwh",
    "gross_cost_eur",
    "ere_rate_eur_kwh",
    "ere_rebate_eur",
    "net_cost_eur",
    "net_eur_kwh",
    "public_rate_eur_kwh",
    "public_cost_eur",
    "savings_vs_public_eur",
]

COMBINED_CSV_COLUMNS = [*SESSION_CSV_COLUMNS, *COST_EXTRA_COLUMNS]


@dataclass(frozen=True)
class TariffConfig:
    """Tariefparameters voor een dynamisch energiecontract en optionele ERE-vergoeding."""

    markup_incl_vat: float = DEFAULT_MARKUP_INCL_VAT
    energy_tax_incl_vat: float = DEFAULT_ENERGY_TAX_INCL_VAT
    vat_rate: float = DEFAULT_VAT_RATE
    ere_rate_eur_kwh: float = DEFAULT_ERE_RATE_EUR_KWH
    public_charge_rate_eur_kwh: float = DEFAULT_PUBLIC_CHARGE_RATE_EUR_KWH

    def all_in_price_eur_kwh(self, epex_excl_vat: float) -> float:
        """Bereken all-in kWh-prijs incl. btw op basis van kale EPEX-uurprijs."""
        return (epex_excl_vat * (1.0 + self.vat_rate)) + self.markup_incl_vat + self.energy_tax_incl_vat


@dataclass(frozen=True)
class SessionCostResult:
    """Berekende kosten, ERE-vergoeding en vergelijking met openbaar laden."""

    avg_epex_excl_vat_eur_kwh: float | None
    avg_all_in_eur_kwh: float | None
    gross_cost_eur: float | None
    ere_rate_eur_kwh: float
    ere_rebate_eur: float | None
    net_cost_eur: float | None
    net_eur_kwh: float | None
    public_rate_eur_kwh: float
    public_cost_eur: float | None
    savings_vs_public_eur: float | None
    missing_hours: tuple[str, ...]


def allocate_interval_to_utc_hours(interval: EnergyInterval) -> list[tuple[str, float]]:
    """Verdeel een laadinterval naar verhouding van tijdsduur over UTC-klokuren.

    Voor een standaard Zaptec Go 2 uurinterval (bijv. 13:12:27–14:00:00 of
    00:00:00.048–01:00:00.030) voorkomt dit dat milliseconden-jitter rond het
    hele uur een verkeerd klokuur raakt.
    """
    start_utc = interval.start.astimezone(UTC)
    end_utc = interval.end.astimezone(UTC)
    total_seconds = (end_utc - start_utc).total_seconds()
    if total_seconds <= 0:
        return [(utc_hour_key(start_utc), interval.energy_kwh)]

    # Snelle en jitter-bestendige check: als het interval <= 61 min is en vrijwel
    # volledig binnen 1 klokuur valt (max 5 sec overlap met buuruur), wijs 100% toe.
    mid_utc = start_utc + timedelta(seconds=total_seconds / 2.0)
    mid_hour_start = mid_utc.replace(minute=0, second=0, microsecond=0)
    mid_hour_end = mid_hour_start + timedelta(hours=1)
    if (
        start_utc >= mid_hour_start - timedelta(seconds=5)
        and end_utc <= mid_hour_end + timedelta(seconds=5)
    ):
        return [(utc_hour_key(mid_hour_start), interval.energy_kwh)]

    allocations: list[tuple[str, float]] = []
    cur = start_utc.replace(minute=0, second=0, microsecond=0)
    while cur < end_utc:
        nxt = cur + timedelta(hours=1)
        overlap_start = max(start_utc, cur)
        overlap_end = min(end_utc, nxt)
        overlap_sec = (overlap_end - overlap_start).total_seconds()
        if overlap_sec > 0:
            share_kwh = interval.energy_kwh * (overlap_sec / total_seconds)
            allocations.append((utc_hour_key(cur), share_kwh))
        cur = nxt

    return allocations


def calculate_session_cost(
    session: dict[str, Any],
    prices: dict[str, dict[str, Any]],
    tariff: TariffConfig,
    min_kwh: float = DEFAULT_MIN_KWH,
) -> SessionCostResult:
    """Bereken stroomkosten en ERE-vergoeding voor één Zaptec-sessie."""
    session_start = parse_iso_datetime(
        get_field(session, "startDateTime", "sessionStart", "startedAt")
    )
    session_end = parse_iso_datetime(
        get_field(session, "endDateTime", "sessionEnd", "endedAt", "commitEndDateTime")
    )
    raw_energy = get_field(session, "energy", "totalEnergy", "energyKwh")
    total_energy_kwh: float | None = None
    if raw_energy is not None:
        try:
            total_energy_kwh = float(raw_energy)
        except (TypeError, ValueError):
            total_energy_kwh = None

    ere_rebate = (
        total_energy_kwh * tariff.ere_rate_eur_kwh
        if total_energy_kwh is not None
        else None
    )
    public_cost = (
        total_energy_kwh * tariff.public_charge_rate_eur_kwh
        if total_energy_kwh is not None
        else None
    )

    energy_details = get_field(session, "energyDetails", default=[])
    if not isinstance(energy_details, list) or not energy_details:
        return SessionCostResult(
            avg_epex_excl_vat_eur_kwh=None,
            avg_all_in_eur_kwh=None,
            gross_cost_eur=None,
            ere_rate_eur_kwh=tariff.ere_rate_eur_kwh,
            ere_rebate_eur=ere_rebate,
            net_cost_eur=None,
            net_eur_kwh=None,
            public_rate_eur_kwh=tariff.public_charge_rate_eur_kwh,
            public_cost_eur=public_cost,
            savings_vs_public_eur=None,
            missing_hours=(),
        )

    intervals = build_energy_intervals(
        energy_details=energy_details,
        session_start=session_start,
        session_end=session_end,
        total_energy_kwh=total_energy_kwh,
    )
    active_intervals = [iv for iv in intervals if iv.energy_kwh >= min_kwh]
    if not active_intervals:
        return SessionCostResult(
            avg_epex_excl_vat_eur_kwh=None,
            avg_all_in_eur_kwh=None,
            gross_cost_eur=0.0,
            ere_rate_eur_kwh=tariff.ere_rate_eur_kwh,
            ere_rebate_eur=0.0,
            net_cost_eur=0.0,
            net_eur_kwh=None,
            public_rate_eur_kwh=tariff.public_charge_rate_eur_kwh,
            public_cost_eur=0.0,
            savings_vs_public_eur=0.0,
            missing_hours=(),
        )

    epex_cost_sum = 0.0
    gross_cost_sum = 0.0
    priced_kwh_sum = 0.0
    missing_hours: list[str] = []

    for interval in active_intervals:
        for hour_key, share_kwh in allocate_interval_to_utc_hours(interval):
            price_entry = prices.get(hour_key)
            if not price_entry or price_entry.get("epex_excl_vat") is None:
                if hour_key not in missing_hours:
                    missing_hours.append(hour_key)
                continue
            epex_excl = float(price_entry["epex_excl_vat"])
            all_in = tariff.all_in_price_eur_kwh(epex_excl)
            epex_cost_sum += share_kwh * epex_excl
            gross_cost_sum += share_kwh * all_in
            priced_kwh_sum += share_kwh

    if missing_hours or priced_kwh_sum <= 0:
        return SessionCostResult(
            avg_epex_excl_vat_eur_kwh=None,
            avg_all_in_eur_kwh=None,
            gross_cost_eur=None,
            ere_rate_eur_kwh=tariff.ere_rate_eur_kwh,
            ere_rebate_eur=ere_rebate,
            net_cost_eur=None,
            net_eur_kwh=None,
            public_rate_eur_kwh=tariff.public_charge_rate_eur_kwh,
            public_cost_eur=public_cost,
            savings_vs_public_eur=None,
            missing_hours=tuple(missing_hours),
        )

    avg_epex = epex_cost_sum / priced_kwh_sum
    avg_all_in = gross_cost_sum / priced_kwh_sum

    # Gebruik het exacte sessietotaal voor bruto/ERE/openbaar als dat aanwezig is (voorkomt
    # afrondingsverschil van 0,001 kWh tussen som van intervallen en totaal).
    effective_kwh = total_energy_kwh if total_energy_kwh and total_energy_kwh > 0 else priced_kwh_sum
    gross_cost = avg_all_in * effective_kwh
    ere_rebate = effective_kwh * tariff.ere_rate_eur_kwh
    net_cost = gross_cost - ere_rebate
    net_per_kwh = net_cost / effective_kwh if effective_kwh > 0 else None
    public_cost = effective_kwh * tariff.public_charge_rate_eur_kwh
    savings_vs_public = public_cost - net_cost

    return SessionCostResult(
        avg_epex_excl_vat_eur_kwh=avg_epex,
        avg_all_in_eur_kwh=avg_all_in,
        gross_cost_eur=gross_cost,
        ere_rate_eur_kwh=tariff.ere_rate_eur_kwh,
        ere_rebate_eur=ere_rebate,
        net_cost_eur=net_cost,
        net_eur_kwh=net_per_kwh,
        public_rate_eur_kwh=tariff.public_charge_rate_eur_kwh,
        public_cost_eur=public_cost,
        savings_vs_public_eur=savings_vs_public,
        missing_hours=(),
    )


def session_to_combined_row(
    session: dict[str, Any],
    prices: dict[str, dict[str, Any]],
    tariff: TariffConfig,
    tz: ZoneInfo,
    min_kwh: float = DEFAULT_MIN_KWH,
    decimal_sep: str = ",",
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Bouw één gecombineerde CSV-rij (sessie-info + dynamische kosten + ERE)."""
    base_row = session_to_csv_row(
        session=session,
        tz=tz,
        min_kwh=min_kwh,
        decimal_sep=decimal_sep,
    )
    cost = calculate_session_cost(
        session=session,
        prices=prices,
        tariff=tariff,
        min_kwh=min_kwh,
    )
    combined = {
        **base_row,
        "avg_epex_excl_vat_eur_kwh": format_number(
            cost.avg_epex_excl_vat_eur_kwh, 5, decimal_sep
        ),
        "avg_all_in_eur_kwh": format_number(cost.avg_all_in_eur_kwh, 5, decimal_sep),
        "gross_cost_eur": format_number(cost.gross_cost_eur, 2, decimal_sep),
        "ere_rate_eur_kwh": format_number(cost.ere_rate_eur_kwh, 3, decimal_sep),
        "ere_rebate_eur": format_number(cost.ere_rebate_eur, 2, decimal_sep),
        "net_cost_eur": format_number(cost.net_cost_eur, 2, decimal_sep),
        "net_eur_kwh": format_number(cost.net_eur_kwh, 5, decimal_sep),
        "public_rate_eur_kwh": format_number(cost.public_rate_eur_kwh, 3, decimal_sep),
        "public_cost_eur": format_number(cost.public_cost_eur, 2, decimal_sep),
        "savings_vs_public_eur": format_number(cost.savings_vs_public_eur, 2, decimal_sep),
    }
    return combined, cost.missing_hours


def write_combined_csv(
    rows: list[dict[str, Any]],
    output_path: Path,
    delimiter: str = ";",
) -> None:
    """Schrijf de gecombineerde CSV weg (UTF-8 met BOM voor Excel & Google Sheets)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COMBINED_CSV_COLUMNS, delimiter=delimiter)
        writer.writeheader()
        writer.writerows(rows)


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip().replace(",", "."))


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Combineer Zaptec-laadsessies met dynamische EPEX-uurprijzen "
            "en optionele ERE-vergoeding naar een aparte CSV."
        )
    )
    parser.add_argument(
        "--sessions",
        default="output/raw_sessions.json",
        help="Pad naar Zaptec JSON-sessies (standaard: output/raw_sessions.json).",
    )
    parser.add_argument(
        "--prices",
        default="output/energy_prices.json",
        help="Pad naar lokale EPEX-uurprijzencache (standaard: output/energy_prices.json).",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="output/zaptec_kosten.csv",
        help="Pad voor de gecombineerde CSV (standaard: output/zaptec_kosten.csv).",
    )
    parser.add_argument(
        "--markup",
        type=float,
        default=None,
        help=(
            "Inkoopvergoeding incl. btw in €/kWh "
            f"(standaard uit ENERGY_MARKUP_INCL_VAT of {DEFAULT_MARKUP_INCL_VAT})."
        ),
    )
    parser.add_argument(
        "--energy-tax",
        type=float,
        default=None,
        help=(
            "Energiebelasting incl. btw in €/kWh "
            f"(standaard uit ENERGY_TAX_INCL_VAT of {DEFAULT_ENERGY_TAX_INCL_VAT})."
        ),
    )
    parser.add_argument(
        "--vat",
        type=float,
        default=None,
        help=(
            "BTW-tarief als decimaal, bijv. 0.21 "
            f"(standaard uit ENERGY_VAT_RATE of {DEFAULT_VAT_RATE})."
        ),
    )
    parser.add_argument(
        "--ere-rate",
        type=float,
        default=None,
        help=(
            "Geschatte ERE-vergoeding in €/kWh "
            f"(standaard uit ERE_RATE_EUR_KWH of {DEFAULT_ERE_RATE_EUR_KWH})."
        ),
    )
    parser.add_argument(
        "--public-rate",
        type=float,
        default=None,
        help=(
            "Vast vergelijkingstarief voor openbaar laden in €/kWh "
            f"(standaard uit PUBLIC_CHARGE_RATE_EUR_KWH of {DEFAULT_PUBLIC_CHARGE_RATE_EUR_KWH})."
        ),
    )
    parser.add_argument(
        "--delimiter",
        default=";",
        help="CSV-scheidingsteken (standaard ';' voor NL Excel/Google Sheets).",
    )
    parser.add_argument(
        "--decimal",
        choices=("auto", ",", "."),
        default="auto",
        help="Decimaalteken: 'auto' (',' bij ';'), ',' of '.'.",
    )
    parser.add_argument(
        "--timezone",
        default=DEFAULT_TIMEZONE,
        help=f"Tijdzone voor weergave in CSV (standaard: {DEFAULT_TIMEZONE}).",
    )
    parser.add_argument(
        "--min-kwh",
        type=float,
        default=DEFAULT_MIN_KWH,
        help=f"Minimale kWh per interval (standaard: {DEFAULT_MIN_KWH}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        tz = ZoneInfo(args.timezone)
    except Exception as exc:
        print(f"Fout: onbekende tijdzone {args.timezone!r}: {exc}", file=sys.stderr)
        return 1

    try:
        tariff = TariffConfig(
            markup_incl_vat=(
                args.markup
                if args.markup is not None
                else _env_float("ENERGY_MARKUP_INCL_VAT", DEFAULT_MARKUP_INCL_VAT)
            ),
            energy_tax_incl_vat=(
                args.energy_tax
                if args.energy_tax is not None
                else _env_float("ENERGY_TAX_INCL_VAT", DEFAULT_ENERGY_TAX_INCL_VAT)
            ),
            vat_rate=(
                args.vat
                if args.vat is not None
                else _env_float("ENERGY_VAT_RATE", DEFAULT_VAT_RATE)
            ),
            ere_rate_eur_kwh=(
                args.ere_rate
                if args.ere_rate is not None
                else _env_float("ERE_RATE_EUR_KWH", DEFAULT_ERE_RATE_EUR_KWH)
            ),
            public_charge_rate_eur_kwh=(
                args.public_rate
                if args.public_rate is not None
                else _env_float(
                    "PUBLIC_CHARGE_RATE_EUR_KWH", DEFAULT_PUBLIC_CHARGE_RATE_EUR_KWH
                )
            ),
        )
    except ValueError as exc:
        print(f"Fout in tarief-instellingen (.env/CLI): {exc}", file=sys.stderr)
        return 1

    sessions_path = Path(args.sessions)
    prices_path = Path(args.prices)

    if not sessions_path.exists():
        print(f"Fout: sessiebestand niet gevonden: {sessions_path}", file=sys.stderr)
        return 1
    if not prices_path.exists():
        print(
            f"Fout: prijzenbestand niet gevonden: {prices_path}. "
            f"Draai eerst: uv run energy-prices --from-sessions {sessions_path}",
            file=sys.stderr,
        )
        return 1

    raw_sessions = json.loads(sessions_path.read_text(encoding="utf-8"))
    if not isinstance(raw_sessions, list):
        print(f"Fout: {sessions_path} bevat geen JSON-lijst van sessies.", file=sys.stderr)
        return 1

    prices = load_price_cache(prices_path)
    decimal_sep = resolve_decimal_separator(args.decimal, args.delimiter)

    rows: list[dict[str, Any]] = []
    all_missing_hours: set[str] = set()
    total_kwh = 0.0
    total_gross = 0.0
    total_ere = 0.0
    total_net = 0.0
    total_public = 0.0
    priced_sessions = 0

    for session in raw_sessions:
        row, missing = session_to_combined_row(
            session=session,
            prices=prices,
            tariff=tariff,
            tz=tz,
            min_kwh=args.min_kwh,
            decimal_sep=decimal_sep,
        )
        rows.append(row)
        all_missing_hours.update(missing)

        cost = calculate_session_cost(
            session=session,
            prices=prices,
            tariff=tariff,
            min_kwh=args.min_kwh,
        )
        raw_e = get_field(session, "energy", "totalEnergy", "energyKwh")
        if raw_e is not None:
            total_kwh += float(raw_e)
        if cost.gross_cost_eur is not None and cost.net_cost_eur is not None:
            priced_sessions += 1
            total_gross += cost.gross_cost_eur
            total_ere += cost.ere_rebate_eur or 0.0
            total_net += cost.net_cost_eur
            total_public += cost.public_cost_eur or 0.0

    rows.sort(key=lambda r: r["session_start"])
    output_path = Path(args.output)
    write_combined_csv(rows, output_path=output_path, delimiter=args.delimiter)

    if all_missing_hours:
        sample = ", ".join(sorted(all_missing_hours)[:5])
        print(
            f"Waarschuwing: {len(all_missing_hours)} uurprijzen ontbraken in {prices_path} "
            f"(o.a. {sample}). Draai: uv run energy-prices --from-sessions {sessions_path}",
            file=sys.stderr,
        )

    print(
        f"Klaar! {len(rows)} sessies ({priced_sessions} met kosten) geëxporteerd naar {output_path}."
    )
    print(
        f"Tarieven: inkoop={tariff.markup_incl_vat:.5f}, belasting={tariff.energy_tax_incl_vat:.5f}, "
        f"btw={tariff.vat_rate * 100:.0f}%, ERE={tariff.ere_rate_eur_kwh:.3f}, "
        f"openbaar={tariff.public_charge_rate_eur_kwh:.3f} €/kWh."
    )
    if priced_sessions > 0:
        avg_net = total_net / total_kwh if total_kwh > 0 else 0.0
        print(
            f"Totaal ({total_kwh:.2f} kWh): bruto € {total_gross:.2f} | "
            f"ERE -€ {total_ere:.2f} | netto € {total_net:.2f} (gem. € {avg_net:.4f}/kWh)."
        )
        if tariff.public_charge_rate_eur_kwh > 0:
            total_savings = total_public - total_net
            print(
                f"Vergelijk openbaar (€ {tariff.public_charge_rate_eur_kwh:.3f}/kWh): "
                f"€ {total_public:.2f} | besparing thuis (netto): € {total_savings:.2f}."
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
