# Band-retest strategie (regelboek + testresultaat)

Dit is de strategie zoals uitgelegd in `trade_strat.docx`, uitgewerkt in `src/bandretest/`.
Ze staat los van Gemini's Track 1A en Track 2; die code is niet gewijzigd.

## Regels

1. **Indicator:** de band tussen EMA 34 en SMA 21. De kleur doet er niet toe.
2. **Timeframes:** trades op 15m, 1h en 4h. 1d en 1w alleen voor niveaus.
3. **Doorbraak:** een kaars sluit volledig aan de andere kant van de band. Geen instap op die kaars.
4. **Retest = instap:** de prijs raakt de band opnieuw; trade in de richting van de doorbraak.
   - Eerste retest binnen 12 kaarsen na de doorbraak, volgende binnen 12 kaarsen na de vorige.
   - Een nieuwe retest telt pas als er een kaars tussen zit die de band niet raakt.
   - Maximaal 3 retests per doorbraak.
5. **Ongeldig:** een kaars sluit volledig aan de andere kant. Dat is een nieuwe doorbraak de andere kant op.
6. **Stop-loss:** 0,1% voorbij de verre kant van de band, nooit verder dan 1% van de instap.
7. **Doel:** het dichtstbijzijnde obstakel: bandrand van een hogere timeframe, lokale top/bodem
   op 4h of 1d, of een weekzone. Geen obstakel: geen vast doel, alleen de meeschuivende stop.
8. **Stopbeheer:** bij +1× risico naar break-even, daarna meeschuiven achter de band.
9. **Filters:** geen trade als de prijs binnen de band van de hogere timeframe zit (4h voor
   15m/1h, 1d voor 4h). Geen long vlak onder een weekzone, geen short vlak erboven (2%).
10. **Eigen niveaus:** `config/levels.yaml` (alleen live/paper, niet in de backtest).

## Aannames die niet uit de uitleg komen

- Lokale top/bodem: hoogste/laagste van 10 kaarsen links en rechts op 4h, 5 op 1d, 3 op 1w.
- Weekzone: minstens 2 weektoppen of -bodems binnen 2% van elkaar.
- Kosten: BloFin 0,02% maker, 0,06% taker, plus 0,03% slippage op markt- en stoporders.

## Testopzet

- Data: Binance USDT-perps, 2020 t/m 5 dec 2026, voor BTC, ETH, SOL, XRP, BNB en ZEC.
- Orders worden op 5m-kaarsen afgehandeld. Stop gaat altijd voor doel. Raakt de kaars van
  de instap ook de stop, dan is het een volledig verlies.
- Eén vaste basis; elke variant wijzigt één instelling. Vergeleken op 2020–2024.
- 2025–2026 is bewust **niet** bekeken. Die periode blijft over voor één eindcontrole.

## Resultaat 2020–2024 (R = veelvoud van het risico per trade)

| Timeframe | Trades | Winst% | Gem. R vóór kosten | Kosten | Gem. R na kosten |
|---|---|---|---|---|---|
| 15m | 59.095 | 16,6% | +0,03 | 0,47 | −0,44 |
| 1h | 14.517 | 15,5% | +0,04 | 0,33 | −0,29 |
| 4h | 3.963 | 11,6% | +0,01 | 0,24 | −0,23 |

Alle elf varianten verliezen op alle drie de timeframes. De beste (stop minstens 0,5%)
komt op −0,13 tot −0,16 R per trade.

Losse controle met andere code: na een retest bereikt de prijs +1% vóór −1% in 50 tot 52%
van de gevallen. De retest op zich voorspelt de richting dus niet.

## Bredere stop (2020–2024)

Een vaste stop van 2% vanaf de instap haalt de kosten bijna weg, maar er komt geen winst
voor in de plaats: het resultaat komt uit rond nul.

| Variant | 15m | 1h | 4h |
|---|---|---|---|
| Basis (stop 0,1% voorbij band, max 1%) | −0,44 | −0,29 | −0,23 |
| Vaste stop 1% | −0,08 | −0,07 | −0,08 |
| Vaste stop 2% | −0,04 | −0,02 | −0,03 |
| Stop 2% voorbij de band (max 5%) | −0,05 | −0,00 | +0,01 |
| Vaste stop 2%, 50% bij doel + rest meeschuiven | −0,05 | −0,02 | +0,01 |

Gemiddelde R per trade na kosten. De twee plusjes op 4h (+0,01 R) vallen binnen de
toevalsmarge en zijn geen bewijs van winst. Leverage verandert deze cijfers niet: die
bepaalt alleen hoeveel marge een positie vraagt.

## Regels op de slotkoers van de candle (2020–2024)

Vier manieren om "candle sluit in de band = geen trade" en "retest pas tellen bij de
slotkoers" toe te passen:

- **close_strict**: de candle raakt de band en sluit er weer buiten (aan de kant van de
  doorbraak); instap op de slotkoers. Sluit hij in de band, dan geen trade.
- **close_strict_void**: zelfde, en een slot in de band beëindigt de setup; het
  eerstvolgende slot buiten de band telt als nieuwe doorbraak.
- **touch_void**: instap bij aanraking zoals de basis, maar een slot in de band beëindigt
  de setup.
- **close_in_band**: alleen een candle die ín de band sluit telt als retest (een wick
  niet); instap op de slotkoers.

| Variant | 15m | 1h | 4h |
|---|---|---|---|
| basis (aanraking) | −0,44 | −0,29 | −0,23 |
| close_strict | −0,50 | −0,30 | −0,22 |
| close_strict_void | −0,47 | −0,29 | −0,21 |
| touch_void | −0,42 | −0,27 | −0,21 |
| close_in_band | −0,82 | −0,57 | −0,39 |
| basis, stop 2% | −0,04 | −0,02 | −0,03 |
| close_strict, stop 2% | −0,08 | −0,07 | −0,04 |
| close_strict_void, stop 2% | −0,08 | −0,09 | −0,05 |
| touch_void, stop 2% | −0,04 | −0,04 | −0,05 |
| close_in_band, stop 2% | −0,08 | −0,10 | −0,04 |

Gemiddelde R per trade na kosten. Vóór kosten blijft elke variant rond nul (0,00 tot
+0,04 R). Instappen op de slotkoers is een marktorder en kost daardoor meer dan de
limietorder bij aanraking.

## Doorbraak pas bij een hele candle voorbij de band (2020–2024)

Regel: de candle die door de band heen breekt telt niet als doorbraak. Pas de eerste
candle die helemaal (met wicks) voorbij de band staat is de doorbraak; daarna geldt de
retest. Een slot aan de verkeerde kant van de band beëindigt de setup. `full_body` is
dezelfde regel met alleen de body van de candle.

| Variant | 15m | 1h | 4h |
|---|---|---|---|
| basis | −0,44 | −0,29 | −0,23 |
| full_candle | −0,47 | −0,30 | −0,20 |
| full_body | −0,46 | −0,28 | −0,19 |
| basis, stop 2% | −0,04 | −0,02 | −0,03 |
| full_candle, stop 2% | −0,02 | −0,00 | −0,07 |
| full_body, stop 2% | −0,04 | −0,01 | −0,05 |

De regel haalt ongeveer 40% van de trades weg. `full_candle` met stop 2% op 1h is de
eerste versie die op nul uitkomt (3.347 trades, −0,00 R ± 0,05); per jaar: 2020 +0,01,
2021 −0,01, 2022 −0,07, 2023 −0,04, 2024 +0,11. Dat is niet te onderscheiden van nul.

## Winstdoelen (2020–2024, met de hele-candle-regel)

| Variant | 15m | 1h | 4h | Trades terug naar instap (1h) | Winnende trades (1h) |
|---|---|---|---|---|---|
| doel = eerste obstakel | −0,47 | −0,30 | −0,20 | 31% | 15% |
| alles eruit op 1R | −0,47 | −0,33 | −0,26 | 0% | 47% |
| alles eruit op 1,5R | −0,47 | −0,34 | −0,26 | 14% | 33% |
| alles eruit op 2R | −0,47 | −0,34 | −0,24 | 21% | 27% |
| helft eruit op 1R | −0,47 | −0,32 | −0,23 | 31% | 43% |
| stop 2%, doel = eerste obstakel | −0,02 | −0,00 | −0,07 | 11% | 39% |
| stop 2%, alles eruit op 1R | −0,03 | −0,03 | −0,08 | 0% | 50% |
| stop 2%, alles eruit op 1,5R | −0,03 | −0,02 | −0,07 | 8% | 42% |
| stop 2%, alles eruit op 2R | −0,03 | −0,01 | −0,07 | 10% | 40% |
| stop 2%, helft eruit op 1R | −0,03 | −0,01 | −0,07 | 11% | 51% |

Een vast winstdoel doet wat het moet doen (minder trades terug naar nul, meer winnaars),
maar het gemiddelde verbetert niet: de winnaars worden even veel kleiner. Met stop 2% en
doel 1R wint precies de helft van de trades (50,5% op 1h).

## Stop in twee stappen (2020–2024, met de hele-candle-regel)

- Beide helften delen de eerste stop en gaan bij +1R naar de instapprijs.
- **Eerste helft:** eruit op het doel (eerste obstakel) of op de krappe trailing stop
  achter de band van de instap-timeframe.
- **Tweede helft:** geen doel, ruimere trailing stop achter de band van de hogere
  timeframe (4h voor 15m/1h, 1d voor 4h).
- `half_trail` is de oudere versie: helft eruit op het doel, de rest op de krappe stop.
- `no_tp`: ook de eerste helft heeft geen doel, alleen de krappe trailing stop.

| Variant (stop 2%) | 15m | 1h | 4h |
|---|---|---|---|
| alles eruit op het doel | −0,02 | −0,00 | −0,07 |
| half_trail | −0,03 | +0,02 | −0,04 |
| twee stappen | −0,03 | +0,05 | −0,02 |
| twee stappen, no_tp | −0,03 | +0,06 | +0,02 |

Met de stop achter de band (zonder 2%) blijft alles negatief (−0,47 / −0,27 / −0,18).

Twee stappen op 1h: 2.697 trades, +0,05 R ± 0,09. Per jaar: 2020 +0,03, 2021 +0,07,
2022 −0,00, 2023 −0,06, 2024 +0,20. Zonder de beste 1% van de trades is het −0,11 R: de
winst hangt aan een klein aantal grote uitschieters. Dit is nog geen bewijs van winst.

## Gebroken weekly zone (2020–2024)

Regel: geen long in of tot 2% rond een weekly zone zolang de laatste gesloten 4h-candle
nog onder die zone staat (gebroken steun = weerstand); geen short zolang die erboven staat.
Met de automatisch gevonden zones verandert dit bijna niets (6 van de 8.227 trades op 15m
vallen weg): de bot vindt weinig zones. Voor ETH ziet hij er geen rond 1.600. Met een
handmatig level in `config/levels.yaml` (alleen live/paper) werkt de regel wel: de long
van 3 december 23:55 op ETH 1h vervalt dan.

## Raster van stop en winstdoel (2020–2024, hele-candle-regel)

Zelfde instappen, vaste stop en vast doel, geen break-even en geen trailing. "Nodig" is
het winstpercentage waarbij je vóór kosten op nul uitkomt (= 1 / (1 + doel in R)).

1h, stop 2%:

