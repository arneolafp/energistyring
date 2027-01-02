"""Konstanter for Energistyring."""

DOMAIN = "energistyring"

SUBENTRY_LOAD = "load"

CONF_ENTITY = "entity"
CONF_PRIORITY = "priority"
CONF_ENABLED = "enabled"
CONF_POWER_KW = "power_kw"
CONF_POWER_ENTITY = "power_entity"
CONF_ENERGY_ENTITY = "energy_entity"
CONF_SETPOINT_ENTITY = "setpoint_entity"
CONF_REDUCE_DEGREES = "reduce_degrees"
CONF_MIN_TEMP = "min_temp"
# Hvor rommets temperatur leses, når termostatens egen måling ikke er
# rommet. Badets termostat står i gangen; uten dette feltet vernet vakten
# gangen og trodde den vernet badet.
CONF_TEMP_ENTITY = "temp_entity"
# Settpunktet eies av en annen regulator. Da er `hvac_mode: off` det eneste
# kuttet som biter, og det eneste som ikke starter en skrivekrig.
CONF_EXTERNAL_SETPOINT = "external_setpoint"

# --- prisplanlegging per last ------------------------------------------
# En bryterlast som skal gå et visst antall timer før en frist, og som ikke
# bryr seg om *når*: VVB, elbillader, varmekabler. Feltene er valgfrie, og
# fristen er den som avgjør: uten den er lasten bare en kuttkandidat.
CONF_DEADLINE_ENTITY = "deadline_entity"
CONF_HOURS_ENTITY = "hours_needed_entity"
CONF_MAX_PRICE_ENTITY = "max_price_entity"
# Egen av/på for planleggingen. Skilt fra `enabled`, som gjelder om vakten
# får kutte lasten i det hele tatt — man kan godt ville kutte en last uten
# å ville planlegge den.
CONF_SCHEDULE_ENABLED_ENTITY = "schedule_enabled_entity"

# Behovsberegning. Timebehovet regnes ut i stedet for å stilles for hånd, av
# to ledd: etterslepet (hva som mangler for å nå målet) og reserven (hva som
# vil bli brukt før neste oppvarming). Begge valgfrie; effekten hentes fra
# lastens eget `power_kw`.
CONF_DEMAND_TARGET = "demand_target_entity"
CONF_DEMAND_CURRENT = "demand_current_entity"
CONF_DEMAND_KWH_PER_UNIT = "demand_kwh_per_unit_entity"
# Hele kapasiteten, for et mål i prosent. Et batteri måles i ladegrad, og
# da er det kapasiteten som gjør prosent om til kWh, ikke energi per grad.
CONF_DEMAND_CAPACITY = "demand_capacity_entity"
CONF_DEMAND_PERSONS = "demand_persons_entity"
CONF_DEMAND_MIN_HOURS = "demand_min_hours_entity"
CONF_DEMAND_KWH_PER_PERSON = "demand_kwh_per_person_entity"

DEFAULT_PRIORITY = 50
DEFAULT_POWER_KW = 1.5
DEFAULT_REDUCE_DEGREES = 3.0
DEFAULT_MIN_TEMP = 10.0

# --- hovedoppsett (options flow) ---------------------------------------
CONF_POWER_SOURCE = "power_source"
CONF_STEP = "step"
CONF_MARGIN = "margin"
CONF_INTERVAL = "interval"
CONF_SMOOTHING = "smoothing"
CONF_RESTORE_MARGIN = "restore_margin"
CONF_MIN_SHED = "min_shed"
CONF_SETTLE = "settle"
# Det alt annet enn de planlagte lastene ventes å trekke. Grensen minus dette
# er effekten planleggeren har å fordele i hvert intervall. 0 = hele grensen.
CONF_PLAN_RESERVE = "plan_reserve_kw"
# Hendelsene: hvor de sendes, og hvilke entiteter som følges.
CONF_EVENT_TOPIC = "event_topic"
CONF_EVENT_ENTITIES = "event_entities"
# Spotprisene planleggeren leser. Uten den er det ingen planlegging — og det
# er en gyldig tilstand: vakten alene er en komplett installasjon.
CONF_PRICE_ENTITY = "price_entity"

# Energileddet i nettleia. Legges på spotprisen før noe rangeres, slik at
# planen følger det kunden betaler og ikke bare kraftprisen. Satsene tar et
# tall eller entiteten som holder tallet.
CONF_TARIFF_DAY = "tariff_day_rate"
CONF_TARIFF_NIGHT = "tariff_night_rate"
CONF_TARIFF_DAY_START = "tariff_day_start"
CONF_TARIFF_DAY_END = "tariff_day_end"
# Fastleddet: «øvre grense i kWh/h: kroner per måned», ett par per trinn.
CONF_TARIFF_STEPS = "tariff_capacity_steps"
# Fastprisavtale (Norgespris): prisen, taket i kWh per måned, og telleren
# som sier hvor mye av taket som er brukt.
CONF_FIXED_PRICE = "fixed_price"
CONF_FIXED_CAP = "fixed_price_cap_kwh"
CONF_FIXED_CONSUMPTION = "fixed_price_consumption_entity"

# --- datagrunnlag ------------------------------------------------------
# Energisensorene med timesstatistikk som effektleddgrunnlaget hentes fra.
# Egen måler dekker hull etter nedetid; nettselskapet er fasit for avsluttede
# døgn. Forskyvning og overskriving følger kilden — se datasources.py.
CONF_METER_ENERGY = "meter_energy_entity"
CONF_GRID_ENERGY = "grid_energy_entity"
# Nettselskapets eget API, for dem som ikke har en sensor å peke på. Se
# grid_providers.py. Målepunktet trengs bare når tokenet dekker flere.
CONF_GRID_PROVIDER = "grid_provider"
CONF_GRID_TOKEN = "grid_token"
CONF_GRID_METERING_POINT = "grid_metering_point"
# Utetemperaturen sier noe om behovet (varmetapet) og om virkningsgraden
# (varmepumpa). Målingen gjelder nå; værentiteten gir prognosen planleggeren
# trenger for timene som kommer. MET er standarden i Home Assistant.
CONF_OUTDOOR_TEMP = "outdoor_temp_entity"
CONF_WEATHER = "weather_entity"

# Seksjonene i innstillingsskjemaet. Bare skjemaet er delt opp; innstillingene
# lagres flatt.
SECTION_SOURCES = "sources"
SECTION_TARIFF = "tariff"
SECTION_GUARD = "guard"
SECTION_EVENTS = "events"
SETTINGS_SECTIONS = (SECTION_SOURCES, SECTION_TARIFF, SECTION_GUARD, SECTION_EVENTS)

DEFAULT_MARGIN = 0.5
DEFAULT_INTERVAL = 20
DEFAULT_SMOOTHING = 120
DEFAULT_RESTORE_MARGIN = 0.3
DEFAULT_MIN_SHED = 300
DEFAULT_SETTLE = 60
