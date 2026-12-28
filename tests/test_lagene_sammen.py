"""Effektvakta og prisplanleggeren på samme bryter.

Dette er koblingen koordinatoren gjør hver tick, uten Home Assistant rundt:
vakten melder, planleggeren melder, resolveren avgjør, writeren skriver.

Før denne laginndelingen kalte begge `turn_on`/`turn_off` selv. Da ble det en
skrivekrig på VVB — planleggeren ville ha den på i den billige timen, vakten
ville ha den av for å berge effekttrinnet, og de vekslet hver tick. Testene her
fester at krigen ikke kan oppstå, fordi det bare finnes én skriver.
"""

from datetime import datetime, timedelta, timezone

import pytest
from energistyring_load_resolver import LoadResolver
from energistyring_load_schedule import ScheduledLoad
from energistyring_load_writer import LoadWriter
from energistyring_peak_guard import LAYER as VAKT
from energistyring_peak_guard import PeakGuard
from energistyring_price_engine import PriceEngine, PriceSlot
from energistyring_resolver import SetpointResolver

TZ = timezone(timedelta(hours=1))
VVB = "switch.vvb"

# Billigst kl. 03, dyrest kl. 18. Fire timer før fristen kl. 06 gir 02-06.
PRISER = [1.5, 1.4, 1.2, 0.9, 1.0, 1.1] + [2.0] * 18


class FakeApp:
    def __init__(self, states):
        self.states = states
        self.calls = []

    def get_state(self, entity, attribute=None, **kw):
        if attribute:
            return self.states.get((entity, attribute))
        return self.states.get(entity, "unknown")

    def turn_on(self, entity, **kw):
        self.calls.append(("on", entity))
        self.states[entity] = "on"

    def turn_off(self, entity, **kw):
        self.calls.append(("off", entity))
        self.states[entity] = "off"

    def call_service(self, *a, **kw):
        self.calls.append(("service", a, kw))

    def set_state(self, entity, **kw):
        self.states[entity] = kw.get("state")


def raw(base):
    return [
        {
            "start": (base + timedelta(hours=h)).isoformat(),
            "end": (base + timedelta(hours=h + 1)).isoformat(),
            "value": p,
        }
        for h, p in enumerate(PRISER)
    ]


@pytest.fixture
def rigg():
    base = datetime(2026, 3, 21, 0, 0, tzinfo=TZ)
    app = FakeApp(
        {
            VVB: "off",
            "input_number.vvb_timer": "4",
            "input_number.vvb_frist": "6",
            "input_boolean.vvb_plan": "on",
            "sensor.nordpool": "1.2",
            ("sensor.nordpool", "raw_today"): raw(base),
            ("sensor.nordpool", "tomorrow_valid"): False,
            # Vakten trenger disse for å kunne kjøre i det hele tatt.
            "input_boolean.aktiv": "on",
            "sensor.grense": "5.0",
            "sensor.denne_timen": "0.0",
            "sensor.effekt": "1000",
        }
    )
    price = PriceEngine(app, "sensor.nordpool")
    load = ScheduledLoad(
        app,
        price,
        {
            "name": "VVB",
            "switch": VVB,
            "hours_needed_entity": "input_number.vvb_timer",
            "deadline_entity": "input_number.vvb_frist",
            "enabled_entity": "input_boolean.vvb_plan",
        },
    )
    resolver = LoadResolver()
    writer = LoadWriter(app)
    # Tom trapp med vilje: VVB er en planlagt last som vakten ikke styrer.
    # Det er nettopp tilfellet som falt ut før koordinatoren slo sammen
    # vaktens liste med resolverens egen.
    guard = PeakGuard(
        app,
        {
            "power_entity": "sensor.effekt",
            "hour_energy_entity": "sensor.denne_timen",
            "limit_entity": "sensor.grense",
            "enabled_entity": "input_boolean.aktiv",
            "stages": [],
        },
        SetpointResolver(),
        resolver,
    )
    return app, load, resolver, writer, guard


