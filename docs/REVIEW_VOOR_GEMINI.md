# Algoritme, testmethode en resultaten, ter controle door een tweede lezer

Dit document beschrijft stap voor stap wat de code doet en wat de tests hebben opgeleverd,
zodat iemand anders (mens of AI) het kan nalopen op denkfouten en programmeerfouten. Het
beschrijft de code zoals die nu is, niet zoals ze bedoeld was. De algoritmes staan in
hoofdstuk 1 t/m 7, de resultaten in hoofdstuk 8, en waar ik zelf twijfel in hoofdstuk 9.
Hoofdstuk 10 is later toegevoegd: de test van de tweede uitleg ("dagkaart eerst").

Repository: `furkanHisto/crypto-trading-bot`, branch `claude/band-retest-strategy`.
Alle cijfers zijn opnieuw te maken met de opdrachten in `docs/STRATEGIE.md`.

Gevraagd aan de lezer: zoek vooral naar (a) gebruik van informatie uit de toekomst,
(b) te gunstige aannames over het vullen van orders en kosten, (c) fouten in de statistiek
en (d) plekken waar de code afwijkt van deze beschrijving.

| Onderdeel | Bestand |
|---|---|
| Band-retest: signaal, filters, simulatie | `src/bandretest/engine.py` |
| Tops/bodems en weekly zones | `src/bandretest/levels.py` |
| Indicator (EMA 34 / SMA 21) | `src/indicators/mwhalekiller.py` |
| Varianten en de backtest-runner | `scripts/run_bandretest_backtest.py` |
| Controle op vooruitkijken | `scripts/check_no_lookahead.py`, `tests/test_bandretest.py` |
| Controle van de dagstrategie | `scripts/research/verify_trend_breakout_binance.py` |
| Test "zijwaarts overslaan" | `scripts/research/sideways_buckets.py` |
| Blinde test | `scripts/research/blind_test.py` |
| Dagkaart-eerst strategie (hoofdstuk 10) | `scripts/research/daily_band_strategy.py` |

## 1. Data

- Bron: het publieke archief van Binance USDT-M perpetual futures (data.binance.vision),
  candles 5m, 15m, 1h, 4h, 1d en de funding-historie, 2020-01-01 t/m 2026-12-05.
- Weekcandles worden zelf gemaakt uit dagcandles (maandag 00:00 UTC, alleen hele weken).
- De bot is bedoeld voor BloFin; Binance-prijzen zijn een benadering daarvan.
- Munten band-retest: BTC, ETH, SOL, XRP, BNB, ZEC (ontwikkeling) en ADA, DOGE, LINK,
  LTC, AVAX, DOT, BCH, TRX (alleen als controle gebruikt).

## 2. Indicator

Op de slotkoersen van elke timeframe: `EMA34` en `SMA21`. De band is het gebied
daartussen: `upper = max(EMA34, SMA21)`, `lower = min(EMA34, SMA21)`.

## 3. Band-retest, geteste versie `fc_two_step_touch_flip_sl2%`

Draait apart per munt en per instap-timeframe (15m, 1h, 4h). Per munt en timeframe is er
hooguit één positie tegelijk. De drie timeframes weten niets van elkaar.

Afwijkingen van de standaardinstellingen: `breakout_mode="full_candle"`,
`sl_min_pct = sl_max_pct = 0.02`, `two_step=True`, `zone_touch=True`,
`zone_flip_filter=True`. Verder: `retest_window=12`, `max_retests=3`, `min_rr=1.0`,
`be_trigger_r=1.0`, `sl_buffer_pct=0.001`, `zone_near_pct=0.02`.

Geteste afgeleiden van deze versie: `trend_filter_1d=True` (alleen long als de laatste
gesloten dagcandle boven de 1d-band sloot, alleen short eronder) en `min_retest_no=2`
(de eerste retest wordt geteld maar niet gehandeld; instap pas bij de tweede).

### 3.1 Doorbraak (beoordeeld op het slot van candle `j`)

```
s = +1 als close[j] > upper[j];  -1 als close[j] < lower[j];  anders 0
als s tegengesteld is aan de huidige kant:      # slot aan de verkeerde kant
    setup vervalt, kant = "onbevestigd"
b = +1 als low[j]  > upper[j]      # hele candle, met wicks, boven de band
    -1 als high[j] < lower[j]      # hele candle onder de band
     0 anders
als b != 0 en b != huidige kant:
    als er al een eerdere kant bekend was:
        nieuwe setup in richting b; retests = 0; laatste_event = j
    kant = b
```

De allereerste kant na het opstarten geeft geen setup. Een candle die in één keer door
de band gaat is dus geen doorbraak; de eerste hele candle erna wel.

### 3.2 Retest en instap (binnen candle `j`, vóórdat die sluit)

```
als setup actief en (j - laatste_event) > 12:  setup vervalt
lim = upper[j-1] bij long, lower[j-1] bij short      # bandwaarde van de VORIGE candle
geraakt = low[j] <= lim (long)  of  high[j] >= lim (short)
als geraakt:
    als "armed":                 # er zat minstens één candle tussen die de band niet raakte
        armed = False; retests += 1; laatste_event = j
        als retests <= 3:
            zoek de eerste 5m-candle q binnen candle j met low[q] <= lim (long)
            fill = min(open[q], lim) bij long,  max(open[q], lim) bij short
            als er nog een positie loopt op deze munt/timeframe: overslaan
            anders: filters en doel bepalen (3.3), dan simuleren (3.4)
anders:
    armed = True
```

De instap is een limietorder op de dichtstbijzijnde rand van de band. Hij geldt als
gevuld zodra een 5m-candle de prijs aanraakt.

### 3.3 Stop, filters en doel (alleen met candles die vóór de open van candle `j` gesloten zijn)

1. **Stop**: verre rand van de band ∓ 0,1%, daarna begrensd op minimaal én maximaal 2%
   van de instap. In deze versie is de stop dus altijd precies 2% van de instap. `1R` =
   die afstand.
