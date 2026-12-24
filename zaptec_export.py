"""Zaptec laadpaal historie exporter naar CSV (1 rij per laadsessie).

Haalt laadsessies op via de Zaptec API met `DetailLevel=1` (`EnergyDetails`),
zodat ook bij Eco-modus zichtbaar is wanneer er daadwerkelijk geladen is
in plaats van alleen wanneer de laadkabel aangesloten zat.
"""

from __future__ import annotations

import argparse
import csv
import getpass
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

API_BASE_URL = "https://api.zaptec.com"
TOKEN_URL = f"{API_BASE_URL}/oauth/token"
USER_AGENT = "zaptec-laadpaal-export/0.2.0"
DEFAULT_TIMEZONE = "Europe/Amsterdam"
DEFAULT_MIN_KWH = 0.005

CSV_COLUMNS = [
    "session_id",
    "device_id",
    "device_name",
    "session_start",
    "session_end",
    "connected_duration_min",
    "actual_charge_start",
    "actual_charge_end",
    "delay_before_charge_min",
    "active_charge_duration_min",
    "charging_windows",
    "active_intervals_count",
    "total_energy_kwh",
    "avg_charge_power_kw",
    "energy_details_summary",
]


@dataclass(frozen=True)
class EnergyInterval:
    """Eén tijdsinterval waarin energie is gemeten."""

    start: datetime
    end: datetime
    energy_kwh: float


@dataclass(frozen=True)
class ChargeAnalysis:
    """Berekende werkelijke laadtijden uit EnergyDetails."""

    actual_charge_start: datetime | None
    actual_charge_end: datetime | None
    delay_before_charge_min: float | None
    active_charge_duration_min: float | None
    charging_windows: str
    active_intervals_count: int
    avg_charge_power_kw: float | None
    energy_details_summary: str


def get_field(mapping: dict[str, Any], *names: str, default: Any = None) -> Any:
    """Haal een veld case-insensitief op uit een JSON-dict."""
    if not isinstance(mapping, dict):
        return default
    for name in names:
        if name in mapping:
            return mapping[name]
    lower_map = {k.lower(): v for k, v in mapping.items()}
    for name in names:
        key = name.lower()
        if key in lower_map:
            return lower_map[key]
    return default


def parse_iso_datetime(value: str | None) -> datetime | None:
    """Parse een ISO-8601 timestamp uit de Zaptec API als timezone-aware datetime (UTC)."""
    if not value or not isinstance(value, str):
        return None
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def parse_duration(value: Any) -> timedelta | None:
    """Parse een duur zoals '00:15:00', '1.00:00:00' of seconden naar timedelta."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return timedelta(seconds=float(value)) if value > 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    days = 0
    if "." in text and ":" in text:
        before_colon = text.split(":", 1)[0]
        if "." in before_colon:
            day_part, hour_part = before_colon.split(".", 1)
            try:
                days = int(day_part)
                text = f"{hour_part}:{text.split(':', 1)[1]}"
            except ValueError:
                return None
    parts = text.split(":")
    if len(parts) != 3:
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = float(parts[2])
    except ValueError:
        return None
    delta = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    return delta if delta.total_seconds() > 0 else None


def parse_cli_date(value: str, tz: ZoneInfo, end_of_day: bool = False) -> datetime:
    """Parse een CLI-datum ('YYYY-MM-DD' of ISO-8601) naar timezone-aware UTC datetime."""
    text = value.strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        dt = datetime.fromisoformat(text)
        if end_of_day:
            dt = dt.replace(hour=23, minute=59, second=59)
        dt = dt.replace(tzinfo=tz)
        return dt.astimezone(UTC)
    parsed = parse_iso_datetime(text)
    if parsed is None:
        raise ValueError(f"Ongeldige datum/tijd: {value!r}. Gebruik bijv. YYYY-MM-DD.")
    return parsed.astimezone(UTC)


def format_local_dt(dt: datetime | None, tz: ZoneInfo) -> str:
    """Formatteer een datetime in de gekozen lokale tijdzone."""
    if dt is None:
        return ""
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


def format_utc_iso(dt: datetime) -> str:
    """Formatteer een datetime als UTC ISO-8601 string voor API-queryparameters."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_number(value: float | None, decimals: int, decimal_sep: str = ".") -> str:
    """Formatteer een getal met gekozen decimaalteken ('.' of ',')."""
    if value is None:
        return ""
    text = f"{value:.{decimals}f}"
    if decimal_sep != ".":
        text = text.replace(".", decimal_sep)
    return text


