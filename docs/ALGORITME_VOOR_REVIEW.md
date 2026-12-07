# Algoritme en testmethode, ter controle door een tweede lezer

Dit document beschrijft stap voor stap wat de code doet, zodat iemand anders (mens of
AI) het kan nalopen op denkfouten en programmeerfouten. Het beschrijft de code zoals die
nu is, niet zoals ze bedoeld was. Waar ik zelf twijfel staat dat in hoofdstuk 8.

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
- Foutmarge in de tabellen: `1,96 × standaardafwijking / √aantal` (zie 8.1).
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

## 8. Punten waar ik zelf een fout of zwakte vermoed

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