2. **Hogere-timeframe-filter**: geen trade als de instapprijs binnen de band ligt van de
   laatste gesloten candle van de filter-timeframe (4h voor 15m en 1h; 1d voor 4h).
3. **Weekly zones** (hoofdstuk 4). Geen long als het midden van een zone 0–2% boven de
   instap ligt; geen short als het 0–2% eronder ligt.
4. **Gebroken zone**: geen long in of binnen 2% rond een zone zolang de laatste gesloten
   4h-candle onder die zone sloot; geen short zolang die erboven sloot.
5. **Doel** = dichtstbijzijnde obstakel in de richting van de trade uit: de bandrand van
   hogere timeframes (1h: 4h en 1d), ongebroken tops/bodems op 4h en 1d, en de rand van
   weekly zones. Geen obstakel: geen vast doel.
6. Ligt het doel dichterbij dan 1R: trade overslaan.

### 3.4 Uitstappen in twee stappen (gesimuleerd op 5m-candles)

De positie bestaat uit twee helften met elk een eigen stop; beide beginnen op de stop
uit 3.3.

```
voor elke 5m-candle q vanaf de vul-candle:
    1. stop geraakt (low <= stop bij long)?  -> die helft sluit
         prijs = stop;  als de candle al voorbij de stop opent: de open (slechter)
    2. op de vul-candle zelf wordt verder niets gecontroleerd (alleen de stop kan afgaan)
    3. eerste helft: doel geraakt (high >= doel)? -> sluit op het doel
    4. prijs raakt +1R, of de eerste helft is op het doel gesloten:
         beide stops gaan naar de instapprijs (alleen als dat gunstiger is)
aan het einde van elke instap-candle k, zodra break-even actief is:
    krap  = verre bandrand van candle k ∓ 0,1%
    eerste helft: stop = krap, als dat gunstiger is
    tweede helft: stop = de RUIMSTE van krap en de verre bandrand van de laatste gesloten
                  candle van de filter-timeframe, als dat gunstiger is
einde van de data: wat nog open staat sluit op de laatste slotkoers ("EOD")
```

Stops schuiven alleen in het voordeel van de trade. Binnen één 5m-candle geldt altijd:
eerst de stop, dan het doel.

### 3.5 Kosten en resultaat

- Limietinstap en doel: maker 0,02%. Stop en marktorders: taker 0,06% plus 0,03% slippage.
- Funding: som van de funding-rates tussen instap en uitstap × instapprijs; een long
  betaalt bij positieve funding.
- `R_netto = (bruto winst − fees − slippage + funding) / stopafstand`.

## 4. Weekly zones (`levels.py`)

- **Pivot-zones**: een weekly top/bodem is een week die strikt hoger/lager is dan de 3
  weken ervoor en minstens zo hoog/laag als de 3 weken erna. Hij telt pas mee na het slot
  van die derde week. Pivots binnen 2% van elkaar vormen een cluster; vanaf 2 pivots is
  het een zone (laagste tot hoogste prijs, ± 0,5%). Deze zones vervallen nooit.
- **Aanraak-zones**: twee weekly lows (of twee highs) binnen 0,25% van elkaar, 4 tot 52
  weken uit elkaar. Zichtbaar vanaf het slot van de tweede week, vervalt 26 weken na de
  laatste aanraking.
- **Tops/bodems 4h en 1d** (alleen als doel): 10 respectievelijk 5 candles aan elke kant;
  ze vervallen zodra een latere candle er voorbij sluit.
- Handmatige niveaus uit `config/levels.yaml` worden in de backtest niet gebruikt.

## 5. Testmethode band-retest

- Ontwikkeling op 6 munten, 2020–2024. 2025–2026 is één keer gebruikt voor de vooraf
  vastgelegde versie, en daarna nog één keer voor de trendfilter.
- De 8 andere munten zijn alleen als controle gebruikt.
- In totaal zijn ongeveer 80 varianten op dezelfde ontwikkeldata geprobeerd.
- Foutmarge in de tabellen: `1,96 × standaardafwijking / √aantal` (zie 9.1).
- Controle op vooruitkijken: dezelfde run op volledige data en op data die op een datum
  is afgekapt; alle trades die vóór die datum sloten moeten identiek zijn (18 runs gelijk,
  plus 6 testgevallen in `tests/test_bandretest.py`).

Uitkomst: geen aangetoond voordeel (1h: +0,06 R ± 0,09 op de ontwikkeldata, +0,03 R ±
0,13 op 2025–2026, −0,02 R ± 0,06 op de 8 andere munten).

## 6. Controle van de dagstrategie (`verify_trend_breakout_binance.py`)

Los van `src/strategy/trend_breakout.py` opnieuw geschreven. Per munt, op dagcandles:

```
ATR14  = Wilder-gemiddelde van de true range (ewm alpha = 1/14)
EMA200 = ewm span 200 op de slotkoers
op het slot van dag i, als er geen positie is:
    LONG  als close[i] > hoogste high van dag i-40 t/m i-1  en close[i] > EMA200[i]
    SHORT als close[i] < laagste low van dag i-40 t/m i-1   en close[i] < EMA200[i]
    stop   = close[i] ∓ 3 × ATR14[i]
    instap = open[i+1], met 0,03% slippage in het nadeel
    overslaan als de stopafstand kleiner is dan 0,5% van de instap
elke dag b vanaf i+1:
    als low[b] <= stop (long): uitstap op min(open[b], stop); op de instapdag op de stop
    anders, na het slot: stop = max(stop, laagste low van de laatste 20 dagen t/m b)
de dag na de uitstap wordt weer naar een nieuw signaal gezocht
```

Kosten: 0,06% taker en 0,03% slippage per kant, echte funding. Trades die aan het eind
nog open staan tellen mee tegen de laatste slotkoers en worden ook apart gemeld.

Munten: de 7 uit `SPEC.md`, 7 andere grote munten, en 65 overige munten die Binance in
2020 als future had (ook munten die later zijn geschrapt; die stoppen op hun laatste dag).

Rekeningcurve: elke trade riskeert een vast percentage van de rekeningwaarde op de dag
ervoor (inclusief open winst/verlies); open trades worden elke dag op de slotkoers
gewaardeerd.

