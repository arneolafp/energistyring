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

from .numbers import resolve_number

_LOGGER = logging.getLogger(__name__)

# Prisen vi later som om det er når kilden ikke svarer. Høy med vilje: et
# ukjent tall skal aldri se ut som et røverkjøp og starte en last.
UNKNOWN_PRICE = 999.0


class GridTariff:
    """Energileddet i nettleia: kroner per kWh, som følger klokka.

    Dette er ikke spotpris, men det legges på hver kWh på nøyaktig samme
    måte, og en plan som ser bort fra det rangerer intervallene mot feil
    tall. Så lenge leddet var lite var forskjellen kosmetisk. Det er den
    ikke lenger.

    Norsk nettleie har to satser: dag på hverdager, og natt — som også
    gjelder hele helga. Leddet er en **regel**, ikke en måling, og hører
    derfor hjemme her framfor i en kurve noen andre regner ut: da kan det
    testes uten HA, og satsene skrus opp uten at noe annet røres.

    Satsene tar et tall eller entiteten som holder tallet. Nettleia endrer
    seg ved nyttår, og da skal ingen måtte inn i konfigurasjonsflyten.
    """

    def __init__(
        self,
        app: Any,
        day_rate: float | str = 0.0,
        night_rate: float | str = 0.0,
        day_start_hour: int = 6,
        day_end_hour: int = 22,
    ) -> None:
        self._app = app
        self._day_rate = day_rate
        self._night_rate = night_rate
        self._day_start_hour = day_start_hour
        self._day_end_hour = day_end_hour

    def rate_at(self, moment: datetime) -> float:
        """Satsen som gjelder i dette øyeblikket."""
        # Lørdag og søndag går på nattsats hele døgnet.
        if moment.weekday() >= 5:
            return resolve_number(self._app, self._night_rate)
        if self._day_start_hour <= moment.hour < self._day_end_hour:
            return resolve_number(self._app, self._day_rate)
        return resolve_number(self._app, self._night_rate)


class FixedPrice:
    """En fastprisavtale: samme pris for hver kWh, opp til et tak i måneden.

    Norgespris er slik. Under taket koster en kWh det samme klokka tre om
    natta som klokka seks om kvelden, og spotkurven er da ikke en pris
    kunden betaler. En plan som likevel rangerer etter den, flytter last
    for å spare øre som ikke finnes — og lar ledig effekt stå ubrukt mens
    den venter på et «billig» kvarter.

    Over taket gjelder spotprisen igjen, og planen regner som før.

    Prisen og taket tar et tall eller entiteten som holder tallet.
    """

    def __init__(
        self,
        app: Any,
        price: float | str = 0.0,
        cap_kwh: float | str = 0.0,
        consumption_entity: str | None = None,
    ) -> None:
        self._app = app
        self._price = price
        self._cap = cap_kwh
        self._consumption_entity = consumption_entity

    @property
    def price(self) -> float:
        return resolve_number(self._app, self._price)

    @property
    def active(self) -> bool:
        """Om fastprisen gjelder nå.

        Uten tak gjelder den alltid. Med tak gjelder den til telleren har
        passert det. En teller som ikke svarer er ukjent, ikke full: da
        gjelder fastprisen, som er det vanlige gjennom det meste av måneden.
        """
        if self.price <= 0:
            return False
        cap = resolve_number(self._app, self._cap)
        if cap <= 0 or not self._consumption_entity:
            return True
        try:
            used = float(self._app.get_state(self._consumption_entity))
        except (TypeError, ValueError):
            return True
        return used < cap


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

    def __init__(
        self,
        app: Any,
        price_entity: str,
        tariff: GridTariff | None = None,
        fixed: FixedPrice | None = None,
    ) -> None:
        self._app = app
        self._entity = price_entity
        self._tariff = tariff
        self._fixed = fixed

    @property
    def fixed_active(self) -> bool:
        """Om en fastprisavtale bestemmer prisen nå, ikke spotkurven."""
        return self._fixed is not None and self._fixed.active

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
        # Med fastpris er kurven bare en klokke: intervallene finnes, men
        # alle koster det samme før nettleddet legges på.
        fixed = self._fixed.price if self.fixed_active else None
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
            if fixed is not None:
                price = fixed
            if day_offset:
                start += timedelta(days=day_offset)
                end += timedelta(days=day_offset)
            # Nettleddet legges på her, før noe rangeres, slik at alt
            # nedenfor — billigste intervaller, vinduer, planen — regner på
            # det kunden faktisk betaler.
            if self._tariff is not None:
                price += self._tariff.rate_at(start)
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
                price=s.price + self._tariff_delta(s.start),
                start=s.start + timedelta(days=1),
                end=s.end + timedelta(days=1),
            )
            for s in today_slots
        ]

    def _tariff_delta(self, start: datetime) -> float:
        """Hvor mye nettleddet flytter seg når et intervall skyves et døgn.

        Stedfortrederen er dagens kurve forskjøvet, og satsen følger
        ukedagen. En fredag som blir lørdag skifter fra dag- til nattsats,
        og uten dette ville helga blitt planlagt mot hverdagstall.
        """
        if self._tariff is None:
            return 0.0
        return self._tariff.rate_at(start + timedelta(days=1)) - self._tariff.rate_at(
            start
        )

    # -- punktet nå ------------------------------------------------------

    @property
    def current_price(self) -> float:
        try:
            return float(self._app.get_state(self._entity))
        except (ValueError, TypeError):
            return UNKNOWN_PRICE

    def total_price_at(self, moment: datetime) -> float:
        """Spotprisen pluss nettleddet: samme valuta som intervallene.

        ``current_price`` er børsen alene. Et pristak og et prisintervall
        må måles mot det samme, ellers sammenlignes kroner med kroner som
        ikke er de samme kronene.
        """
        spot = self._fixed.price if self.fixed_active else self.current_price
        if spot == UNKNOWN_PRICE or self._tariff is None:
            return spot
        return spot + self._tariff.rate_at(moment)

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