def resolve_decimal_separator(decimal_arg: str, delimiter: str) -> str:
    """Bepaal decimaalteken: bij 'auto' wordt ',' gebruikt voor ';' en '.' voor ','."""
    if decimal_arg == "auto":
        return "," if delimiter == ";" else "."
    return decimal_arg


def _detect_cumulative(energies: list[float], total_energy: float | None) -> bool:
    """Detecteer of energyDetails-waarden cumulatief oplopen i.p.v. delta per interval."""
    if len(energies) < 2:
        return False
    is_monotonic = all(b >= a - 1e-6 for a, b in zip(energies, energies[1:]))
    if not is_monotonic:
        return False
    max_val = max(energies)
    sum_val = sum(energies)
    if max_val <= 0:
        return False
    if total_energy is not None and total_energy > 0:
        return max_val <= total_energy * 1.05 and sum_val > total_energy * 1.25
    return False


def _is_boundary_tick(dt: datetime, tolerance_seconds: float = 5.0) -> bool:
    """Controleer of een timestamp op een heel kwartier/half uur/heel uur ligt."""
    seconds_in_quarter = (dt.minute % 15) * 60 + dt.second + dt.microsecond / 1_000_000
    return seconds_in_quarter <= tolerance_seconds or (900 - seconds_in_quarter) <= tolerance_seconds


def _infer_periodic_step(timestamps: list[datetime]) -> timedelta:
    """Leid de vaste meetstap (bijv. 15, 30 of 60 min) af uit periodieke ticks."""
    boundary_ticks = [ts for ts in timestamps if _is_boundary_tick(ts)]
    boundary_diffs = [
        (b - a).total_seconds()
        for a, b in zip(boundary_ticks, boundary_ticks[1:])
        if (b - a).total_seconds() >= 60
    ]
    if boundary_diffs:
        # Kleinste verschil tussen opeenvolgende periodieke ticks is 1 basisinterval
        # (gaten tijdens Eco-modus zijn veelvouden van die stap).
        min_seconds = min(boundary_diffs)
        rounded_minutes = max(1, round(min_seconds / 60.0))
        return timedelta(minutes=rounded_minutes)

    return timedelta(hours=1)


def _is_end_timestamp_series(
    parsed_points: list[tuple[datetime, float, timedelta | None]],
    session_start: datetime | None,
) -> bool:
    """Herken Zaptec OCMF/archived meter-ticks waarbij timestamp het EINDE van het interval is.

    In `GET /api/sessions/archived` start `energyDetails` met een beginmeting bij
    `startDateTime` (`energy == 0`) en geeft elke volgende entry de energie die is
    geleverd in het interval tot en met die `timestamp` (zonder `duration`-veld).
    """
    if len(parsed_points) < 2:
        return False
    if any(p[2] is not None for p in parsed_points):
        return False
    first_ts, first_energy, _ = parsed_points[0]
    if abs(first_energy) > 1e-6:
        return False
    if session_start is not None and abs((first_ts - session_start).total_seconds()) <= 120:
        return True
    # Ook als session_start ontbreekt maar eerste punt 0 is en daarna positieve waarden komen
    return any(p[1] > 0 for p in parsed_points[1:])