## 7. Test "zijwaarts overslaan" en de blinde test

- `sideways_buckets.py`: neemt de bestaande trades uit hoofdstuk 3, berekent per trade zes
  maten op de laatste gesloten candle vóór de instap (48 candles terug: aantal wissels van
  kant, efficiëntie, ADX 14, helling van de band, aandeel slotkoersen in de band, range in
  ATR), verdeelt de trades in drie gelijke groepen met grenzen van de 6 ontwikkelmunten, en
  past dezelfde grenzen toe op de 8 andere munten.
- `blind_test.py`: trekt met een vaste seed 100 van de 1h-trades (14 munten, 2020–2026)
  en tekent elke trade tot aan de instap: alle gesloten 1h- en 4h-candles vóór de vulling,
  plus van de vul-candle alleen de open en de vulprijs. Munt, datum en prijs zijn verborgen.
  Ronde 2 trekt 100 andere trades en toont 15m, 1h, 4h, 1d en 1w apart, elk met de
  candle die op het instapmoment nog loopt (opgebouwd uit 5m-candles tot aan de vulling).
- De eigenaar van de strategie koos per grafiek "nemen" of "skippen". De uitkomst van een
  trade is het resultaat van de bot-simulatie uit 3.4 (R na kosten); "winnend" = boven nul.
- Los van de uitstapregels is ook gemeten of de prijs na de instap eerst +1R, +2R of +3R
  haalt of eerst de stop (5m-candles, tot 30 dagen, stop gaat voor bij dezelfde candle).
- Nabootsen van de keuzes: per trade zijn kenmerken berekend op de laatste gesloten
  candle vóór de instap (o.a. breedte van de 4h-band in ATR, efficiëntie en aantal wissels
  op 4h, helling van de band, richting). Een logistische regressie op die kenmerken
  voorspelt de keuzes; het model is daarna toegepast op alle 1h-trades van hoofdstuk 3.

## 8. Resultaten

R = resultaat als veelvoud van het risico per trade, na kosten en funding. ± is de marge
uit hoofdstuk 5 (zie 9.1 voor de beperking). Tussen haakjes het aantal trades.

### 8.1 Band-retest op de ontwikkeldata (6 munten, 2020–2024), gemiddelde R per trade

| Versie | 15m | 1h | 4h |
|---|---|---|---|
| Basis: stop 0,1% voorbij de band (max 1%), doel = eerste obstakel | −0,44 (59.095) | −0,29 (14.517) | −0,23 (3.963) |
| Vaste stop 2% | −0,04 | −0,02 | −0,03 |
| Instap op candle-slot, stop 2% | −0,08 | −0,07 | −0,04 |
| Doorbraak = hele candle voorbij de band, stop 2% | −0,02 | −0,00 | −0,07 |
| Idem, alles eruit op 1R | −0,03 | −0,03 | −0,08 |
| Idem, uitstappen in twee stappen | −0,03 | +0,05 | −0,02 |
| Idem + extra weekly zones + gebroken-zone-regel (hoofdversie, hoofdstuk 3) | −0,02 | +0,06 | +0,01 |
| Hoofdversie met trailing achter swings in plaats van de band | −0,05 | −0,01 | +0,02 |
| Hoofdversie + trendfilter 1d | +0,01 | +0,16 | +0,05 |
| Hoofdversie, alleen tweede retest | −0,01 | +0,02 | +0,16 |

- Vóór kosten ligt de basis op +0,01 tot +0,04 R; de kosten zijn 0,24 tot 0,47 R omdat
  de stop zo dicht bij de instap ligt.
- Raster met vaste stop en vast doel (18 combinaties, stop 1/2/3%, doel 0,5R tot 5R): het
  winstpercentage ligt overal binnen 1 à 2 procentpunt van wat nodig is om op nul te
  eindigen (bijvoorbeeld stop 2%, doel 2%: 49,9% wint, 50,0% nodig).
- Losse controle: na een retest haalt de prijs +1% vóór −1% in 50 tot 52% van de gevallen.

### 8.2 Hoofdversie en twee afgeleiden op drie datasets

| Data | Timeframe | Hoofdversie | + trendfilter 1d | Alleen tweede retest |
|---|---|---|---|---|
| 6 munten, 2020–2024 | 15m | −0,02 (4.905) | +0,01 | −0,01 ± 0,08 (2.634) |
| | 1h | +0,06 ± 0,09 (2.459) | +0,16 ± 0,14 | +0,02 ± 0,13 (972) |
| | 4h | +0,01 ± 0,16 (1.094) | +0,05 | +0,16 ± 0,28 (383) |
| 6 munten, 2025–2026 | 15m | −0,01 ± 0,08 (1.351) | +0,04 | 0,00 ± 0,11 (749) |
| | 1h | +0,03 ± 0,13 (650) | +0,04 ± 0,18 | −0,19 ± 0,14 (244) |
| | 4h | +0,14 ± 0,34 (342) | +0,31 ± 0,53 | −0,33 ± 0,19 (115) |
| 8 andere munten, 2020–2026 | 15m | −0,07 ± 0,04 (9.350) | −0,05 | −0,07 ± 0,06 (4.884) |
| | 1h | −0,02 ± 0,06 (4.551) | +0,01 ± 0,08 | 0,00 ± 0,11 (1.683) |
| | 4h | +0,06 ± 0,15 (2.033) | +0,19 ± 0,26 | +0,14 ± 0,16 (688) |

- Hoofdversie op 2025–2026, 4h: ZEC levert +68 R, de andere vijf munten samen −19 R.
- Zonder de beste 1% van de trades is de hoofdversie op de 6 munten negatief: 1h 2020–2024
  −0,11 R; 2025–2026 −0,09 / −0,08 / −0,10 R (15m / 1h / 4h).
- Conclusie: geen aangetoond voordeel; de trendfilter en de tweede-retest-regel houden
  niet stand buiten de data waarop ze er goed uitzagen.

### 8.3 Zijwaarts overslaan

