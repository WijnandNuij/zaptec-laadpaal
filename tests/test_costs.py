"""Unit tests voor EPEX-prijsparsing en dynamische kosten- en ERE-berekening."""

from __future__ import annotations

from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from zaptec_laadpaal.calculate_costs import (
    TariffConfig,
    calculate_session_cost,
    session_to_combined_row,
    write_combined_csv,
)
from zaptec_laadpaal.energy_prices import parse_energyzero_day_response, utc_hour_key
from zaptec_laadpaal.zaptec_export import parse_iso_datetime

AMSTERDAM = ZoneInfo("Europe/Amsterdam")


def test_parse_energyzero_day_response() -> None:
    payload = {
        "interval": "RESPONSE_INTERVAL_HOUR",
        "base": [
            {
                "start": "2026-12-08T23:00:00Z",
                "end": "2026-12-09T00:00:00Z",
                "price": {"value": "0.10000"},
            },
            {
                "start": "2026-12-09T00:00:00Z",
                "end": "2026-12-09T01:00:00Z",
                "price": {"value": "0.15000"},
            },
        ],
        "base_with_vat": [
            {
                "start": "2026-12-08T23:00:00Z",
                "end": "2026-12-09T00:00:00Z",
                "price": {"value": "0.12100"},
            },
        ],
    }

    parsed = parse_energyzero_day_response(payload, tz=AMSTERDAM)
    assert "2026-12-08T23:00:00Z" in parsed
    assert parsed["2026-12-08T23:00:00Z"]["local_start"] == "2026-12-09 00:00:00"
    assert parsed["2026-12-08T23:00:00Z"]["epex_excl_vat"] == pytest.approx(0.10)
    assert parsed["2026-12-08T23:00:00Z"]["epex_incl_vat"] == pytest.approx(0.121)
    assert parsed["2026-12-09T00:00:00Z"]["epex_incl_vat"] == pytest.approx(0.1815)


def test_dynamic_cost_and_ere_calculation(tmp_path: Path) -> None:
    """Bereken exacte kosten voor 2 laaduren met verschillende EPEX-prijzen + ERE."""
    # 01:00-02:00 CET (00:00-01:00 UTC): 10 kWh @ EPEX 0.10 excl btw
    # 02:00-03:00 CET (01:00-02:00 UTC): 10 kWh @ EPEX 0.20 excl btw
    session = {
        "id": "sess-cost-1",
        "deviceId": "ZAP001234",
        "deviceName": "ZAP001234",
        "startDateTime": "2026-12-08T17:00:00+00:00",
        "endDateTime": "2026-12-09T07:00:00+00:00",
        "energy": 20.0,
        "energyDetails": [
            {"timestamp": "2026-12-08T17:00:00+00:00", "energy": 0},
            {"timestamp": "2026-12-09T01:00:00.048+00:00", "energy": 10.0},
            {"timestamp": "2026-12-09T02:00:00.030+00:00", "energy": 10.0},
            {"timestamp": "2026-12-09T07:00:00+00:00", "energy": 0},
        ],
    }
    prices = {
        "2026-12-09T00:00:00Z": {"epex_excl_vat": 0.10},
        "2026-12-09T01:00:00Z": {"epex_excl_vat": 0.20},
    }
    tariff = TariffConfig(
        markup_incl_vat=0.02,
        energy_tax_incl_vat=0.10,
        vat_rate=0.21,
        ere_rate_eur_kwh=0.10,
        public_charge_rate_eur_kwh=0.40,
    )

    result = calculate_session_cost(session, prices=prices, tariff=tariff)
    # Gemiddelde EPEX excl btw = 0.15 -> incl btw = 0.1815
    # All-in = 0.1815 + 0.02 + 0.10 = 0.3015 €/kWh
    # Bruto = 20 * 0.3015 = € 6.03
    # ERE = 20 * 0.10 = € 2.00
    # Netto = € 4.03 -> 0.2015 €/kWh
    # Openbaar = 20 * 0.40 = € 8.00 -> besparing = € 3.97
    assert result.missing_hours == ()
    assert result.avg_epex_excl_vat_eur_kwh == pytest.approx(0.15)
    assert result.avg_all_in_eur_kwh == pytest.approx(0.3015)
    assert result.gross_cost_eur == pytest.approx(6.03)
    assert result.ere_rebate_eur == pytest.approx(2.00)
    assert result.net_cost_eur == pytest.approx(4.03)
    assert result.net_eur_kwh == pytest.approx(0.2015)
    assert result.public_rate_eur_kwh == pytest.approx(0.40)
    assert result.public_cost_eur == pytest.approx(8.00)
    assert result.savings_vs_public_eur == pytest.approx(3.97)

    row, missing = session_to_combined_row(
        session, prices=prices, tariff=tariff, tz=AMSTERDAM, decimal_sep=","
    )
    assert missing == ()
    assert row["gross_cost_eur"] == "6,03"
    assert row["ere_rebate_eur"] == "2,00"
    assert row["net_cost_eur"] == "4,03"
    assert row["ere_rate_eur_kwh"] == "0,100"
    assert row["public_rate_eur_kwh"] == "0,400"
    assert row["public_cost_eur"] == "8,00"
    assert row["savings_vs_public_eur"] == "3,97"

    out_csv = tmp_path / "zaptec_kosten.csv"
    write_combined_csv([row], out_csv, delimiter=";")
    text = out_csv.read_text(encoding="utf-8-sig")
    assert (
        ";gross_cost_eur;ere_rate_eur_kwh;ere_rebate_eur;net_cost_eur;net_eur_kwh;"
        "public_rate_eur_kwh;public_cost_eur;savings_vs_public_eur"
    ) in text
    assert ";6,03;0,100;2,00;4,03;0,20150;0,400;8,00;3,97" in text


def test_missing_price_hour_reports_missing() -> None:
    session = {
        "id": "sess-missing",
        "startDateTime": "2026-12-09T00:00:00+00:00",
        "endDateTime": "2026-12-09T01:00:00+00:00",
        "energy": 5.0,
        "energyDetails": [
            {"timestamp": "2026-12-09T00:00:00+00:00", "energy": 0},
            {"timestamp": "2026-12-09T01:00:00+00:00", "energy": 5.0},
        ],
    }
    result = calculate_session_cost(session, prices={}, tariff=TariffConfig())
    assert result.gross_cost_eur is None
    assert result.missing_hours == ("2026-12-09T00:00:00Z",)
    dt = parse_iso_datetime("2026-12-09T00:30:00Z")
    assert dt is not None and utc_hour_key(dt) == "2026-12-09T00:00:00Z"
