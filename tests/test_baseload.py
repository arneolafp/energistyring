"""Det lærte grunnforbruket."""

from datetime import datetime, timedelta, timezone

from energistyring_baseload import BaseloadProfile

TZ = timezone(timedelta(hours=1))


def run(profile, start, minutes, total_kw, planned_kw=0.0, step=20):
    """Mat profilen med jevne målinger i et antall minutter."""
    t = start
    end = start + timedelta(minutes=minutes)
    while t <= end:
        profile.sample(t, total_kw, planned_kw)
        t += timedelta(seconds=step)
    return end


class TestLaering:
    START = datetime(2026, 12, 30, 3, 0, tzinfo=TZ)

    def test_ingenting_er_laert_fra_start(self):
        p = BaseloadProfile()
        assert p.expected(3) is None
        assert p.learned_hours == 0

    def test_en_hel_time_laeres_naar_neste_begynner(self):
        p = BaseloadProfile()
        run(p, self.START, 61, 2.0)
        assert abs(p.expected(3) - 2.0) < 0.01
        assert p.expected(4) is None

    def test_planlagte_laster_trekkes_fra(self):
        """Berederen som går kl. 03 skal ikke bli grunnforbruk kl. 03."""
        p = BaseloadProfile()
        run(p, self.START, 61, 3.95, planned_kw=1.95)
        assert abs(p.expected(3) - 2.0) < 0.01

    def test_blir_aldri_negativt(self):
        """En effektsensor som henger igjen kan vise mer enn totalen."""
        p = BaseloadProfile()
        run(p, self.START, 61, 1.0, planned_kw=1.4)
        assert p.expected(3) == 0.0

    def test_en_halv_time_teller_ikke(self):
        """Etter en omstart midt i timen er snittet ikke timens snitt."""
        p = BaseloadProfile()
        run(p, self.START + timedelta(minutes=35), 26, 6.0)
        assert p.expected(3) is None

    def test_hull_i_maalingene_er_ikke_forbruk(self):
        """Ti minutter uten målinger skal ikke fylles med siste verdi."""
        p = BaseloadProfile()
        t = run(p, self.START, 20, 2.0)
        run(p, t + timedelta(minutes=30), 11, 2.0)
        assert p.expected(3) is None  # bare en halv time er målt

    def test_ny_time_jevnes_inn(self):
        p = BaseloadProfile(alpha=0.3)
        p.record(7, 2.0)
        p.record(7, 4.0)
        assert abs(p.expected(7) - 2.6) < 1e-9

    def test_profilen_foelger_etter_paa_faa_doegn(self):
        """Fra tom til bebodd hytte: fire døgn er nok til å komme nær."""
        p = BaseloadProfile()
        p.record(7, 0.8)
        for _ in range(4):
            p.record(7, 4.0)
        assert p.expected(7) > 3.0


class TestLagring:
    def test_tur_retur(self):
        p = BaseloadProfile()
        p.record(3, 1.5)
        p.record(18, 4.25)
        q = BaseloadProfile()
        q.restore(p.as_dict())
        assert q.expected(3) == 1.5
        assert q.expected(18) == 4.25
        assert q.expected(4) is None
        assert q.learned_hours == 2

    def test_soeppel_forkastes(self):
        q = BaseloadProfile()
        for bad in (None, "x", {}, {"kw": [1.0] * 5}, {"kw": "nei"}):
            q.restore(bad)
        assert q.learned_hours == 0

    def test_ugyldige_verdier_hoppes_over(self):
        kw = [None] * 24
        kw[2], kw[3], kw[4] = 1.2, "tull", -1.0
        q = BaseloadProfile()
        q.restore({"kw": kw})
        assert q.expected(2) == 1.2
        assert q.expected(3) is None
        assert q.expected(4) is None