| Doel | Trades | Wint | Nodig | Gemiddeld na kosten |
|---|---|---|---|---|
| 1% (0,5R) | 7.767 | 66,1% | 66,7% | −0,04 |
| 2% (1R) | 6.237 | 49,9% | 50,0% | −0,04 |
| 3% (1,5R) | 5.426 | 40,6% | 40,0% | −0,03 |
| 4% (2R) | 4.914 | 34,3% | 33,3% | −0,01 |
| 6% (3R) | 4.291 | 25,8% | 25,0% | −0,01 |
| 10% (5R) | 3.646 | 18,0% | 16,7% | +0,03 (± 0,08) |

Met stop 1% en 3%, en op 15m en 4h, hetzelfde beeld: het winstpercentage ligt bij elke
combinatie binnen 1 à 2 procentpunt van wat nodig is. Geen enkele plaatsing van stop en
doel geeft een duidelijk voordeel. Alleen op 1h scoren verre doelen (3R en verder) iets
boven de nullijn, binnen de toevalsmarge. De 18 varianten heten `grid_s<stop>_t<doel>`.

## Extra weekly zones (2020–2024)

De oude zoekregel telt alleen weekbodems en -toppen die lager/hoger zijn dan de 3 weken
ervoor en erna. Daardoor miste de bot bijvoorbeeld ETH 1.600 (weekbodems 1.602,0 en
1.601,7, met een diepere uitschieter ernaast). Nieuwe, extra regel (`zone_touch`):

- twee weekbodems (of twee weektoppen) binnen 0,25% van elkaar,
- minstens 4 en hoogstens 52 weken uit elkaar,
- de zone is zichtbaar vanaf het slot van de tweede week en vervalt 26 weken na de
  laatste aanraking.

Ruimer dan 0,25% (bijvoorbeeld 1%) levert rond de 100 zones per munt op, met bijna altijd
een zone vlak bij de prijs; dat is onbruikbaar. Met deze instelling vindt de bot ETH
1.594–1.610 zelf en vervalt de long van 3 december 2026.

| Variant (hele candle, stop 2%) | 15m | 1h | 4h |
|---|---|---|---|
| alles eruit op het doel | −0,02 | −0,00 | −0,07 |
| + extra zones | −0,02 | +0,00 | −0,06 |
| + extra zones + gebroken-zone-regel | −0,02 | +0,00 | −0,05 |
| twee stappen | −0,03 | +0,05 | −0,02 |
| twee stappen + extra zones | −0,03 | +0,06 | +0,00 |
| twee stappen + extra zones + gebroken-zone-regel | −0,02 | +0,06 | +0,01 |

De extra zones halen 8 à 11% van de trades weg en maken elke regel een fractie beter.
Beste versie op 1h: 2.459 trades, +0,06 R ± 0,09; per jaar 2020 +0,03, 2021 +0,07,
2022 −0,01, 2023 −0,07, 2024 +0,29; zonder de beste 1% van de trades −0,11 R.

## Trailing stop achter swings (`exit_policy="structural"`, 2020–2024)

Beleid met de standaardwaarden uit de opzet, niets bijgesteld:

- break-even (instap + 0,1% voor kosten) na een candle-slot op +1,5R;
- helft eruit op +2R;
- daarna volgt de stop de laatste bevestigde swing (2 candles links en rechts) met een
  buffer van 0,5 × ATR(14);
- "climax": staat het slot meer dan 3 × ATR voorbij de EMA 20, dan gaat de stop naar de
  EMA 20 of naar slot ± 1,5 × ATR, de krapste van de twee;
- de stop verschuift alleen op gesloten candles en alleen in het voordeel van de trade.

Afwijking van de tekst: de climax-regel geldt alleen als de prijs ver vóór de trade uit
loopt. Letterlijk (met de absolute afstand) zou hij ook aanslaan als de prijs ver de
verkeerde kant op staat, en dan komt de stop aan de verkeerde kant van de prijs.

| Variant (hele candle) | 15m | 1h | 4h |
|---|---|---|---|
| stop achter de band | −0,47 | −0,31 | −0,16 |
| stop 2% | −0,06 | −0,01 | −0,02 |
| stop 2% + extra zones + gebroken-zone-regel | −0,05 | −0,01 | +0,02 |

Rond nul, iets onder de stop in twee stappen op 1h, maar minder afhankelijk van
uitschieters (grootste winnaar 16R tegen 41R).

## Controle op look-ahead

- Beslissingen vallen alleen op gesloten candles; orders worden op 5m-candles afgehandeld
  met de voor de bot ongunstigste volgorde (stop vóór doel).
- `tests/test_bandretest.py` draait zes varianten op volledige en op afgekapte data: alle
  trades van vóór de afkapdatum moeten exact gelijk zijn.
- `scripts/check_no_lookahead.py` doet hetzelfde op echte data. Uitkomst voor ETH en BTC,
  drie timeframes, drie versies (18 runs, afgekapt op 2024-07-01): alles gelijk.

Het resterende risico is geen look-ahead maar het aantal pogingen: er zijn ruim 70
varianten op dezelfde jaren getest. Een kleine plus telt pas als hij standhoudt op
2025–2026, die nog niet zijn aangeraakt.

## Eenmalige controle op 2025–2026 (uitgevoerd op 2026-12-07)

Vooraf vastgelegde versie: `fc_two_step_touch_flip_sl2%` (hele-candle-doorbraak, stop 2%,
stop in twee stappen, extra weekly zones, gebroken-zone-regel). Eén keer gedraaid op
2025-01-01 t/m 2026-12-05, 6 munten. Deze jaren zijn hierna niet meer "ongezien".

| Timeframe | Trades | Gemiddeld na kosten | Marge (95%) | Totaal | Grootste terugval | Zelfde versie 2020–2024 |
|---|---|---|---|---|---|---|
| 15m | 1.351 | −0,01 R | ± 0,08 | −14 R | 58 R | −0,02 R |
| 1h | 650 | +0,03 R | ± 0,13 | +18 R | 55 R | +0,06 R |
| 4h | 342 | +0,14 R | ± 0,34 | +49 R | 36 R | +0,01 R |

- 1h per jaar: 2025 −0,05 R, 2026 +0,13 R. 4h: 2025 −0,13 R, 2026 +0,60 R.
- De plus op 4h komt van één munt: ZEC 4h levert +68 R, de andere vijf samen −19 R.
- Zonder de beste 1% van de trades is elke timeframe negatief (−0,09 / −0,08 / −0,10 R).
- Acht trades stonden aan het eind van de data nog open en zijn tegen de laatste prijs
  meegeteld (samen ongeveer +39 R, waarvan +18 R op 4h).

Conclusie: de uitkomst past bij 2020–2024 en is niet van nul te onderscheiden. Er is geen
aangetoond voordeel. De terugval (55 R op 1h) is drie keer zo groot als de totale winst
(18 R), dus deze versie is niet geschikt om met echt geld te draaien.

```bash
python scripts/run_bandretest_backtest.py --period oos --variants "fc_two_step_touch_flip_sl2%"
```

## Trendfilter op de 1d-band, en waarom hij niet telt

Regel (`trend_filter_1d`): alleen long als de laatste gesloten 1d-candle boven de 1d-band
staat, alleen short als hij eronder staat. Bovenop de versie van de eenmalige controle.

| Data | 15m | 1h | 4h |
|---|---|---|---|
| 6 munten, 2020–2024, zonder filter | −0,02 | +0,06 | +0,01 |
| 6 munten, 2020–2024, met filter | +0,01 | +0,16 (± 0,14) | +0,05 |
| 6 munten, 2025–2026, met filter (tweede blik op deze jaren) | +0,04 | +0,04 (± 0,18) | +0,31 (± 0,53) |
| 8 andere munten, 2020–2026, zonder filter | −0,07 | −0,02 | +0,06 |
| 8 andere munten, 2020–2026, met filter | −0,05 | +0,01 (± 0,08) | +0,19 (± 0,26) |

De 8 andere munten (ADA, DOGE, LINK, LTC, AVAX, DOT, BCH, TRX) waren nooit eerder
gebruikt. Op de zes oorspronkelijke munten leek de filter een doorbraak (1h +0,16 R, alle
vijf jaren nul of hoger). Op verse data blijft daar niets van over (1h +0,01 R en
+0,04 R). De winst op de zes munten zat bovendien alleen in de longs (+0,27 R tegen
0,00 R voor shorts) in jaren waarin crypto vooral steeg.

Les: een verbetering op de jaren en munten waarop is gezocht zegt weinig. Nieuwe regels
tellen pas als ze ook op andere munten en latere jaren standhouden.

## Zijwaartse markt overslaan: gemeten, helpt niet

Vraag: de bot neemt elke trade, met de hand worden trades in een zijwaartse markt
overgeslagen. Kan dat in code, en helpt het?

Getest op de trades van `fc_two_step_touch_flip_sl2%`. Voor elke trade zijn zes maten
voor "zijwaarts" berekend op gesloten candles die bij instap bekend waren (48 candles
terug): aantal keer dat de prijs van kant van de band wisselde, efficiëntie (netto
beweging gedeeld door afgelegde weg), ADX 14, helling van de band, aandeel candles in de
band en de hoogte van de range in ATR. De trades zijn per maat in drie gelijke groepen
verdeeld. De grenzen komen van de 6 munten 2020–2024 en zijn ongewijzigd toegepast op
de 8 andere munten. Dit is drie keer gedaan: met de maat op de instap-timeframe, op de
timeframe erboven (4h, voor 4h-trades 1d) en op 1d.

Uitkomst op 1h, maat op de instap-timeframe (gemiddelde R na kosten):

| Maat | Data | Meest zijwaarts | Midden | Minst zijwaarts |
|---|---|---|---|---|
| ADX 14 | 6 munten | +0,16 (± 0,17) | +0,02 | 0,00 |
| ADX 14 | 8 andere | +0,09 (± 0,14) | −0,14 | −0,01 |
| Efficiëntie | 6 munten | +0,08 | +0,07 | +0,03 |
| Efficiëntie | 8 andere | −0,03 | −0,03 | −0,01 |
| Helling band | 6 munten | +0,13 | +0,10 | −0,05 |
| Helling band | 8 andere | +0,05 | −0,05 | −0,06 |
| Wissels | 6 munten | +0,09 (veel) | +0,02 | +0,09 (weinig) |
| Wissels | 8 andere | +0,01 (veel) | −0,03 | −0,04 (weinig) |

Geen enkele maat laat op beide sets munten zien dat trades in een zijwaartse markt
slechter zijn. Op 1h wijzen drie maten zelfs licht de andere kant op, binnen de marge.
Op 15m en 4h en met de maat op een hogere timeframe is er evenmin een vast patroon.
Een zijwaarts-filter is daarom niet aan de strategie toegevoegd.

Waarschijnlijke verklaring: op een grafiek is een zijwaartse periode achteraf zichtbaar,
inclusief de candles na de instap. Op het moment van de doorbraak is juist niet bekend of
de range voorbij is.

```bash
python scripts/research/sideways_buckets.py is.csv other.csv --variant "fc_two_step_touch_flip_sl2%"
```

## Blinde test: nemen of skippen (ronde 1, 2026-12-07)

100 willekeurige 1h-trades van `fc_two_step_touch_flip_sl2%` (14 munten, 2020–2026) zijn
getekend tot aan de instap, met 1h en 4h in beeld en munt, datum en prijs verborgen. Per
grafiek is met de hand "nemen" of "skippen" gekozen (`scripts/research/blind_test.py`).

