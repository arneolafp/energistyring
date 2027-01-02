# Energistyring

Egendefinert Home Assistant-integrasjon som styrer forbruket mot et
effekttrinn i nettleia. Den måler, regner ut hvor grensen faktisk ligger, og
kutter laster i prioritert rekkefølge når taket nærmer seg.

Logikken er fri for Home Assistant-importer og når omverdenen gjennom et lite
adapter-objekt. Derfor kjører testsuiten uten en kjørende HA:

```bash
python -m pytest
```

## Installasjon

**Marketplace** → tre prikker → **Custom repositories** → lim inn
`https://github.com/arneolafp/energistyring`, kategori **Integration** →
installer → restart Home Assistant. På installasjoner som ennå har **HACS**
i stedet for Marketplace er stegene de samme.

Deretter settes den opp fra grensesnittet. Integrasjonen ligger inert til den
legges til — uten en config entry laster HA ingenting.

### Forutsetninger

- **En effektsensor fra måleren.** Vakten styrer etter denne. HAN-port via
  `amshan` er det vanlige.
- **En energisensor med `state_class: total_increasing`**, hvis du vil at
  effektleddgrunnlaget skal hentes fra historikken. Valgfri. Enhver slik
  sensor har timesstatistikk i HA.
- **En prissensor**, hvis du vil ha prisplanlegging. Valgfri — vakten alene
  er en komplett installasjon.

## Oppsett

**Oppsett:** Innstillinger → Enheter og tjenester → Legg til integrasjon →
Energistyring. Velg effektsensoren fra måleren og hvilket effekttrinn du styrer
mot. Legg deretter til én last per forbruker. Laster som deler prioritet
kuttes sammen, og laveste prioritet kuttes først.

Hver lasttype har sin egen knapp og sitt eget skjema:

| Type | Styrer | Egne felter |
|---|---|---|
| **Termostat** | klimaentitet | settpunkt-hjelper, senking ved kutt, laveste temperatur, temperaturkilde |
| **Varmtvannsbereder** | bryter | frist, timer, vedlikehold, personer, SP og MV for tanken |
| **Lader** | bryter | frist, timer, ladegrad (SP, MV og batterikapasitet), pristak |
| **Bryter** | bryter | frist, timer, pristak — alt valgfritt |

Prioritet, av/på, antatt effekt og effektsensor er felles.

Berederen har ikke pristak, og det er med vilje. Et tak og en frist er to
ordrer som kan motsi hverandre, og taket vinner: i en dyr periode kan
berederen da bli stående kald i ukevis.

Laderen regner timebehovet av ladegraden: ønsket ladegrad minus bilens
målte, ganger batterikapasiteten, delt på ladeeffekten. Svarer ikke bilens
sensor, er behovet ukjent og regnes som null. Uten de tre feltene gjelder
«Timer som trengs», som før. Dynamisk ladeeffekt kommer senere.

**Oppgraderer du fra 1.8 eller eldre,** flyttes lastene av seg selv ved første
oppstart: klimaentiteter blir termostater, brytere med behovsfelter blir
beredere, brytere som heter noe med lader blir ladere, og resten brytere.
Loggen sier hva hver last ble. En lader som ikke ble kjent igjen står som
bryter og mister ingenting; slett den og legg den inn som lader hvis du vil
ha riktig merkelapp.