Zes maten × drie timeframes waarop de maat is berekend × drie instap-timeframes, grenzen
van de 6 munten toegepast op de 8 andere. Geen enkele maat laat op beide sets zien dat
trades in een zijwaartse markt slechter zijn. Voorbeeld 1h, ADX 14 op 1h, van meest naar
minst zijwaarts: 6 munten +0,16 / +0,02 / 0,00; 8 andere +0,09 / −0,14 / −0,01.

### 8.4 Blinde test (150 handmatige keuzes)

| | Nemen | Skippen |
|---|---|---|
| Ronde 1 (1h en 4h zichtbaar, 100 trades) | −0,14 R (46), 26% winnend | −0,15 R (54), 39% winnend |
| Ronde 2 (vijf timeframes, 50 trades) | +0,07 R (21), 38% winnend | +0,31 R (29), 38% winnend |
| Samen | −0,07 R ± 0,39 (67) | +0,01 R ± 0,35 (83) |
| Prijs haalt eerst +1R / +2R / +3R (samen) | 52% / 30% / 23% | 52% / 30% / 25% |

- Permutatietest op het verschil in gemiddelde R (beide rondes): kans op toeval 77%.
- Afloop van de 67 genomen trades: 32 stop (−1,06 R), 25 rond de instap (+0,08 R),
  10 op de meeschuivende stop (+2,69 R). Van de 83 overgeslagen: 40 / 23 / 20.
- Nabootsmodel ronde 1 (kenmerken: long, helling 1h-band over 96 candles in de richting
  van de trade, beweging en helling op 4h): 74% van de keuzes goed in kruisvalidatie. Op
  7.627 1h-trades: "nemen" +0,07 R ± 0,08 (3.575), "skippen" −0,04 R ± 0,05 (4.052);
  alle longs +0,06 R, alle shorts −0,05 R.
- Nabootsmodel ronde 2 (breedte 4h-band, efficiëntie 4h, wissels 4h): 80% goed. Op 7.611
  1h-trades: "nemen" +0,03 R ± 0,08 (2.568), "skippen" 0,00 R ± 0,06 (5.043); per dataset
  +0,15 / −0,14 / −0,01 tegen +0,01 / +0,10 / −0,02.

### 8.5 Dagstrategie `trend_breakout_v1` (Donchian 40, EMA 200, stop 3 × ATR, uitstap 20 dagen)

| Munten | Periode | Trades | Gemiddeld | ± (hoofdstuk 5) | Hele maanden opnieuw getrokken |
|---|---|---|---|---|---|
| 7 uit de spec | 2023-12 t/m 2026-12 | 111 | +0,55 R | 0,48 | |
| 7 uit de spec | 2020 t/m 2023-11 | 127 | +1,36 R | 1,34 | |
| 7 andere grote munten | 2023-12 t/m 2026-12 | 111 | +0,77 R | 0,87 | |
| 7 andere grote munten | 2020 t/m 2023-11 | 127 | +0,24 R | 0,43 | |
| Deze 14 samen | 2020 t/m 2026-12 | 476 | +0,73 R | 0,44 | +0,23 tot +1,35 |
| 65 overige munten uit 2020 | 2020 t/m 2026-12 | 1.821 | +0,15 R | 0,10 | −0,03 tot +0,33 |
| Alle 79 | 2020 t/m 2026-12 | 2.297 | +0,27 R | 0,12 | +0,06 tot +0,51 |
| Alle 79 | 2022 t/m 2026-12 | 1.857 | +0,16 R | 0,09 | −0,04 tot +0,34 |
| Alle 79, alleen long | 2020 t/m 2026-12 | 929 | +0,54 R | 0,29 | +0,07 tot +1,09 |
| Alle 79, alleen short | 2020 t/m 2026-12 | 1.368 | +0,08 R | 0,05 | −0,11 tot +0,28 |

- `SPEC.md` meldt +0,59 R over 115 trades op OKX-data voor de eerste regel; de herbouw
  geeft +0,55 R over 111 trades.
- Afgekapt op 2024-07-01 zijn alle 290 eerder gesloten trades identiek.
- Buurwaarden (N = 20, 30, 40, 55, 80; stop 2, 3, 4 × ATR), alle 14 munten: +0,23 tot
  +1,16 R, oplopend met N.
- Per jaar, alle 79 munten: 2020 +3,13; 2021 +0,30; 2022 +0,06; 2023 0,00; 2024 +0,22;
  2025 +0,13; 2026 +0,45.
- De beste 1% van de trades (22 stuks) levert 84% van de totale winst.

| Rekeningcurve (munten, risico per trade) | Per jaar | Grootste terugval |
|---|---|---|
| 14 munten, 1% | +49% | 51% (mei 2021 – nov 2024) |
| 14 munten, 0,5% | +26% | 32% |
| 79 munten, 0,25% | +20% | 42% (sep 2021 – mrt 2024) |
| 65 overige munten, 0,2% | +7% | 30% |
| Bitcoin kopen en vasthouden | +27% | 77% |

## 9. Punten waar ik zelf een fout of zwakte vermoed

1. **Foutmarges te smal.** De formule in hoofdstuk 5 neemt aan dat trades onafhankelijk
   zijn. Trades op verschillende munten in dezelfde periode winnen en verliezen samen.
   Voor de dagstrategie is dit nagerekend door hele maanden opnieuw te trekken: het
   95%-interval wordt dan voor alle 79 munten +0,06 tot +0,51 R, voor de 65 niet-gekozen
   munten −0,03 tot +0,33 R en vanaf 2022 −0,04 tot +0,34 R. Voor de band-retest is dit
   niet nagerekend; daar was de uitkomst al niet van nul te onderscheiden.
2. **Limietorder gevuld bij aanraking.** In het echt wordt een limietorder die precies op
   de prijs ligt lang niet altijd gevuld als de prijs alleen aantikt en omdraait. Dat zijn
   juist de beste trades; trades waar de prijs doorheen schiet worden altijd gevuld. De
   backtest is hier waarschijnlijk te gunstig.
