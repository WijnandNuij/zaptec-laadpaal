"""Unit tests voor Zaptec Eco-modus energiedetails-analyse en CSV-conversie."""

from __future__ import annotations

from pathlib import Path
from zoneinfo import ZoneInfo

from zaptec_laadpaal.zaptec_export import resolve_decimal_separator, session_to_csv_row, write_csv

AMSTERDAM = ZoneInfo("Europe/Amsterdam")


def test_zaptec_go2_immediate_charge_end_timestamps_and_nl_decimals() -> None:
    """Zaptec Go 2 OCMF-ticks: timestamp is het EINDE van het meetinterval."""
    session = {
        "id": "sess-go2-immediate-1",
        "deviceId": "ZAP001234",
        "deviceName": "ZAP001234",
        # 13:12:27 CET -> 15:08:28 CET
        "startDateTime": "2026-11-27T12:12:27.637+00:00",
        "endDateTime": "2026-11-27T14:08:28.187+00:00",
        "energy": 17.646,
        "energyDetails": [
            {"timestamp": "2026-11-27T12:12:27.429+00:00", "energy": 0},
            {"timestamp": "2026-11-27T13:00:00.044+00:00", "energy": 7.238},
            {"timestamp": "2026-11-27T14:00:00.248+00:00", "energy": 9.146},
            {"timestamp": "2026-11-27T14:08:26.451+00:00", "energy": 1.262},
        ],
    }

    row = session_to_csv_row(session, tz=AMSTERDAM, decimal_sep=",")

    assert row["session_start"] == "2026-11-27 13:12:27"
    assert row["session_end"] == "2026-11-27 15:08:28"
    assert row["actual_charge_start"] == "2026-11-27 13:12:27"
    assert row["actual_charge_end"] == "2026-11-27 15:08:26"
    assert row["delay_before_charge_min"] == "0,0"
    assert row["active_charge_duration_min"] == "116,0"
    assert row["charging_windows"] == "2026-11-27 13:12-15:08"
    assert row["total_energy_kwh"] == "17,646"
    assert row["avg_charge_power_kw"] == "9,13"
    assert "2026-11-27 13:12-14:00: 7,24 kWh" in row["energy_details_summary"]


def test_zaptec_go2_eco_mode_overnight_delay() -> None:
    """Eco-modus nachtsessie: 16:47 aangesloten, laadt pas 01:00-06:00 CET."""
    session = {
        "id": "sess-go2-eco-overnight-1",
        "deviceId": "ZAP001234",
        "deviceName": "ZAP001234",
        # 16:47:46 CET -> 08:26:07 CET
        "startDateTime": "2026-12-08T15:47:46.543+00:00",
        "endDateTime": "2026-12-09T07:26:07.29+00:00",
        "energy": 47.846,
        "energyDetails": [
            {"timestamp": "2026-12-08T15:47:46.219+00:00", "energy": 0},
            {"timestamp": "2026-12-09T01:00:00.048+00:00", "energy": 11.043},
            {"timestamp": "2026-12-09T02:00:00.03+00:00", "energy": 11.372},
            {"timestamp": "2026-12-09T03:00:00.013+00:00", "energy": 11.287},
            {"timestamp": "2026-12-09T04:00:00.038+00:00", "energy": 10.893},
            {"timestamp": "2026-12-09T05:00:00.134+00:00", "energy": 3.251},
            {"timestamp": "2026-12-09T07:26:06.97+00:00", "energy": 0},
        ],
    }

    row = session_to_csv_row(session, tz=AMSTERDAM, decimal_sep=",")

    assert row["actual_charge_start"] == "2026-12-09 01:00:00"
    assert row["actual_charge_end"] == "2026-12-09 06:00:00"
    assert row["delay_before_charge_min"] == "492,2"  # 8 uur 12 min uitstel
    assert row["active_charge_duration_min"] == "300,0"  # 5 uur actief
    assert row["charging_windows"] == "2026-12-09 01:00-06:00"
    assert row["avg_charge_power_kw"] == "9,57"


