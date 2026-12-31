"""Hendelsene: det styringen gjorde, og hva som kom ut av det.

Home Assistant husker målinger, men ikke beslutninger. Hva vakten kuttet,
hvor mye en last fikk, hvordan timen endte mot grensen — det er borte etter
ti døgn, og uten det kan ingen svare på om styringen virket.

Her blir det til hendelser med fast form, som kan lagres hvor som helst.
Hver hendelse har en egen id, så den som lagrer kan ta imot den samme to
ganger uten skade. Det er forutsetningen for køen: heller levere én gang
for mye enn én gang for lite.

Modulen er fri for Home Assistant-importer.
"""

from __future__ import annotations

import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any

# Så mange hendelser holdes når ingen tar imot. En time gir normalt et par
# stykker, så dette er uker. Blir køen full, faller de eldste ut: de nyeste
# er de det er mest sannsynlig at noen venter på.
CAPACITY = 2000

# Lengste avstand mellom to tikk som fortsatt regnes som sammenhengende.
MAX_GAP_SECONDS = 180.0

HOUR_CLOSED = "hour_closed"
GUARD_ACTION = "guard_action"
LOAD_RUN = "load_run"
STATE_CHANGED = "state_changed"


def utc_iso(at: datetime) -> str:
    """Tidspunktet i UTC. Lokal tid hører ikke hjemme i en database."""
    return at.astimezone(timezone.utc).isoformat(timespec="seconds")


class EventLog:
    """Lager hendelsene og holder dem til de er levert."""

    def __init__(
        self, instance: str = "", version: str = "", capacity: int = CAPACITY
    ) -> None:
        self.instance = instance
        self.version = version
        self._outbox: deque[dict[str, Any]] = deque(maxlen=capacity)
        self.dropped = 0
        self.emitted = 0
        self.last: dict[str, Any] | None = None

    def emit(self, kind: str, at: datetime, data: dict[str, Any]) -> dict[str, Any]:
        event = {
            "id": uuid.uuid4().hex,
            "type": kind,
            "ts": utc_iso(at),
            "instance": self.instance,
            "version": self.version,
            "data": data,
        }
        if len(self._outbox) == self._outbox.maxlen:
            self.dropped += 1
        self._outbox.append(event)
        self.emitted += 1
        self.last = event
        return event

    @property
    def pending(self) -> list[dict[str, Any]]:
        return list(self._outbox)

    def delivered(self, ids: set[str]) -> None:
        """Stryk de som er levert. Resten blir stående i samme rekkefølge."""
        if not ids:
            return
        kept = [e for e in self._outbox if e["id"] not in ids]
        self._outbox.clear()
        self._outbox.extend(kept)

    def clear(self) -> None:
        self._outbox.clear()

    def restore(self, events: Any) -> None:
        """Ta inn en lagret kø, foran det som alt ligger der."""
        if not isinstance(events, list):
            return
        ok = [
            e
            for e in events
            if isinstance(e, dict) and e.get("id") and e.get("type") and "data" in e
        ]
        known = {e["id"] for e in self._outbox}
        current = list(self._outbox)
        self._outbox.clear()
        self._outbox.extend([e for e in ok if e["id"] not in known] + current)


class HourBook:
    """Energien hver last har trukket i timen som løper."""

    def __init__(self) -> None:
        self._kwh: dict[str, float] = {}
        self._last: datetime | None = None

    def add(self, now: datetime, draw_kw: dict[str, float]) -> None:
        """Meld inn hva lastene trekker nå. Hull mellom tikk telles ikke."""
        last, self._last = self._last, now
        if last is None:
            return
        elapsed = (now - last).total_seconds()
        if not 0 < elapsed <= MAX_GAP_SECONDS:
            return
        for name, kw in draw_kw.items():
            self._kwh[name] = self._kwh.get(name, 0.0) + kw * elapsed / 3600.0

    def close(self) -> dict[str, float]:
        """Timens tall, og blanke ark for den neste."""
        done = {name: round(kwh, 3) for name, kwh in self._kwh.items()}
        self._kwh = {}
        return done


class RunTracker:
    """Følger en bryterlast fra den slår seg på til den slår seg av.

    Én kjøring er én rad: når, hvor lenge, hvor mye energi, og hvem som
    ville det. Energien leses av måleren når lasten har en; ellers er den
    effekten ganger tiden, og hendelsen sier hvilken av dem det ble.
    """

    def __init__(self) -> None:
        self._runs: dict[str, dict[str, Any]] = {}

    def update(
        self,
        now: datetime,
        entity: str,
        name: str,
        on: bool,
        meter_kwh: float | None,
        rate_kw: float,
        cause: str,
    ) -> dict[str, Any] | None:
        """Meld inn lastens tilstand. Returnerer kjøringen når den er over.

        `cause` er hvem som ville ha lasten slik akkurat nå. Ved start er
        det grunnen til at den går, ved slutt grunnen til at den stoppet.
        """
        run = self._runs.get(entity)
        if on:
            if run is None:
                self._runs[entity] = {
                    "started": now,
                    "meter_start": meter_kwh,
                    "meter_last": meter_kwh,
                    "estimated": 0.0,
                    "cause": cause,
                    "last": now,
                }
                return None
            elapsed = (now - run["last"]).total_seconds()
            if 0 < elapsed <= MAX_GAP_SECONDS:
                run["estimated"] += rate_kw * elapsed / 3600.0
            run["last"] = now
            if meter_kwh is not None:
                if run["meter_start"] is None:
                    run["meter_start"] = meter_kwh
                run["meter_last"] = meter_kwh
            return None

        if run is None:
            return None
        del self._runs[entity]

        # Måleren kan melde siste stand like etter at bryteren slo av.
        end_reading = meter_kwh if meter_kwh is not None else run["meter_last"]
        start_reading = run["meter_start"]
        metered = (
            start_reading is not None
            and end_reading is not None
            and end_reading >= start_reading
        )
        kwh = end_reading - start_reading if metered else run["estimated"]
        return {
            "load": name,
            "entity": entity,
            "started": utc_iso(run["started"]),
            "ended": utc_iso(now),
            "minutes": round((now - run["started"]).total_seconds() / 60.0, 1),
            "kwh": round(kwh, 3),
            "metered": metered,
            "cause": run["cause"],
            "ended_by": cause,
        }