| Keuze | Trades | Gemiddeld na kosten | Winnend |
|---|---|---|---|
| Nemen | 46 | −0,14 R | 26% |
| Skippen | 54 | −0,15 R | 39% |

- Geen verschil tussen genomen en overgeslagen trades (kans op toeval 97%). De twee
  grootste winnaars (+7,6 R en +7,3 R) zaten bij "nemen"; zonder die twee is het −0,49 R
  tegen −0,25 R voor "skippen".
- Wat de keuzes bepaalt: long wordt veel vaker genomen dan short (33 van 50 tegen 13 van
  50), en een trade wordt genomen als de prijs op 1h en 4h al enkele dagen in de richting
  van de trade loopt. Een eenvoudig model met die kenmerken voorspelt 74% van de keuzes.
- Dat model toegepast op alle 7.627 1h-trades: "nemen" +0,07 R (± 0,08), "skippen"
  −0,04 R (± 0,05). Het verschil wijst op alle drie de datasets dezelfde kant op (6 munten
  2020–2024: +0,16 tegen −0,03; 2025–2026: +0,07 tegen −0,01; 8 andere munten: +0,02 tegen
  −0,06), maar komt vrijwel helemaal van de voorkeur voor longs: alle longs +0,06 R, alle
  shorts −0,05 R.

Beperking: in ronde 1 waren alleen 1h en 4h te zien.

### Ronde 2: andere trades, met 15m, 1h, 4h, 1d en 1w (50 beantwoord)

| Keuze | Trades | Gemiddeld na kosten | Winnend |
|---|---|---|---|
| Nemen | 21 | +0,07 R | 38% |
| Skippen | 29 | +0,31 R | 38% |
| Beide rondes: nemen | 67 | −0,07 R (± 0,39) | 30% |
| Beide rondes: skippen | 83 | +0,01 R (± 0,35) | 39% |

- Ook met alle timeframes geen voordeel voor de genomen trades (verschil over beide rondes
  −0,08 R, kans op toeval 77%). De twee grootste winnaars van ronde 2 (+9,4 R en +5,5 R)
  zijn overgeslagen.
- De keuzes in ronde 2 volgen wel een duidelijke regel: nemen bij een brede 4h-band, een
  rechte 4h-beweging (hoge efficiëntie) en weinig wissels van kant op 4h. Dat is "niet
  zijwaarts". Een model met die drie kenmerken voorspelt 80% van de keuzes. De voorkeur
  voor longs uit ronde 1 is in ronde 2 verdwenen.
- Die regel op alle 7.611 1h-trades: "nemen" +0,03 R (± 0,08), "skippen" 0,00 R (± 0,06).
  Per dataset wisselt het teken (6 munten 2020–2024: +0,15 tegen +0,01; 2025–2026: −0,14
  tegen +0,10; 8 andere munten: −0,01 tegen −0,02).

Conclusie: wat met het oog als "zijwaarts" wordt overgeslagen is in code na te bootsen,
maar de overgeslagen trades zijn niet slechter dan de genomen trades. Het kleine verschil
in ronde 1 kwam van de voorkeur voor longs. Een zijwaarts-filter verbetert de band-retest
niet.

## Pas instappen bij de tweede retest (`min_retest_no=2`)

Regel: de eerste retest wordt niet gehandeld. Houdt de band (geen slot erdoorheen) en
loopt de prijs weer weg, dan is de volgende aanraking de instap. Getest bovenop
`fc_two_step_touch_flip_sl2%`, met alleen de tweede retest (`..._r2only_sl2%`).

| Data | Timeframe | Elke retest | Alleen tweede retest |
|---|---|---|---|
| 6 munten, 2020–2024 | 15m | −0,02 R (4.905) | −0,01 R ± 0,08 (2.634) |
| 6 munten, 2020–2024 | 1h | +0,06 R (2.459) | +0,02 R ± 0,13 (972) |
| 6 munten, 2020–2024 | 4h | +0,01 R (1.094) | +0,16 R ± 0,28 (383) |
| 6 munten, 2025–2026 | 15m | −0,01 R (1.351) | 0,00 R ± 0,11 (749) |
| 6 munten, 2025–2026 | 1h | +0,03 R (650) | −0,19 R ± 0,14 (244) |
| 6 munten, 2025–2026 | 4h | +0,14 R (342) | −0,33 R ± 0,19 (115) |
| 8 andere munten, 2020–2026 | 15m | −0,07 R (9.350) | −0,07 R ± 0,06 (4.884) |
| 8 andere munten, 2020–2026 | 1h | −0,02 R (4.551) | 0,00 R ± 0,11 (1.683) |
| 8 andere munten, 2020–2026 | 4h | +0,06 R (2.033) | +0,14 R ± 0,16 (688) |

Het aantal trades halveert ruwweg. Op 15m en 1h verandert het gemiddelde niet. Op 4h is
het op twee datasets hoger en op 2025–2026 duidelijk lager; alle drie samen +0,10 R over
1.186 trades, binnen de marge, en zonder de beste 1% van de trades nul of negatief.
Conclusie: geen aantoonbare verbetering.

```bash
python scripts/run_bandretest_backtest.py --period is --variants "fc_two_step_touch_flip_sl2%" "fc_two_step_touch_flip_r2only_sl2%"
```

## Controle van de dagstrategie `trend_breakout_v1` (Track 1A)

De regels uit `SPEC.md` zijn los van de bestaande code opnieuw geschreven
(`scripts/research/verify_trend_breakout_binance.py`) en gedraaid op Binance-data
2020-01 t/m 2026-12-05: doorbraak boven de hoogste / onder de laagste prijs van 40 dagen
op de dagslotkoers, alleen in de richting van de EMA 200, instap op de volgende dagopening,
stop 3 × ATR 14, daarna een stop op het laagste / hoogste punt van 20 dagen. Kosten: 0,06%
taker en 0,03% slippage per kant, echte funding.

| Munten | Periode | Trades | Gemiddeld na kosten | Marge (95%) | Zonder beste 3 |
|---|---|---|---|---|---|
| 7 uit de spec | 2023-12 t/m 2026-12 (venster van de spec) | 111 | +0,55 R | ± 0,48 | +0,24 R |
| 7 uit de spec | 2020 t/m 2023-11 (niet eerder gebruikt) | 127 | +1,36 R | ± 1,34 | +0,35 R |
| 7 andere grote munten | 2023-12 t/m 2026-12 | 111 | +0,77 R | ± 0,87 | +0,20 R |
| 7 andere grote munten | 2020 t/m 2023-11 | 127 | +0,24 R | ± 0,43 | −0,10 R |
| 65 overige munten uit 2020 | 2020 t/m 2026-12 | 1.821 | +0,15 R | ± 0,10 | +0,09 R |
| Alle 79 munten | 2020 t/m 2026-12 | 2.297 | +0,27 R | ± 0,12 | +0,20 R |

De "65 overige" zijn alle munten die Binance in 2020 als future had en die niet in de
eerste 14 zitten, inclusief acht die later van de beurs zijn gehaald (EOS, MATIC, SRM,
HNT, TOMO, SXP, BZRX, YFII). Ze zijn niet op resultaat gekozen.

- De spec meldt +0,59 R over 115 trades (OKX-data). De herbouw geeft op dezelfde munten en
  jaren +0,55 R over 111 trades: het cijfer klopt.
- Geen look-ahead: met de data afgekapt op 2024-07-01 zijn alle 290 eerder gesloten trades
  identiek.
- Buurwaarden (N 20–80, stop 2–4 × ATR) zijn allemaal positief; N = 40 is geen toevalstreffer.
- De winst zit in weinig trades: bij 14 munten leveren 10 van de 476 trades 77% van de
  winst, bij 79 munten levert de beste 1% (22 trades) 84%. Het zijn allemaal longs in een
  grote stijging (BNB en BTC 2020–2021, XRP 2024, ZEC 2025).
- Shorts leveren weinig: +0,08 R (± 0,05) over 1.368 trades op 79 munten; longs +0,54 R
  (± 0,29).
- Per jaar, alle 79 munten: 2020 +3,13 R, 2021 +0,30, 2022 +0,06, 2023 0,00, 2024 +0,22,
  2025 +0,13, 2026 +0,45.
- De 14 eerste munten zijn de grote winnaars van nu. Op de 65 niet-gekozen munten is het
  gemiddelde vijf keer zo klein (+0,15 R tegen +0,73 R).

Rekeningcurve (winst telt mee, open trades op dagkoers):

| Munten en risico per trade | Per jaar | Grootste terugval | Duur terugval |
|---|---|---|---|
| 14 munten, 1% | +49% | 51% | mei 2021 – nov 2024 |
| 14 munten, 0,5% | +26% | 32% | mei 2021 – nov 2024 |
| 79 munten, 0,25% | +20% | 42% | sep 2021 – mrt 2024 |
| 65 overige munten, 0,2% | +7% | 30% | mrt 2024 – dec 2024 |
| Bitcoin kopen en vasthouden | +27% | 77% | nov 2021 – mrt 2024 |

De marges in de tabel nemen aan dat trades los van elkaar staan. Dat klopt niet: trades
op verschillende munten in dezelfde maand winnen en verliezen samen. Met hele maanden
opnieuw getrokken wordt het 95%-interval: alle 79 munten +0,06 tot +0,51 R; de 65 overige
munten −0,03 tot +0,33 R; alle 79 vanaf 2022 −0,04 tot +0,34 R; shorts −0,11 tot +0,28 R.

Conclusie: de dagstrategie heeft waarschijnlijk een bescheiden voordeel (+0,15 R tot
+0,27 R per trade op munten die niet achteraf zijn gekozen), maar het bewijs is dunner
dan de tabel doet lijken: op de niet-gekozen munten en op de jaren vanaf 2022 valt nul
net binnen de marge. De +81% uit de spec komt
van een gunstig venster en van munten die achteraf winnaars bleken; de 14,9% terugval
uit de spec is te laag, over 2020–2026 is het 30% tot 50%. De strategie verdient vooral
in grote stijgingen en staat daartussen jaren stil.

```bash
python scripts/fetch_binance_history.py --timeframes 1d --end 2026-12-05 --symbols <munten>
python scripts/research/verify_trend_breakout_binance.py --universe --grid
```

## Dagkaart eerst (`strat_2.docx`, getest op 2026-12-07)

De tweede uitleg zet de dagkaart voorop. Hij heeft zes onderdelen. Stop, doel en
positiegrootte staan er niet in; die zijn hieronder ingevuld en als aanname gemarkeerd.

| # | Regel uit de uitleg | Zo getest |
|---|---|---|
| 1 | Prijs breekt door de dagband, instap op de retest | Band-retest met 1d als instap-timeframe |
| 2 | Dagcandle gaat in 1 of 2 candles door de band: instap zoeken op 4h/1h (of 15m/5m) | Trades op 5m/15m/1h/4h in de eerste 7 dagen na zo'n doorbraak, in dezelfde richting |
| 3 | Dagkaart zijwaarts in de band: geen trade | Dagtrades gesorteerd op hoe zijwaarts de dagkaart was |
| 4 | Positie openen als een lokale top of bodem (1d, 1w) weer wordt bereikt | Beide lezingen: terugkaatsen (short op de top) en doorbreken (long door de top) |
| 5 | Geen long onder een gebroken weekzone, of long met doel in die zone | `zone_flip_filter` op de dagtrades; de zone is al een doel |
| 6 | Instap gemist: op 5m/15m/1h een trade zoeken in de richting van de dagkaart | Zelfde als 2, plus de eerdere `trend_filter_1d` |