3. **Break-even binnen één 5m-candle.** De stop gaat naar de instap in de candle waarin
   +1R wordt geraakt, maar wordt pas vanaf de volgende 5m-candle gecontroleerd.
4. **Stop altijd precies 2%.** Door `sl_min_pct = sl_max_pct` speelt de band geen rol meer
   in de stop. Is dat nog de strategie zoals bedoeld?
5. **Drie timeframes los van elkaar.** Op één munt kunnen tegelijk een 15m-, 1h- en
   4h-positie open staan; de resultaten per timeframe zijn dus niet zomaar op te tellen.
6. **Weekly zones zijn mijn invulling** van "zones op de weekgrafiek". Ze zijn afgestemd
   op één voorbeeld (ETH rond 1600).
7. **Veel varianten op dezelfde data.** Met ongeveer 80 pogingen is de beste uitkomst op
   de ontwikkeldata per definitie geflatteerd.
8. **Dagstrategie, keuze van munten.** Munten die na 2020 zijn genoteerd doen niet mee.
   Bij geschrapte munten sluit de laatste trade op de laatste slotkoers.
9. **Dagstrategie, details.** Funding wordt bij een stop tot het midden van de dag
   gerekend. EMA en ATR starten vanaf de eerste candle (TradingView start met een gewoon
   gemiddelde). Op de dag van een uitstap wordt geen nieuw signaal genomen.
10. **Rekeningcurve.** Geen controle op margin of maximale hefboom; kosten en funding
    tellen pas mee bij de uitstap.
11. **Zijwaarts-test.** Trades zijn achteraf gesorteerd; de backtest is niet opnieuw
    gedraaid met het filter, dus het effect van vrijgekomen posities is niet gemeten.
12. **Binance in plaats van BloFin.** Prijzen, funding en uitschieters kunnen verschillen.
13. **Blinde test.** 150 keuzes is weinig (marge ± 0,4 R). De uitkomst hangt af van de
    uitstapregels van de bot, niet van hoe de eigenaar zelf een trade zou beheren. In
    ronde 1 waren alleen 1h en 4h te zien.
14. **Nabootsmodel.** De kenmerken zijn gekozen nadat ik had gezien welke het sterkst met
    de keuzes samenhingen, op 100 respectievelijk 50 voorbeelden. De modellen van ronde 1
    en ronde 2 gebruiken andere kenmerken; de keuzes zelf waren dus niet stabiel.
15. **Losse analyses buiten de repo.** Het scoren van de keuzes zit in `blind_test.py`;
    de analyse van de kenmerken en het nabootsmodel zijn losse scripts die niet zijn
    ingecheckt.

## 10. Dagkaart-eerst strategie (`strat_2.docx`), toegevoegd op 2026-12-07

De eigenaar heeft een tweede uitleg geschreven met de dagkaart voorop. De resultaten
staan volledig in `docs/STRATEGIE.md`, sectie "Dagkaart eerst". Hier staat wat de code doet.

### 10.1 Wijziging in de simulator

`run_stream` accepteert nu ook `"1d"` en `"5m"` als instap-timeframe. Voor `"1d"`: doelen
zijn de weekband, dagtoppen/-bodems (geen 4h-toppen) en weekzones; de filter-timeframe en
de meelopende helft gebruiken de weekband; de regel "gebroken zone" kijkt naar het laatste
dagslot. Alles blijft op 5m-candles afgehandeld met de regels uit 3.2–3.5. Controle op
vooruitkijken: ETH afgekapt op 2024-07-01 geeft 57 identieke trades.

### 10.2 Retest op de dagband (`daily`)

`Params(breakout_mode="close", sl_min_pct=0.02, sl_max_pct=0.10, htf_inside_filter=False,
zone_touch=True, two_step=True)`. Daarnaast een "kale" reeks: zelfde instap, vaste stop
(achter de band, 3% of 5%), vast doel (1R, 2R, 3R), geen break-even, geen filters.

### 10.3 Scherpe doorbraak (`sharp`)

Per dag: `s = +1` als slot > bovenrand, `−1` als slot < onderrand, anders 0. Scherp omhoog
op dag `i` als `s[i] = +1` en `s[i−1] = −1` of `s[i−2] = −1` (omlaag gespiegeld). Bestaande
trades van de hoofdversie (5m, 15m, 1h, 4h) worden achteraf gemerkt: instap binnen 3 of 7
dagen na het slot van zo'n dag, en zelfde richting of niet. Er is geen nieuwe backtest met
alleen deze trades gedraaid.

### 10.4 Lokale toppen en bodems (`pivots`)

`find_pivots` op 1d (5 candles links en rechts) en 1w (3). Een niveau geldt vanaf het slot
van de bevestigende candle tot het slot van de eerste candle die erdoorheen sluit. Instap
op de eerste 5m-candle die het niveau raakt. "fade": limietorder tegen de beweging in.
"break": stoporder met de beweging mee (taker + slippage). Stop 0,5 of 1 × ATR14 van de
laatst gesloten dag, vast doel 1R/2R/3R, stop vóór doel binnen één candle, geen doel op de
vulcandle. Op de vulcandle telt de stop van "fade" zodra de candle hem raakt; bij "break"
alleen als de candle erdoorheen sluit (de candle komt daar van de stopkant). Controle:
winstkans fade + winstkans break + beide verliezen = 100% (41% + 56% + 3%).

### 10.5 Zwakke punten van deze test

16. **Stop, doel en positiegrootte staan niet in de uitleg.** Ze zijn door mij ingevuld. De
    uitkomst van 10.2 hangt bijna geheel aan de meelopende helft achter de weekband.
17. **De 65 controlemunten zijn op 15m-candles afgehandeld** (via `load_coarse`, die de
    15m-candles op de plek van de 5m-candles zet). Uitstaptijden wijken daardoor tot 10
    minuten af; funding over die minuten kan één betaling verschillen.
18. **Toppen/bodems: overlappende trades.** Meerdere niveaus kunnen op hetzelfde moment
    geraakt worden en tellen dan als aparte trades. Met één trade per munt, dag en richting
    is de uitkomst vrijwel gelijk (doorbreken +0,14 R en +0,06 R).
