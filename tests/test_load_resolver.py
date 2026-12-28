"""Tester for bryterlastenes resolver."""

import pytest
from energistyring_load_resolver import LoadResolver

VVB = "switch.vvb"
LADER = "switch.lader"


@pytest.fixture
def r():
    return LoadResolver()


class TestUendret:
    def test_ingen_oensker_lar_eieren_vaere_i_fred(self, r):
        res = r.resolve(VVB)
        assert res.untouched
        assert res.desired is False

    def test_aa_slippe_siste_lag_gir_lasten_tilbake(self, r):
        r.request("pris", VVB, True)
        assert not r.resolve(VVB).untouched
        r.release("pris", VVB)
        assert r.resolve(VVB).untouched
        assert r.entities == ()

    def test_uendret_er_ikke_det_samme_som_av(self, r):
        """Ingen ønsker betyr «ikke rør», ikke «slå av».

        Writeren må kunne skille de to, ellers slår energistyringa av laster
        ingen har bedt den om å røre.
        """
        fri = r.resolve(VVB)
        r.request("pris", VVB, False)
        avslaatt = r.resolve(VVB)
        assert fri.desired == avslaatt.desired is False
        assert fri.untouched and not avslaatt.untouched


class TestOensker:
    def test_ett_oenske_om_paa_slaar_paa(self, r):
        r.request("pris", VVB, True)
        assert r.resolve(VVB).desired is True

    def test_ett_oenske_om_av_slaar_av(self, r):
        r.request("pris", VVB, False)
        assert r.resolve(VVB).desired is False

    def test_oensker_summerer_ikke_men_ett_paa_holder(self, r):
        """En bryter er på eller av. To som vil ha på gir ikke «mer på»,
        og én som vil ha av opphever ikke den som vil ha på."""
        r.request("pris", VVB, True)
        r.request("annet", VVB, False)
        assert r.resolve(VVB).desired is True

    def test_lagene_rapporteres_sortert(self, r):
        r.request("pris", VVB, True)
        r.request("effektvakt", VVB, False)
        assert r.resolve(VVB).layers == ("effektvakt", "pris")

    def test_laster_holdes_fra_hverandre(self, r):
        r.request("pris", VVB, True)
        assert r.resolve(LADER).untouched
        assert r.resolve(VVB).desired is True


class TestNekt:
    def test_nekt_slaar_gjennom_mot_oenske(self, r):
        r.request("pris", VVB, True)
        r.request("effektvakt", VVB, False, binding=True)
        res = r.resolve(VVB)
        assert res.desired is False
        assert res.vetoed

    def test_nekt_slaar_gjennom_mot_bindende_paa(self, r):
        """Regelen er bevisst usymmetrisk.

        En last som står på når den ikke skulle, kan løfte timen over
        nettleias trinn og koste en måned. Motsatt feil koster forsinket
        oppvarming. Derfor vinner av.
        """
        r.request("frostvakt", VVB, True, binding=True)
        r.request("effektvakt", VVB, False, binding=True)
        assert r.resolve(VVB).desired is False

    def test_to_nekt_er_fortsatt_av(self, r):
        r.request("effektvakt", VVB, False, binding=True)
        r.request("annet", VVB, False, binding=True)
        assert r.resolve(VVB).desired is False

    def test_aa_slippe_nektet_frigjoer_oensket_under(self, r):
        r.request("pris", VVB, True)
        r.request("effektvakt", VVB, False, binding=True)
        assert r.resolve(VVB).desired is False
        r.release("effektvakt", VVB)
        assert r.resolve(VVB).desired is True

    def test_ubundet_av_er_ikke_et_nekt(self, r):
        r.request("effektvakt", VVB, False)
        r.request("pris", VVB, True)
        res = r.resolve(VVB)
        assert res.desired is True
        assert not res.vetoed


class TestBokfoering:
    def test_holds_sier_hvem_som_holder(self, r):
        r.request("pris", VVB, True)
        assert r.holds("pris", VVB)
        assert not r.holds("effektvakt", VVB)
        assert not r.holds("pris", LADER)

    def test_release_layer_slipper_alt_laget_holder(self, r):
        r.request("pris", VVB, True)
        r.request("pris", LADER, True)
        r.request("effektvakt", VVB, False, binding=True)
        r.release_layer("pris")
        assert not r.holds("pris", VVB)
        assert not r.holds("pris", LADER)
        assert r.holds("effektvakt", VVB)
        assert r.resolve(LADER).untouched

    def test_nytt_oenske_fra_samme_lag_erstatter_det_gamle(self, r):
        r.request("pris", VVB, True)
        r.request("pris", VVB, False)
        assert r.layers_on(VVB) == ("pris",)
        assert r.resolve(VVB).desired is False

    def test_aa_slippe_noe_som_ikke_holdes_er_ufarlig(self, r):
        r.release("pris", VVB)
        r.request("pris", VVB, True)
        r.release("effektvakt", VVB)
        assert r.resolve(VVB).desired is True


class TestForklaring:
    def test_forklaringen_navngir_laget_som_nektet(self, r):
        r.request("pris", VVB, True, reason="billigste kvarter")
        r.request("effektvakt", VVB, False, binding=True, reason="prognose over grense")
        tekst = r.resolve(VVB).explanation
        assert "nektet av effektvakt" in tekst
        assert "billigste kvarter" in tekst
        assert "prognose over grense" in tekst

    def test_forklaringen_staar_uten_begrunnelse(self, r):
        r.request("pris", VVB, True)
        assert r.resolve(VVB).explanation == "pris vil på → på"