Data: de 14 munten met 5m-historie en, als controle, 65 andere munten die Binance in 2020
als future had (orders daar op 15m-candles afgehandeld). Marges zijn 95%-intervallen met
hele maanden opnieuw getrokken.

### 1. Retest op de dagband

Aannames: doorbraak op de slotkoers, limietorder op de bandrand, stop 0,1% voorbij de verre
bandrand maar minimaal 2% en maximaal 10% (gemiddeld 3,2%), stop naar de instap bij +1R,
helft eruit op het dichtstbijzijnde obstakel (dagtop/-bodem, weekband, weekzone), de andere
helft loopt mee achter de weekband.

| Munten | Trades | Gemiddeld | Marge | Vanaf 2023 | Beste 5 trades |
|---|---|---|---|---|---|
| 14 | 1.107 | +0,55 R | +0,09 tot +1,11 | +0,01 R (−0,13 tot +0,17) | 547 R van de 607 R |
| 65 andere | 5.468 | +0,09 R | −0,08 tot +0,31 | −0,03 R | 644 R van de 471 R |
| alle 79 | 6.575 | +0,16 R | −0,03 tot +0,42 | −0,02 R (−0,15 tot +0,13) | |

- 77% van de trades verliest. De winst komt van een handvol longs uit eind 2020 – begin
  2021 die maanden zijn vastgehouden met een stop van 2% (ADA +215 R, BNB +182 R, EGLD
  +307 R). Zonder de beste tien trades is het gemiddelde op 79 munten −0,02 R.
- Per jaar, 14 munten: 2020 +2,28 R, 2021 +0,61, 2022 +0,19, 2023 +0,04, 2024 −0,01,
  2025 +0,05, 2026 −0,06. Longs +1,10 R, shorts +0,01 R.
- De instap zelf, los van het uitstappen (vaste stop achter de band, vast doel, geen
  filters): doel 2R geeft +0,08 R op 14 munten (0,00 tot +0,16) en +0,02 R op 65 munten
  (−0,03 tot +0,07); doel 3R +0,15 R en +0,02 R. Niet van nul te onderscheiden.
- Zonder de meelopende helft (alles eruit op het doel of de dagband): +0,06 R en +0,01 R.
- Hele-candle-doorbraak, alleen tweede retest en een vaste stop van 5% geven hetzelfde
  beeld: hoog gemiddelde op de 14 munten door dezelfde paar trades, rond nul op de 65.
- Kosten zijn op de dagkaart klein: 0,04 R per trade. Op 5m met een krappe stop
  (0,5–1%) is dat 0,21 R.

Conclusie: de retest op de dagband verliest niet, maar heeft geen aantoonbaar voordeel. De
winst in de tabel is "longs laten lopen in de stijging van 2020–2021", niet de instap.

### 2 en 6. Scherpe doorbraak op de dagkaart, instap op een lagere timeframe

Scherpe doorbraak: de dagcandle sluit voorbij de band en sloot één of twee dagen eerder
nog aan de andere kant. Hoofdversie `fc_two_step_touch_flip_sl2%`, 14 munten, 2020–2026.

| Instap | Alle trades | ≤ 7 dagen na scherpe doorbraak, zelfde richting | Tegen de richting in |
|---|---|---|---|
| 5m | −0,05 R | −0,09 R (−0,13 tot −0,04; 3.783 trades) | −0,08 R |
| 15m | −0,05 R | −0,05 R (−0,12 tot +0,02; 2.403) | −0,06 R |
| 1h | +0,01 R | +0,02 R (−0,09 tot +0,14; 1.228) | −0,08 R |
| 4h | +0,05 R | +0,28 R (0,00 tot +0,58; 415) | −0,12 R |

Het 4h-cijfer rust op 44 trades van zes munten in 2025–2026 (+1,74 R); de andere twee
datasets geven +0,10 R en +0,11 R met marges ruim over nul. Op 5m en 15m is instappen na
een scherpe doorbraak slechter dan gemiddeld. Alleen in de richting van de dagband
handelen (regel 6) geeft 5m −0,04 R, 15m −0,02 R, 1h +0,06 R, 4h +0,14 R, alle met nul in
de marge; dat is de `trend_filter_1d` van hierboven. Instappen op 5m met een krappe stop
(0,5–1%) verliest 0,20 R per trade: de kosten zijn daar 0,21 R.

### 3. Zijwaarts op de dagkaart

Vier maten op het moment van instap (aandeel dagsloten in de band over 20 dagen, aantal
wissels van bandkant in 40 dagen, helling van de band over 10 dagen, rechtlijnigheid over
20 dagen). Bij geen enkele maat is het zijwaartse derde deel duidelijk slechter. Met de
vlakste band is de uitkomst zelfs het hoogst (+0,12 R tegen +0,07 R bij de steilste).

### 4. Lokale toppen en bodems

Top/bodem: hoogste/laagste van 5 dagen ervoor en erna (week: 3 weken), dus pas 5 dagen
later bekend; geldig tot een dagslot erdoorheen. Eerste keer dat de prijs het niveau weer
raakt. Stop 0,5 × dag-ATR (gemiddeld 3 tot 4%), vast doel 2R.

| | 14 munten (3.952) | 65 andere (15.301) |
|---|---|---|
| Terugkaatsen: short op de top, long op de bodem | −0,21 R (−0,27 tot −0,15) | −0,16 R (−0,21 tot −0,10) |
| Doorbreken: long door de top, short door de bodem | +0,15 R (+0,07 tot +0,22) | +0,07 R (0,00 tot +0,14) |

- Terugkaatsen verliest in elk jaar, op beide groepen munten, long en short, met de
  weektrend mee (−0,23 R) en ertegenin (−0,17 R). Op weektoppen/-bodems −0,22 R en −0,18 R.
- Doorbreken is elk jaar behalve 2026 positief op de 14 munten (2020 +0,37 R … 2025
  +0,19 R, 2026 −0,06 R) en elk jaar licht positief op de 65 (+0,02 tot +0,13 R), geteld
  met één trade per munt, dag en richting. Dit is
  hetzelfde verschijnsel als de dagstrategie hieronder (doorbraak van een oude top loopt
  vaker door dan terug), en net zo bescheiden: op de 65 munten raakt de marge nul.
- Het doorbreken is achteraf bedacht als spiegelbeeld van de regel; dat telt als een
  nieuwe poging, geen bewijs.

### 5. Gebroken weekzone

Op de dagtrades houdt de automatische regel 1 van de 1.107 trades tegen (65 munten: 3 van
5.468). De automatische zones liggen te zelden vlak boven een dagretest om de regel te
kunnen beoordelen; een met de hand getekende zone is niet te testen zonder terugkijken.

### Samengevat

| Onderdeel | Uitkomst |
|---|---|
| Retest op de dagband | Rond nul sinds 2022; winst alleen uit een paar longs van 2020–2021 |
| Scherpe doorbraak → lagere timeframe | Geen betrouwbaar effect; op 5m en 15m slechter |
| Zijwaarts overslaan | Geen verschil |
| Terugkaatsen op oude top/bodem | Verliest duidelijk (−0,16 tot −0,21 R) |
| Doorbreken van oude top/bodem | Licht positief (+0,07 tot +0,15 R), niet bewezen |
| Gebroken weekzone | Niet te beoordelen |

```bash
python scripts/fetch_binance_history.py --timeframes 15m --end 2026-12-05 --symbols <65 munten>
python scripts/research/daily_band_strategy.py daily --out daily.csv        # 14 munten
python scripts/research/daily_band_strategy.py --universe 65 daily          # 65 andere
python scripts/research/daily_band_strategy.py chop --trades daily.csv --variant raw_band_t2
python scripts/research/daily_band_strategy.py lower --tfs 5m --out lower5m.csv
python scripts/research/daily_band_strategy.py sharp --trades lower5m.csv --variant "main_sl2%"
python scripts/research/daily_band_strategy.py pivots --mode fade
python scripts/research/daily_band_strategy.py --universe 65 pivots --mode break
```

## Papieren test van de trendstrategie (gestart 2026-12-08)

De dagstrategie `trend_breakout_v1` loopt op papier: er worden geen orders geplaatst.

- **Stand:** `paper/trend_breakout/STATUS.md` (leesbaar), `trades.csv` en `positions.csv`.
- **Instellingen:** `config/trend_paper.yaml`. Start $10.000, 0,5% risico per trade, 26
  munten: van de 79 geteste munten degene die nog verhandeld worden en over de laatste 30
  dagen gemiddeld minstens $15 miljoen per dag omzetten.
- **Werking:** `scripts/run_trend_paper.py` haalt de dagcandles opnieuw op uit het publieke
  Binance-archief, speelt de regels na vanaf de startdatum en schrijft de stand opnieuw.
  Er is geen opgeslagen toestand: een gemiste of dubbele run kan niets stukmaken. Open
  posities die er vóór de startdatum al "zouden zijn" tellen niet mee; de rekening begint leeg.
- **Regels:** `src/trendpaper/replay.py`. Op alle 79 munten over 2020–2026 geeft deze code
  exact dezelfde 2.297 trades als de eerder gecontroleerde backtest.
- **Vertraging:** het archief verschijnt 8 tot 12 uur na het dagslot (00:00 UTC). De instap
  telt op de openingskoers van de dag, zoals in de backtest. Voor meehandelen met echt geld
  is later een directe koersbron nodig.
- **Funding** van de lopende maand komt pas na afloop van de maand in het archief en telt
  tot dan als nul.

Wat de test moet laten zien: of het resultaat per trade in de buurt blijft van de backtest
(+0,15 R tot +0,27 R, met 30 tot 50% terugval onderweg). Dat vraagt minstens enkele
tientallen gesloten trades; een paar weken zegt niets.

```bash
python scripts/run_trend_paper.py                 # stand bijwerken
python scripts/run_trend_paper.py --start 2026-06-01 --out /tmp/proef   # wat als eerder gestart
```

## Datafout gevonden en hersteld (2026-12-07)

In de maandbestanden van het Binance-archief ontbreken voor 30 munten (alfabetisch vanaf
FIL, waaronder SOL, XRP, ZEC, LTC en TRX) vijf dagen: 26–28 februari en 1–2 april 2022, op
alle timeframes. De dagbestanden van die dagen bestaan wel. `download_klines` vult zulke
gaten nu aan uit de dagbestanden (`fill_gaps`); de lokale data is hersteld.

Alle tabellen hierboven van vóór deze datum zijn met die vijf ontbrekende dagen berekend.
Nagerekend op de herstelde data: de dagstrategie geeft exact dezelfde 2.297 trades en
+0,27 R; de hoofdversie van de band-retest verschuift per timeframe hooguit 0,02 R; de
cijfers van "Dagkaart eerst" hooguit 0,01 R. Geen enkele conclusie verandert.

## Tweede ronde dagkaart: alleen BTC, score per trade (getest op 2026-12-07)