def test_eco_mode_split_windows_with_explicit_duration() -> None:
    """Ondersteunt ook legacy-formaat met expliciet `duration`-veld."""
    session = {
        "id": "sess-eco-1",
        "deviceId": "ZAP001234",
        "deviceName": "Oprit",
        "userFullName": "Test Gebruiker",
        "tokenName": "Sleutel 1",
        "startDateTime": "2026-12-20T17:00:00Z",
        "endDateTime": "2026-12-21T07:00:00Z",
        "energy": 21.0,
        "energyDetails": [
            {"timestamp": "2026-12-20T17:00:00Z", "duration": "01:00:00", "energy": 0.0},
            {"timestamp": "2026-12-21T00:00:00Z", "duration": "01:00:00", "energy": 7.0},
            {"timestamp": "2026-12-21T01:00:00Z", "duration": "01:00:00", "energy": 7.0},
            {"timestamp": "2026-12-21T02:00:00Z", "duration": "01:00:00", "energy": 0.0},
            {"timestamp": "2026-12-21T03:00:00Z", "duration": "01:00:00", "energy": 7.0},
        ],
    }

    row = session_to_csv_row(session, tz=AMSTERDAM, decimal_sep=".")

    assert row["actual_charge_start"] == "2026-12-21 01:00:00"
    assert row["actual_charge_end"] == "2026-12-21 05:00:00"
    assert row["delay_before_charge_min"] == "420.0"
    assert row["active_charge_duration_min"] == "180.0"
    assert row["charging_windows"] == "2026-12-21 01:00-03:00 | 2026-12-21 04:00-05:00"


def test_cumulative_energy_details_detection() -> None:
    """Ondersteunt ook cumulatieve kWh-waarden zonder expliciet duration-veld."""
    session = {
        "Id": "sess-cum-1",
        "DeviceId": "ZAP001234",
        "StartDateTime": "2026-06-01T18:00:00Z",
        "EndDateTime": "2026-06-01T21:00:00Z",
        "Energy": 10.0,
        "EnergyDetails": [
            {"Timestamp": "2026-06-01T18:00:00Z", "Energy": 0.0},
            {"Timestamp": "2026-06-01T19:00:00Z", "Energy": 0.0},
            {"Timestamp": "2026-06-01T19:30:00Z", "Energy": 5.0},
            {"Timestamp": "2026-06-01T20:00:00Z", "Energy": 10.0},
            {"Timestamp": "2026-06-01T21:00:00Z", "Energy": 10.0},
        ],
    }

    row = session_to_csv_row(session, tz=AMSTERDAM, decimal_sep=".")

    assert row["actual_charge_start"] == "2026-06-01 21:00:00"
    assert row["actual_charge_end"] == "2026-06-01 22:00:00"
    assert row["delay_before_charge_min"] == "60.0"
    assert row["active_charge_duration_min"] == "60.0"
    assert row["avg_charge_power_kw"] == "10.00"


def test_short_session_single_hourly_boundary_no_false_gap() -> None:
    """Sessie met maar één heel uur ertussen (17:37 -> 18:00 -> 18:59) heeft geen gat."""
    session = {
        "id": "sess-go2-short-1",
        "startDateTime": "2026-12-02T16:37:48+00:00",
        "endDateTime": "2026-12-02T17:59:19+00:00",
        "energy": 12.669,
        "energyDetails": [
            {"timestamp": "2026-12-02T16:37:48+00:00", "energy": 0},
            {"timestamp": "2026-12-02T17:00:00+00:00", "energy": 4.08},
            {"timestamp": "2026-12-02T17:59:18+00:00", "energy": 8.589},
        ],
    }

    row = session_to_csv_row(session, tz=AMSTERDAM, decimal_sep=",")

    assert row["charging_windows"] == "2026-12-02 17:37-18:59"
    assert row["active_charge_duration_min"] == "81,5"
    assert row["avg_charge_power_kw"] == "9,33"


def test_decimal_auto_resolution_and_csv_write(tmp_path: Path) -> None:
    assert resolve_decimal_separator("auto", ";") == ","
    assert resolve_decimal_separator("auto", ",") == "."
    assert resolve_decimal_separator(",", ",") == ","

    session = {
        "id": "sess-empty",
        "startDateTime": "2026-12-22T10:00:00Z",
        "endDateTime": "2026-12-22T11:30:00Z",
        "energy": 4.5,
    }
    row = session_to_csv_row(session, tz=AMSTERDAM, decimal_sep=",")
    assert row["total_energy_kwh"] == "4,500"

    csv_path = tmp_path / "out.csv"
    write_csv([row], csv_path, delimiter=";")
    content = csv_path.read_text(encoding="utf-8-sig")
    assert "session_id;device_id;" in content
    assert ";4,500;" in content