def build_energy_intervals(
    energy_details: list[dict[str, Any]],
    session_start: datetime | None,
    session_end: datetime | None,
    total_energy_kwh: float | None,
) -> list[EnergyInterval]:
    """Zet ruwe `energyDetails` om naar genormaliseerde per-interval metingen `[start, end]`."""
    parsed_points: list[tuple[datetime, float, timedelta | None]] = []
    for item in energy_details:
        if not isinstance(item, dict):
            continue
        ts = parse_iso_datetime(get_field(item, "timestamp", "time", "dateTime"))
        raw_energy = get_field(item, "energy", "energyKwh", "value")
        if ts is None or raw_energy is None:
            continue
        try:
            energy_val = float(raw_energy)
        except (TypeError, ValueError):
            continue
        duration = parse_duration(get_field(item, "duration", "interval"))
        parsed_points.append((ts, energy_val, duration))

    if not parsed_points:
        return []

    parsed_points.sort(key=lambda p: p[0])
    timestamps = [p[0] for p in parsed_points]
    energies = [p[1] for p in parsed_points]
    periodic_step = _infer_periodic_step(timestamps)

    # 1. Cumulatieve reeks (oplopende meterstand)
    if _detect_cumulative(energies, total_energy_kwh):
        intervals: list[EnergyInterval] = []
        for idx, (ts, energy_val, explicit_dur) in enumerate(parsed_points):
            if idx == 0:
                delta_kwh = energy_val
                start_ts = session_start if session_start and session_start < ts else ts
                if explicit_dur and start_ts == ts:
                    start_ts = ts - explicit_dur
                elif start_ts == ts:
                    start_ts = ts - periodic_step
                end_ts = ts
            else:
                prev_ts, prev_energy, _ = parsed_points[idx - 1]
                delta_kwh = max(0.0, energy_val - prev_energy)
                gap = ts - prev_ts
                start_ts = (
                    max(prev_ts, ts - periodic_step)
                    if gap > periodic_step * 1.1
                    else prev_ts
                )
                end_ts = ts
            intervals.append(EnergyInterval(start=start_ts, end=end_ts, energy_kwh=delta_kwh))
        return intervals

    # 2. Zaptec /api/sessions/archived meter-ticks: timestamp = EINDE van het interval
    if _is_end_timestamp_series(parsed_points, session_start):
        intervals = []
        for idx in range(1, len(parsed_points)):
            prev_ts = parsed_points[idx - 1][0]
            ts, energy_val, _ = parsed_points[idx]
            gap = ts - prev_ts
            if gap <= timedelta(0):
                continue
            # Als Zaptec uren zonder verbruik (Eco-modus standby) heeft overgeslagen,
            # hoort de gemeten energie bij de laatste meetstap voor `ts`.
            if gap > periodic_step * 1.1:
                start_ts = max(prev_ts, ts - periodic_step)
            else:
                start_ts = prev_ts
            intervals.append(
                EnergyInterval(start=start_ts, end=ts, energy_kwh=max(0.0, energy_val))
            )
        return intervals

    # 3. Expliciete start-timestamp + duration (o.a. legacy endpoints)
    intervals = []
    for idx, (ts, energy_val, explicit_dur) in enumerate(parsed_points):
        if explicit_dur is not None:
            end_ts = ts + explicit_dur
        elif idx + 1 < len(parsed_points) and parsed_points[idx + 1][0] > ts:
            next_gap = parsed_points[idx + 1][0] - ts
            end_ts = ts + periodic_step if next_gap > periodic_step * 1.5 else parsed_points[idx + 1][0]
        else:
            end_ts = ts + periodic_step

        if session_end is not None and end_ts > session_end > ts:
            end_ts = session_end

        intervals.append(EnergyInterval(start=ts, end=end_ts, energy_kwh=max(0.0, energy_val)))

    return intervals


def merge_charging_windows(
    active_intervals: list[EnergyInterval],
    tolerance_seconds: float = 65.0,
) -> list[tuple[datetime, datetime]]:
    """Voeg aaneensluitende actieve laadintervallen samen tot laadblokken."""
    if not active_intervals:
        return []
    windows: list[tuple[datetime, datetime]] = [
        (active_intervals[0].start, active_intervals[0].end)
    ]
    for interval in active_intervals[1:]:
        prev_start, prev_end = windows[-1]
        if (interval.start - prev_end).total_seconds() <= tolerance_seconds:
            windows[-1] = (prev_start, max(prev_end, interval.end))
        else:
            windows.append((interval.start, interval.end))
    return windows