Script: `scripts/research/btc_setup_score.py`, grafieken: `scripts/research/plot_setup_examples.py`
(uitvoer in `docs/voorbeelden/`). Gevraagd: alleen BTC; bij een dagcandle die in één keer
door de band gaat en groot is, instappen op 5m/15m/1h en niet op de dag-retest; de limiet
van 12 candles voor de dag-retest laten vallen; toppen en bodems op de dagkaart beter
herkennen; elke trade een score geven en de winstkans per score bekijken.

BTC alleen is weinig: 80 trades op de dagkaart in zeven jaar. Daarom staat bij elk cijfer
ook hetzelfde cijfer voor de 13 andere munten met 5m-data. Een BTC-uitkomst die daar niet
terugkomt, is waarschijnlijk toeval.

### Wat is aangepast

* `retest_window=0` in de simulator betekent: geen limiet. De opzet blijft staan tot de
  dagband de andere kant op breekt.
* "Doorbraak in één candle": de dagcandle sluit voorbij de band en de candle ervoor sloot
  aan de andere kant. "Groot": het bereik van die candle is minstens 1,5 keer de ATR(14).
  Let op: op de dagkaart is de band smal, dus 48 van de 80 BTC-doorbraken gaan in één
  candle. Pas "en groot" maakt het bijzonder (22 van de 80).
* Instap op de lagere timeframe: de gewone band-retest van die timeframe (stop 2%, doel op
  de eerstvolgende bekende zone, uitstap in twee stappen), alleen in de richting van de
  dagdoorbraak en alleen tot 5 dagen erna. Twee startmomenten getest: na het slot van de
  dagcandle, en al tijdens de dag zelf zodra een 5m-candle voorbij de dagband sluit.
* Toppen en bodems: nieuwe functie `find_swings` ("zigzag"). Een top telt pas als de prijs
  er minstens 2 (of 3) keer de dag-ATR onder is gesloten. Dat geeft minder, grotere toppen
  en bodems dan de oude regel met 5 candles links en rechts (BTC: 150 in plaats van 285).

### 1. Dag-retest zonder limiet van 12 candles

| | BTC | 13 andere munten |
|---|---|---|
| met limiet van 12 | 78 trades, −0,15 R (−0,39..+0,18) | 1.030 trades, +0,60 R (+0,11..+1,19) |
| zonder limiet | 80 trades, +0,15 R (−0,31..+0,78) | 1.184 trades, +0,56 R (+0,14..+1,06) |
| retest later dan 12 candles | 25 trades, +0,65 R | 321 trades, +0,14 R (−0,14..+0,45) |
| retest binnen 12 candles | 55 trades, −0,08 R | 863 trades, +0,71 R (+0,15..+1,40) |
| sinds 2023, zonder limiet | 45 trades, −0,12 R | 639 trades, +0,06 R (−0,09..+0,25) |

De limiet weglaten kost niets en levert niets aantoonbaars op. Bij BTC lijken de late
retests beter, bij de andere munten juist slechter; dat spreekt elkaar tegen. Het plusje
van de andere munten komt net als eerder uit vijf trades van 2020–2021 (546 van de 658 R).

"Geen trade op de dag-retest na een doorbraak in één candle": geen steun. BTC: retests na
zo'n doorbraak +0,30 R (48 trades), na een gewone doorbraak −0,07 R (32). Andere munten:
+0,55 R tegen +0,57 R. Na een *grote* doorbraak in één candle: BTC +0,11 R (22 trades)
tegen +0,17 R voor de rest; andere munten +0,21 R tegen +0,66 R. Alleen dat laatste wijst
een beetje in de richting van de regel, en de marges overlappen.

### 2. Grote doorbraak in één dagcandle → instap op 5m, 15m of 1h

Gemiddeld resultaat per trade in R na kosten (95%-marge tussen haakjes waar er genoeg
trades zijn).

| BTC | alle trades van die timeframe | na slot dagcandle, groot | vanaf het moment zelf, groot |
|---|---|---|---|
| 5m | 1.198: −0,06 | 60: +0,18 (−0,02..+0,36) | 67: +0,15 (−0,04..+0,34) |
| 15m | 704: −0,05 | 54: −0,02 (−0,31..+0,34) | 55: −0,04 (−0,34..+0,33) |
| 1h | 350: −0,10 | 16: +0,32 | 16: +0,32 |

| 13 andere munten | alle trades | na slot dagcandle, groot | vanaf het moment zelf, groot |
|---|---|---|---|
| 5m | 26.126: −0,05 | 1.124: 0,00 (−0,09..+0,08) | 1.354: −0,01 (−0,09..+0,07) |
| 15m | 14.926: −0,05 | 757: +0,01 (−0,12..+0,16) | 810: +0,01 (−0,13..+0,16) |
| 1h | 7.315: +0,02 | 283: −0,06 (−0,23..+0,13) | 295: −0,06 (−0,22..+0,13) |

Bij BTC lijkt 5m na een grote dagdoorbraak te werken (+0,15 tot +0,18 R, 68% winnende
trades), en "klein" doet het slechter (−0,10 R, 37 trades). Maar: het zijn 60–67 trades uit
maar 25 doorbraken, de marge loopt door nul, sinds 2023 is het 0,00 R (24 trades), en de
13 andere munten geven precies nul. Per munt loopt dezelfde regel van −0,29 R (TRX) tot
+0,43 R (SOL); BTC zit daar gewoon tussenin. Dit is dus geen bewezen voordeel. Wat wel
klopt: het filter haalt de verliezende 5m-strategie (−0,05 R) naar ongeveer nul.

### 3. Toppen en bodems op de dagkaart, met de betere herkenning

Eerste terugkeer naar een top of bodem, stop 0,5 ATR, doel 2 R (bij "na afwijzing": stop
achter de afwijzende candle).

| | BTC | 13 andere munten |
|---|---|---|
| ertegenin, oude regel (5 candles) | 285: −0,30 R (−0,47..−0,12) | 3.670: −0,21 R (−0,26..−0,15) |
| ertegenin, zigzag 2 ATR | 150: −0,31 R (−0,54..−0,06) | 2.064: −0,18 R (−0,25..−0,10) |
| ertegenin, zigzag 3 ATR | 83: −0,22 R (−0,56..+0,15) | 978: −0,22 R (−0,32..−0,13) |
| ertegenin na afwijzing op dagslot, zigzag 2 ATR | 66: −0,42 R (−0,69..−0,15) | 972: −0,11 R (−0,24..+0,02) |
| meegaan met de doorbraak, oude regel | 285: +0,09 R (−0,10..+0,29) | 3.670: +0,15 R (+0,08..+0,23) |
| meegaan met de doorbraak, zigzag 2 ATR | 150: +0,07 R (−0,19..+0,33) | 2.064: +0,13 R (+0,04..+0,22) |
| meegaan met de doorbraak, zigzag 3 ATR | 83: −0,01 R (−0,33..+0,28) | 978: +0,13 R (+0,01..+0,24) |

De betere herkenning verandert de uitkomst niet. Een top of bodem is een goed signaal voor
de *doorbraak* (meegaan), niet voor de terugkaatsing. Ook wachten tot een dagcandle het
niveau eerst afwijst helpt niet. De nieuwe herkenning geeft wel minder en duidelijkere
niveaus, wat prettig is als doel (take-profit) en voor de score.

### 4. Score per trade

Acht punten, elk één punt, vooraf vastgelegd en bekend op het moment van instap:
dagband aan de goede kant; weekband aan de goede kant; doorbraak in één dagcandle in de
richting van de trade (hooguit 5 dagen oud); die candle was groot; een dagtop of -bodem
ligt vlak achter de instap (binnen 1,5 keer de stopafstand); minstens 2 R ruimte tot de
eerste zone; weekband ligt niet in de weg (niet erin en niet binnen 2 R ervoor); dagkaart
niet zijwaarts (hooguit 2 wisselingen van bandzijde in 40 dagen).

Alle band-retest-trades (5m, 15m, 1h, 4h en 1d zonder limiet):

| score | BTC: trades, winnend, gemiddeld | 13 andere (5m/15m/1h): trades, winnend, gemiddeld |
|---|---|---|
| 0 | 36, 50%, +0,04 R | 670, 42%, −0,17 R |
| 1 | 216, 46%, −0,12 R | 4.453, 45%, −0,06 R |
| 2 | 496, 48%, −0,07 R | 9.886, 46%, −0,06 R |
| 3 | 626, 48%, −0,08 R | 12.676, 46%, −0,03 R |
| 4 | 552, 46%, −0,09 R | 10.231, 46%, −0,04 R |
| 5 | 472, 42%, −0,05 R | 8.186, 45%, 0,00 R |
| 6 | 122, 47%, −0,04 R | 1.937, 46%, −0,05 R |
| 7 | 22, 64%, +0,08 R | 301, 43%, −0,17 R |
| 8 | 4, 100%, +0,95 R | 27, 33%, +1,53 R |

De score sorteert trades niet. De winstkans is bij elke score 42–50%; de samenhang tussen
score en resultaat is nul (BTC −0,07, andere munten −0,03). Score 6 of hoger: BTC 148
trades, 51% winnend, 0,00 R; andere munten 2.591 trades, 42% winnend, −0,01 R. De 26
BTC-trades met score 7–8 zien er goed uit, maar bij de andere munten doet score 7 het
slecht (−0,17 R).

Per punt, BTC (gemiddelde met / zonder): eendaagse doorbraak +0,11 / −0,09 R; weekband
goede kant −0,03 / −0,11 R; weekband niet in de weg −0,05 / −0,13 R; top of bodem achter
de instap −0,05 / −0,09 R. De andere vier punten wijzen de verkeerde kant op: dagband
goede kant −0,09 / −0,05 R, 2 R ruimte −0,11 / −0,04 R, niet zijwaarts −0,10 / −0,02 R.
Bij de 13 andere munten is elk verschil hooguit 0,09 R.

### Voorbeelden (`docs/voorbeelden/`)

Voor BTC en ETH, gekozen met een vaste regel (de situatie van de foto, of de laatste), niet
op het oog. Elke figuur heeft bovenaan een overzicht en onderaan de trade zelf; onder de
titel staan instap, stop, doel en uitstap met datum en tijd in UTC (en Belgische/
Nederlandse tijd). Koersen zijn van Binance-perp (`BTCUSDT.P`, `ETHUSDT.P` op TradingView).

* `a1_`, `a2_`: de twee situaties van de foto's (28 feb 2022 en 1 okt 2021). De
  doorbraakdag is als gekleurde strook getekend op de dagkaart én op de 5m-kaart.
* `b1_`, `b2_`: laatste winnende en laatste verliezende 5m-trade na een grote
  dagdoorbraak, per munt.
* `c_`: de laatste lokale top en bodem (zigzag 2 ATR) waar de prijs binnen 150 dagen op
  terugkwam, met de trade ertegenin (stop 0,5 ATR, doel 2 R) en in tekst wat meegaan met
  de doorbraak gaf. Dit is de test uit punt 3; de bot handelt dit niet in de hoofdstrategie.
* `d_`: de laatste 1h-trade waarvan het doel de rand van een weekzone was en die dat doel
  haalde. Weekzones gebruikt de bot als doel en als filter (geen long vlak onder een zone,
  geen short vlak erboven), niet als instap. BTC 1h: 40 trades met een weekzone als doel,
  12 keer gehaald, gemiddeld +0,18 R; ETH: 71 trades, 18 keer gehaald, +0,04 R.

