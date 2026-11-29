#!/usr/bin/env python3
"""Echte COP berekenen uit Home Assistant-historie.

Leest cumulatieve kWh-tellers en temperaturen via de HA REST API.
Berekent COP per buitentemperatuur-bucket:

  COP ruimte = Δsensor.remko_mqtt_energy_heating / Δelektrisch aandeel ruimte
  COP SWW    = Δsensor.remko_mqtt_energy_dhw_heating / Δelektrisch aandeel SWW

Elektrisch verbruik (sensor.remko_mqtt_electr_energy_heatpump) is totaal.
Bij gelijktijdige Δheating en Δdhw wordt het elektrische verbruik verdeeld
naar verhouding van beide warmte-delta's. Dat is een schatting; bij
uitsluitend één warmtetelleractieve periode gaat alle electrical naar die
teller.

Gebruik:
  export HA_URL=http://10.6.147.143:8123
  export HA_TOKEN="$(cat ~/.config/ha_token)"
  python3 ha_cop.py --days 10
  python3 ha_cop.py --days 10 --csv cop_rows.csv --json
"""

from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import os
import sys
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

DEFAULT_HA_URL = "http://10.6.147.143:8123"
DEFAULT_TZ = "Europe/Amsterdam"

DEFAULT_ENTITIES = {
    "electric": "sensor.remko_mqtt_electr_energy_heatpump",
    "heating": "sensor.remko_mqtt_energy_heating",
    "dhw": "sensor.remko_mqtt_energy_dhw_heating",
    "outside": "sensor.remko_mqtt_outside_temp",
    "heating_set": "number.remko_mqtt_heating_water_temp_req",
    "dhw_set": "number.remko_mqtt_water_temp_req",
    "mode": "sensor.remko_mqtt_operating_mode",
}


def parse_dt(value: str, tz: ZoneInfo) -> datetime:
    """ISO-tijd naar timezone-aware datetime."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt


def parse_num(value) -> Optional[float]:
    """State naar float; 'unknown'/'unavailable' worden None."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class StepSeries:
    """Step-function uit HA state history."""

    def __init__(self, states: Sequence[dict], numeric: bool = True) -> None:
        points: List[Tuple[datetime, object]] = []
        for s in states:
            raw = s.get("state")
            value = parse_num(raw) if numeric else str(raw)
            if value is None:
                continue
            stamp = s.get("last_changed") or s.get("last_updated")
            if not stamp:
                continue
            dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            points.append((dt, value))
        points.sort(key=lambda item: item[0])

        # Zelfde timestamp: laatste state wint.
        dedup: Dict[datetime, object] = {}
        for dt, value in points:
            dedup[dt] = value
        self.points: List[Tuple[datetime, object]] = sorted(dedup.items())
        self.times = [dt for dt, _ in self.points]

    def value_at(self, moment: datetime) -> object:
        i = bisect.bisect_right(self.times, moment) - 1
        return self.points[i][1] if i >= 0 else None

    def number_at(self, moment: datetime) -> Optional[float]:
        value = self.value_at(moment)
        return value if isinstance(value, (int, float)) else None


def fetch_history(
    base: str,
    token: str,
    start: datetime,
    end: datetime,
    entities: Sequence[str],
) -> Dict[str, List[dict]]:
    """HA history per dag ophalen; response is list per entity_id."""
    groups: Dict[str, List[dict]] = {eid: [] for eid in entities}
    url_base = base.rstrip("/") + "/api/history/period/"
    query_base = {
        "filter_entity_id": ",".join(entities),
        "significant_changes_only": "0",
        "no_attributes": "1",
    }

    day = start.date()
    last_day = end.date()
    while day <= last_day:
        day_start = max(start, datetime.combine(day, datetime.min.time(), tzinfo=start.tzinfo))
        day_end = min(end, day_start + timedelta(days=1))
        if day_start >= day_end:
            break
        query = dict(query_base)
        query["end_time"] = day_end.isoformat()
        url = url_base + quote(day_start.isoformat(), safe="") + "?" + urlencode(query)
        req = Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with urlopen(req, timeout=60) as resp:
                data = json.load(resp)
        except HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:200]
            raise RuntimeError(f"HA API gaf HTTP {exc.code}: {body}") from exc
        except OSError as exc:
            raise RuntimeError(f"HA API niet bereikbaar: {exc}") from exc

        for group in data:
            if not group:
                continue
            eid = group[0].get("entity_id")
            if eid in groups:
                groups[eid].extend(group)
        day += timedelta(days=1)

    for eid in groups:
        seen = set()
        kept = []
        for state in sorted(
            groups[eid],
            key=lambda s: s.get("last_changed") or s.get("last_updated") or "",
        ):
            key = (
                state.get("last_changed") or state.get("last_updated"),
                state.get("state"),
            )
            if key in seen:
                continue
            seen.add(key)
            kept.append(state)
        groups[eid] = kept
    return groups