19. **"Doorbreken" is achteraf bedacht** als spiegelbeeld van de geteste regel, na het
    zien van het verlies van "terugkaatsen". Stoporders op een bekend niveau kunnen in het
    echt meer slippage krijgen dan de aangenomen 0,03%.
20. **De scherpe-doorbraak-test is een sortering achteraf**, met vensters (3 en 7 dagen)
    die ik zelf heb gekozen.
21. **Dode perioden.** Twee van de 65 munten (CTK, CVC) hebben een lange vlakke periode in
    de data; niveaus met een dag-ATR onder 0,5% van de prijs worden overgeslagen.
22. **Ontbrekende dagen in de brondata (gevonden op 2026-12-07).** De maandbestanden van
    het Binance-archief missen voor 30 munten 26–28 februari en 1–2 april 2022. Alle
    resultaten in hoofdstuk 8 zijn daarmee berekend. Op herstelde data blijft de
    dagstrategie gelijk (2.297 trades, +0,27 R) en verschuift de band-retest hooguit
    0,02 R per timeframe. De downloader vult zulke gaten nu aan (`fill_gaps`).

## 11. Papieren test van de dagstrategie (gestart 2026-12-08)

`src/trendpaper/replay.py` en `scripts/run_trend_paper.py`. Geen opgeslagen toestand:
elke run haalt de dagcandles opnieuw op, speelt de regels na vanaf de startdatum en
schrijft `paper/trend_breakout/STATUS.md`, `trades.csv` en `positions.csv` opnieuw.
Controle: met startdatum nul geeft deze code op alle 79 munten dezelfde 2.297 trades als
`verify_trend_breakout_binance.py` (instapmoment, richting, reden en resultaat tot op
1e-12). Positiegrootte: 0,5% van de gerealiseerde rekening op het moment van instap.
Zwakke punten: koersen komen 8 tot 12 uur na het dagslot beschikbaar, dus de instap op de
openingskoers is voor een mens niet meer haalbaar op het moment dat het signaal bekend
is; funding van de lopende maand telt als nul tot het maandbestand verschijnt; de 26
munten zijn op omzet van vandaag gekozen uit de 79 geteste munten.

## 12. Tweede ronde dagkaart: BTC, score per trade (toegevoegd op 2026-12-07)

Code: `scripts/research/btc_setup_score.py` (`run`, `report`, `swings`, `swings-report`) en
`scripts/research/plot_setup_examples.py`. Uitkomsten: `docs/STRATEGIE.md`, hoofdstuk
"Tweede ronde dagkaart".

### 12.1 Wijzigingen in de simulator

* `Params.retest_window = 0` schakelt de limiet uit (`engine.py`, hoofdlus).
* `run_stream(..., gate=...)`: per instapcandle de enige richting die geopend mag worden.
  De controle staat in `open_trade` en gebruikt de waarde op de beslis-candle. Een
  geweigerde retest telt wel mee in het aantal retests.
* Elke trade krijgt `break_ns`: de sluittijd van de doorbraakcandle van zijn opzet.
* `levels.find_swings`: toppen en bodems op grootte (close minstens `k` ATR van het
  uiterste vandaan), zichtbaar vanaf het slot van de bevestigende candle.
* Controle: de hoofdversie geeft op 15m, 1h en 4h exact dezelfde trades en R-som als voor
  de wijziging (15.630 / 7.665 / 3.457 trades). Tests: 129 geslaagd.

### 12.2 Hoe de poort ("gate") is gebouwd

`build_gates`: laatste gesloten dagcandle per instapcandle; laatste doorbraak in één
candle daarvoor; open als die minder dan 5 dagen oud is en de laatste dagclose buiten de
band nog aan die kant ligt. Variant "vanaf het moment zelf": op elke 5m-close wordt de
dagband van gisteren bijgewerkt met de actuele prijs (EMA: `e + 2/35·(p − e)`, SMA:
`s + (p − c[−21])/21`); de poort gaat open bij de eerste 5m-close voorbij die band terwijl
gisteren aan de andere kant sloot, en bij "groot" bovendien pas als het dagbereik tot dan
toe ≥ 1,5 ATR van gisteren is.

### 12.3 Zwakke punten van deze test

23. BTC alleen: 80 dagtrades, 25 grote doorbraken in één candle. De 13 andere munten zijn
    als controle gebruikt; het BTC-resultaat op 5m komt daar niet terug.
24. De vensterlengte (5 dagen) en de drempel (1,5 ATR) zijn vooraf gekozen op basis van de
    foto's van de gebruiker, niet geoptimaliseerd, maar ook niet op gevoeligheid getest.
    De eerdere test gebruikte 7 dagen en "1 of 2 candles".
25. De acht scorepunten wegen gelijk. Een geleerd gewicht per punt is bewust niet
    geprobeerd (overfitting op 2.500 BTC-trades); het is wel de voor de hand liggende
    volgende stap en zou op de controlemunten gevalideerd moeten worden.
26. Scorepunt "top of bodem achter de instap" gebruikt zigzag-niveaus van het laatste jaar,
    ook als ze al gebroken zijn; een andere definitie kan iets anders geven.
27. "Winnend" is r_net > 0. Door de stop op instapprijs en de uitstap in twee stappen zijn
    veel winnende trades klein (+0,1 tot +0,5 R).
28. De top/bodem-test gebruikt vaste doelen in R, geen bekende zones als doel.
29. Vierde testronde op dezelfde data: de kans op een toevalstreffer neemt toe.

## 13. Uitstapvarianten (toegevoegd op 2026-12-07)

Code: `scripts/research/exit_variants.py`; uitkomsten in `docs/STRATEGIE.md`, hoofdstuk
"Uitstappen". Twee nieuwe parameters in `simulate_two_step`: `runner_lock` (stop van de
tweede helft naar een deel van de afstand instap–doel zodra de eerste helft op het doel is
gesloten; geldt vanaf de volgende 5m-candle) en `runner_trail="tight"` (tweede helft volgt
de band van de instap-timeframe). Bestaande varianten geven exact dezelfde trades.

