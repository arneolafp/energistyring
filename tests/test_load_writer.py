"""Tester for den ene som slår bryterlastene av og på."""

import pytest
from energistyring_load_resolver import LoadResolver
from energistyring_load_writer import LoadWriter

VVB = "switch.vvb"
LADER = "switch.lader"


class FakeApp:
    def __init__(self, states=None):
        self.states = states or {}
        self.calls = []

    def get_state(self, entity, attribute=None, **kw):
        return self.states.get(entity)

    def turn_on(self, entity, **kw):
        self.calls.append(("on", entity))
        self.states[entity] = "on"

    def turn_off(self, entity, **kw):
        self.calls.append(("off", entity))
        self.states[entity] = "off"


def resolutions(resolver, *entities):
    return {e: resolver.resolve(e) for e in entities}


@pytest.fixture
def setup():
    app = FakeApp({VVB: "off", LADER: "off"})
    return app, LoadWriter(app), LoadResolver()


class TestSkriving:
    def test_slaar_paa_naar_et_lag_vil(self, setup):
        app, writer, r = setup
        r.request("pris", VVB, True)
        assert writer.apply(resolutions(r, VVB)) == 1
        assert app.calls == [("on", VVB)]

    def test_skriver_ikke_naar_lasten_allerede_staar_der(self, setup):
        app, writer, r = setup
        r.request("pris", VVB, True)
        writer.apply(resolutions(r, VVB))
        app.calls.clear()
        assert writer.apply(resolutions(r, VVB)) == 0
        assert app.calls == []

    def test_slaar_av_naar_nektet(self, setup):
        app, writer, r = setup
        r.request("pris", VVB, True)
        writer.apply(resolutions(r, VVB))
        app.calls.clear()

        r.request("effektvakt", VVB, False, binding=True)
        assert writer.apply(resolutions(r, VVB)) == 1
        assert app.calls == [("off", VVB)]

    def test_ukjent_tilstand_skrives_heller_enn_gjettes(self, setup):
        app, writer, r = setup
        app.states[VVB] = "unavailable"
        r.request("pris", VVB, True)
        assert writer.apply(resolutions(r, VVB)) == 1

    def test_hver_last_for_seg(self, setup):
        app, writer, r = setup
        r.request("pris", VVB, True)
        r.request("pris", LADER, False)
        writer.apply(resolutions(r, VVB, LADER))
        assert ("on", VVB) in app.calls
        assert ("off", LADER) not in app.calls  # sto av fra før


class TestOvergangenTilbake:
    def test_slipper_og_slaar_av_det_vi_selv_slo_paa(self, setup):
        app, writer, r = setup
        r.request("pris", VVB, True)
        writer.apply(resolutions(r, VVB))
        app.calls.clear()

        r.release("pris", VVB)
        assert writer.apply(resolutions(r, VVB)) == 1
        assert app.calls == [("off", VVB)]
        assert writer.held == frozenset()

    def test_slipper_og_slaar_paa_igjen_det_vi_slo_av(self, setup):
        """Effektvaktas tilfelle: vi tok lasten fra eieren, og gir den tilbake.

        Writeren ble skrevet for planleggeren, som slår laster *på*. Vakten
        gjør det motsatte. Husket writeren bare det den hadde slått på, ble
        alt vakten kuttet stående av for alltid.
        """
        app, writer, r = setup
        app.states[VVB] = "on"
        r.request("effektvakt", VVB, False, binding=True)
        assert writer.apply(resolutions(r, VVB)) == 1
        assert app.calls == [("off", VVB)]

        r.release("effektvakt", VVB)
        assert writer.apply(resolutions(r, VVB)) == 1
        assert app.states[VVB] == "on"

    def test_lar_staa_det_eieren_selv_slo_paa(self, setup):
        """Sto lasten på før vi fikk en mening, er den ikke vår å slå av."""
        app, writer, r = setup
        app.states[VVB] = "on"
        r.request("pris", VVB, True)
        writer.apply(resolutions(r, VVB))
        assert app.calls == []
        assert writer.switched_on == frozenset()

        r.release("pris", VVB)
        assert writer.apply(resolutions(r, VVB)) == 0
        assert app.states[VVB] == "on"

    def test_slipper_uten_aa_roere_det_vi_aldri_slo_paa(self, setup):
        app, writer, r = setup
        r.request("effektvakt", VVB, False, binding=True)
        writer.apply(resolutions(r, VVB))
        app.calls.clear()

        r.release("effektvakt", VVB)
        assert writer.apply(resolutions(r, VVB)) == 0
        assert app.calls == []

    def test_en_last_vi_aldri_har_hatt_roeres_ikke(self, setup):
        app, writer, r = setup
        assert writer.apply(resolutions(r, VVB)) == 0
        assert app.calls == []

    def test_vi_slaar_av_igjen_selv_om_lasten_ble_slaatt_av_underveis(self, setup):
        """Eieren slo den av, vi slo den på igjen, så ble den sluppet."""
        app, writer, r = setup
        r.request("pris", VVB, True)
        writer.apply(resolutions(r, VVB))
        app.states[VVB] = "off"
        writer.apply(resolutions(r, VVB))
        app.calls.clear()

        r.release("pris", VVB)
        writer.apply(resolutions(r, VVB))
        assert app.states[VVB] == "off"


class TestBokfoering:
    def test_held_foelger_hvem_vi_har_en_mening_om(self, setup):
        _, writer, r = setup
        r.request("pris", VVB, True)
        writer.apply(resolutions(r, VVB, LADER))
        assert writer.held == frozenset({VVB})

    def test_switched_on_skiller_vaart_fra_eierens(self, setup):
        app, writer, r = setup
        app.states[LADER] = "on"
        r.request("pris", VVB, True)
        r.request("pris", LADER, True)
        writer.apply(resolutions(r, VVB, LADER))
        assert writer.switched_on == frozenset({VVB})

    def test_av_fjerner_lasten_fra_det_vi_har_slaatt_paa(self, setup):
        _, writer, r = setup
        r.request("pris", VVB, True)
        writer.apply(resolutions(r, VVB))
        assert VVB in writer.switched_on

        r.request("effektvakt", VVB, False, binding=True)
        writer.apply(resolutions(r, VVB))
        assert VVB not in writer.switched_on