def positive_intervals(series: StepSeries) -> List[Tuple[datetime, datetime, float]]:
    """Negeer teller-resets; geef alleen stijgende delen."""
    out = []
    for (t0, v0), (t1, v1) in zip(series.points, series.points[1:]):
        if not isinstance(v0, (int, float)) or not isinstance(v1, (int, float)):
            continue
        delta = float(v1) - float(v0)
        if delta > 0:
            out.append((t0, t1, delta))
    return out


def delta_overlap(
    intervals: Sequence[Tuple[datetime, datetime, float]],
    t0: datetime,
    t1: datetime,
) -> float:
    """Gedeelte van stijgende teller-delta binnen [t0, t1)."""
    total = 0.0
    for start, end, delta in intervals:
        lo = max(start, t0)
        hi = min(end, t1)
        if hi <= lo:
            continue
        span = (end - start).total_seconds()
        if span <= 0:
            continue
        total += delta * ((hi - lo).total_seconds() / span)
    return total


def bucket_key(temp: Optional[float], step: float) -> Optional[float]:
    if temp is None:
        return None
    return math.floor(temp / step) * step


def bucket_label(key: Optional[float], step: float) -> str:
    if key is None:
        return "onbekend"
    return f"{key:g} .. {key + step:g} °C"


def compute_rows(
    groups: Dict[str, List[dict]],
    cfg: Dict[str, str],
    start: datetime,
    end: datetime,
    bucket_step: float,
) -> Tuple[List[dict], List[dict], dict]:
    electric = StepSeries(groups[cfg["electric"]], numeric=True)
    heating = StepSeries(groups[cfg["heating"]], numeric=True)
    dhw = StepSeries(groups[cfg["dhw"]], numeric=True)
    outside = StepSeries(groups.get(cfg["outside"], []), numeric=True)
    heating_set = StepSeries(groups.get(cfg["heating_set"], []), numeric=True)
    dhw_set = StepSeries(groups.get(cfg["dhw_set"], []), numeric=True)
    mode = StepSeries(groups.get(cfg["mode"], []), numeric=False)

    i_el = positive_intervals(electric)
    i_heat = positive_intervals(heating)
    i_dhw = positive_intervals(dhw)
    if not i_el:
        raise RuntimeError("geen stijgend elektrisch verbruik in deze periode")

    boundaries = {start, end}
    for intervals in (i_el, i_heat, i_dhw):
        for t0, t1, _ in intervals:
            if start <= t0 <= end:
                boundaries.add(t0)
            if start <= t1 <= end:
                boundaries.add(t1)
    times = sorted(boundaries)

    rows: List[dict] = []
    for t0, t1 in zip(times, times[1:]):
        if t0 >= end or t1 <= start:
            continue
        t0 = max(t0, start)
        t1 = min(t1, end)
        if t1 <= t0:
            continue

        el = delta_overlap(i_el, t0, t1)
        dh = delta_overlap(i_heat, t0, t1)
        dd = delta_overlap(i_dhw, t0, t1)
        if el <= 0 and dh <= 0 and dd <= 0:
            continue

        thermal = dh + dd
        if thermal > 0 and el > 0:
            el_heat = el * dh / thermal
            el_dhw = el * dd / thermal
        else:
            el_heat = 0.0
            el_dhw = 0.0
        unknown_el = max(0.0, el - el_heat - el_dhw)

        mid = t0 + (t1 - t0) / 2
        temp = outside.number_at(mid)
        key = bucket_key(temp, bucket_step)
        row = {
            "start": t0.isoformat(),
            "end": t1.isoformat(),
            "minutes": round((t1 - t0).total_seconds() / 60.0, 2),
            "outside_c": temp,
            "bucket": key,
            "bucket_label": bucket_label(key, bucket_step),
            "heating_set_c": heating_set.number_at(mid),
            "dhw_set_c": dhw_set.number_at(mid),
            "mode": mode.value_at(mid),
            "el_kwh": el,
            "heating_kwh": dh,
            "dhw_kwh": dd,
            "el_heating_kwh": el_heat,
            "el_dhw_kwh": el_dhw,
            "unknown_el_kwh": unknown_el,
            "cop_heating": (dh / el_heat) if el_heat > 0 else None,
            "cop_dhw": (dd / el_dhw) if el_dhw > 0 else None,
        }
        rows.append(row)

    buckets: Dict[Optional[float], dict] = {}
    for r in rows:
        key = r["bucket"]
        b = buckets.setdefault(
            key,
            {
                "bucket": key,
                "label": r["bucket_label"],
                "minutes": 0.0,
                "segments": 0,
                "el_kwh": 0.0,
                "heating_kwh": 0.0,
                "dhw_kwh": 0.0,
                "el_heating_kwh": 0.0,
                "el_dhw_kwh": 0.0,
                "unknown_el_kwh": 0.0,
            },
        )
        b["minutes"] += r["minutes"]
        b["segments"] += 1
        for field in (
            "el_kwh",
            "heating_kwh",
            "dhw_kwh",
            "el_heating_kwh",
            "el_dhw_kwh",
            "unknown_el_kwh",
        ):
            b[field] += r[field]

    bucket_rows = sorted(
        buckets.values(),
        key=lambda b: (-1e9 if b["bucket"] is None else b["bucket"]),
    )
    for b in bucket_rows:
        b["cop_heating"] = (
            b["heating_kwh"] / b["el_heating_kwh"] if b["el_heating_kwh"] > 0 else None
        )
        b["cop_dhw"] = b["dhw_kwh"] / b["el_dhw_kwh"] if b["el_dhw_kwh"] > 0 else None
        b["cop_total"] = (
            (b["heating_kwh"] + b["dhw_kwh"])
            / (b["el_heating_kwh"] + b["el_dhw_kwh"])
            if (b["el_heating_kwh"] + b["el_dhw_kwh"]) > 0
            else None
        )

    totals = {
        "minutes": sum(r["minutes"] for r in rows),
        "segments": len(rows),
        "el_kwh": sum(r["el_kwh"] for r in rows),
        "heating_kwh": sum(r["heating_kwh"] for r in rows),
        "dhw_kwh": sum(r["dhw_kwh"] for r in rows),
        "el_heating_kwh": sum(r["el_heating_kwh"] for r in rows),
        "el_dhw_kwh": sum(r["el_dhw_kwh"] for r in rows),
        "unknown_el_kwh": sum(r["unknown_el_kwh"] for r in rows),
    }
    totals["cop_heating"] = (
        totals["heating_kwh"] / totals["el_heating_kwh"]
        if totals["el_heating_kwh"] > 0
        else None
    )
    totals["cop_dhw"] = (
        totals["dhw_kwh"] / totals["el_dhw_kwh"] if totals["el_dhw_kwh"] > 0 else None
    )
    totals["cop_total"] = (
        (totals["heating_kwh"] + totals["dhw_kwh"])
        / (totals["el_heating_kwh"] + totals["el_dhw_kwh"])
        if (totals["el_heating_kwh"] + totals["el_dhw_kwh"]) > 0
        else None
    )
    return rows, bucket_rows, totals