def format_windows(windows: list[tuple[datetime, datetime]], tz: ZoneInfo) -> str:
    """Formatteer laadblokken compact en leesbaar in lokale tijd."""
    parts: list[str] = []
    for start, end in windows:
        start_local = start.astimezone(tz)
        end_local = end.astimezone(tz)
        if start_local.date() == end_local.date():
            parts.append(
                f"{start_local.strftime('%Y-%m-%d %H:%M')}-{end_local.strftime('%H:%M')}"
            )
        else:
            parts.append(
                f"{start_local.strftime('%Y-%m-%d %H:%M')}-{end_local.strftime('%Y-%m-%d %H:%M')}"
            )
    return " | ".join(parts)


def format_energy_summary(
    active_intervals: list[EnergyInterval],
    tz: ZoneInfo,
    decimal_sep: str = ".",
) -> str:
    """Compact overzicht van actieve laadintervallen (van-tot: kWh) voor op één CSV-rij."""
    parts: list[str] = []
    last_date: str | None = None
    for interval in active_intervals:
        start_local = interval.start.astimezone(tz)
        end_local = interval.end.astimezone(tz)
        date_str = start_local.strftime("%Y-%m-%d")
        if date_str != last_date:
            start_label = start_local.strftime("%Y-%m-%d %H:%M")
            last_date = date_str
        else:
            start_label = start_local.strftime("%H:%M")
        end_label = end_local.strftime("%H:%M")
        kwh_str = format_number(interval.energy_kwh, 2, decimal_sep)
        parts.append(f"{start_label}-{end_label}: {kwh_str} kWh")
    return " | ".join(parts)


def analyze_energy_details(
    energy_details: list[dict[str, Any]] | None,
    session_start: datetime | None,
    session_end: datetime | None,
    total_energy_kwh: float | None,
    tz: ZoneInfo,
    min_kwh: float = DEFAULT_MIN_KWH,
    decimal_sep: str = ".",
) -> ChargeAnalysis:
    """Bereken werkelijke laadtijden, Eco-modus wachttijd en laadblokken."""
    if not energy_details:
        return ChargeAnalysis(
            actual_charge_start=None,
            actual_charge_end=None,
            delay_before_charge_min=None,
            active_charge_duration_min=None,
            charging_windows="",
            active_intervals_count=0,
            avg_charge_power_kw=None,
            energy_details_summary="",
        )

    intervals = build_energy_intervals(
        energy_details=energy_details,
        session_start=session_start,
        session_end=session_end,
        total_energy_kwh=total_energy_kwh,
    )
    active = [iv for iv in intervals if iv.energy_kwh >= min_kwh]
    if not active:
        return ChargeAnalysis(
            actual_charge_start=None,
            actual_charge_end=None,
            delay_before_charge_min=None,
            active_charge_duration_min=0.0,
            charging_windows="",
            active_intervals_count=0,
            avg_charge_power_kw=None,
            energy_details_summary="",
        )

    actual_start = active[0].start
    actual_end = active[-1].end

    delay_min: float | None = None
    if session_start is not None:
        delay_seconds = max(0.0, (actual_start - session_start).total_seconds())
        delay_min = round(delay_seconds / 60.0, 1)

    windows = merge_charging_windows(active)
    active_seconds = sum(max(0.0, (end - start).total_seconds()) for start, end in windows)
    if session_start is not None and session_end is not None:
        connected_seconds = max(0.0, (session_end - session_start).total_seconds())
        if connected_seconds > 0:
            active_seconds = min(active_seconds, connected_seconds)
    active_duration_min = round(active_seconds / 60.0, 1)

    avg_power_kw: float | None = None
    if total_energy_kwh is not None and total_energy_kwh > 0 and active_seconds > 0:
        avg_power_kw = round(total_energy_kwh / (active_seconds / 3600.0), 2)

    return ChargeAnalysis(
        actual_charge_start=actual_start,
        actual_charge_end=actual_end,
        delay_before_charge_min=delay_min,
        active_charge_duration_min=active_duration_min,
        charging_windows=format_windows(windows, tz),
        active_intervals_count=len(active),
        avg_charge_power_kw=avg_power_kw,
        energy_details_summary=format_energy_summary(active, tz, decimal_sep=decimal_sep),
    )


