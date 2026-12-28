"""Den ene som faktisk slår bryterlastene av og på.

Motstykket til `writer.py`, som eier klimaentitetene. Lagene melder ønsker til
`LoadResolver`, resolveren regner ut svaret, og denne setter det. Ingen andre i
energistyringa kaller `turn_on` eller `turn_off` på en styrt last.

To ting holdes rede på, og begge fordi de krever en skriving ingen ba om
direkte:

**Hva vi har slått på.** Slipper siste lag en last vi selv slo på, må den av.
Uten det blir VVB stående og varme fordi et lag ble skrudd av — den samme
feilen som et scene-snapshot som fanget en midlertidig verdi som normalen.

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
        # Laster vi selv slo på. Vi slår bare av igjen det vi slo på — aldri
        # noe eieren satte.
        self._switched_on: set[str] = set()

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
        """Gi lasten tilbake til eieren.

        Slår den av hvis vi slo den på. Lot vi den være, lar vi den være.
        """
        if entity not in self._held:
            return 0

        writes = 0
        if entity in self._switched_on:
            log.info("Energistyring: slipper %s og slår den av igjen", entity)
            if self._set(entity, False):
                writes += 1
        else:
            log.info("Energistyring: slipper %s som den står", entity)

        self._held.discard(entity)
        return writes

    # -- selve skrivingen ----------------------------------------------

    def _set(self, entity: str, desired: bool) -> bool:
        """Sett lasten, men bare hvis den ikke allerede står der."""
        if self._current(entity) is desired:
            # Bokføringen må stemme selv når vi ikke skriver: står lasten
            # allerede på fordi eieren slo den på, har ikke vi slått den på,
            # og skal ikke slå den av når vi slipper.
            return False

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