Zwakke punten:

30. De varianten hebben niet exact dezelfde trades: er is één positie tegelijk per
    timeframe, dus een trade die korter duurt laat meer nieuwe trades toe. De gemiddelden
    per trade zijn daardoor niet volledig gepaard.
31. "Vast doel 2 R" laat trades zonder bekend doel ook op 2 R sluiten; bij de andere
    varianten lopen die door op de meeschuivende stop.
32. Het beste cijfer (5m na dagdoorbraak, vast 2 R, BTC + ETH: +0,21 R) is gekozen uit
    5 varianten × 6 opzetten en komt bij de 12 andere munten niet terug (+0,02 R).

## 14. Filters, doelniveaus en "echt grote" doorbraak (toegevoegd op 2026-12-07)

Code: `scripts/research/filter_check.py`, `scripts/research/big_break.py`; uitkomsten in
`docs/STRATEGIE.md`, hoofdstuk "Handelt de bot wel zoals bedoeld?".

Nieuw in de simulator: `target_levels` ("all" = zoals het was; "day" = alleen onverbroken
toppen/bodems van de dagkaart; "swing" = alleen zigzag-toppen/bodems van de dagkaart met
`swing_atr_k` ATR, via `find_swings`) en `wilder_atr` in `levels.py`. Bestaande varianten
geven exact dezelfde trades. Nieuw in `btc_setup_score.py`: `DayCtx.big` / `big_move` en de
poorten `close_big` / `intra_big` (grens = max van het 95e percentiel van de dagbody's van
de laatste 365 dagen en 1,5 × ATR14, beide bekend vóór de dag begint).

Zwakke punten:

33. Zesde testronde op dezelfde data. `swing_doel` en de "grote doorbraak" zijn bedacht na
    het bekijken van één voorbeeld (BTC, sep 2026) en twee foto's van de gebruiker; de
    drempels 5% en 1,5 ATR zijn zo gekozen dat die twee foto's erin vallen.
34. "Grote doorbraak": BTC 16 en ETH 10 gebeurtenissen in zeven jaar; meerdere trades per
    gebeurtenis hangen samen. Bij 12 andere munten is het effect nul.
35. De automatische weekzones liggen erg dicht op elkaar (BTC: 12 zones tussen 60.000 en
    100.000 op 9 sep 2026). Dat is waarschijnlijk meer dan een mens zou tekenen; de
    zone-filter en het "dichtste doel" hangen daar sterk van af.
36. `swing_doel` op 1d: winstpercentage 21–24%, de 5 beste trades zijn 630 van de 987 R.

## 15. Instap in het midden van de band, stop die de prijs volgt (toegevoegd op 2026-12-09)

Code: `scripts/research/entry_stop_variants.py`; uitkomsten in `docs/STRATEGIE.md`, hoofdstuk
"Instap in het midden van de band"; een korte, losse versie voor controle staat in
`docs/VRAAG_AAN_GEMINI.md`.

Nieuw in de simulator (bestaande varianten geven exact dezelfde trades):

* `entry_depth` (0 = rand, 0,5 = midden): het instapniveau schuift dit deel van de
  bandbreedte de band in; een retest telt pas als de prijs dat niveau raakt.
* `peak_trail_r`: zodra `be_trigger_r` is gehaald, volgt de stop van elk open deel de
  hoogste high (long) of laagste low (short) sinds de instap op dit aantal R afstand. De
  stop wordt bijgewerkt na elke gesloten 5m-candle en geldt vanaf de volgende.

Zwakke punten:

37. Zevende testronde op dezelfde data.
38. De varianten hebben niet dezelfde trades: een trade die eerder sluit laat meer nieuwe
    trades toe (bij *volg* 30–150% meer trades). Gemiddelden per trade zijn niet gepaard.
39. Limietorder in het midden: gevuld zodra de low van een 5m-candle het niveau raakt
    (geen wachtrij, geen gedeeltelijke vulling).
40. Bij *midden* op de dagkaart is de stop korter, dus 1R is een kleinere prijsbeweging;
    resultaten in R zijn vergelijkbaar bij vast risico per trade, niet in procenten.
41. `be_2R` lijkt overal iets beter, maar geen enkel verschil valt buiten de 95%-marge.

## 16. Stop in het midden van de band na het eerste doel; 5m alleen zolang het volatiel is (toegevoegd op 2026-12-09)

Code: `scripts/research/entry_stop_variants.py` (stops `na_tp_midden`, `na_tp_achterkant`;
opzetten "5m/15m groot 24u", "heet", "24u heet"; commando `plot-hot`) en `build_gates` in
`scripts/research/btc_setup_score.py`. Uitkomsten, denkwijze en kritiek staan volledig in
`docs/VRAAG_AAN_GEMINI.md`.

Nieuw in de simulator (bestaande varianten geven exact dezelfde trades):

* `tp_band_stop` (−1 = uit; 0,5 = midden; 1 = verre rand): zodra de eerste helft op het doel
  is gesloten, volgt de stop van de tweede helft de band van de instap-timeframe op die
  diepte. Gezet op de band van de laatst gesloten candle, bijgewerkt na elke gesloten
  candle, nooit achteruit.

Nieuw in `build_gates`:

* `big_24h`: 5m/15m-instappen alleen in de eerste 24 uur na de eerste 5m-slotkoers voorbij
  de dagband waarop de beweging sinds het slot van gisteren "echt groot" is.
* `big_hot`: het oude venster (dag + 5 dagen), alleen terwijl de range van de laatste 24
  gesloten 5m-candles minstens 0,5 × dag-ATR is. `big_24h_hot`: beide.

Zwakke punten:

42. `tp_band_stop` werkt alleen na het eerste doel; trades die het doel niet halen vallen
    nog steeds terug naar de instap (14–36%).
43. Op 1d haalt de regel de winst grotendeels weg (+0,44 → 0,00; +0,94 → +0,26): de vijf
    beste trades leveren 256R in plaats van 630R.