def session_to_csv_row(
    session: dict[str, Any],
    tz: ZoneInfo,
    min_kwh: float = DEFAULT_MIN_KWH,
    decimal_sep: str = ".",
) -> dict[str, Any]:
    """Converteer één ruwe Zaptec API-sessie naar één CSV-rij."""
    session_start = parse_iso_datetime(
        get_field(session, "startDateTime", "sessionStart", "startedAt")
    )
    session_end = parse_iso_datetime(
        get_field(session, "endDateTime", "sessionEnd", "endedAt", "commitEndDateTime")
    )

    connected_duration_min: float | None = None
    if session_start is not None and session_end is not None:
        connected_duration_min = round(
            max(0.0, (session_end - session_start).total_seconds()) / 60.0, 1
        )

    raw_energy = get_field(session, "energy", "totalEnergy", "energyKwh")
    total_energy_kwh: float | None = None
    if raw_energy is not None:
        try:
            total_energy_kwh = round(float(raw_energy), 3)
        except (TypeError, ValueError):
            total_energy_kwh = None

    energy_details = get_field(session, "energyDetails", default=[])
    if not isinstance(energy_details, list):
        energy_details = []

    analysis = analyze_energy_details(
        energy_details=energy_details,
        session_start=session_start,
        session_end=session_end,
        total_energy_kwh=total_energy_kwh,
        tz=tz,
        min_kwh=min_kwh,
        decimal_sep=decimal_sep,
    )

    return {
        "session_id": get_field(session, "id", "sessionId", default="") or "",
        "device_id": get_field(session, "deviceId", "chargerDeviceId", default="") or "",
        "device_name": get_field(session, "deviceName", "chargerName", default="") or "",
        "session_start": format_local_dt(session_start, tz),
        "session_end": format_local_dt(session_end, tz),
        "connected_duration_min": format_number(connected_duration_min, 1, decimal_sep),
        "actual_charge_start": format_local_dt(analysis.actual_charge_start, tz),
        "actual_charge_end": format_local_dt(analysis.actual_charge_end, tz),
        "delay_before_charge_min": format_number(
            analysis.delay_before_charge_min, 1, decimal_sep
        ),
        "active_charge_duration_min": format_number(
            analysis.active_charge_duration_min, 1, decimal_sep
        ),
        "charging_windows": analysis.charging_windows,
        "active_intervals_count": analysis.active_intervals_count,
        "total_energy_kwh": format_number(total_energy_kwh, 3, decimal_sep),
        "avg_charge_power_kw": format_number(analysis.avg_charge_power_kw, 2, decimal_sep),
        "energy_details_summary": analysis.energy_details_summary,
    }


