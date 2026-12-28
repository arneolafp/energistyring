"""Laster som skal gå i døgnets billigste intervaller.

En styrt last er en bryter som skal stå på et visst antall timer før en frist,
og som ikke bryr seg om *når* — VVB, elbillader, varmekabler. Da er svaret å
legge timene i de billigste intervallene fristen rekker over.

Porteringen hit endret én ting, og den er hele poenget: originalen kalte
`turn_on` og `turn_off` selv. Det gjorde den til en skriver, og effektvakta er
også en skriver på de samme bryterne — den slår dem av for å berge timen. To
skrivere på én bryter er en krig, og originalen hadde allerede en motpart som
«holdt lasten nede selv om noe annet slo den på igjen».

Nå melder planleggeren inn et *ønske* til `LoadResolver` i stedet. Effektvakta
melder inn et nekt. Resolveren avgjør, `LoadWriter` skriver, og krigen finnes
ikke lenger — fordi det bare er én som skriver.

Oppløsningen er ikke antatt: antall intervaller regnes ut fra hvor lange
intervallene faktisk er. Fire timer blir seksten kvarter eller fire timer, alt
etter hva kilden leverer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil
from typing import Any

from .price_engine import PriceEngine, PriceSlot

log = logging.getLogger(__name__)

# Laget planleggeren melder inn under. Effektvakta bruker "effektvakt"; disse
# to er de eneste som rører bryterlastene, og de er bevisst navngitt slik at
# en forklaringslinje sier hvem som ville hva.
LAYER = "pris"


@dataclass
class AutoCalcConfig:
    """Hvordan timebehovet regnes ut av seg selv.

    Alternativet er at noen stiller et tall for hånd og glemmer å flytte det.
    Her leses mål og nåverdi av to entiteter, og behovet følger avstanden.
    """

    target_entity: str
    current_entity: str
    power_kw: float
    # For temperaturbaserte laster: kWh per grad.
    kwh_per_unit: float = 0.0
    # For ladenivå: hele kapasiteten i kWh.
    capacity: float = 0.0
    # "absolute" (grader) eller "percent" (ladenivå).
    unit_type: str = "absolute"


class ScheduledLoad:
    """En bryterlast som skal gå i de billigste intervallene."""

    def __init__(
        self,
        app: Any,
        price_engine: PriceEngine,
        config: dict[str, Any],
    ) -> None:
        self._app = app
        self._price_engine = price_engine
        self.name: str = config["name"]
        self.switch_entity: str = config["switch"]
        self._hours_needed_entity: str = config["hours_needed_entity"]
        self._deadline_entity: str = config["deadline_entity"]
        self._max_price_entity: str | None = config.get("max_price_entity")
        self._enabled_entity: str | None = config.get("enabled_entity")

        self._auto_calc: AutoCalcConfig | None = None
        if "auto_calc" in config:
            ac = config["auto_calc"]
            self._auto_calc = AutoCalcConfig(
                target_entity=ac["target_entity"],
                current_entity=ac["current_entity"],
                power_kw=ac["power_kw"],
                kwh_per_unit=ac.get("kwh_per_unit", 0.0),
                capacity=ac.get("capacity", 0.0),
                unit_type=ac.get("unit_type", "absolute"),
            )

        self.schedule: list[PriceSlot] = []

    # -- det som leses ---------------------------------------------------

    def is_enabled(self) -> bool:
        if not self._enabled_entity:
            return True
        return self._app.get_state(self._enabled_entity) == "on"

    def _get_float(self, entity: str, default: float = 0.0) -> float:
        try:
            return float(self._app.get_state(entity))
        except (ValueError, TypeError):
            return default

    @property
    def hours_needed(self) -> float:
        if self._auto_calc:
            return self._calculate_hours()
        return self._get_float(self._hours_needed_entity, 0.0)

    @property
    def deadline_hour(self) -> int:
        return int(self._get_float(self._deadline_entity, 7.0))

    @property
    def max_price(self) -> float:
        """Pristak. 0 betyr intet tak — ikke «gratis eller aldri»."""
        if not self._max_price_entity:
            return 0.0
        return self._get_float(self._max_price_entity, 0.0)

    def _calculate_hours(self) -> float:
        """Regn timebehovet ut fra avstanden mellom mål og nåverdi."""
        ac = self._auto_calc
        if not ac:
            return 0.0

        delta = self._get_float(ac.target_entity) - self._get_float(ac.current_entity)
        if delta <= 0 or ac.power_kw <= 0:
            return 0.0

        if ac.unit_type == "percent":
            kwh_needed = (delta / 100.0) * ac.capacity
        else:
            kwh_needed = delta * ac.kwh_per_unit

        # Rundes opp til nærmeste kvarter. Å runde ned ville systematisk
        # levere litt for lite, hver eneste gang.
        return ceil((kwh_needed / ac.power_kw) * 4) / 4

    def get_deadline(self, now: datetime) -> datetime:
        """Neste gang klokka slår fristtimen."""
        deadline = now.replace(
            hour=self.deadline_hour, minute=0, second=0, microsecond=0
        )
        if now >= deadline:
            deadline += timedelta(days=1)
        return deadline

    # -- planen ----------------------------------------------------------

    def update_schedule(
        self, now: datetime, all_slots: list[PriceSlot] | None = None
    ) -> None:
        """Regn ut hvilke intervaller lasten skal gå i."""
        hours = self.hours_needed
        if hours <= 0:
            self.schedule = []
            return

        deadline = self.get_deadline(now)
        available = self._price_engine.get_available_slots(now, deadline, all_slots)
        if not available:
            self.schedule = []
            return

        # Antall intervaller, ikke antall timer. Det er dette som gjør
        # kvartersoppløsning til en ikke-sak.
        slot_duration_hours = available[0].duration_minutes / 60.0
        slots_needed = ceil(hours / slot_duration_hours) if slot_duration_hours else 0

        # Allerede sortert billigste først.
        self.schedule = available[:slots_needed]

        log.debug(
            "Energistyring: %s trenger %.2f t (%d intervaller) innen %s, fikk %d av %d",
            self.name,
            hours,
            slots_needed,
            deadline.strftime("%H:%M"),
            len(self.schedule),
            len(available),
        )

    def should_be_on(self, now: datetime) -> bool:
        """Om lasten burde gå akkurat nå."""
        if self.hours_needed <= 0:
            return False

        if not any(slot.is_current(now) for slot in self.schedule):
            return False

        cap = self.max_price
        if cap > 0 and self._price_engine.current_price > cap:
            log.info(
                "Energistyring: %s står over, pris %.3f over tak %.3f",
                self.name,
                self._price_engine.current_price,
                cap,
            )
            return False

        return True

    # -- ønsket ----------------------------------------------------------

    def submit(self, now: datetime, resolver: Any) -> None:
        """Meld ønsket inn til resolveren.

        Dette er alt planleggeren gjør mot omverdenen. Er lasten slått av som
        styrt last, slippes den helt — da skal eieren kunne styre bryteren
        fritt, og en planlegger som fortsatt melder «av» ville stått i veien.
        """
        if not self.is_enabled():
            resolver.release(LAYER, self.switch_entity)
            return

        desired = self.should_be_on(now)
        resolver.request(
            LAYER,
            self.switch_entity,
            desired,
            reason=self._reason(now, desired),
        )

    def _reason(self, now: datetime, desired: bool) -> str:
        if desired:
            return f"{self.name}: planlagt intervall"
        if self.hours_needed <= 0:
            return f"{self.name}: intet behov"
        if not self.schedule:
            return f"{self.name}: ingen intervaller før fristen"
        return f"{self.name}: utenfor planlagte intervaller"

    # -- innsyn ----------------------------------------------------------

    def windows(self) -> list[dict]:
        """Planen som sammenhengende vinduer, ikke løse intervaller.

        Fire kvarter på rad er ett vindu, ikke fire rader. Med
        kvartersoppløsning er det forskjellen på en plan man kan lese og
        seksten linjer man ikke orker. Samme grunn som at resten av modulen
        regner i intervaller: oppløsningen skal ikke lekke ut.
        """
        if not self.schedule:
            return []

        ordered = sorted(self.schedule, key=lambda s: s.start)
        vinduer: list[dict] = []
        start, slutt = ordered[0].start, ordered[0].end
        priser = [ordered[0].price]

        for slot in ordered[1:]:
            if slot.start == slutt:
                slutt = slot.end
                priser.append(slot.price)
                continue
            vinduer.append(_vindu(start, slutt, priser))
            start, slutt, priser = slot.start, slot.end, [slot.price]

        vinduer.append(_vindu(start, slutt, priser))
        return vinduer


    def get_status(self) -> dict:
        """Statusen, slik sensoren og feilsøkingen trenger den."""
        return {
            "name": self.name,
            "enabled": self.is_enabled(),
            "hours_needed": round(self.hours_needed, 2),
            "deadline_hour": self.deadline_hour,
            "max_price": self.max_price,
            "scheduled_slots": len(self.schedule),
            "windows": self.windows(),
            "schedule": [
                {
                    "start": s.start.isoformat(),
                    "end": s.end.isoformat(),
                    "price": s.price,
                }
                for s in sorted(self.schedule, key=lambda s: s.start)
            ],
        }


def _vindu(start, slutt, priser: list[float]) -> dict:
    """Ett sammenhengende vindu, med prisspennet det dekker."""
    return {
        "start": start.isoformat(),
        "end": slutt.isoformat(),
        "label": f"{start:%H:%M}\u2013{slutt:%H:%M}",
        "hours": round((slutt - start).total_seconds() / 3600, 2),
        "min_price": round(min(priser), 4),
        "max_price": round(max(priser), 4),
    }
