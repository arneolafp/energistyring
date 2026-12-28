"""Prisene, som intervaller det går an å planlegge mot.

Leser spotprisene av en entitet og gjør dem om til `PriceSlot`-er med start,
slutt og pris. Resten av energistyringa forholder seg til intervaller, ikke til
attributtnavn.

**Oppløsningen er ikke antatt noe sted.** Hvert intervall kjenner sin egen
varighet, og den som planlegger regner i timer som deles på varigheten. Da
virker det samme regnestykket enten kilden leverer timer eller kvarter. Nordpool
gikk over til kvarter — 96 poster per døgn — uten at noe her måtte endres, og
det var ikke flaks: det var `duration_minutes` som gjorde det.

Kilden er foreløpig attributtene til nordpool-integrasjonen. Formen den
leverer er kjent nøyaktig ett sted, `_parse_raw_slots`, slik at en annen kilde
— et MQTT-topic med samme kurve — kan legges til der uten at planleggeren
merker det.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

_LOGGER = logging.getLogger(__name__)

# Prisen vi later som om det er når kilden ikke svarer. Høy med vilje: et
# ukjent tall skal aldri se ut som et røverkjøp og starte en last.
UNKNOWN_PRICE = 999.0


def _implied_end(raw: list[dict], i: int, start: datetime) -> datetime | None:
    """Sluttidspunktet for en kilde som bare oppgir start.

    Nordpool oppgir både start og slutt. Andre kilder — strømpris-API-er,
    et MQTT-topic — oppgir bare start, og lar neste post si hvor denne
    slutter. Uten dette ble hele slike kurver forkastet i stillhet.

    Siste post har ingen neste, og låner da lengden fra forrige. Det er
    bedre enn å anta en time: kilden kan levere kvarter.
    """
    for j in range(i + 1, len(raw)):
        nxt = _as_datetime(raw[j].get("start"))
        if nxt is not None and nxt > start:
            return nxt
    for j in range(i - 1, -1, -1):
        prev = _as_datetime(raw[j].get("start"))
        if prev is not None and prev < start:
            return start + (start - prev)
    return None


def _as_datetime(value: Any) -> datetime | None:
    """Tidspunktet, enten kilden gir en streng eller et ferdig datetime.

    Nordpool-integrasjonen legger **ekte datetime-objekter** i attributtene
    sine. `datetime.fromisoformat()` kaster TypeError på dem, og med et
    `except` rundt hele posten ble hele kurven forkastet i stillhet — 96 av
    96 poster — så ingen last ville noen gang startet. En annen kilde, som et
    MQTT-topic, leverer ISO-strenger. Begge skal virke.
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


@dataclass(frozen=True, order=True)
class PriceSlot:
    """Ett prisintervall, med start, slutt og pris.

    Sorteres på pris først, så starttid. Da gir `sorted()` billigste først, og
    ved lik pris den tidligste — som er den riktige tie-breakeren: en last som
    kan gå nå eller om tre timer til samme pris, bør gå nå.
    """

    price: float
    start: datetime
    end: datetime = field(compare=False)

    @property
    def duration_minutes(self) -> int:
        return int((self.end - self.start).total_seconds() / 60)

    def is_current(self, now: datetime) -> bool:
        return self.start <= now < self.end

    def is_before(self, deadline: datetime) -> bool:
        return self.start < deadline

    def is_after(self, reference: datetime) -> bool:
        return self.end > reference