Hvordan timene legges i døgnets billigste intervaller står under
[Prisplanlegging](#prisplanlegging).

Innstillingene har tre seksjoner:

| Seksjon | Innhold |
|---|---|
| **Datagrunnlag** | Sensorene integrasjonen leser. Bare effektsensoren er påkrevd. |
| **Nettleie** | Energileddet: dagsats, nattsats og når dagsatsen gjelder. |
| **Vakten** | Intervall, glatting, hysterese, minste kuttid og pause. |

Under Datagrunnlag ligger også målt utetemperatur og værvarsel (Met.no er
standarden i HA). De leses inn, men brukes ikke i beregninger ennå — de er
grunnlaget for behov og virkningsgrad i varmestyringen som kommer.

**`switch.energistyring` defaulter til av.** Vakten måler og varsler, men rører
ingen last før du armerer den.

### Hvordan den er satt sammen

`peak_guard.py` kjenner ikke Home Assistant. Den når omverdenen gjennom et
adapter-objekt — `get_state`, `turn_on`, `turn_off`, `set_state` — som
`ha_adapter.py` implementerer mot HA-kjernen. `writer.py` bruker i tillegg
`call_service`. Derfor kjører testene i `tests/` uten en kjørende HA.

`metering.py` eier målekjeden: glatting av effekt, integrasjon til energi, og
nullstilling hver hele time. Også den er fri for HA-importer og dermed testbar.

`coordinator.py` binder det sammen: måler, regner ut grensen, lar vakten
bestemme.

### Grensen

Vakten styrer mot den strengeste av fire ting, og grensesensoren sier i
attributtet `determined_by` hvilken som gjelder:

| `determined_by` | Hva som binder |
|---|---|
| `trinn` | nettleias tak, minus sikkerhetsmargin og reaksjonspåslag |
| `effektledd` | hvor høyt dagen kan gå før snittet av de tre høyeste passerer trinnet |
| `gratissone` | tredje tellende døgn — under den endrer dagen ingenting |
| `dagens topp` | dagen er allerede bokført; resten av døgnet er gratis opp dit |

**Sikkerhetsmargin** (`number.energistyring_sikkerhetsmargin`) er din preferanse:
hvor mye komfort du gir avkall på for å være trygg. Man kan ikke styre mot
5,00 blank.

**Reaksjonspåslaget** er noe annet, og du skal ikke stille på det. Vakten
glatter effekt over to minutter, kutter ett trinn av gangen med pause imellom,
og alt som brukes i mellomtiden er allerede bokført. Hvor mye det utgjør måler
den selv, og legger på i tillegg.

Den lærer bare av timer der den faktisk ble prøvet. De fleste timer kommer
aldri nær grensen, og null overskytelse der betyr ikke at vakten er god — bare
at den ikke ble testet. Påslaget er rullende maks over de siste ti prøvede
timene: det hopper opp med én gang ved en overraskelse, og faller først når
den gamle toppen faller ut av vinduet. For mye påslag koster litt komfort. For
lite koster et helt effekttrinn i tretti dager.

De målte overskytelsene ligger i attributtet `measured_overshoots`.

### Effektleddet

`sensor.energistyring_effektledd` viser snittet av de tre høyeste timene på **tre
ulike døgn** i måneden. Det er dette nettleias effektledd prises ut fra — ikke
den enkelte høyeste timen. Døgnregelen betyr at tre dyre timer samme kveld
teller som én topp. Attributtene navngir de tellende døgnene med dato, time og
kWh, så tallet kan kontrolleres mot fakturaen.

Sensoren begynner tom, men timesforbruket finnes allerede: enhver
energisensor med `state_class: total_increasing` har langtidsstatistikk i HA,
og den slettes ikke slik vanlig historikk gjør. Velg kildene under
**Datagrunnlag**, så henter integrasjonen månedens døgntopper selv — ved
oppstart, og ti over hver hele time. Ingen automasjon trengs.

Det finnes to kilder, og begge er valgfrie:

| Kilde | Forskyvning | Kan senke et døgn | Rolle |
|---|---|---|---|
| Egen måler (HAN-porten) | −1 time | nei | fyller hull etter nedetid |
| Nettselskapet | 0 | ja, ferdige døgn | fasit |

Forskyvning og overskriving er egenskaper ved kilden, ikke valg per henting.
Derfor følger de av hvilket felt sensoren står i.

**Egen måler forskyves −1** fordi HAN-port-måleren publiserer registeret like
etter hvert timeskille. Forbruket for 03–04 dukker opp i HA først kl. 04 og
bokføres på feil time. Verifisert mot Elhub: åtte timer på rad stemte til
tredje desimal med den forskyvningen. Den får bare heve, aldri senke, så
hentingen kan ikke ødelegge et grunnlag som er målt live.

**Mistenkelige timer holdes utenfor.** Har Home Assistant vært nede, bærer
den første timen etterpå alt forbruket fra nedetiden — flere døgn bokført på
én time. Det samme skjer i det små når én avlesning går tapt. Slike timer tas
ikke inn fra egen måler; døgnet får sin høyeste troverdige time i stedet.
Uten nettselskapet som kilde blir slike døgn stående for lave, ikke for høye.

### Fastleddets trinn

Under «Nettleie» kan prisen på hvert trinn legges inn som par av øvre grense
i kWh/h og kroner per måned:

```
2:175, 5:290, 10:480, 15:670, 20:865
```

`sensor.energistyring_effektledd` viser da under `capacity` hvilket trinn
månedens snitt ligger på, hva det koster, hvor mye som er igjen til grensa, og
hva neste trinn koster ekstra. Tallene brukes ikke i styringen. De er der for
å kunne regne på om et høyere trinn lønner seg mot bedre bruk av billige timer.

### Nettselskapets tall som kilde

HAN-porten mister av og til en avlesning. Det spiller liten rolle for
styringen — vakten integrerer effekt løpende og måler selv — men det ødelegger
grunnlaget, som krever presisjon framfor fart. En tapt avlesning gjør vårt
tall for *høyt*, og da er det nettselskapets lavere tall som er riktig.

**Kilden er valgfri.** Den krever API-tilgang hos nettselskapet, og det har
ikke alle. Uten den går grunnlaget på det vakten selv måler.

Det er to veier inn, og de kan brukes hver for seg:

- **En sensor.** Har du en sensor med timesstatistikk fra nettselskapet — fra
  en integrasjon, eller fra Node-RED — velger du den i feltet
  «Energisensor, nettselskapet».
- **Nettselskapets API direkte.** Velg nettselskap og lim inn tokenet under
  Datagrunnlag. Integrasjonen henter da inneværende måned selv, uten sensor.

**Elvia er første nettselskap med direkte henting.** Token lages på Min side
under «Tilgang til data» → «Opprett token for målerverdier i API». Samme sted
kan du gi selskaper tilgang, og legge til et annet kundeforhold — for
eksempel en samboers. Dekker tokenet flere målepunkter, oppgir du
målepunkt-ID-en i feltet under tokenet; ellers brukes det første.

Tokenet lagres utenfor innstillingene, slik Home Assistant lagrer
innlogginger, og skjemaet viser det aldri tilbake. La feltet stå tomt for å
beholde det som er lagret. Velg «Ingen» som nettselskap for å slette det.

Home Assistant har også en egen Elvia-integrasjon. Den ber om flere år med
historikk ved oppsett, og Elvia avviser forespørselen når kundeforholdet er
yngre enn det — med en 401 som integrasjonen viser som «Authentication
failed», selv om tokenet er riktig. Direkte henting spør bare om inneværende
måned og rammes ikke.

Svikter hentingen, står nettselskapets egen feilmelding i attributtet
`sources`, ordrett.

**Historikken lagres som langtidsstatistikk.** Første gang hentes timene
tilbake til kundeforholdet begynte — tidspunktet står i svaret fra
nettselskapet, så ingenting gjettes — men aldri lenger enn tre år. Etterpå
legges bare nye timer til. Statistikken heter `energistyring:elvia_consumption`
og kan brukes i statistikk-grafer og i energipanelet. Vanlig historikk i Home
Assistant slettes etter ti dager; denne blir stående.

Ferske timer nettselskapet ikke har kvalitetssikret holdes tilbake til de er
det, i opptil sju døgn. Statistikken er en løpende sum, og en rad som er
skrevet kan ikke rettes uten å forskyve alt etter den.

Et nytt nettselskap er én funksjon i `grid_providers.py`: gitt token og
tidsrom, lever timene som (starttid, kWh). Resten er felles.

**Nettselskapet publiserer først dagen etter.** Derfor er dette et samarbeid,
ikke et bytte: nettselskapet eier de avsluttede døgnene, HAN-porten eier det
som skjer nå. Dagens topp — den vakten regner grensen ut fra — fortsetter å
komme fra egen måling.

Overskriving gjelder bare døgn med minst 23 timer. Et halvferdig døgn ser ut
som et lavt døgn, og skal ikke få overskrive en topp som er målt riktig.
Delvise døgn tas inn forsiktig og kan bare heve. Egen måler tas alltid inn
først og nettselskapet sist, så rettingen blir stående fra time til time.

Attributtet `sources` på `sensor.energistyring_effektledd` viser hva hver
kilde leverte sist: tidspunkt, antall døgn lest, ferdige og tatt inn. En
kilde som har sluttet å levere, synes der.

Tjenesten `energistyring.import_history` finnes fortsatt, for engangstilfeller:
en annen sensor, eller en forskyvning som må prøves ut.

```yaml
action: energistyring.import_history
data:
  energy_entity: sensor.cumulative_hourly_active_import_energy_q1_q4
  hour_offset: -1
  replace: false
```

### Når historikken er gal

Mister HA en avlesning, blir den timen null og den neste dobbelt så stor. To
timer slås sammen, og resultatet ser ut som en topp det aldri var. Slike døgn
merkes `suspect`, og listes under `suspect_days` på effektledd-sensoren.

HAs egen statistikk kan ikke skrives om. Men grunnlaget kan rettes med
nettselskapets tall, som er fasit:

```yaml
action: energistyring.set_day_peak
data:
  date: "2026-09-11"
  kwh: 3.588
  hour: 3
```

I motsetning til importen kan denne **senke** en verdi. Arbeidsflyten er:
sensoren flagger døgnet, du slår opp timen i Elhub, og legger inn fasit.

### Prisplanlegging

En bryterlast som skal gå et visst antall timer før en frist, og som ikke bryr
seg om *når*, kan legges i døgnets billigste intervaller. VVB, elbillader,
varmekabler. Et rom kan ikke: det skal holde en temperatur, ikke rekke et
antall timer.

Planlegging er valgfritt i to ledd. Uten en spotprissensor finnes den ikke, og
uten en frist på lasten er den bare en kuttkandidat for vakten — som før.

**Oppsett:** velg spotprissensoren under Innstillinger. Det er Nordpool-sensoren
som bærer attributtene `raw_today` og `raw_tomorrow`. Gi deretter lasten en
frist og et timebehov under **Prisplanlegging** når du legger den til eller
endrer den.

| Felt | Hva det er |
|---|---|
| Frist | `input_number` med klokketimen lasten skal være ferdig til hvert døgn (7 betyr 07), eller `input_datetime` med én bestemt dato og tid. |
| Timer som trengs | `input_number` med antall timer. Legges i de billigste intervallene før fristen. |
| Pristak | `input_number`. Lasten står over dyrere intervaller, selv om den da ikke rekker fristen. 0 betyr intet tak. |
| Av/på | `input_boolean`. Av betyr at planleggeren slipper lasten helt, og du styrer bryteren fritt. |

#### Frist flere døgn fram

Med en `input_datetime` som frist kan lasten ha flere døgn på seg: bilen skal
være ladet til torsdag morgen. Prisene er bare kjent ut morgendagen, så de
billigste timene i hele perioden kan ikke velges på forhånd. Behovet fordeles
i stedet jevnt: hver gang planen regnes, tas den andelen av behovet som
svarer til hvor stor del av tiden fram til fristen som har kjent pris, og
den legges i de billigste av de kjente intervallene.

28 timer over fire døgn blir omtrent sju timer i døgnet. Regnes behovet av en
måling, som ladegraden, retter planen seg selv: lades det mer enn ventet en
natt, blir andelen mindre neste døgn.

Ingen ekstra timer tas fordi de ser billige ut. Det ville krevd en forventning
om prisene senere i perioden. Er fristen passert, tømmes planen til du setter
en ny. Attributtene `deadline` og `planned_hours` på plansensoren viser
fristen og hvor mange timer som er lagt ut nå.

#### Behovet er energi

Planleggeren regner behovet i kWh. «Timer som trengs» ganges med lastens
effekt, og ladegrad og personer gir energi direkte. Timer er det energien
blir til når intervaller skal velges, ikke det som bokføres.

Det lasten alt har fått mot fristen trekkes fra. Med en **energimåler** på
lasten (valgfritt felt, en teller i kWh) er levert det som faktisk gikk
gjennom. En bereder som slår seg av på egen termostat har da ikke levert noe
selv om bryteren står på, og en last som trekker mindre enn merkeeffekten får
gå lenger. Uten måler regnes effekten ganger tiden bryteren har stått på.

Et behov som leses av en måling, som ladegraden, synker av seg selv og
trekkes ikke fra én gang til. Ny frist nullstiller regnskapet.

Planen regner fortsatt med merkeeffekten når den velger intervaller. Trekker
lasten mindre, oppdages det først mens den går, og er de billigste timene de
siste før fristen, rekker den ikke å ta igjen alt. Plansensoren viser
`energy_needed_kwh`, `delivered_kwh` og `metered` per last.

#### Effektbudsjett

Hver last for seg velger de billigste intervallene, og da velger alle de
samme. Berederen og laderen havner oppå hverandre i nattens billigste time,
og vakten må kutte en av dem.

Planleggeren lar dem derfor dele på effekten. Budsjettet er grensen vakten
holder timen under, minus **grunnforbruket** — det romvarmen, matlagingen og
resten ventes å trekke. Det som er igjen er hva de planlagte lastene kan
trekke til sammen i ett intervall.

Grunnforbruket læres, det stilles ikke inn. For hver avsluttet klokketime
tar appen snittet av totalforbruket minus det de planlagte lastene selv
trakk (effektsensoren deres, eller merkeeffekten mens bryteren sto på), og
jevner det inn i en profil med 24 timer. De planlagte lastene holdes utenfor
med vilje: ellers ville berederen som går kl. 04 bli en del av grunnforbruket
kl. 04, og planen ville flyttet seg bort fra sine egne spor.

Profilen følger med på tre–fire døgn, så den finner selv forskjellen på tom
og bebodd hytte. En time må være målt minst tre kvarter for å telle.
`sensor.energistyring_grunnforbruk` viser ventet forbruk denne timen og hele
profilen, og det er derfra den hentes tilbake etter en omstart. Timer som
ennå ikke er lært, bruker tallet «øvrig forbruk før det er lært» under
Vakten.

Lastene tar plass etter tur, og hver velger sine billigste blant
intervallene det fortsatt er plass i. Den med minst tid til overs velger
først: en bereder med frist kl. 06 har få timer å velge blant, en lader med
fire døgn på seg kan flytte seg.

**Fristen går foran budsjettet.** Rekker ikke de ledige intervallene til, tas
de fulle også, og `over_budget_slots` på lasten teller dem. Da er det vakten
som rydder i timen, som før.

Plansensoren viser `budget_kw` (for timen som løper) og `peak_planned_kw`.

#### Behov i stedet for et tall

Timebehovet kan stilles for hånd, men det blir fort stående igjen fra forrige
gang. Settes feltene under **Behovsberegning**, regnes det ut i stedet, av tre
ledd som svarer på hver sin ting:

**Reserven** er energien som vil bli brukt før neste oppvarming, og følger
antall personer. Den trenger ingen sensor, bare et tall for belegget — og det
er den vanlige veien inn.

**Etterslepet** er energien som mangler for å nå settpunktet (SP). Det krever
en målt verdi (MV), og legges til reserven når begge finnes.

**Vedlikeholdet** er et gulv: timene lasten skal gå uansett, også når ingen er
der. Det er ikke et tillegg — er det folk der, er reserven allerede større, og
gulvet binder ikke.

```
timer = maks(vedlikehold, (etterslep_kWh + reserve_kWh) / lastens effekt)
```

Brøken rundes opp til nærmeste kvarter.

For en 200-liters bereder på 1,95 kW med 0,23 kWh per grad og 2 kWh per
person: fire personer gir 8 kWh, altså 4,25 timer — omtrent én time per person
og døgn. Står tanken i tillegg 15 grader for kaldt, legges 3,45 kWh til.

Effekten hentes fra lastens eget anslag; den står der allerede.

**Vedlikeholdet finnes fordi en kald tank er dyrere enn den ser ut.** Står en
bereder helt av mens huset er tomt, må hele oppvarmingen tas ved ankomst — på
samme tid som rommene varmes opp. For en 200-liters tank er det rundt 15 kWh
oppå all romvarmen, altså én stor topp rett i ansiktet på vakten, som da må
kutte noe annet. På et kort besøk rekker vannet dessuten ikke å bli varmt. Et
par timer i døgnet, lagt i de billigste intervallene, koster lite og fjerner
begge problemene. Er MV montert, gjør etterslepet jobben bedre: sett gulvet til
0, så er det borte.

**En sensor som ikke svarer teller ikke som null.** Da utelates etterslepet, og
reserven svarer alene. Uten det ville en død måling sett ut som en iskald tank
og bedt om sju timers oppvarming.

Et rent etterslepsregnestykke ville svart null så snart måltemperaturen er
nådd — også med fire personer som skal dusje. Det er derfor reserven finnes.

**Morgendagens priser kommer først ved 13-tiden.** Fram til da bruker
planleggeren dagens kurve forskjøvet et døgn som stedfortreder. Døgnrytmen er
den samme; det er nivået som flytter seg. En plan lagt før klokka 13 kan derfor
endre seg når de ekte prisene kommer.

**Oppløsningen er ikke antatt noe sted.** Kilden kan levere timer eller
kvarter; planleggeren regner i intervaller og deler på varigheten deres.
Nordpools overgang til kvarter krevde ingen endring.

#### Nettleddet hører med

Spotprisen er ikke det du betaler. Energileddet i nettleia legges på hver
kWh, og det følger klokka: dagsats på hverdager, nattsats om natta og hele
helga. Rangerer planen på ren spotpris, rangerer den mot feil tall.

Så lenge leddet var lite var forskjellen kosmetisk, men den kan snu
rekkefølgen. En dagtime til 1,00 i spot koster 1,46 med dagsats; en
nattetime til 1,10 koster 1,41. Spotprisen peker på dagtimen, regninga på
natta.

Satsene settes under integrasjonens innstillinger, og tar et tall eller
entiteten som holder tallet. Står begge på null, regnes det på ren spotpris.
Leddet er en **regel**, ikke en måling, så det bor her framfor i en kurve noe
annet regner ut — da kan det testes, og satsene skrus opp ved nyttår uten at
noe annet røres.

#### Fastpris

Med en fastprisavtale som Norgespris koster en kWh det samme hele døgnet, og
spotkurven er ikke en pris du betaler. Sett fastprisen under «Nettleie og
strømavtale», så rangerer planen etter fastpris pluss nettledd. Da skiller
bare dag- og nattsatsen intervallene fra hverandre, og ved lik pris går
lasten med en gang: ledig effekt brukes nå i stedet for å stå og vente på et
kvarter som er noen øre billigere på børsen. En frist flere døgn fram
fordeles heller ikke utover; alt legges så tidlig som effektbudsjettet
tillater. Vakten holder fortsatt timen under grensen.

Har avtalen et tak i måneden, oppgis taket og telleren for månedens forbruk.
Over taket regner planen på spotpris igjen. Prisen er et tall i
innstillingene, og endres der når avtalen endres.

En last med egen termostat — berederen — legges motsatt ved lik pris: i de
siste intervallene før fristen, så vannet er varmt når det skal brukes.

#### Hvem vinner

Planleggeren og effektvakta rører de samme bryterne, og de vil ofte motsatt
ting: planleggeren vil ha VVB på i den billige timen, vakten vil ha den av for
å berge effekttrinnet.

De skriver ikke selv. Begge melder inn til `load_resolver.py`, og **nektet
vinner alltid** — også over et bindende ønske om på. Regelen er med vilje ikke
symmetrisk: en last som står på når den ikke skulle, kan løfte timesforbruket
over nettleias trinn og koste en hel måned. En last som står av når den gjerne
skulle vært på, koster forsinket oppvarming. De to feilene er ikke like mye
verdt.

Melder ingen noe, rører ingen lasten. Da styrer eieren fritt.

**Et system utenfor dette laget kan ikke megles med.** Styrer du den samme
bryteren fra Node-RED eller en automasjon som kaller `switch.turn_on` direkte,
er du tilbake til to skrivere på én bryter. Koble fra det andre før du slår på
planlegging for lasten.

#### Planen

`sensor.energistyring_plan` viser hvor mange laster planen vil ha i gang nå, og
per last hva planen ville, hva svaret ble, og hvorfor:

| Attributt | |
|---|---|
| `planned_now` | hva planen ville |
| `desired_now` | hva svaret ble etter at alle lag meldte seg |
| `explanation` | hvorfor, med lagene navngitt |
| `overruled` | lastene der de to er uenige |
| `next_start` | når neste vindu begynner |
| `windows` | planen som sammenhengende vinduer, ikke løse intervaller |

De to første er ikke det samme, og det er grunnen til at sensoren finnes. Ser
du bare at lasten står av, ser det ut som planleggeren ikke virker — mens den
i virkeligheten ble overstyrt av vakten, som gjorde jobben sin.

#### Slått på for hånd

Slår du en planlagt last på selv utenfor planen, får den stå i tre timer eller
til du slår den av igjen. Planen er et forslag til når det er billigst, ikke
et forbud mot varmt vann. Vakten kan fortsatt kutte lasten for å berge timen.
Energien som leveres bokføres som all annen, så planen krymper
tilsvarende. Unntaket er berederen: det du fyller for hånd om ettermiddagen
er tappet igjen til kvelden, så oppvarmingen før fristen står. Er tanken
alt varm, kutter termostaten, og kjøringen koster ingenting.

#### Over en omstart

Levert energi og en kjøring for hånd lagres, og tas opp igjen etter en omstart
eller en endring i innstillingene. Sto lasten på mens Home Assistant var nede,
regnes det måleren har talt i mellomtiden med.

#### Måleren kan ta feil

En økning i energimåleren godtas bare når lasten kan ha trukket den: effekten
ganger tiden bryteren har stått på siden forrige avlesning, med 50 % slakk.
Et større sprang regnes ikke som levert energi.

### Hendelser

Home Assistant husker målinger, men ikke beslutninger. Hva vakten kuttet,
hvor mye en last fikk og hvordan timen endte mot grensen er borte etter ti
døgn. Energistyring sender derfor det den gjør som hendelser med fast form.

Hendelsene går alltid på Home Assistants hendelsesbuss som
`energistyring_event`. Settes et **MQTT-emne** under Hendelser i
innstillingene, sendes de også dit, med typen lagt til sist:
`posaasen/hytta/energistyring/event/hour_closed`. Da venter de i en kø som
lagres, og sendes når MQTT er tilkoblet. Et brudd lager ikke hull, og hytta
merker ikke om mottakeren er borte. Køen holder 2000 hendelser; blir den
full, faller de eldste ut.

Alle hendelser har samme konvolutt:

```json
{
  "id": "3f0c…",
  "type": "hour_closed",
  "ts": "2026-12-31T04:00:02+00:00",
  "instance": "Hytta",
  "version": "1.14.0",
  "data": {}
}
```

`id` er unik, så den som lagrer kan ta imot samme hendelse to ganger uten
skade. Tider er alltid UTC.

| Type | Når | `data` |
|---|---|---|
| `hour_closed` | Hver hele time | `hour_start`, `local_hour`, `kwh`, `limit_kwh`, `limit_reason`, `tested`, `overshoot_kwh`, `loads_kwh` per planlagt last, `baseload_kw`, `outdoor_c`, `states` |
| `guard_action` | Vakten kutter eller slipper | `load`, `entities`, `action` (`av`, `senk`, `slipp`), `reason`, `projected_kwh`, `limit_kwh`, `kw` |
| `load_run` | En planlagt last slår seg av | `load`, `entity`, `started`, `ended`, `minutes`, `kwh`, `metered`, `cause`, `ended_by` |
| `state_changed` | En fulgt entitet endrer seg | `entity`, `old`, `new` |

`hour_closed` bygger på vaktens egen måling av effekten, ikke på
målerregisteret, så timen er den forbruket faktisk skjedde i. `kwh` i
`load_run` er lest av lastens energimåler når den har en (`metered`), ellers
effekten ganger tiden. `cause` og `ended_by` er `plan`, `vakt`, `manuell`
eller `annet`.

**Tilstander som følges** er entitetene du velger selv: hyttestatus, antall
personer, modus per rom. De gir en `state_changed` hver gang de endrer seg,
og står i `states` i hver avsluttet time.

`sensor.energistyring_status` viser under `events` hvor mange hendelser som
er laget og hvor mange som venter. En kø som bare vokser betyr at mottakeren
er borte. Planen sendes ikke som hendelse ennå.

### Resolveren

`resolver.py` gir **én skriver per klimaentitet**. I stedet for at hvert
system skriver rett til termostaten, melder de inn *ønsker*, og resolveren
regner ut ett svar som `writer.py` setter.

`load_resolver.py` gjør det samme for bryterlastene, der lagene er
effektvakta og prisplanleggeren. De to kjenner ikke hverandre; de melder
hver sin vilje, og resolveren avgjør.

To slags ønsker:

- **Vanlige** legges sammen.
- **Bindende** er et tak, og summerer ikke. Energistyringa bruker dette: den ber
  ikke om «to grader ned», den krever «ikke over base minus to». To tak gir
  det laveste, ikke summen, og et lag som vil ha varmere kan ikke oppheve det.

Hvert rom kan gjøre rede for tallet sitt. Det ligger i attributtet `setpoint`
på `sensor.energistyring_status`:

```
21 grunnlinje −3 (energistyring, bindende) = 18
```

`writer.py` holder rede på hvilke rom den har rørt, fordi overgangen tilbake
krever en skriving: når siste lag slipper et rom, må grunnlinja settes én
gang. Uten det ville rommet blitt stående nedkjølt — fella enhver løsning
bygget på scene-snapshot går i.

## Om

Utviklet av Arne-Olaf Posaasen. Bygget i tilknytning til Airlab AS.

Lisensiert under [MIT](LICENSE).