### Samengevat

* Geen enkel onderdeel van deze ronde geeft een aantoonbaar voordeel. Het beste spoor is
  "5m-instap na een grote doorbraak in één dagcandle" bij BTC, maar dat rust op 25
  gebeurtenissen en komt bij 13 andere munten niet terug.
* Meer punten die samenvallen geeft geen hogere winstkans. Een score op deze acht punten
  is dus niet bruikbaar om trades te kiezen.
* Toppen en bodems: meegaan met de doorbraak werkt licht, ertegenin handelen verliest,
  ook met de betere herkenning.
* Dit is de vierde ronde tests op dezelfde zeven jaar data. Hoe meer varianten, hoe groter
  de kans dat er één toevallig goed uitkomt. Een BTC-plusje van 60 trades telt daarom niet
  als bewijs; alleen een papieren test vooruit in de tijd kan dat geven.

## Uitstappen: valt de winst terug naar nul? (getest op 2026-12-07)

Script: `scripts/research/exit_variants.py`. Aanleiding: op de grafiek leek de stop eerst
mee omhoog te gaan en daarna terug te vallen naar de instapprijs. Dat zijn twee aparte
stops. De positie wordt in twee helften gesloten: helft 1 gaat eruit op het doel (of op een
strakke meeschuivende stop achter de band van de instap-timeframe); helft 2 krijgt vanaf
+1 R de stop op de instapprijs en schuift daarna pas mee achter de band van een hogere
timeframe. Een stop gaat in de simulator nooit achteruit.

De klacht klopt wel voor helft 2: die eindigt vaak op de instapprijs. Zo eindigen trades nu
(BTC + ETH): 40–54% op de eerste stop-loss, 16–34% op de instapprijs, 12–34% op een
meeschuivende stop.

Vijf manieren van uitstappen op dezelfde instappen (gemiddeld per trade in R na kosten):

| BTC + ETH | nu (twee helften) | alles op het doel | rest 50% vastzetten | rest strakke trail | vast doel 2 R, stop blijft |
|---|---|---|---|---|---|
| 5m na grote dagdoorbraak | +0,06 | +0,10 | +0,07 | +0,09 | **+0,21** (−0,00..+0,41) |
| 5m | −0,06 | −0,05 | −0,06 | −0,06 | −0,06 |
| 15m | −0,03 | −0,03 | −0,03 | −0,04 | −0,07 |
| 1h | −0,03 | −0,05 | −0,03 | −0,02 | −0,10 |
| 4h | −0,02 | −0,12 | 0,00 | −0,07 | −0,15 |
| 1d | **+0,44** | −0,01 | −0,03 | −0,04 | −0,09 |

| 12 andere munten | nu | alles op het doel | rest 50% vastzetten | rest strakke trail | vast doel 2 R |
|---|---|---|---|---|---|
| 5m na grote dagdoorbraak | −0,01 | +0,02 | −0,01 | +0,02 | +0,02 |
| 5m | −0,05 | −0,04 | −0,05 | −0,05 | −0,04 |
| 15m | −0,05 | −0,04 | −0,05 | −0,05 | −0,03 |
| 1h | +0,02 | −0,02 | 0,00 | −0,01 | 0,00 |
| 4h | +0,07 | −0,03 | +0,03 | +0,04 | 0,00 |
| 1d | **+0,54** | +0,05 | +0,38 | +0,21 | +0,04 |

"Rest 50% vastzetten": zodra helft 1 op het doel is gesloten, gaat de stop van helft 2 naar
halverwege instap en doel (`runner_lock=0.5`). "Rest strakke trail": helft 2 volgt de band
van de instap-timeframe (`runner_trail="tight"`).

* Op 5m, 15m en 1h maakt de manier van uitstappen bijna niets uit: alles ligt tussen −0,10
  en +0,02 R. Een andere stop verdeelt hetzelfde resultaat anders (meer kleine winsten of
  minder grote), maar maakt het gemiddelde niet beter. Het probleem zit daar in de
  instappen, niet in de stop.
* Op 4h en vooral 1d is de ruime tweede helft juist waar de winst vandaan komt (de enkele
  lange trend). Die strakker zetten kost daar het meeste.
* Alleen bij "5m na een grote dagdoorbraak" doet een simpel vast doel van 2 R met een stop
  die blijft staan het beter bij BTC + ETH (+0,21 R, 42% winnend, 192 trades). De marge
  raakt nul en bij de 12 andere munten is het +0,02 R. Geen bewijs, wel de beste kandidaat
  voor een papieren test.

## Handelt de bot wel zoals bedoeld? Filters, doelen en "echt grote" doorbraak (getest op 2026-12-07)

Aanleiding: bij het voorbeeld van de BTC-top van 82.829 (21 sep 2026) stond een short
getekend. Dat was een **testtrade** (tegen een dagtop in handelen), geen trade van de
strategie; de grafieken `c_…` zeggen dat nu ook in de titel. De vraag erachter is wel
terecht: waarom nam de bot daarvóór geen long met die weerstand als doel?

### Wat de bot in dat geval deed

* Ma 17 aug 2026: dagcandle sluit boven de band (doorbraak omhoog).
* Wo 9 sep 2026: eerste keer terug op de dagband (77.972). De bot wilde long, maar sloeg de
  trade over: de dichtste weekzone begon al op 78.914, dus het doel lag veel dichterbij dan
  de stop (74.170).
* De bot telde op dat moment **12 weekzones tussen 60.000 en 100.000**, gemiddeld om de 3%.
  Daardoor ligt er bijna altijd een "weerstand" vlak boven de instap.
* Op 4h, 1h, 15m en 5m nam de bot op 5–6 sep wel longs (doel dagtop 81.500); alle vier
  raakten op 8 sep de stop van 2%.

Grafiek: `docs/voorbeelden/f_BTC_retest_9-sep-2026_weekzones_vs_dagtop.png`.

### Hoeveel retests weigert de bot, en waarom

BTC + ETH, aantal retests dat de strategie zag en wat ermee gebeurde:

| | retests | trade | weekzone te dichtbij | doel < 1R | prijs in hogere band | al in een trade |
|---|---|---|---|---|---|---|
| 5m | 92.269 | 2.910 | 11.800 | 18.686 | 8.517 | 48.065 |
| 15m | 29.273 | 1.677 | 3.886 | 6.180 | 2.631 | 14.078 |
| 1h | 6.508 | 853 | 1.018 | 1.556 | 1.054 | 1.826 |
| 4h | 1.651 | 461 | 278 | 227 | 201 | 433 |
| 1d | 579 | 176 | 86 | 46 | 0 | 187 |

### Dezelfde strategie met de filters eraf en met een ander doel

Gemiddeld resultaat per trade in R (`scripts/research/filter_check.py`):

* **zone_doel**: een weekzone vlak voor de instap blokkeert niet meer, ze is alleen doel;
* **geen_filter**: daarbovenop mag het doel dichterbij dan 1R liggen en mag de prijs in de
  band van de hogere timeframe staan;
* **swing_doel**: geen zone-filter, en het doel is alleen de dichtste *grote* top of bodem
  van de dagkaart (een top waar de prijs minstens 2 dag-ATR van is weggelopen;
  `target_levels="swing"`). Ligt die dichterbij dan 1R, dan geen trade.

| BTC + ETH | nu | zone_doel | geen_filter | swing_doel |
|---|---|---|---|---|
| 5m | −0,06 | −0,06 | −0,05 | −0,05 |
| 15m | −0,03 | −0,02 | −0,05 | −0,02 |
| 1h | −0,03 | −0,04 | −0,04 | +0,02 |
| 4h | −0,02 | +0,05 | +0,06 | +0,11 |
| 1d | +0,44 | +0,38 | +0,34 | **+0,94** |

| 12 andere munten | nu | zone_doel | geen_filter | swing_doel |
|---|---|---|---|---|
| 5m | −0,05 | −0,05 | −0,05 | −0,05 |
| 15m | −0,05 | −0,06 | −0,05 | −0,06 |
| 1h | +0,02 | +0,01 | −0,02 | −0,01 |
| 4h | +0,07 | +0,06 | +0,08 | +0,06 |
| 1d | +0,54 | +0,55 | +0,44 | +0,54 |

* De filters hielden op 5m, 15m en 1h geen winst tegen: ook zonder filters blijft het rond
  of onder nul. De trades die de bot weigerde, verliezen daar gemiddeld ook.
* Op de dagkaart helpt het grote-dagtop-doel bij BTC + ETH (173 trades, 95%-marge +0,14 tot
  +2,12 R) en verandert het bij de andere munten niets aan het gemiddelde. Over alle 14
  munten sinds 2023: +0,05 R (nu) tegen +0,29 R (marge +0,01 tot +0,61).
* Het winstpercentage is laag (21–24%); de winst komt nog steeds uit weinig grote trades
  (de 5 beste zijn 630 van de 987 R).

### "Echt grote" doorbraak

De oude regel (dagbereik ≥ 1,5 ATR) liet ook kleine candles in een rustige markt toe:
46 dagen bij BTC. Nieuwe regel (`BIG_QUANTILE`, `BIG_ATR` in `btc_setup_score.py`): de candle
gaat in één keer door de band, hoort bij de 5% grootste dagcandles van het afgelopen jaar én
is minstens 1,5 keer een normale dag. Bij BTC blijven 16 dagen over (o.a. 1 okt 2021 en
28 feb 2022), bij ETH 10. Overzicht: `docs/voorbeelden/e_BTC_grote_dagdoorbraken.png` en
`e_ETH_…`.

Instap op de retest in de richting van de doorbraak, op de doorbraakdag en de vijf dagen
erna (`scripts/research/big_break.py`), gemiddeld per trade in R:

| | oud, uitstap nu | oud, vast 2R | groot, uitstap nu | groot, vast 2R |
|---|---|---|---|---|
| BTC 5m | +0,15 (67) | +0,33 (77) | +0,33 (34) | **+0,73 (39)** |
| BTC + ETH 5m | +0,06 (168) | +0,21 (192) | +0,21 (66) | **+0,52 (81)** |
| BTC + ETH 15m | +0,04 (126) | +0,23 (144) | +0,30 (47) | +0,56 (60) |
| 12 andere 5m | −0,01 (1.253) | +0,02 (1.401) | −0,06 (512) | +0,04 (556) |
| 12 andere 15m | 0,00 (739) | −0,02 (823) | −0,10 (278) | 0,00 (296) |

(tussen haakjes het aantal trades)

* BTC + ETH, 5m, groot, vast 2R: 95%-marge +0,28 tot +0,77 R; 2020–22 +0,59 R, sinds 2023
  +0,41 R (marge −0,01 tot +0,83). Bij BTC 11 van de 12 gebeurtenissen met trades positief,
  bij ETH 6 van de 9.
* Het zijn weinig gebeurtenissen (BTC 16, ETH 10 in zeven jaar) en bij de 12 andere munten
  is er niets te zien. Dit is de sterkste kandidaat tot nu toe, geen bewijs.

## Instap in het midden van de band en een stop die de prijs volgt (getest op 2026-12-09)

Twee vragen: (1) de bot stapt in zodra de prijs de band raakt — wat als hij pas instapt in
het **midden** van de band? (2) veel trades eindigen op de instapprijs — kan de stop de
prijs beter volgen? Code: `scripts/research/entry_stop_variants.py`.