def fmt(value: Optional[float], digits: int = 2) -> str:
    return "?" if value is None else f"{value:.{digits}f}"


def render_report(start: datetime, end: datetime, buckets: List[dict], totals: dict) -> str:
    lines = [
        "REMKO echte COP uit Home Assistant-historie",
        "=" * 72,
        f"Periode : {start:%d-%m-%Y %H:%M} – {end:%d-%m-%Y %H:%M} ({start.tzinfo})",
        f"Duur    : {totals['minutes'] / 60.0:.1f} uur, {totals['segments']} segmenten",
        "",
        f"Elektrisch totaal : {fmt(totals['el_kwh'])} kWh",
        f"Ruimtewarmte      : {fmt(totals['heating_kwh'])} kWh -> COP {fmt(totals['cop_heating'])}",
        f"SWW-warmte        : {fmt(totals['dhw_kwh'])} kWh -> COP {fmt(totals['cop_dhw'])}",
        f"Totaal warmte     : {fmt(totals['heating_kwh'] + totals['dhw_kwh'])} kWh -> COP {fmt(totals['cop_total'])}",
        f"Niet-toegewezen el: {fmt(totals['unknown_el_kwh'])} kWh",
        "",
        "Per buitentemperatuur:",
        "  bucket          uren   el kWh  heat kWh  COP heat  dhw kWh  COP dhw",
        "  " + "-" * 70,
    ]
    for b in buckets:
        lines.append(
            f"  {b['label']:>14} {b['minutes'] / 60.0:7.1f} {b['el_kwh']:8.1f} "
            f"{b['heating_kwh']:9.1f} {fmt(b['cop_heating']):>8} "
            f"{b['dhw_kwh']:8.1f} {fmt(b['cop_dhw']):>8}"
        )
    return "\n".join(lines)


