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
from datetime import datetime, time, timedelta
from math import ceil
from typing import Any, Callable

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

    Behovet har to ledd, og begge er valgfrie:

    **Etterslepet** er energien som mangler for å nå målet — hvor kaldt det er
    blitt siden sist. Det krever en måling.

    **Reserven** er energien som vil bli brukt før neste oppvarming, og den
    følger antall personer. En tom hytte tapper ikke varmtvann.

    **Vedlikeholdet** er et gulv: timene lasten skal gå uansett, også når
    hytta er tom. Det står i stedet for etterslepet så lenge ingen sensor
    måler tanken. En kald tank ved ankomst betyr at hele oppvarmingen kommer
    som én topp oppå romvarmen, og at vannet ikke rekker å bli varmt på en
    helgetur. Gulvet erstatter ikke reserven, det ligger under den: er det
    folk der, er reserven allerede større. Settes gulvet til 0, er det borte.

    Er bare reserven satt opp, virker modellen uten noen sensor montert. Det
    er den vanlige veien inn: belegget vet man, temperaturen i tanken må
    måles.

    Tallfeltene tar enten et tall eller entiteten som holder tallet.
    Kalibrering — kWh per grad, kWh per person — hører hjemme i en hjelper, så
    den kan justeres mot virkeligheten uten å gå veien om konfigurasjonen.
    """

    # Etterslepet
    target_entity: str = ""
    current_entity: str = ""
    kwh_per_unit: float | str = 0.0
    # Hele kapasiteten, for ladenivå i prosent.
    capacity: float | str = 0.0
    # "absolute" (grader) eller "percent" (ladenivå).
    unit_type: str = "absolute"

    # Reserven
    persons_entity: str = ""
    kwh_per_person: float | str = 0.0

    # Vedlikeholdet
    min_hours: float | str = 0.0

    power_kw: float | str = 0.0


# Lengste avstand mellom to tikk som fortsatt bokføres som gangtid. Lengre
# enn dette er et hull — en omstart, en hengt løkke — og et hull er ikke
# levert tid.
MAX_TICK_SECONDS = 120.0
# Så mye kan mangle på et helt intervall før det regnes som levert. Bryteren
# slår inn noen sekunder ut i intervallet, og uten slingringsmonn ville den
# resten bli rundet opp til et helt intervall til.
DELIVERED_TOLERANCE_HOURS = 0.03
# En energimåler melder gjerne bare hvert andre til fjerde minutt. Mens
# lasten går, regnes effekten ganger tiden siden siste melding med — men
# aldri lenger enn dette, så en måler som har stilnet ikke dikter opp energi.
MAX_METER_LAG_SECONDS = 300.0
# Et sprang i måleren godtas bare når lasten kan ha trukket det: effekten
# ganger tiden bryteren har stått på siden forrige avlesning, med slakk for
# en last som trekker mer enn oppgitt, og et lite fast tillegg for tikket der
# bryteren slo inn. Z-Wave-målere melder av og til en gal verdi — et sprang
# på 22 kWh i to minutter er sett — og et slikt sprang er ikke levert energi.
METER_STEP_SLACK = 1.5
METER_STEP_KWH = 0.1
# Så lenge får en last stå når eieren har slått den på for hånd utenfor
# planen. Lenge nok til å varme en bereder, kort nok til at en glemt bryter
# ikke tar styringen fra planen for godt.
MANUAL_RUN_HOURS = 3.0
UKEDAGER = ("man", "tir", "ons", "tor", "fre", "lør", "søn")
# Lengste nedetid som regnes som gangtid når regnskapet hentes fram igjen
# og bryteren sto på da det ble lagret.
MAX_RESTORE_GAP_SECONDS = 6 * 3600.0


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
        # Effekten lasten trekker når den går. Det er den som opptar plass i
        # effektbudsjettet; 0 betyr at lasten ikke teller der.
        self.power_kw: float = float(config.get("power_kw") or 0.0)
        self.switch_entity: str = config["switch"]
        self._hours_needed_entity: str = config["hours_needed_entity"]
        self._deadline_entity: str = config["deadline_entity"]
        self._max_price_entity: str | None = config.get("max_price_entity")
        self._enabled_entity: str | None = config.get("enabled_entity")
        # Energimåleren på lasten, en teller i kWh. Med den er «levert» det
        # som faktisk gikk gjennom, ikke det bryteren antyder.
        self._energy_entity: str | None = config.get("energy_entity")
        # En last med egen termostat, som berederen. Den skal være varm
        # *til* fristen, så ved lik pris velges de seneste intervallene,
        # ikke de første. Og det eieren kjører for hånd midt på dagen
        # erstatter ikke oppvarmingen før fristen: vannet brukes opp igjen.
        self._thermostat: bool = bool(config.get("thermostat"))

        self._auto_calc: AutoCalcConfig | None = None
        if "auto_calc" in config:
            ac = config["auto_calc"]
            self._auto_calc = AutoCalcConfig(
                target_entity=ac.get("target_entity", ""),
                current_entity=ac.get("current_entity", ""),
                power_kw=ac.get("power_kw", 0.0),
                kwh_per_unit=ac.get("kwh_per_unit", 0.0),
                capacity=ac.get("capacity", 0.0),
                unit_type=ac.get("unit_type", "absolute"),
                persons_entity=ac.get("persons_entity", ""),
                kwh_per_person=ac.get("kwh_per_person", 0.0),
                min_hours=ac.get("min_hours", 0.0),
            )

        self.schedule: list[PriceSlot] = []
        # Fristen og kvoten slik siste plan så dem. Til statusen.
        self.deadline: datetime | None = None
        self.quota_hours: float = 0.0
        # Intervaller planen måtte ta selv om budsjettet var brukt opp.
        self.over_budget_slots: int = 0
        # Energien lasten alt har fått mot fristen som gjelder nå. Et fast
        # behov krymper ikke av seg selv mens lasten går; uten dette velges
        # like mange nye timer ved hvert tikk, og lasten går til fristen i
        # stedet for det den ble bedt om.
        self.delivered_kwh: float = 0.0
        # Den delen av det leverte som kom mens lasten sto på for hånd.
        self.manual_kwh: float = 0.0
        # Om det siste regnskapet kom fra måleren eller ble regnet av tiden.
        self.metered: bool = False
        self._meter_base: float | None = None
        # Forrige avlesning, og tiden bryteren har stått på siden den.
        self._meter_last: float | None = None
        self._meter_on_seconds: float = 0.0
        self._delivered_for: datetime | None = None
        # Eieren har slått lasten på for hånd, og den får stå til dette.
        self.manual_until: datetime | None = None
        # Forrige tikk sto bryteren av, og planen ville ha den av. Bare da
        # er en bryter som står på nå slått på av noen andre enn oss.
        self._was_off: bool = False
        self._last_tick: datetime | None = None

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
    def _rate(self) -> float:
        """kW lasten regnes å trekke når den går.

        Det er dette som gjør timer om til energi og tilbake. Uten en kjent
        effekt er én time én enhet, og planen regner i timer som før.
        """
        if self.power_kw > 0:
            return self.power_kw
        if self._auto_calc:
            power = self._resolve(self._auto_calc.power_kw)
            if power > 0:
                return power
        return 1.0

    @property
    def energy_needed(self) -> float:
        """Energien som gjenstår før fristen, i kWh.

        Behovet er energi. Timer er bare det energien blir til når den deles
        på effekten, og de regnes ut til slutt, når intervaller skal velges.

        Det som er levert trekkes fra den delen av behovet som ikke måles.
        Et behov lest av en måling — ladegraden, tanktemperaturen — synker
        av seg selv mens lasten går, og skal ikke trekkes fra én gang til.
        """
        rate = self._rate
        if not self._auto_calc:
            total = self._get_float(self._hours_needed_entity, 0.0) * rate
            return max(total - self._counted_kwh, 0.0)

        ac = self._auto_calc
        demand = self._demand_kwh(ac)
        floor = self._resolve(ac.min_hours) * rate
        if self._is_measured(ac):
            # Etterslepet følger målingen. Bare vedlikeholdet er en fast
            # mengde, og bare det krymper med det som er levert.
            return max(demand, floor - self._counted_kwh, 0.0)
        return max(max(demand, floor) - self._counted_kwh, 0.0)

    @property
    def hours_needed(self) -> float:
        """Timene som gjenstår, rundet opp til nærmeste kvarter.

        Å runde ned ville systematisk levert litt for lite, hver gang.
        """
        quarters = self.energy_needed / self._rate * 4
        whole = int(quarters + 1e-9)
        # Mangler det bare sekunder på et helt kvarter, er kvarteret levert.
        # Før noe er levert finnes det ingen slik rest å tilgi.
        slack = DELIVERED_TOLERANCE_HOURS * 4 if self.delivered_kwh > 0 else 1e-6
        if quarters - whole < slack:
            return whole / 4
        return (whole + 1) / 4

    @property
    def delivered_hours(self) -> float:
        """Det som er levert, uttrykt som timer på lastens effekt."""
        return self.delivered_kwh / self._rate

    @property
    def _counted_kwh(self) -> float:
        """Det leverte som går til fradrag i behovet før fristen.

        For en last med termostat teller ikke kjøring for hånd. Berederen
        som ble fylt klokka fire om ettermiddagen er tappet igjen til
        kvelden, og uten oppvarmingen før fristen er morgendusjen kald.
        Termostaten sørger for at en tank som alt er varm ikke trekker noe.
        """
        if self._thermostat:
            return max(self.delivered_kwh - self.manual_kwh, 0.0)
        return self.delivered_kwh

    def _is_measured(self, ac: AutoCalcConfig) -> bool:
        """Om behovet leses av en måling som svarer."""
        if not (ac.target_entity and ac.current_entity):
            return False
        return (
            self._read(ac.target_entity) is not None
            and self._read(ac.current_entity) is not None
        )

    def _read_meter(self) -> float | None:
        """Energimålerens stand i kWh. None uten måler, eller uten svar.

        Uten en kjent effekt brukes måleren ikke: da regnes behovet i
        timer, og kWh fra en måler er en annen enhet.
        """
        if not self._energy_entity or self.power_kw <= 0:
            return None
        value = self._read(self._energy_entity)
        if value is None:
            return None
        unit = self._app.get_state(self._energy_entity, attribute="unit_of_measurement")
        if unit == "Wh":
            return value / 1000.0
        if unit == "MWh":
            return value * 1000.0
        return value

    def _since_last_report(self, now: datetime) -> float:
        """Anslått energi siden måleren sist meldte fra, i kWh.

        Standen henger etter. Uten dette ser det ut til å mangle et par
        minutters energi akkurat idet et intervall slutter, og planen tar
        et intervall til for å dekke en mangel som ikke finnes.
        """
        if self._app.get_state(self.switch_entity) != "on":
            return 0.0
        last_reported = getattr(self._app, "last_reported", None)
        if last_reported is None:
            return 0.0
        reported = last_reported(self._energy_entity)
        if not isinstance(reported, datetime):
            return 0.0
        lag = (now - reported).total_seconds()
        if not 0 < lag <= MAX_METER_LAG_SECONDS:
            return 0.0
        return self._rate * lag / 3600.0

    def _account(self, now: datetime, deadline: datetime | None) -> None:
        """Bokfør, og hold rede på hva som kom under kjøring for hånd."""
        if deadline != self._delivered_for:
            self.manual_kwh = 0.0
            before = 0.0
        else:
            before = self.delivered_kwh
        self._book(now, deadline)
        if self.manual_until is not None:
            self.manual_kwh += max(self.delivered_kwh - before, 0.0)

    def _book(self, now: datetime, deadline: datetime | None) -> None:
        """Bokfør energien lasten har fått siden perioden begynte.

        Måleren når lasten har en: da er det levert det måleren sier, verken
        mer eller mindre. En bereder som slår seg av på egen termostat har
        ikke levert noe selv om bryteren står på, og en som fortsatt varmer
        opp fra kaldt trekker kanskje ikke full effekt.

        Uten måler regnes effekten ganger tiden bryteren har stått på. Det
        er bryteren som teller, ikke planen: nekter vakten lasten, står den
        av, og intervallet er ikke levert. Slår eieren den på for hånd, er
        vannet like varmt for det.

        Ny frist betyr ny periode, og regnskapet begynner på null.
        """
        if deadline != self._delivered_for:
            self._delivered_for = deadline
            self.delivered_kwh = 0.0
            self._meter_base = None
            self._meter_last = None
            self._meter_on_seconds = 0.0
        last, self._last_tick = self._last_tick, now
        elapsed = (now - last).total_seconds() if last is not None else 0.0
        on = self._app.get_state(self.switch_entity) == "on"
        if on and elapsed > 0:
            self._meter_on_seconds += elapsed

        reading = self._read_meter()
        if reading is not None:
            if self._meter_base is None or self._meter_last is None:
                # Første avlesning i perioden. Det som alt er bokført
                # beholdes.
                self._meter_base = reading - self.delivered_kwh
            else:
                step = reading - self._meter_last
                possible = (
                    self._rate * self._meter_on_seconds / 3600.0
                    * METER_STEP_SLACK + METER_STEP_KWH
                )
                if step < 0 or step > possible:
                    # Nullstilt måler, en gal verdi, eller veien tilbake
                    # fra en gal verdi. Spranget er ikke levert energi, så
                    # grunnlaget flyttes med det og regnskapet står urørt.
                    self._meter_base += step
            if reading != self._meter_last:
                self._meter_last = reading
                self._meter_on_seconds = 0.0
            # Aldri nedover: var måleren borte en stund, kan tiden ha
            # bokført litt mer enn måleren siden viser.
            self.delivered_kwh = max(
                self.delivered_kwh,
                reading - self._meter_base + self._since_last_report(now),
            )
            self.metered = True
            return

        self.metered = False
        if not 0 < elapsed <= MAX_TICK_SECONDS:
            return
        if on:
            self.delivered_kwh += self._rate * elapsed / 3600.0

    @property
    def deadline_hour(self) -> int:
        return int(self._get_float(self._deadline_entity, 7.0))

    @property
    def max_price(self) -> float:
        """Pristak. 0 betyr intet tak — ikke «gratis eller aldri»."""
        if not self._max_price_entity:
            return 0.0
        return self._get_float(self._max_price_entity, 0.0)

    def _read(self, entity: str) -> float | None:
        """Verdien, eller None når entiteten ikke svarer med et tall."""
        try:
            return float(self._app.get_state(entity))
        except (ValueError, TypeError):
            return None

    def _resolve(self, value: float | str, default: float = 0.0) -> float:
        """Et tall, eller entiteten som holder tallet."""
        try:
            return float(value)
        except (TypeError, ValueError):
            pass
        if isinstance(value, str) and value:
            return self._get_float(value, default)
        return default

    def _deficit_kwh(self, ac: AutoCalcConfig) -> float:
        """Energien som mangler for å nå målet.

        Null uten en måling. Uten sensor er etterslepet *ukjent*, og å gjette
        på det ville vært verre enn å la reserven svare alene.
        """
        if not (ac.target_entity and ac.current_entity):
            return 0.0

        # En sensor som ikke svarer er *ukjent*, ikke null. `_get_float` ville
        # gitt 0, og en tank på «0 grader» ber om sju timers oppvarming den
        # ikke trenger. Samme lærdom som de frosne effektmålerne: en verdi
        # uten gyldighet kan ikke brukes til å regne på.
        target = self._read(ac.target_entity)
        current = self._read(ac.current_entity)
        if target is None or current is None:
            return 0.0

        delta = target - current
        if delta <= 0:
            return 0.0
        if ac.unit_type == "percent":
            return (delta / 100.0) * self._resolve(ac.capacity)
        return delta * self._resolve(ac.kwh_per_unit)

    def _reserve_kwh(self, ac: AutoCalcConfig) -> float:
        """Energien som vil bli brukt før neste oppvarming.

        Null når ingen er der. Tanken skal ikke varmes for en tom hytte — og
        det er dette leddet som gjør at modellen virker før en temperatursensor
        er montert.
        """
        if not ac.persons_entity:
            return 0.0
        persons = self._get_float(ac.persons_entity)
        if persons <= 0:
            return 0.0
        return persons * self._resolve(ac.kwh_per_person)

    def _demand_kwh(self, ac: AutoCalcConfig) -> float:
        """Energien etterslepet og reserven ber om, uten vedlikeholdet.

        Null uten en kjent effekt: da finnes det ingenting å gjøre energien
        om til gangtid med.
        """
        if self._resolve(ac.power_kw) <= 0:
            return 0.0
        return max(self._deficit_kwh(ac) + self._reserve_kwh(ac), 0.0)

    def get_deadline(self, now: datetime) -> datetime | None:
        """Fristen: neste gang klokka slår fristtimen, eller en dato.

        En tallhjelper holder en klokketime som gjentas hvert døgn. En
        dato-og-tid-hjelper holder ett bestemt tidspunkt, gjerne flere døgn
        fram: bilen skal være ladet til torsdag morgen. None når datoen
        ikke lar seg lese.
        """
        if self._deadline_entity.startswith("input_datetime."):
            return self._dated_deadline(now)
        deadline = now.replace(
            hour=self.deadline_hour, minute=0, second=0, microsecond=0
        )
        if now >= deadline:
            deadline += timedelta(days=1)
        return deadline

    def _dated_deadline(self, now: datetime) -> datetime | None:
        raw = str(self._app.get_state(self._deadline_entity) or "")
        try:
            deadline = datetime.fromisoformat(raw)
        except ValueError:
            # En hjelper uten dato holder bare et klokkeslett. Da er det
            # neste gang klokka er det, som med tallhjelperen.
            try:
                at = time.fromisoformat(raw)
            except ValueError:
                return None
            deadline = datetime.combine(now.date(), at, tzinfo=now.tzinfo)
            if now >= deadline:
                deadline += timedelta(days=1)
            return deadline
        # Hjelperen lagrer lokal tid uten sone.
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=now.tzinfo)
        return deadline

    @staticmethod
    def quota(
        hours: float, now: datetime, horizon: datetime, deadline: datetime
    ) -> float:
        """Hvor mange av timene som skal legges i intervallene med kjent pris.

        Prisene er bare kjent ut morgendagen. Ligger fristen lenger fram, kan
        ikke de billigste timene i hele perioden velges — de fleste har ingen
        pris ennå. Behovet fordeles i stedet jevnt: andelen er behovet,
        ganget med hvor stor del av tiden fram til fristen som har kjent
        pris. Fire døgn og 28 timer gir sju timer i døgnet, lagt der det er
        billigst i hvert.

        Den jevne andelen holder fristen av seg selv. Det som utsettes er
        aldri mer enn det er plass til etterpå, så lenge behovet i det hele
        tatt får plass før fristen — og gjør det ikke det, blir andelen
        større enn de kjente timene, og alle tas. Et eget ledd for «det som
        må tas nå» ville aldri vært størst.

        Ingen ekstra timer tas fordi de ser billige ut: det ville krevd en
        forventning om prisene senere i perioden, og den finnes ikke.
        """
        if deadline <= horizon:
            return hours
        total = (deadline - now).total_seconds()
        known = (horizon - now).total_seconds()
        if total <= 0 or known <= 0:
            return hours
        return min(hours, hours * known / total)

    # -- planen ----------------------------------------------------------

    def slack_hours(self, now: datetime) -> float:
        """Hvor mye tid lasten har til overs før fristen. Uendelig uten behov."""
        hours = self.hours_needed
        deadline = self.get_deadline(now)
        if hours <= 0 or deadline is None:
            return float("inf")
        return (deadline - now).total_seconds() / 3600.0 - hours

    def update_schedule(
        self,
        now: datetime,
        all_slots: list[PriceSlot] | None = None,
        occupied: dict[datetime, float] | None = None,
        budget_kw: float | None = None,
        reserve: Callable[[datetime], float] | None = None,
    ) -> None:
        """Regn ut hvilke intervaller lasten skal gå i.

        Med `occupied` og `budget_kw` planlegges lasten inn i det som er
        igjen av effekten: intervaller der andre planlagte laster alt har
        brukt opp budsjettet, velges sist. `reserve` er det alt annet
        ventes å trekke i et intervall, og går av budsjettet før lastene
        får noe. Se `plan_loads`.
        """
        self.deadline = self.get_deadline(now)
        self._account(now, self.deadline)
        hours = self.hours_needed
        self.quota_hours = 0.0
        self.over_budget_slots = 0
        if hours <= 0:
            self.schedule = []
            return

        deadline = self.deadline
        if deadline is None or deadline <= now:
            # En frist som er passert er ikke en frist. Planen tømmes heller
            # enn å lade mot et tidspunkt som ikke finnes.
            self.schedule = []
            return

        available = self._price_engine.get_available_slots(now, deadline, all_slots)
        if not available:
            self.schedule = []
            return
        if self._thermostat:
            # Fortsatt billigste først, men ved lik pris det seneste. Med
            # fastpris er hele natta lik, og en bereder som varmes klokka
            # 22 har tapt varme og vann før noen står opp.
            available = sorted(
                available, key=lambda s: (s.price, -s.start.timestamp())
            )

        # Ligger fristen bak de kjente prisene, tas bare en andel nå. Resten
        # venter på priser som ikke er kommet.
        horizon = max(s.end for s in available)
        # Med fastpris er det ingenting å vente på: timene bak horisonten
        # koster det samme som de foran, og ledig effekt nå er bedre brukt
        # enn spart.
        fixed = getattr(self._price_engine, "fixed_active", False) is True
        if deadline - horizon > timedelta(hours=1) and not fixed:
            hours = self.quota(hours, now, horizon, deadline)
        self.quota_hours = hours

        # Antall intervaller, ikke antall timer. Det er dette som gjør
        # kvartersoppløsning til en ikke-sak.
        slot_duration_hours = available[0].duration_minutes / 60.0
        slots_needed = ceil(hours / slot_duration_hours) if slot_duration_hours else 0

        # Allerede sortert billigste først. Med et budsjett kommer de
        # intervallene det er plass i først, fortsatt billigste først.
        # **Fristen går foran budsjettet:** rekker ikke de ledige til, tas de
        # fulle også. En bereder skal ikke bli kald fordi en lader sto i
        # veien — da er det vakten som får rydde i timen, slik den gjorde før.
        if occupied is not None and budget_kw is not None and self.power_kw > 0:
            room = [
                s for s in available
                if occupied.get(s.start, 0.0)
                + self.power_kw
                + (reserve(s.start) if reserve else 0.0)
                <= budget_kw + 1e-9
            ]
            fits = {s.start for s in room}
            full = [s for s in available if s.start not in fits]
            chosen = (room + full)[:slots_needed]
            self.over_budget_slots = sum(1 for s in chosen if s.start not in fits)
            self.schedule = chosen
        else:
            self.schedule = available[:slots_needed]

        if occupied is not None:
            for s in self.schedule:
                occupied[s.start] = occupied.get(s.start, 0.0) + self.power_kw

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

        current = next((s for s in self.schedule if s.is_current(now)), None)
        if current is None:
            return False

        # Taket måles mot intervallets egen pris — den planen valgte etter,
        # og den har nettleddet med. Spotprisen alene ville sluppet igjennom
        # timer som koster mer enn taket når regninga kommer.
        cap = self.max_price
        if cap > 0 and current.price > cap:
            log.info(
                "Energistyring: %s står over, pris %.3f over tak %.3f",
                self.name,
                current.price,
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
            self.manual_until = None
            self._was_off = False
            resolver.release(LAYER, self.switch_entity)
            return

        desired = self.should_be_on(now)
        if self._manual_run(now, desired):
            resolver.request(
                LAYER,
                self.switch_entity,
                True,
                reason=(
                    f"{self.name}: slått på for hånd, står til "
                    f"{self.manual_until:%H:%M}"
                ),
            )
            return
        resolver.request(
            LAYER,
            self.switch_entity,
            desired,
            reason=self._reason(now, desired),
        )

    # -- over en omstart ---------------------------------------------------

    def as_dict(self, now: datetime) -> dict[str, Any]:
        """Det som må overleve en omstart eller en endring i innstillingene.

        Uten dette begynner regnskapet på null hver gang: det som alt er
        levert blir planlagt en gang til, og en last eieren har slått på for
        hånd blir slått av fordi ingen husker hvorfor den står på.
        """
        return {
            "delivered_kwh": round(self.delivered_kwh, 3),
            "manual_kwh": round(self.manual_kwh, 3),
            "delivered_for": (
                self._delivered_for.isoformat() if self._delivered_for else None
            ),
            "meter_base": self._meter_base,
            "meter_last": self._meter_last,
            "manual_until": (
                self.manual_until.isoformat() if self.manual_until else None
            ),
            "on": self._app.get_state(self.switch_entity) == "on",
            "at": now.isoformat(),
        }

    def restore(self, data: Any, now: datetime) -> None:
        """Ta opp igjen det `as_dict` lagret. Uleselige data hoppes over."""
        if not isinstance(data, dict):
            return
        try:
            delivered = float(data.get("delivered_kwh") or 0.0)
            period = data.get("delivered_for")
            self._delivered_for = datetime.fromisoformat(period) if period else None
            self.delivered_kwh = max(delivered, 0.0)
            self.manual_kwh = min(
                max(float(data.get("manual_kwh") or 0.0), 0.0), self.delivered_kwh
            )
            base, last = data.get("meter_base"), data.get("meter_last")
            self._meter_base = float(base) if base is not None else None
            self._meter_last = float(last) if last is not None else None
            manual = data.get("manual_until")
            until = datetime.fromisoformat(manual) if manual else None
            self.manual_until = until if until and until > now else None
            saved = data.get("at")
            gap = (
                (now - datetime.fromisoformat(saved)).total_seconds()
                if saved
                else 0.0
            )
        except (TypeError, ValueError):
            self.delivered_kwh = 0.0
            self.manual_kwh = 0.0
            self._delivered_for = None
            self._meter_base = self._meter_last = None
            self.manual_until = None
            return
        # Sto lasten på da det ble lagret, kan den ha trukket strøm mens vi
        # var nede. Den tiden må regnes som gangtid, ellers ser måleren ut
        # til å ha hoppet og økningen blir forkastet.
        if data.get("on") and 0 < gap <= MAX_RESTORE_GAP_SECONDS:
            self._meter_on_seconds = gap

    def _manual_run(self, now: datetime, planned: bool) -> bool:
        """Om eieren har slått lasten på for hånd, og den skal få stå.

        Utenfor planen melder planleggeren «av» ved hvert tikk, og uten
        dette ville en bryter slått på for hånd blitt slått av igjen før
        vannet var lunkent. Planen er et forslag til når det er billigst,
        ikke et forbud mot varmt vann.

        Kjøringen varer til eieren slår av igjen, eller i `MANUAL_RUN_HOURS`.
        Vakten kan fortsatt nekte lasten for å berge timen; da står bryteren
        av, og kjøringen er over. Energien som leveres bokføres som all
        annen, og planen krymper tilsvarende — unntatt for en last med
        termostat, se `_counted_kwh`.
        """
        state = self._app.get_state(self.switch_entity)
        on = state == "on"
        if self.manual_until is not None:
            if not on or now >= self.manual_until:
                self.manual_until = None
        elif on and self._was_off and not planned:
            self.manual_until = now + timedelta(hours=MANUAL_RUN_HOURS)
            log.info(
                "Energistyring: %s slått på for hånd, står til %s",
                self.name,
                self.manual_until.strftime("%H:%M"),
            )
        self._was_off = (
            state == "off" and not planned and self.manual_until is None
        )
        return self.manual_until is not None

    def _reason(self, now: datetime, desired: bool) -> str:
        if desired:
            return f"{self.name}: planlagt intervall"
        if self.hours_needed <= 0:
            return f"{self.name}: intet behov"
        if self.deadline is None:
            return f"{self.name}: fristen kan ikke leses"
        if self.deadline <= now:
            return f"{self.name}: fristen er passert"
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
        # Går planen over flere døgn, er «22:15–00:00» to ganger ikke til
        # å skille fra hverandre. Da får hvert vindu ukedagen foran.
        dager = [datetime.fromisoformat(v["start"]) for v in vinduer]
        if len({d.date() for d in dager}) > 1:
            for vindu, dag in zip(vinduer, dager):
                vindu["label"] = f"{UKEDAGER[dag.weekday()]} {vindu['label']}"
        return vinduer


    def get_status(self) -> dict:
        """Statusen, slik sensoren og feilsøkingen trenger den."""
        return {
            "name": self.name,
            "enabled": self.is_enabled(),
            "hours_needed": round(self.hours_needed, 2),
            "deadline_hour": self.deadline.hour if self.deadline else self.deadline_hour,
            "deadline": self.deadline.isoformat() if self.deadline else None,
            # Timene planen la ut nå. Lavere enn behovet når fristen ligger
            # bak de kjente prisene, og resten venter.
            "planned_hours": round(self.quota_hours, 2),
            # Det lasten alt har fått mot denne fristen. `hours_needed` og
            # `energy_needed_kwh` er det som gjenstår etter at dette er
            # trukket fra. `metered` sier om det er lest av måleren.
            "delivered_hours": round(self.delivered_hours, 2),
            "energy_needed_kwh": round(self.energy_needed, 2),
            "delivered_kwh": round(self.delivered_kwh, 2),
            # Av det leverte: det som kom under kjøring for hånd. For en
            # last med termostat går det ikke til fradrag i behovet.
            "manual_kwh": round(self.manual_kwh, 2),
            "metered": self.metered,
            # Satt når eieren har slått lasten på for hånd utenfor planen.
            "manual_until": (
                self.manual_until.isoformat() if self.manual_until else None
            ),
            "power_kw": self.power_kw,
            # Intervaller tatt selv om effektbudsjettet var fullt, fordi
            # fristen ellers ikke ville holdt.
            "over_budget_slots": self.over_budget_slots,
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


def plan_loads(
    loads: list[ScheduledLoad],
    now: datetime,
    all_slots: list[PriceSlot] | None = None,
    budget_kw: float | None = None,
    reserve: Callable[[datetime], float] | None = None,
) -> dict[datetime, float]:
    """Planlegg lastene sammen, innenfor ett effektbudsjett.

    Hver last for seg velger de billigste intervallene, og da velger alle de
    samme. Berederen og laderen havner oppå hverandre i nattens billigste
    time, og vakten må kutte en av dem — og det er berederen, som da ikke
    får timene sine. Planen var aldri gjennomførbar.

    Her deler de på effekten. Budsjettet er hva de planlagte lastene kan
    trekke til sammen i ett intervall. Lastene tar plass etter tur, og hver
    velger sine billigste blant intervallene det fortsatt er plass i.

    **Den med minst tid til overs velger først.** En last med frist i morgen
    tidlig har få intervaller å velge blant; en med fire døgn på seg kan
    flytte seg nesten hvor som helst. Motsatt rekkefølge ville latt den
    fleksible ta de timene den andre ikke kan være foruten.

    `reserve` gir det alt annet ventes å trekke i intervallet som starter
    på et gitt tidspunkt. Det går av budsjettet før lastene får noe, så en
    morgentime med mye romvarme har mindre å dele ut enn en nattetime.

    Uten budsjett (None) planlegges hver last for seg, som før. Returnerer
    planlagt effekt per intervall, til innsyn.
    """
    occupied: dict[datetime, float] = {}
    order = sorted(loads, key=lambda load: load.slack_hours(now))
    for load in order:
        load.update_schedule(now, all_slots, occupied, budget_kw, reserve)
    return occupied