class ZaptecClient:
    """Eenvoudige client voor de Zaptec Cloud API."""

    def __init__(self, timeout: float = 30.0) -> None:
        self._client = httpx.Client(
            base_url=API_BASE_URL,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
        )
        self._access_token: str | None = None

    def __enter__(self) -> ZaptecClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def authenticate(self, username: str, password: str) -> None:
        """Vraag een OAuth 2.0 Bearer-token op met gebruikersnaam en wachtwoord."""
        response = self._client.post(
            "/oauth/token",
            data={
                "grant_type": "password",
                "username": username,
                "password": password,
                "scope": "openid",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if response.status_code != 200:
            detail = response.text.strip()
            raise RuntimeError(
                f"Inloggen bij Zaptec mislukt (HTTP {response.status_code}). "
                f"Controleer je e-mailadres en wachtwoord. Details: {detail}"
            )
        payload = response.json()
        token = get_field(payload, "access_token")
        if not token:
            raise RuntimeError("Geen access_token ontvangen van Zaptec API.")
        self._access_token = str(token)

    def _auth_headers(self) -> dict[str, str]:
        if not self._access_token:
            raise RuntimeError("Niet ingelogd; roep eerst authenticate() aan.")
        return {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
        }

    def list_chargers(self) -> list[dict[str, Any]]:
        """Haal alle toegankelijke laadpalen op voor het ingelogde account."""
        response = self._client.get("/api/chargers", headers=self._auth_headers())
        response.raise_for_status()
        payload = response.json()
        data = get_field(payload, "data", "items", default=[])
        return data if isinstance(data, list) else []

    def fetch_archived_sessions(
        self,
        from_utc: datetime,
        to_utc: datetime,
        charger_id: str | None = None,
        installation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Haal afgeronde laadsessies op via GET /api/sessions/archived met cursor-paginering."""
        sessions: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()

        while True:
            params: dict[str, Any] = {
                "From": format_utc_iso(from_utc),
                "To": format_utc_iso(to_utc),
                "DetailLevel": 1,
            }
            if charger_id:
                params["ChargerId"] = charger_id
            elif installation_id:
                params["InstallationId"] = installation_id
            if cursor:
                params["Cursor"] = cursor

            response = self._client.get(
                "/api/sessions/archived",
                params=params,
                headers=self._auth_headers(),
            )
            response.raise_for_status()
            payload = response.json()

            if isinstance(payload, list):
                sessions.extend(payload)
                break

            page_items = get_field(payload, "data", "items", "sessions", default=[])
            if isinstance(page_items, list):
                sessions.extend(page_items)

            has_more = bool(get_field(payload, "hasMore", "hasNextPage", default=False))
            next_cursor = get_field(payload, "cursor", "nextCursor", "continuationToken")
            if not has_more or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(str(next_cursor))
            cursor = str(next_cursor)

        return sessions

    def fetch_legacy_chargehistory(
        self,
        from_utc: datetime,
        to_utc: datetime,
        charger_id: str | None = None,
        installation_id: str | None = None,
        page_size: int = 100,
    ) -> list[dict[str, Any]]:
        """Fallback voor het oudere endpoint GET /api/chargehistory met PageIndex-paginering."""
        sessions: list[dict[str, Any]] = []
        page_index = 0

        while True:
            params: dict[str, Any] = {
                "From": format_utc_iso(from_utc),
                "To": format_utc_iso(to_utc),
                "DetailLevel": 1,
                "PageSize": page_size,
                "PageIndex": page_index,
            }
            if charger_id:
                params["ChargerId"] = charger_id
            elif installation_id:
                params["InstallationId"] = installation_id

            response = self._client.get(
                "/api/chargehistory",
                params=params,
                headers=self._auth_headers(),
            )
            response.raise_for_status()
            payload = response.json()

            page_items = get_field(payload, "data", default=[])
            if isinstance(page_items, list):
                sessions.extend(page_items)

            pages = get_field(payload, "pages", default=1)
            page_index += 1
            if not page_items or page_index >= int(pages):
                break

        return sessions


def write_csv(rows: list[dict[str, Any]], output_path: Path, delimiter: str = ";") -> None:
    """Schrijf sessierijen weg als UTF-8 CSV (met BOM voor Windows Excel / Google Sheets)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, delimiter=delimiter)
        writer.writeheader()
        writer.writerows(rows)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Haal Zaptec laadsessies op via de API en exporteer naar CSV "
            "(1 rij per sessie, inclusief werkelijke laadtijden bij Eco-modus)."
        )
    )
    parser.add_argument(
        "--from",
        dest="from_date",
        help="Startdatum (YYYY-MM-DD of ISO-8601). Standaard: 30 dagen geleden.",
    )
    parser.add_argument(
        "--to",
        dest="to_date",
        help="Einddatum (YYYY-MM-DD of ISO-8601). Standaard: vandaag.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="output/zaptec_sessies.csv",
        help="Pad voor het CSV-bestand (standaard: output/zaptec_sessies.csv).",
    )
    parser.add_argument(
        "--delimiter",
        default=";",
        help="CSV-scheidingsteken (standaard ';' voor NL Excel/Google Sheets; of ',').",
    )
    parser.add_argument(
        "--decimal",
        choices=("auto", ",", "."),
        default="auto",
        help="Decimaalteken: 'auto' (',' bij ';', '.' bij ','), ',' of '.'.",
    )
    parser.add_argument(
        "--username",
        help="Zaptec e-mailadres (anders uit ZAPTEC_USERNAME of interactief gevraagd).",
    )
    parser.add_argument(
        "--charger-id",
        help="Specifieke ChargerId (GUID). Laat leeg om automatisch op te halen.",
    )
    parser.add_argument(
        "--installation-id",
        help="Specifieke InstallationId (GUID). Optioneel.",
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
        help=(
            "Minimale kWh per interval om als actief laden te tellen "
            f"(standaard: {DEFAULT_MIN_KWH})."
        ),
    )
    parser.add_argument(
        "--endpoint",
        choices=("archived", "legacy"),
        default="archived",
        help="API-endpoint: 'archived' (/api/sessions/archived) of 'legacy' (/api/chargehistory).",
    )
    parser.add_argument(
        "--list-chargers",
        action="store_true",
        help="Toon alleen alle laadpalen in je account en stop daarna.",
    )
    parser.add_argument(
        "--dump-json",
        help="Sla de ruwe JSON-sessies optioneel op naar dit bestand (voor inspectie).",
    )
    parser.add_argument(
        "--from-json",
        help="Lees sessies uit een eerder opgeslagen JSON-dump i.p.v. de API aan te roepen.",
    )
    return parser