def write_csv(path: str, rows: List[dict]) -> None:
    fields = [
        "start",
        "end",
        "minutes",
        "outside_c",
        "bucket",
        "bucket_label",
        "heating_set_c",
        "dhw_set_c",
        "mode",
        "el_kwh",
        "heating_kwh",
        "dhw_kwh",
        "el_heating_kwh",
        "el_dhw_kwh",
        "unknown_el_kwh",
        "cop_heating",
        "cop_dhw",
    ]
    out_dir = os.path.dirname(os.path.abspath(path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Echte REMKO-COP uit Home Assistant")
    ap.add_argument("--url", default=os.environ.get("HA_URL", DEFAULT_HA_URL))
    ap.add_argument("--start", default=None, help="ISO starttijd, bv. 2026-11-19T00:00:00+01:00")
    ap.add_argument("--end", default=None, help="ISO eindtijd")
    ap.add_argument("--days", type=float, default=10.0, help="Dagen terug als --start ontbreekt")
    ap.add_argument("--bucket", type=float, default=2.0, help="Buitentemp-bucket in °C")
    ap.add_argument("--electric", default=DEFAULT_ENTITIES["electric"])
    ap.add_argument("--heating", default=DEFAULT_ENTITIES["heating"])
    ap.add_argument("--dhw", default=DEFAULT_ENTITIES["dhw"])
    ap.add_argument("--outside", default=DEFAULT_ENTITIES["outside"])
    ap.add_argument("--heating-set", default=DEFAULT_ENTITIES["heating_set"])
    ap.add_argument("--dhw-set", default=DEFAULT_ENTITIES["dhw_set"])
    ap.add_argument("--mode", default=DEFAULT_ENTITIES["mode"])
    ap.add_argument("--csv", default=None, help="Schrijf segmenten naar CSV")
    ap.add_argument("--json", action="store_true", help="JSON-output op stdout")
    args = ap.parse_args(argv)

    token = os.environ.get("HA_TOKEN")
    if not token:
        print("FOUT: HA_TOKEN ontbreekt. Zet eerst: export HA_TOKEN=\"$(cat ~/.config/ha_token)\"", file=sys.stderr)
        return 2

    tz = ZoneInfo(DEFAULT_TZ)
    end = parse_dt(args.end, tz) if args.end else datetime.now(tz)
    start = (
        parse_dt(args.start, tz)
        if args.start
        else end - timedelta(days=args.days)
    )
    if start >= end:
        print("FOUT: --start moet vóór --end liggen", file=sys.stderr)
        return 2

    cfg = {
        "electric": args.electric,
        "heating": args.heating,
        "dhw": args.dhw,
        "outside": args.outside,
        "heating_set": args.heating_set,
        "dhw_set": args.dhw_set,
        "mode": args.mode,
    }
    entities = [e for e in dict.fromkeys(cfg.values()) if e]

    try:
        groups = fetch_history(args.url, token, start, end, entities)
        rows, buckets, totals = compute_rows(groups, cfg, start, end, args.bucket)
    except Exception as exc:  # noqa: BLE001
        print(f"FOUT: {exc}", file=sys.stderr)
        return 1

    if args.csv:
        write_csv(args.csv, rows)

    if args.json:
        print(
            json.dumps(
                {
                    "period": {"start": start.isoformat(), "end": end.isoformat()},
                    "totals": totals,
                    "buckets": buckets,
                    "rows": rows,
                    "csv": os.path.abspath(args.csv) if args.csv else None,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(render_report(start, end, buckets, totals))
        if args.csv:
            print(f"\nCSV: {os.path.abspath(args.csv)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
