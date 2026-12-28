"""Den ene som faktisk slår bryterlastene av og på.

Motstykket til `writer.py`, som eier klimaentitetene. Lagene melder ønsker til
`LoadResolver`, resolveren regner ut svaret, og denne setter det. Ingen andre i
energistyringa kaller `turn_on` eller `turn_off` på en styrt last.

To ting holdes rede på, og begge fordi de krever en skriving ingen ba om
direkte:

**Hva vi overstyrte.** Slipper siste lag en last vi har rørt, settes den
tilbake til det den sto på før vi blandet oss. Det går begge veier, og må gjøre
det: planleggeren slår VVB *på* i billige timer, mens effektvakta slår laderen
*av* for å berge timen. Husket vi bare det første, ble alt vakten kuttet
stående av for alltid — den ville sluppet nektet og ingen ville slått på igjen.

**Hva vi aldri rørte.** En last ingen lag har et ønske om, lar vi være. Det er
forskjellen på «ingen vil ha den på» og «noen krever den av», og den
forskjellen er hele grunnen til at `untouched` finnes: står lasten på fordi et
menneske slo den på, skal ikke energistyringa slå den av bare fordi den ikke
selv hadde noen mening.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .load_resolver import LoadResolution

log = logging.getLogger(__name__)

# Tilstander som ikke er et svar. En last som ikke melder fra kan ikke
# sammenlignes med ønsket, så vi skriver heller enn å gjette.
UNKNOWN = ("unknown", "unavailable", None)


class LoadWriter:
    """Setter resolverens svar på bryterlastene."""

    def __init__(self, app: Any) -> None:
        self._app = app
        # Laster vi har en mening om akkurat nå. Brukes til å oppdage at en
        # last er gitt tilbake, som er det eneste tilfellet som krever en
        # ekstra skriving.
        self._held: set[str] = set()
        # Laster som står på fordi vi slo dem på. Ren observasjon, til status.
        self._switched_on: set[str] = set()
        # Hva lasten sto på første gang vi overstyrte den. Dette er det vi gir
        # tilbake ved slipp — ikke dagens tilstand, som kan være vår egen.
        self._overridden: dict[str, bool] = {}

    @property
    def held(self) -> frozenset[str]:
        return frozenset(self._held)

    @property
    def switched_on(self) -> frozenset[str]:
        return frozenset(self._switched_on)

    def apply(self, resolutions: dict[str, LoadResolution]) -> int:
        """Skriv det som har endret seg. Returnerer antall skrivinger."""
        writes = 0
        for entity, resolution in resolutions.items():
            if resolution.untouched:
                writes += self._release(entity)
                continue

            if self._set(entity, resolution.desired):
                writes += 1
                log.info("Energistyring: %s → %s", entity, resolution.explanation)
            self._held.add(entity)
        return writes

    # -- overgangen tilbake --------------------------------------------

    def _release(self, entity: str) -> int:
        """Gi lasten tilbake til eieren, slik vi fant den.

        Rørte vi den aldri, lar vi den være. Det er forskjellen på en last
        eieren selv satte og en vi har overstyrt.
        """
        if entity not in self._held:
            return 0

        writes = 0
        prior = self._overridden.get(entity)
        if prior is None:
            log.info("Energistyring: slipper %s som den står", entity)
        else:
            log.info(
                "Energistyring: slipper %s og setter den tilbake til %s",
                entity,
                "på" if prior else "av",
            )
            if self._set(entity, prior):
                writes += 1

        self._overridden.pop(entity, None)
        self._held.discard(entity)
        self._switched_on.discard(entity)
        return writes

    # -- selve skrivingen ----------------------------------------------

    def _set(self, entity: str, desired: bool) -> bool:
        """Sett lasten, men bare hvis den ikke allerede står der."""
        current = self._current(entity)
        if current is desired:
            # Bokføringen må stemme selv når vi ikke skriver: står lasten
            # allerede på fordi eieren slo den på, har ikke vi slått den på,
            # og skal ikke slå den av når vi slipper.
            return False

        # Første gang vi overstyrer lasten, husk hva den sto på. Senere
        # skrivinger er våre egne og sier ingenting om eierens vilje.
        # En ulesbar tilstand bokføres ikke: da vet vi ikke hva vi skal
        # gi tilbake, og å gjette ville vært verre enn å la den stå.
        if entity not in self._overridden and current is not None:
            self._overridden[entity] = current

        if desired:
            self._app.turn_on(entity)
            self._switched_on.add(entity)
        else:
            self._app.turn_off(entity)
            self._switched_on.discard(entity)
        return True

    def _current(self, entity: str) -> bool | None:
        state = self._app.get_state(entity)
        if state in UNKNOWN:
            return None
        return state == "on"