44. De volatiliteitsregels laten 7 tot 39 trades over op BTC + ETH in zeven jaar. De
    drempels (24 uur, 2 uur, 0,5 ATR) zijn beredeneerd, niet nagerekend met andere waarden.
45. "Nog in beweging" op het moment van de instap botst met het wachten op een rustige
    retest; in de voorbeelden blijft er geen trade over.

## 17. Winst nemen in drie stappen ("trap") en minder weekzones (toegevoegd op 2026-12-09)

Code: `simulate_ladder` in `src/bandretest/engine.py` (`ladder_r`, `ladder_frac`); stops
`trap_midden`, `trap_ruim` en de varianten `..._mz` (minder zones, `zone_touch=False`) in
`scripts/research/entry_stop_variants.py`; commando's `plot-trades` en `plot-zones`.
Uitkomsten: `docs/STRATEGIE.md`, hoofdstuk "Winst nemen in drie stappen", en
`docs/VRAAG_AAN_GEMINI.md`, 5.5 en 5.6.

Regels van de trap: 50% uit op +1R, 25% op +2R, de rest op het doel; alle drie limietorders
(maker-fee, geen slippage). Een stap die voorbij het doel ligt vervalt; het doel sluit dan
alles. Eén stop voor de hele positie. In één 5m-candle telt eerst de stop, dan de stappen in
volgorde van afstand, dan het doel.

Zwakke punten:

46. De trap haalt de winst op 4h en 1d weg (1d +0,44 → −0,05): na 2R is nog een kwart van
    de positie over en dat sluit op het eerste niveau.
47. Limietorders op 1R en 2R tellen als gevuld zodra de prijs het niveau raakt. In een snelle
    markt (juist na een grote dagcandle) is dat te gunstig.
48. De trap sluit trades eerder, dus er komen meer trades (5m na grote dagcandle: 66 → 101).
    De extra trades zijn herinstappen in dezelfde beweging en zijn niet onafhankelijk.
49. Het beste resultaat (5m, eerste 24 uur, trap: +0,36R, marge +0,13 tot +0,58) rust op 44
    trades en is de uitkomst van de negende testronde op dezelfde data.
50. "Minder zones" verandert het resultaat niet in een vaste richting; de keuze voor
    `zone_touch=False` is dus een smaakkeuze tot de gebruiker zijn eigen niveaus heeft
    aangeleverd.

## 18. Alle regels samen op 1h en 4h, vier munten (toegevoegd op 2026-12-09)

Code: `scripts/research/htf_all_rules.py`; opzetten `1h groot`, `4h groot`, `4h groot vrij` in
`scripts/research/entry_stop_variants.py` (voor de grafieken). Uitkomsten: `docs/STRATEGIE.md`,
hoofdstuk "Alle regels samen op 1h en 4h", en `docs/VRAAG_AAN_GEMINI.md`, 5.7.

Opzet: BTC, ETH, SOL, BNB; 1h en 4h; volledig kruis van venster (3) × doel/zones (3) ×
uitstap (4) × instap (2) × wachttijd (2) = 144 combinaties per timeframe.

Zwakke punten:

51. 144 combinaties per timeframe op dezelfde zeven jaar: de beste cellen (tot +0,71R) zijn
    naar verwachting deels toeval. Er is geen correctie voor het aantal vergelijkingen.
52. Het venster "na een echt grote dagcandle" is positief op de vier munten en negatief op
    de tien controlemunten (1h +0,46 tegen −0,11; 4h +0,53 tegen −0,15). Dat is een sterke
    aanwijzing voor toeval of voor een effect dat alleen op grote munten bestaat; de data
    kan die twee niet uit elkaar houden.
53. De cellen overlappen: dezelfde instappen komen in veel combinaties terug. De
    "gemiddelden per regel" tellen dus dezelfde trades vele keren.
54. De gewone 1h- en 4h-retest hangt aan vijf trades: zonder de beste vijf is het totaal
    negatief op beide timeframes.
55. De wachttijd zonder limiet is een nieuwe regel die pas is toegevoegd toen bleek dat het
    venster op 4h bijna geen trades gaf. Dat is bijsturen op de uitkomst.
56. Vier munten is weinig en ze bewegen samen: een grote dagcandle op BTC is meestal ook een
    grote dagcandle op ETH, SOL en BNB. Het aantal onafhankelijke gebeurtenissen is dus
    kleiner dan het aantal trades.

## 19. Dagkaart: fix en ablatie met vijf modules (toegevoegd op 2026-12-10)

Code: `scripts/research/ablation_1d_v3.py`, `src/bandretest/filters.py`, nieuwe schakelaars
in `src/bandretest/engine.py` (`sl_atr_mult`, `veto`, `counter`, `counter_risk_mult`), tests
in `tests/test_bandretest_v3.py`. Verslag: `docs/ABLATION_1D_V3.md`.

Zwakke punten:

57. Elfde ronde op dezelfde data. 2024–2026 heet hier "out-of-sample", maar is in eerdere
    rondes al vele keren bekeken.
58. De keuzeregel voor de combinatie kijkt naar totale R, en die hangt aan vijf trades. Een
    filter dat toevallig één reuzentrade tegenhoudt "werkt niet", een filter dat hem
    toevallig doorlaat wel. De regel is vooraf vastgelegd, maar hij meet vooral dat toeval.
59. De reuzentrades hebben de minimale stop van 2% op een dagkaart waar één dag vaak 4–6%
    beweegt. De R-getallen zijn daardoor groot; of zo'n stop in het echt net zo vaak blijft
    staan als in de 5m-simulatie is niet aangetoond.
60. Module A is in R vergeleken. Met een stop van 10–15% is 1R veel groter; de vergelijking
    zegt dus vooral dat de krappe stop de hefboom op de winnaars levert.
61. ZEC bepaalt 2024–2026. Zonder ZEC is de baseline daar niet van nul te onderscheiden.
62. De regime-test (E) heeft per bearjaar 16 tot 67 trades op vijf munten die samen bewegen.
63. De papieren test draait nog op de oude doorbraakregel; de fix is daar niet doorgevoerd.