**Instap**: *rand* = limietorder op de dichtste rand van de band (zoals het was); *midden* =
limietorder halverwege de band (`entry_depth=0.5`); raakt de prijs alleen de rand, dan is er
geen trade. De eerste stop wordt op dezelfde manier bepaald.

**Stop** (eerste stop en doel zijn overal gelijk):

* *nu*: bij +1R naar de instap, daarna achter de band.
* *volg 1R*: zoals nu, en vanaf +1R volgt de stop ook de beste prijs op 1R afstand
  (`peak_trail_r=1`): bij +1,5R staat hij op +0,5R, bij +2R op +1R.
* *volg 0,5R*: hetzelfde op 0,5R afstand: bij +1R springt de stop naar +0,5R.
* *later*: de stop gaat pas bij +2R naar de instap in plaats van bij +1R (`be_trigger_r=2`).

Gemiddeld resultaat per trade in R, BTC + ETH (tussen haakjes de 12 andere munten):

| Opzet | rand, nu | midden, nu | rand, volg 1R | rand, volg 0,5R | rand, later |
|---|---|---|---|---|---|
| 5m | −0,06 (−0,05) | −0,06 (−0,04) | −0,06 (−0,05) | −0,06 (−0,05) | −0,06 (−0,04) |
| 15m | −0,03 (−0,05) | −0,03 (−0,06) | −0,04 (−0,05) | −0,04 (−0,05) | −0,02 (−0,05) |
| 1h | −0,03 (+0,02) | −0,04 (0,00) | −0,06 (−0,03) | −0,07 (−0,04) | −0,07 (+0,04) |
| 4h | −0,02 (+0,07) | −0,03 (+0,10) | −0,11 (−0,02) | −0,09 (−0,03) | +0,01 (+0,11) |
| 1d | +0,44 (+0,54) | +0,37 (+0,40) | −0,08 (+0,04) | −0,02 (+0,01) | +0,48 (+0,69) |
| 1d, grote dagtop als doel | +0,94 (+0,54) | +0,39 (+0,48) | −0,03 (+0,04) | 0,00 (+0,01) | +0,98 (+0,66) |
| 5m na echt grote dagdoorbraak | +0,21 (−0,06) | +0,31 (+0,06) | +0,25 (+0,02) | +0,21 (0,00) | +0,41 (−0,03) |
| 15m na echt grote dagdoorbraak | +0,30 (−0,10) | +0,44 (−0,09) | +0,28 (+0,03) | +0,24 (+0,02) | +0,39 (−0,09) |

Hoe de trades eindigen (BTC + ETH, rand): met *nu* eindigt 16% (5m) tot 34% (4h, 1d) op de
instapprijs en ongeveer de helft op de eerste stop. Met *volg* eindigt niets meer op de
instapprijs: de helft sluit met winst op de volgende stop, de andere helft op de eerste
stop. Het winstpercentage gaat naar ongeveer 50%, maar de winsten zijn klein.

* **Midden van de band**: op 5m, 15m, 1h en 4h maakt het geen verschil (de band is daar
  smal: op 5m scheelt het enkele dollars per BTC). Op de dagkaart is het slechter: de stop
  staat dichter bij de instap en wordt vaker geraakt (winstpercentage 24% → 19%). Alleen na
  een echt grote dagdoorbraak is het iets beter, binnen de foutmarge.
* **Stop die de prijs volgt**: doet precies wat gevraagd is (geen trades meer terug op de
  instap), maar het gemiddelde wordt er niet beter van, en op 4h en 1d verdwijnt de winst
  (+0,44 → −0,08; +0,94 → −0,03). De grote trends die daar het geld verdienen worden er na
  een paar uur uit gestopt. Voorbeeld: `g2_BTC_grootste_dagwinnaar.png` (+16,7R wordt
  +0,2R).
* **Later naar de instap** (pas bij +2R): overal gelijk of iets beter dan nu op 4h, 1d en na
  een grote doorbraak. De verschillen vallen binnen de foutmarge; het is een aanwijzing dat
  de stop eerder te vroeg dan te laat naar de instap gaat.
* Voorbeelden: `docs/voorbeelden/g1…g5`. In `g3` (foto 1 van de gebruiker) is het voorstel
  beter: +1,3R in plaats van +0,8R.

## Stop in het midden van de band na het eerste doel, en 5m alleen zolang het volatiel is (getest op 2026-12-09)

Twee regels van de gebruiker, letterlijk nagebouwd. De volledige tabellen, de denkwijze, de
kritiek en de vragen voor een controleur staan in `docs/VRAAG_AAN_GEMINI.md`.

**Regel 1 — stop na het eerste doel** (`tp_band_stop=0.5`): zodra de eerste helft op het doel
is gesloten, gaat de stop van de tweede helft naar het midden van de band van de
instap-timeframe en schuift hij na elke gesloten candle mee. Hij gaat nooit achteruit.

Gemiddeld R per trade, BTC + ETH (tussen haakjes de 12 andere munten):

| Opzet | stop zoals het was | stop in het midden van de band na het doel |
|---|---|---|
| 5m | −0,06 (−0,05) | −0,06 (−0,05) |
| 15m | −0,03 (−0,05) | −0,04 (−0,04) |
| 1h | −0,03 (+0,02) | −0,01 (0,00) |
| 4h | −0,02 (+0,07) | −0,07 (+0,04) |
| 1d | +0,44 (+0,54) | 0,00 (+0,23) |
| 1d, grote dagtop als doel | +0,94 (+0,54) | +0,26 (+0,28) |
| 5m na echt grote dagdoorbraak | +0,21 (−0,06) | +0,30 (0,00) |
| 15m na echt grote dagdoorbraak | +0,30 (−0,10) | +0,35 (+0,06) |

* Op 5m/15m na een grote doorbraak en op 1h iets beter, binnen de foutmarge.
* Op 4h en 1d slechter: de vijf beste dagtrades (alle munten) leveren 256R in plaats van
  630R. De lange trend wordt eerder afgesloten.
* Het probleem "terug naar de instap" blijft voor trades die het doel nooit halen
  (14–36% van de trades).
* Voorbeelden: `docs/voorbeelden/h1…h5`. In `h1` (BTC dag-retest sep 2026) +1,2R in plaats
  van +0,5R; in `h3` (foto 1) +1,5R in plaats van +0,8R.

**Regel 2 — 5m/15m alleen zolang het volatiel is** (`build_gates`: `big_24h`, `big_hot`,
`big_24h_hot`). Het oude venster was: de dag van de echt grote dagcandle en de 5 dagen erna.
Nieuw: alleen de eerste 24 uur nadat de beweging groot werd; of alleen op momenten waarop
de laatste 2 uur minstens een halve dag-ATR bewogen; of beide.

BTC + ETH, gemiddeld R (aantal trades), stop zoals het was:

| Venster | 5m | 15m |
|---|---|---|
| dag van de candle + 5 dagen (oud) | +0,21 (66) | +0,30 (47) |
| eerste 24 uur | +0,21 (38) | −0,30 (22) |
| nog in beweging | +0,39 (17) | −0,53 (11) |
| 24 uur én nog in beweging | +0,50 (11) | −0,90 (7) |

* De regel doet wat gevraagd is: veel minder trades, niets meer in het rustige stuk dagen
  later (BTC: 80 → 22 → 12 → 5 dagen waarin de bot mag handelen, over zeven jaar).
* Beter wordt het niet aantoonbaar: bij "eerste 24 uur" is het 5m-gemiddelde gelijk en ligt
  nul binnen de foutmarge (−0,15 tot +0,64); bij 11–17 trades is er geen marge te geven.
  De trades in de dagen erna haalden ook ongeveer +0,21R.
* "Nog in beweging" botst met de retest zelf: die ontstaat als de prijs rustig terugzakt.
  In beide BTC-voorbeelden blijft er met die regel geen trade over.
* Op de 12 andere munten ligt geen enkele variant aantoonbaar boven nul.
* Voorbeelden: `docs/voorbeelden/i1…i3` (alle 5m-trades na één grote dagcandle, drie
  regels onder elkaar).

## Winst nemen in drie stappen ("trap") en minder weekzones (getest op 2026-12-09)

Voorstel van de gebruiker: **50% van de positie sluiten op +1R, 25% op +2R, de laatste 25%
op het steun- of weerstandsniveau** (het doel). Alle drie met een limietorder, dus lagere
kosten dan een uitstap op de stop. Zo is het ingevuld (`ladder_r=(1, 2)`,
`ladder_frac=(0.5, 0.25)`):

* Ligt het niveau dichterbij dan 2R, dan vervalt de stap op 2R en sluit het niveau alles
  wat er nog staat ("hij neemt ook winst als hij bij die zones komt").
* Is er geen niveau, dan loopt de laatste 25% door op de stop.
* Eén stop voor de hele positie: bij +1R naar de instap; daarna volgt hij het midden van de
  band (*trap, stop midden band*) of schuift hij ruim mee achter de band van de hogere
  timeframe (*trap, ruime stop*).

Gemiddeld R per trade, BTC + ETH (tussen haakjes de 12 andere munten):

| Opzet | zoals het was | trap, stop midden band | trap, ruime stop |
|---|---|---|---|
| 5m | −0,06 (−0,05) | −0,05 (−0,04) | −0,04 (−0,03) |
| 15m | −0,03 (−0,05) | −0,03 (−0,04) | −0,03 (−0,04) |
| 1h | −0,03 (+0,02) | −0,04 (−0,02) | −0,04 (−0,01) |
| 4h | −0,02 (+0,07) | −0,07 (−0,02) | −0,07 (−0,03) |
| 1d | +0,44 (+0,54) | −0,05 (+0,02) | −0,03 (+0,03) |
| 1d, grote dagtop als doel | +0,94 (+0,54) | −0,01 (+0,06) | 0,00 (+0,06) |
| 5m na echt grote dagcandle (5 dagen) | +0,21 (−0,06) | +0,27 (+0,02) | +0,28 (+0,02) |
| 15m na echt grote dagcandle (5 dagen) | +0,30 (−0,10) | +0,28 (+0,04) | +0,37 (+0,03) |
| 5m na echt grote dagcandle (eerste 24 uur) | +0,21 (−0,06) | +0,36 (0,00) | +0,30 (0,00) |

* **5m na een echt grote dagcandle, eerste 24 uur** (BTC + ETH): 44 trades, +0,36R, 95%-marge
  +0,13 tot +0,58; winstpercentage 70%; beide munten en beide periodes positief (2020–22
  +0,45, 2023–26 +0,25); beste trade +1,6R, dus het resultaat hangt niet aan één uitschieter.
  Dit is de eerste variant waarbij de marge van de 24-uursregel boven nul ligt.
* **Dagkaart**: de winst verdwijnt (+0,44 → −0,05; +0,94 → −0,01). Na 2R is nog maar een
  kwart van de positie over, en dat kwart sluit op het eerste niveau. De lange trends worden
  niet meer meegenomen. Voorbeeld: BTC short van 4 nov 2026 was +13,4R en wordt +1,9R
  (`m03`).
* **Gewone retest op 5m, 15m, 1h**: blijft verlies. Het winstpercentage gaat naar ongeveer
  50% en geen enkele trade eindigt nog "op de instap", maar het gemiddelde blijft onder nul.