def tick(now, app, load, resolver, writer, guard):
    """Nøyaktig rekkefølgen koordinatoren kjører."""
    guard.update(now)
    load.update_schedule(now, None)
    load.submit(now, resolver)
    # Koordinatorens _resolve_loads: vaktens liste, pluss alt resolveren
    # har et ønske om.
    loads = guard.resolve_loads()
    for entity in (*resolver.entities, *writer.held):
        if entity not in loads:
            loads[entity] = resolver.resolve(entity)
    writer.apply(loads)


class TestPlanleggerenAlene:
    def test_lasten_gaar_i_det_billige_intervallet(self, rigg):
        app, *rest = rigg
        tick(datetime(2026, 3, 21, 3, 30, tzinfo=TZ), app, *rest)
        assert app.states[VVB] == "on"

    def test_lasten_staar_utenfor_planen(self, rigg):
        app, *rest = rigg
        tick(datetime(2026, 3, 21, 18, 30, tzinfo=TZ), app, *rest)
        assert app.states[VVB] == "off"

    def test_en_last_utenfor_trappa_blir_likevel_skrevet(self, rigg):
        """Vakten kjenner ikke VVB her. Den må skrives likevel.

        Vaktens `resolve_loads` ser bare sin egen trappe. Uten at koordinatoren
        la resolverens egne entiteter til, ble en ren planlagt last aldri
        skrevet — ønsket lå der, og ingen satte det.
        """
        app, load, resolver, writer, guard = rigg
        assert guard.stages == []
        tick(datetime(2026, 3, 21, 3, 30, tzinfo=TZ), app, load, resolver, writer, guard)
        assert ("on", VVB) in app.calls


class TestVaktenVinner:
    def test_nektet_slaar_ønsket(self, rigg):
        """Billig time, men timen ligger an til å sprenge trinnet."""
        app, load, resolver, writer, guard = rigg
        now = datetime(2026, 3, 21, 3, 30, tzinfo=TZ)
        tick(now, app, load, resolver, writer, guard)
        assert app.states[VVB] == "on"

        # Vakten melder sitt nekt, slik `_shed` gjør det.
        resolver.request(VAKT, VVB, on=False, binding=True, reason="berger timen")
        tick(now, app, load, resolver, writer, guard)

        assert app.states[VVB] == "off"
        svar = resolver.resolve(VVB)
        assert svar.vetoed
        assert "nektet av effektvakt" in svar.explanation

    def test_lasten_kommer_tilbake_naar_vakten_slipper(self, rigg):
        app, load, resolver, writer, guard = rigg
        now = datetime(2026, 3, 21, 3, 30, tzinfo=TZ)
        resolver.request(VAKT, VVB, on=False, binding=True, reason="berger timen")
        tick(now, app, load, resolver, writer, guard)
        assert app.states[VVB] == "off"

        # Timen løsner. Planleggerens ønske står fortsatt.
        resolver.release(VAKT, VVB)
        tick(now, app, load, resolver, writer, guard)
        assert app.states[VVB] == "on"

    def test_ingen_veksling_naar_begge_staar_fast(self, rigg):
        """Krigen, hvis den fantes, ville vist seg som skriving hver tick."""
        app, load, resolver, writer, guard = rigg
        now = datetime(2026, 3, 21, 3, 30, tzinfo=TZ)
        resolver.request(VAKT, VVB, on=False, binding=True, reason="berger timen")
        tick(now, app, load, resolver, writer, guard)
        app.calls.clear()

        for minutt in range(1, 6):
            tick(now + timedelta(minutes=minutt), app, load, resolver, writer, guard)
        assert app.calls == []


class TestPlanleggerenSlaasAv:
    def test_lasten_gis_tilbake_til_eieren(self, rigg):
        app, load, resolver, writer, guard = rigg
        now = datetime(2026, 3, 21, 3, 30, tzinfo=TZ)
        tick(now, app, load, resolver, writer, guard)
        assert app.states[VVB] == "on"

        # Brukeren slår av planleggingen. Da slipper planleggeren lasten
        # helt, i stedet for å melde «av» — eieren skal kunne styre fritt.
        app.states["input_boolean.vvb_plan"] = "off"
        tick(now, app, load, resolver, writer, guard)
        assert not resolver.holds("pris", VVB)

        # Vi slo den på, så vi slår den av igjen. Den sto av da vi fant den.
        assert app.states[VVB] == "off"
