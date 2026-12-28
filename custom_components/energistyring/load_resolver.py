"""Én skriver per bryterlast, med lagvise ønsker i stedet for skrivinger.

Dette er bryternes motstykke til `resolver.py`. Der gjelder det settpunkter
på klimaentiteter; her gjelder det laster som bare er på eller av — VVB,
elbillader, varmekabler.

Behovet er det samme, og det var synlig i koden før denne modulen fantes:
`peak_guard` kalte `turn_off` rett på bryterne, og hadde en egen rutine for å
holde dem nede «even if something else turns them back on». Det er en
skrivekrig beskrevet som en funksjon. Legger man en prisstyrt planlegger oppå
— som vil slå VVB *på* i billige timer — blir krigen toveis og evig: den ene
slår på, den andre av, hver tick.

Her melder hvert lag inn et ønske, og ett svar regnes ut.

To slags ønsker:

- **Ønsker** er preferanser. Planleggeren ønsker lasten på i de billige
  intervallene. Ønsker summerer ikke — en bryter er på eller av — så ett
  ønske om på er nok til å slå på, når ingen nekter.
- **Nekt** er bindende. Effektvakta bruker dette: den ber ikke om at lasten
  «helst» er av, den krever det så lenge timen ligger an til å bryte grensen.

**Nekt slår alltid gjennom.** Også mot et bindende ønske om på. Regelen er
ikke symmetrisk, og det er med vilje: en last som står på når den ikke skulle,
kan løfte timesforbruket over nettleias trinn og koste en hel måned. En last
som står av når den gjerne skulle vært på, koster forsinket oppvarming. De to
feilene er ikke like mye verdt.

Som i settpunktsresolveren betyr *ingen ønsker* at ingen rører lasten, og at
eieren — et menneske, en tidsplan, Node-RED — styrer fritt.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LoadRequest:
    """Ett lags ønske for én bryterlast."""

    layer: str
    # Sant når laget vil ha lasten på, usant når det vil ha den av.
    on: bool
    # Bindende ønsker kan ikke overstyres av andre lag. Et bindende «av» er
    # et nekt og vinner over alt; et bindende «på» taper fortsatt for et nekt.
    binding: bool = False
    # Hvorfor, til logg og feilsøking. Ikke tolket.
    reason: str = ""


@dataclass
class LoadResolution:
    """Om lasten skal stå på, og hvorfor."""

    desired: bool
    layers: tuple[str, ...] = ()
    explanation: str = ""
    # Sant når et bindende «av» avgjorde. Writeren bruker det til å skille
    # «ingen vil ha den på» fra «noen krever den av».
    vetoed: bool = False

    @property
    def untouched(self) -> bool:
        """Sant når ingen lag rører lasten, og eieren kan styre fritt."""
        return not self.layers


class LoadResolver:
    """Samler ønsker per bryterlast og regner ut ett svar."""

    def __init__(self) -> None:
        self._requests: dict[str, dict[str, LoadRequest]] = {}

    # -- lagene melder inn ---------------------------------------------

    def request(
        self,
        layer: str,
        entity_id: str,
        on: bool,
        *,
        binding: bool = False,
        reason: str = "",
    ) -> None:
        self._requests.setdefault(entity_id, {})[layer] = LoadRequest(
            layer=layer, on=on, binding=binding, reason=reason
        )

    def release(self, layer: str, entity_id: str) -> None:
        requests = self._requests.get(entity_id)
        if not requests:
            return
        requests.pop(layer, None)
        if not requests:
            del self._requests[entity_id]

    def release_layer(self, layer: str) -> None:
        """Slipp alt ett lag holder. Brukes når et lag slås av."""
        for entity_id in list(self._requests):
            self.release(layer, entity_id)

    def holds(self, layer: str, entity_id: str) -> bool:
        return layer in self._requests.get(entity_id, {})

    @property
    def entities(self) -> tuple[str, ...]:
        return tuple(self._requests)

    def layers_on(self, entity_id: str) -> tuple[str, ...]:
        return tuple(sorted(self._requests.get(entity_id, {})))

    # -- svaret --------------------------------------------------------

    def resolve(self, entity_id: str) -> LoadResolution:
        """Regn ut om lasten skal stå på."""
        requests = self._requests.get(entity_id)
        if not requests:
            return LoadResolution(desired=False, explanation="uendret")

        ordered = [requests[layer] for layer in sorted(requests)]

        # Nekt først. Et bindende «av» avgjør alene, uansett hva andre vil.
        vetoes = [r for r in ordered if r.binding and not r.on]
        if vetoes:
            return LoadResolution(
                desired=False,
                layers=tuple(r.layer for r in ordered),
                explanation=_explain(ordered, False, vetoes),
                vetoed=True,
            )

        # Ingen nekter. Da holder det at noen vil ha den på.
        desired = any(r.on for r in ordered)
        return LoadResolution(
            desired=desired,
            layers=tuple(r.layer for r in ordered),
            explanation=_explain(ordered, desired, []),
        )


def _explain(
    requests: list[LoadRequest],
    desired: bool,
    vetoes: list[LoadRequest],
) -> str:
    """Én linje som forklarer svaret, for logg og feilsøking."""
    parts = []
    for r in requests:
        verb = "på" if r.on else "av"
        kind = ", bindende" if r.binding else ""
        why = f": {r.reason}" if r.reason else ""
        parts.append(f"{r.layer} vil {verb}{kind}{why}")
    text = "; ".join(parts)
    if vetoes:
        who = ", ".join(sorted({r.layer for r in vetoes}))
        return f"{text} → av, nektet av {who}"
    return f"{text} → {'på' if desired else 'av'}"