def resolve_credentials(cli_username: str | None) -> tuple[str, str]:
    """Lees gebruikersnaam (CLI/.env/prompt) en vraag wachtwoord altijd veilig op via getpass."""
    username = (cli_username or os.getenv("ZAPTEC_USERNAME") or "").strip()
    if not username:
        username = input("Zaptec e-mailadres: ").strip()
    if not username:
        raise ValueError("Geen Zaptec e-mailadres opgegeven.")

    password = getpass.getpass("Zaptec wachtwoord (wordt niet opgeslagen): ")
    if not password:
        raise ValueError("Geen Zaptec wachtwoord opgegeven.")
    return username, password


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        tz = ZoneInfo(args.timezone)
    except Exception as exc:
        print(f"Fout: onbekende tijdzone {args.timezone!r}: {exc}", file=sys.stderr)
        return 1

    decimal_sep = resolve_decimal_separator(args.decimal, args.delimiter)

    raw_sessions: list[dict[str, Any]] = []

    if args.from_json:
        source_path = Path(args.from_json)
        try:
            loaded = json.loads(source_path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"Fout bij lezen van {source_path}: {exc}", file=sys.stderr)
            return 1
        if not isinstance(loaded, list):
            print(f"Fout: {source_path} bevat geen JSON-lijst van sessies.", file=sys.stderr)
            return 1
        raw_sessions = loaded
        print(f"{len(raw_sessions)} sessies geladen uit {source_path}.")
    else:
        now_local = datetime.now(tz)
        try:
            to_utc = (
                parse_cli_date(args.to_date, tz, end_of_day=True)
                if args.to_date
                else now_local.astimezone(UTC)
            )
            from_utc = (
                parse_cli_date(args.from_date, tz, end_of_day=False)
                if args.from_date
                else (now_local - timedelta(days=30))
                .replace(hour=0, minute=0, second=0, microsecond=0)
                .astimezone(UTC)
            )
        except ValueError as exc:
            print(f"Fout: {exc}", file=sys.stderr)
            return 1

        if from_utc > to_utc:
            print("Fout: --from ligt na --to.", file=sys.stderr)
            return 1

        try:
            username, password = resolve_credentials(args.username)
        except (ValueError, KeyboardInterrupt) as exc:
            print(f"\nAfgebroken: {exc}", file=sys.stderr)
            return 1

        charger_id = (args.charger_id or os.getenv("ZAPTEC_CHARGER_ID") or "").strip() or None
        installation_id = (
            args.installation_id or os.getenv("ZAPTEC_INSTALLATION_ID") or ""
        ).strip() or None

        try:
            with ZaptecClient() as client:
                print("Inloggen bij Zaptec API...")
                client.authenticate(username, password)

                chargers = client.list_chargers()
                if args.list_chargers:
                    if not chargers:
                        print("Geen laadpalen gevonden in dit account.")
                        return 0
                    print(f"\nGevonden laadpalen ({len(chargers)}):")
                    for ch in chargers:
                        print(
                            f"  - {get_field(ch, 'name', default='(naamloos)')} | "
                            f"DeviceId: {get_field(ch, 'deviceId', default='-')} | "
                            f"ChargerId: {get_field(ch, 'id', default='-')} | "
                            f"InstallationId: {get_field(ch, 'installationId', default='-')}"
                        )
                    return 0

                targets: list[tuple[str | None, str | None, str]] = []
                if charger_id or installation_id:
                    targets.append(
                        (charger_id, installation_id, charger_id or installation_id or "")
                    )
                elif chargers:
                    for ch in chargers:
                        c_id = get_field(ch, "id")
                        i_id = None if c_id else get_field(ch, "installationId")
                        label = (
                            f"{get_field(ch, 'name', default='Laadpaal')} "
                            f"({get_field(ch, 'deviceId', default=c_id)})"
                        )
                        targets.append((c_id, i_id, label))
                else:
                    print(
                        "Fout: geen laadpalen gevonden en geen --charger-id/--installation-id opgegeven.",
                        file=sys.stderr,
                    )
                    return 1

                seen_session_ids: set[str] = set()

                for c_id, i_id, label in targets:
                    print(
                        f"Sessies ophalen voor {label} "
                        f"({format_local_dt(from_utc, tz)} t/m {format_local_dt(to_utc, tz)})..."
                    )
                    if args.endpoint == "archived":
                        batch = client.fetch_archived_sessions(
                            from_utc=from_utc,
                            to_utc=to_utc,
                            charger_id=c_id,
                            installation_id=i_id,
                        )
                    else:
                        batch = client.fetch_legacy_chargehistory(
                            from_utc=from_utc,
                            to_utc=to_utc,
                            charger_id=c_id,
                            installation_id=i_id,
                        )

                    for item in batch:
                        s_id = str(get_field(item, "id", "sessionId", default=""))
                        if s_id and s_id in seen_session_ids:
                            continue
                        if s_id:
                            seen_session_ids.add(s_id)
                        raw_sessions.append(item)

        except httpx.HTTPStatusError as exc:
            print(
                f"API-fout (HTTP {exc.response.status_code}) bij {exc.request.url}: "
                f"{exc.response.text.strip()}",
                file=sys.stderr,
            )
            return 1
        except Exception as exc:
            print(f"Fout tijdens ophalen van Zaptec-gegevens: {exc}", file=sys.stderr)
            return 1

        if args.dump_json:
            dump_path = Path(args.dump_json)
            dump_path.parent.mkdir(parents=True, exist_ok=True)
            dump_path.write_text(
                json.dumps(raw_sessions, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            print(f"Ruwe JSON opgeslagen naar: {dump_path}")

    rows = [
        session_to_csv_row(s, tz=tz, min_kwh=args.min_kwh, decimal_sep=decimal_sep)
        for s in raw_sessions
    ]
    rows.sort(key=lambda r: r["session_start"])

    output_path = Path(args.output)
    write_csv(rows, output_path=output_path, delimiter=args.delimiter)

    with_details = sum(1 for r in rows if r["active_intervals_count"] > 0)
    print(
        f"Klaar! {len(rows)} laadsessies geëxporteerd naar {output_path} "
        f"({with_details} met energiedetails, delimiter={args.delimiter!r}, decimal={decimal_sep!r})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