* **Kosten**: gemiddeld 0,04R per trade in plaats van 0,05R (ongeveer 20% lager).
* Dezelfde acht 5m-trades als `j01–j08`, nu met de trap (`l01–l08`): zes van de acht sluiten
  op +0,7R of meer in plaats van vier rond +0,2R; samen +3,1R in plaats van +5,4R, omdat de
  ene grote winnaar (+5,5R) nu +0,8R is.

**Minder weekzones.** De bot tekent zones op twee manieren: (1) minstens twee weektoppen of
-bodems dicht bij elkaar, (2) twee weeklonten op bijna dezelfde prijs. De tweede soort
levert de meeste zones. Zonder die tweede soort (`zone_touch=False`) liggen er binnen 25%
van de prijs gemiddeld 1,9 zones in plaats van 5,6 (BTC) en 2,2 in plaats van 6,3 (ETH).
Grafiek: `n_BTC_zones_nu_vs_minder.png`, `n_ETH_zones_nu_vs_minder.png`.

Effect op het resultaat (stop zoals het was), BTC + ETH (12 andere munten):

| Opzet | zones zoals nu | minder zones |
|---|---|---|
| 5m | −0,06 (−0,05) | −0,05 (−0,05) |
| 1h | −0,03 (+0,02) | −0,05 (0,00) |
| 4h | −0,02 (+0,07) | −0,09 (+0,07) |
| 1d | +0,44 (+0,54) | +0,69 (+0,49) |
| 5m na echt grote dagcandle (eerste 24 uur) | +0,21 (−0,06) | +0,30 (−0,03) |

Geen vaste richting: soms iets beter, soms iets slechter, alles binnen de foutmarge. Minder
zones is dus vooral een kwestie van "klopt dit met wat de gebruiker zelf tekent"; het maakt
de strategie niet aantoonbaar beter of slechter.

## Papieren test van de band-retest (gestart op 2026-12-09)

De gebruiker heeft op 2026-12-09 ja gezegd tegen een test op papier, op nieuwe candles. Er
worden geen orders geplaatst.

* Script: `scripts/run_bandretest_paper.py`; uitkomst in `paper/band_retest/STATUS.md` en
  `trades.csv`. Elke dag haalt het de nieuwste gesloten 5m-candles op en speelt het de hele
  geschiedenis opnieuw af met de vaste regels; dezelfde data geeft altijd dezelfde trades.
* De regels staan vast sinds 2026-12-09 (`PARAMS_A`, `PARAMS_B`); de test
  `tests/test_bandretest_paper.py` bewaakt dat ze niet ongemerkt veranderen.
* **Opzet A — 5m na een echt grote dagcandle**: retest van de 5m-band in de eerste 24 uur
  nadat de dagbeweging echt groot werd; 50% uit op 1R, 25% op 2R, de rest op het niveau;
  stop bij 1R naar de instap en daarna in het midden van de band; minder weekzones.
* **Opzet B — dag-retest**: retest van de dagband met de dichtste grote dagtop of -bodem als
  doel; eerste helft daar uit, tweede helft met de ruime stop achter de weekband.
* BTC en ETH zijn de test; de 12 andere munten lopen mee als controle.
* Geteld wordt vanaf 2026-12-06: de eerste candle die in geen enkele backtest is gebruikt.
* Wat de backtest gaf, om mee te vergelijken: A op BTC + ETH ongeveer 7 trades per jaar,
  +0,43R per trade; B op BTC + ETH ongeveer 25 trades per jaar, +0,94R; B op de 12 andere
  munten ongeveer 221 per jaar, +0,54R.
* Bij de start stonden er op 9 van de 14 munten nog dag-shorts open uit de daling van
  oktober–december 2026. Die tellen niet mee, maar zolang ze open staan opent opzet B op
  die munten geen nieuwe trade.
* Opzet A levert zo weinig trades dat deze test pas na vele maanden iets zegt.

## Alle regels samen op 1h en 4h, alleen BTC, ETH, SOL en BNB (getest op 2026-12-09)

De gebruiker handelt alleen BTC, ETH, SOL en BNB. Vraag: wat doen alle regels en
verbeteringen die tot nu toe besproken zijn op de 1h- en de 4h-retest?

Script: `scripts/research/htf_all_rules.py` (`run`, `report`). Elke combinatie van de regels
is doorgerekend (144 per timeframe):

* venster: altijd · alleen in de 5 dagen na een echt grote dagcandle · alleen de eerste 24 uur;
* doel: weekzones zoals nu · minder zones · dichtste grote dagtop of -bodem;
* uitstap: zoals het was · stop naar het midden van de band na het doel · trap (50% op 1R,
  25% op 2R, rest op het niveau) met de stop in het midden van de band · trap met de ruime stop;
* instap: rand van de band · midden van de band;
* wachten op de retest: hooguit 12 candles · zonder limiet.

Regel voor regel opgeteld, gemiddelde R per trade na kosten (tussen haakjes de foutmarge):

| Stap | 1h: trades | 1h: gem. R | 4h: trades | 4h: gem. R |
|---|---|---|---|---|
| Zoals het was | 1.864 | +0,05 (−0,04 tot +0,14) | 896 | +0,04 (−0,14 tot +0,25) |
| + minder zones | 2.074 | +0,04 | 1.010 | −0,01 |
| + trap, stop in het midden van de band | 2.583 | −0,02 (−0,07 tot +0,02) | 1.353 | −0,08 (−0,15 tot −0,01) |
| + alleen 5 dagen na een echt grote dagcandle | 36 | +0,46 (+0,04 tot +0,73) | 3 | te weinig |
| + alleen de eerste 24 uur | 4 | te weinig | 3 | te weinig |
| 5 dagen, zonder wachtlimiet | 90 | +0,25 (−0,06 tot +0,49) | 30 | +0,53 (+0,16 tot +0,89) |

Elke regel apart, tegenover "zoals het was":

| Regel | 1h | 4h |
|---|---|---|
| Zoals het was | +0,05 | +0,04 |
| Minder zones | +0,04 | −0,01 |
| Doel = grote dagtop/-bodem | +0,04 | +0,08 |
| Stop naar het midden van de band na het doel | +0,06 | −0,04 |
| Trap, stop in het midden van de band | −0,02 | −0,05 |
| Trap, ruime stop | 0,00 | −0,06 |
| Instap in het midden van de band | +0,04 | +0,06 |
| Wachten zonder limiet | +0,01 | +0,14 (−0,03 tot +0,35) |
| Alleen 5 dagen na een echt grote dagcandle | +0,45 (24 trades) | 2 trades |
| Alleen de eerste 24 uur | 3 trades | 2 trades |

Per munt, "zoals het was": 1h BTC −0,10 · ETH +0,01 · SOL +0,15 · BNB +0,08; 4h BTC −0,24 ·
ETH +0,17 · SOL +0,19 · BNB −0,02. Per periode: 1h 2020–22 +0,06, 2023+ +0,05; 4h 2020–22
+0,19, 2023+ −0,12.

Wat hieruit volgt:

1. **De gewone 1h- en 4h-retest is rond nul.** De foutmarge loopt aan beide kanten over nul.
   Zonder de vijf beste trades is het totaal negatief (1h: totaal +97R, beste vijf +143R;
   4h: totaal +37R, beste vijf +136R). BTC is op beide timeframes negatief.
2. **De trap en de stop in het midden van de band helpen hier niet.** De trap brengt het
   winstpercentage van 28–38% naar ongeveer 50%, maar het gemiddelde zakt onder nul; op 4h
   ligt de hele foutmarge onder nul. Zelfde oorzaak als op de dagkaart: de enkele grote
   winnaars betalen de rest, en de trap kapt die af.
3. **Minder zones, instap in het midden, doel op de dagtop**: geen aantoonbaar verschil.
4. **Alleen na een echt grote dagcandle** is het enige dat er goed uitziet, maar:
   * er blijven heel weinig trades over: 1h 24 tot 90 in zeven jaar, 4h 2 tot 30. Na een
     grote dagcandle komt de prijs zelden binnen 12 candles terug bij de 1h- of 4h-band;
   * "de eerste 24 uur" geeft 3 of 4 trades: op 1h en 4h niet bruikbaar;
   * **controle op tien munten die de gebruiker niet handelt** (ADA, AVAX, BCH, DOGE, DOT,
     LINK, LTC, TRX, XRP, ZEC), zelfde regels: 1h met alle regels −0,11 (100 trades) tegenover
     +0,46 op de vier munten; 4h zonder wachtlimiet −0,15 (103 trades) tegenover +0,53. Het
     voordeel is daar dus weg. Het kan zijn dat het alleen op grote munten werkt, maar het
     kan evengoed toeval zijn. Hetzelfde beeld bij de 5m-opzet van de papieren test: vier
     munten +0,39R (85 trades), tien andere −0,01R (329 trades);
   * er zijn 144 combinaties per timeframe bekeken: een paar goede uitkomsten horen daar
     bij toeval tussen te zitten. Dit is de tiende testronde op dezelfde data.
5. **Ter vergelijking, dezelfde vier munten op de twee opzetten van de papieren test**: 5m in
   de eerste 24 uur na een grote dagcandle met de trap: 85 trades, +0,39R (BTC +0,49, ETH
   +0,36, SOL +0,29, BNB +0,37); dag-retest met de grote dagtop als doel: 409 trades, +1,26R
   (BTC +0,65, ETH +1,21, SOL +1,72, BNB +1,33).

Conclusie: op 1h en 4h is er geen opzet die sterk genoeg is om naast de twee opzetten van de
papieren test te zetten. De beste kandidaat is "4h-retest in de 5 dagen na een echt grote
dagcandle, zonder wachtlimiet, met de trap" (30 trades, +0,53R), maar die zakt door de
controle op de andere munten.

Voorbeelden in `docs/voorbeelden/`: `p01…p06` (de laatste zes 1h-trades na een grote
dagcandle, alle regels), `q01…q06` (de laatste zes 4h-trades, zonder wachtlimiet).

## Dagkaart: fix van de doorbraakregel en vijf modules (getest op 2026-12-10)

5m, 15m, 1h en 4h liggen stil. Volledig verslag: `docs/ABLATION_1D_V3.md`.

* Baseline = de dagopzet van de papieren test met één wijziging: pas een hele dagcandle
  voorbij de band is een doorbraak. Dat haalt de fakeout van ETH 4–5 nov 2026 weg en 25–30%
  van de trades; de totale winst blijft ongeveer gelijk.
* Vijf modules los getest op BTC, ETH, SOL, BNB, ZEC (controle: 8 andere munten): ATR-stop,
  band-breedte, funding, ALT/BTC, EMA 200 (streng en asymmetrisch). Geen enkele verhoogt de
  totale R van 2020–2023 met én zonder ZEC; de combinatie is dus de baseline zelf.
* Baseline, primaire munten: 2020–2023 +456R (200 trades), 2024–2026 +179R (209 trades),
  zonder ZEC +31R (153 trades, interval −0,12 tot +0,64R per trade). Zonder de beste vijf
  trades per periode: +47R en −22R.
* Oordeel: fix houden, geen module toevoegen, niet met echt geld handelen, papieren test
  laten lopen.

## Opnieuw draaien

```bash
python scripts/fetch_binance_history.py --end 2026-12-05
python scripts/run_bandretest_backtest.py --period is
python -m pytest tests/test_bandretest.py
```
