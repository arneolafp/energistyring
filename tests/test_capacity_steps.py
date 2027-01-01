"""Fastleddets trinn: lest fra innstillingen og plassert mot månedens snitt."""

from energistyring_metering import capacity_position, parse_capacity_steps

ELVIA_2027 = "2:175, 5:290, 10:480, 15:670, 20:865"


class TestLesTrinnene:
    def test_par_skilt_med_komma(self):
        assert parse_capacity_steps(ELVIA_2027) == [
            (2.0, 175.0), (5.0, 290.0), (10.0, 480.0), (15.0, 670.0), (20.0, 865.0),
        ]

    def test_sorteres_etter_grense(self):
        assert parse_capacity_steps("10:480, 2:175, 5:290")[0] == (2.0, 175.0)

    def test_semikolon_gir_rom_for_desimalkomma(self):
        assert parse_capacity_steps("2:175,50; 5:290") == [(2.0, 175.5), (5.0, 290.0)]

    def test_uleselige_par_hoppes_over(self):
        assert parse_capacity_steps("2:175, tull, 5:, :3, 10:480") == [
            (2.0, 175.0), (10.0, 480.0),
        ]

    def test_tomt_og_manglende(self):
        assert parse_capacity_steps("") == []
        assert parse_capacity_steps(None) == []


class TestPlassering:
    STEPS = parse_capacity_steps(ELVIA_2027)

    def test_midt_i_et_trinn(self):
        pos = capacity_position(self.STEPS, 3.524)
        assert pos["step"] == 2
        assert (pos["lower_kwh"], pos["upper_kwh"]) == (2.0, 5.0)
        assert pos["kr_month"] == 290.0
        assert pos["headroom_kwh"] == 1.476
        assert pos["next_upper_kwh"] == 10.0
        assert pos["next_extra_kr_month"] == 190.0

    def test_grensa_hoerer_til_trinnet_under(self):
        assert capacity_position(self.STEPS, 5.0)["step"] == 2
        assert capacity_position(self.STEPS, 5.001)["step"] == 3

    def test_oeverste_trinn_har_ikke_noe_neste(self):
        pos = capacity_position(self.STEPS, 18.0)
        assert pos["kr_month"] == 865.0
        assert pos["next_kr_month"] is None

    def test_over_lista_er_prisen_ukjent(self):
        pos = capacity_position(self.STEPS, 22.0)
        assert pos["step"] == 6
        assert pos["kr_month"] is None

    def test_uten_trinn_eller_uten_snitt(self):
        assert capacity_position([], 3.0) is None
        assert capacity_position(self.STEPS, None) is None