class PriceEngine:
    """Leser prisene og svarer på spørsmål om dem."""

    def __init__(self, app: Any, price_entity: str) -> None:
        self._app = app
        self._entity = price_entity

    # -- kilden --------------------------------------------------------

    def _parse_raw_slots(
        self, raw: list[dict], day_offset: int = 0
    ) -> list[PriceSlot]:
        """Gjør kildens poster om til intervaller.

        Det eneste stedet som kjenner kildens form. En post uten de tre
        feltene hoppes over i stillhet — en halv kurve er bedre enn ingen,
        og planleggeren takler hull fordi den regner på det den har.
        """
        slots: list[PriceSlot] = []
        for i, entry in enumerate(raw):
            start = _as_datetime(entry.get("start"))
            if start is None:
                continue
            end = _as_datetime(entry.get("end")) or _implied_end(raw, i, start)
            if end is None or end <= start:
                continue
            try:
                price = float(entry["value"])
            except (KeyError, ValueError, TypeError):
                continue
            if day_offset:
                start += timedelta(days=day_offset)
                end += timedelta(days=day_offset)
            slots.append(PriceSlot(price=price, start=start, end=end))

        # Én tapt post er et hull planleggeren takler. *Alle* postene tapt er
        # noe annet: da er formen en annen enn vi tror, og stillhet ville
        # betydd at ingen last noen gang startet, uten et ord om hvorfor.
        if raw and not slots:
            _LOGGER.warning(
                "Ingen prisintervaller kunne leses av %s — %d poster forkastet. "
                "Første post: %s",
                self._entity,
                len(raw),
                raw[0],
            )
        return slots

    def get_today_slots(self) -> list[PriceSlot]:
        raw = self._app.get_state(self._entity, attribute="raw_today") or []
        return self._parse_raw_slots(raw)

    def get_tomorrow_slots(self) -> list[PriceSlot]:
        raw = self._app.get_state(self._entity, attribute="raw_tomorrow") or []
        return self._parse_raw_slots(raw)

    @property
    def tomorrow_available(self) -> bool:
        return bool(self._app.get_state(self._entity, attribute="tomorrow_valid"))

    def get_proxy_tomorrow(
        self, today_slots: list[PriceSlot] | None = None
    ) -> list[PriceSlot]:
        """Dagens kurve forskjøvet et døgn, som stedfortreder for i morgen.

        Morgendagens priser kommer først ved 13-tiden. Fram til da må en
        planlegger med frist etter midnatt gjette, og dagens kurve er den
        beste gjetningen som finnes: døgnrytmen er den samme, det er nivået
        som flytter seg.
        """
        if today_slots is None:
            today_slots = self.get_today_slots()
        return [
            PriceSlot(
                price=s.price,
                start=s.start + timedelta(days=1),
                end=s.end + timedelta(days=1),
            )
            for s in today_slots
        ]

    # -- punktet nå ------------------------------------------------------

    @property
    def current_price(self) -> float:
        try:
            return float(self._app.get_state(self._entity))
        except (ValueError, TypeError):
            return UNKNOWN_PRICE

    @property
    def average_price(self) -> float:
        try:
            return float(self._app.get_state(self._entity, attribute="average"))
        except (ValueError, TypeError):
            return self.current_price

    # -- kurven ----------------------------------------------------------

    def get_all_slots(self) -> list[PriceSlot]:
        """I dag pluss i morgen, ekte eller stedfortreder."""
        today = self.get_today_slots()
        if self.tomorrow_available:
            tomorrow = self.get_tomorrow_slots()
        else:
            tomorrow = self.get_proxy_tomorrow(today)
        return today + tomorrow

    def get_available_slots(
        self,
        now: datetime,
        deadline: datetime,
        all_slots: list[PriceSlot] | None = None,
    ) -> list[PriceSlot]:
        """Intervallene mellom nå og fristen, billigste først."""
        if all_slots is None:
            all_slots = self.get_all_slots()
        available = [s for s in all_slots if s.is_after(now) and s.is_before(deadline)]
        return sorted(available)

    def get_cheapest_slots(
        self,
        n: int,
        now: datetime,
        deadline: datetime,
        all_slots: list[PriceSlot] | None = None,
    ) -> list[PriceSlot]:
        """De n billigste intervallene mellom nå og fristen."""
        available = self.get_available_slots(now, deadline, all_slots)
        return available[:n]

    def get_ranked_slots(
        self, today_slots: list[PriceSlot] | None = None
    ) -> list[PriceSlot]:
        """Dagens intervaller, billigste først."""
        if today_slots is None:
            today_slots = self.get_today_slots()
        return sorted(today_slots)

    def slot_rank(
        self, now: datetime, today_slots: list[PriceSlot] | None = None
    ) -> tuple[int, int]:
        """(plassering, antall) for intervallet nå, blant dagens priser.

        0 er billigst. Brukes til å avgjøre hvor dyrt «nå» er i forhold til
        resten av døgnet, uten å måtte velge en terskel i kroner.
        """
        ranked = self.get_ranked_slots(today_slots)
        total = len(ranked)
        for i, slot in enumerate(ranked):
            if slot.is_current(now):
                return i, total
        return total, total
