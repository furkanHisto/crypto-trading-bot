# Controlevraag: instap in het midden van de band en een stop die de prijs volgt

*Dit document is geschreven om door een tweede AI (Gemini) of een mens te laten nakijken.
Het staat op zichzelf: de regels, de test, de uitkomsten, de zwakke punten en de vragen.
Datum: 2026-12-09. Het is een backtest op papier; er wordt niet echt gehandeld.*

Repository: <https://github.com/furkanHisto/crypto-trading-bot>, branch
`claude/band-retest-strategy`.

| Onderdeel | Bestand |
|---|---|
| Simulator | `src/bandretest/engine.py` (functies `run_stream`, `decide`, `simulate_two_step`) |
| Niveaus (toppen, bodems, weekzones) | `src/bandretest/levels.py` |
| Deze test | `scripts/research/entry_stop_variants.py` |
| Tests | `tests/test_bandretest.py` |
| Alle eerdere uitkomsten | `docs/STRATEGIE.md`, `docs/REVIEW_VOOR_GEMINI.md` (41 genummerde zwakke punten) |

## 1. De strategie in het kort

* **Band**: de zone tussen de EMA 34 en de SMA 21 van de slotkoers ("MWhalekiller").
  Bovenrand = de hoogste van de twee, onderrand = de laagste.
* **Doorbraak**: een candle ligt helemaal boven de band (long) of helemaal eronder (short);
  op de dagkaart volstaat een slot voorbij de band.
* **Retest**: na de doorbraak komt de prijs terug naar de band. Daar staat een limietorder
  in de richting van de doorbraak. Hooguit 3 retests per doorbraak; één positie tegelijk
  per timeframe.
* **Stop-loss**: net achter de andere kant van de band, met een minimum en een maximum.
  Op 5m–4h is dat vast 2% van de instap; op de dagkaart tussen 2% en 10%.
* **Doel**: het dichtste bekende niveau in de richting van de trade (band van een hogere
  timeframe, top/bodem op 4h of 1d, weekzone). Ligt het dichterbij dan 1R, dan geen trade.
* **Uitstappen in twee helften**: helft 1 sluit op het doel (of op een strakke
  meeschuivende stop achter de band van de instap-timeframe). Helft 2 heeft geen doel en
  een ruimere meeschuivende stop achter de band van een hogere timeframe. Bij +1R gaan
  beide stops naar de instapprijs. Een stop gaat nooit achteruit.
* **R** = het bedrag dat per trade wordt geriskeerd (afstand instap–eerste stop).

## 2. Hoe er getest is

* Data: Binance USDT-perpetuals, 5m-candles, 2020-01 t/m 2026-12-05, 14 munten
  (BTC, ETH, SOL, XRP, BNB, ZEC, ADA, DOGE, LINK, LTC, AVAX, DOT, BCH, TRX).
* Alle signalen op gesloten candles; de afwikkeling loopt candle voor candle op 5m.
* Pessimistische volgorde: raakt een 5m-candle zowel de stop als het doel, dan telt de stop.
  In de candle waarin de order wordt gevuld kan alleen de stop nog geraakt worden.
* Kosten: 0,02% (limiet) of 0,06% (markt/stop) per kant, 0,03% slippage op markt- en
  stoporders, plus funding.
* Foutmarge: 95%-interval met bootstrap waarbij hele kalendermaanden samen worden getrokken.

## 3. Wat er nu getest is

De gebruiker zag twee dingen in de voorbeeldtrades:

1. de bot stapt in zodra de prijs de band **raakt**; voorstel: pas instappen in het
   **midden** van de band;
2. veel trades eindigen op de instapprijs; voorstel: de stop beter laten meeschuiven.

### Instap

| Naam | Regel |
|---|---|
| rand | limiet op de dichtste rand van de band van de laatst gesloten candle (zoals het was) |
| midden | limiet op `rand − 0,5 × bandbreedte` (long) of `rand + 0,5 × bandbreedte` (short). Raakt de prijs alleen de rand, dan telt dat niet als retest en is er geen trade. De eerste stop volgt dezelfde regel als hierboven. |

### Stop (eerste stop en doel zijn in alle varianten gelijk)

| Naam | Regel |
|---|---|
| nu | bij +1R naar de instap; daarna achter de band (helft 1 strak, helft 2 ruim) |
| volg 1R | als *nu*, plus: vanaf +1R is de stop minstens `beste prijs − 1R` (long). Beste prijs = hoogste high sinds de instap. Bijgewerkt na elke gesloten 5m-candle, geldig vanaf de volgende. Geldt voor beide helften. |
| volg 0,5R | hetzelfde met 0,5R afstand (bij +1R springt de stop naar +0,5R) |
| later | de stop gaat pas bij +2R naar de instap in plaats van bij +1R; verder als *nu* |

### Opzetten

* 5m, 15m, 1h, 4h, 1d: de gewone band-retest.
* "1d, grote dagtop als doel": dag-retest waarbij alleen grote toppen/bodems van de dagkaart
  het doel zijn (zigzag: de prijs is er minstens 2 dag-ATR van weggelopen) en weekzones de
  trade niet blokkeren.
* "5m / 15m na echt grote dagdoorbraak": retest op 5m of 15m in de richting van een
  dagcandle die in één keer door de dagband ging, bij de 5% grootste dagcandles van het
  afgelopen jaar hoort én minstens 1,5 × ATR14 groot is; op die dag en de vijf dagen erna.

## 4. Uitkomsten

Gemiddeld resultaat per trade in R na kosten. Eerste getal BTC + ETH, tussen haakjes de
12 andere munten.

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

Aantal trades en winstpercentage, BTC + ETH:

| Opzet | rand, nu | midden, nu | rand, volg 1R | rand, later |
|---|---|---|---|---|
| 5m | 2.910 · 50% | 2.764 · 50% | 3.844 · 50% | 2.494 · 37% |
| 4h | 461 · 32% | 425 · 33% | 665 · 47% | 420 · 35% |
| 1d | 176 · 30% | 199 · 23% | 281 · 47% | 170 · 32% |
| 1d, grote dagtop als doel | 173 · 24% | 250 · 19% | 423 · 47% | 156 · 29% |
| 5m na echt grote dagdoorbraak | 66 · 65% | 60 · 67% | 96 · 65% | 58 · 57% |

95%-marges van de belangrijkste cijfers (BTC + ETH): 1d grote dagtop, rand, nu: +0,14 tot
+2,12 · zelfde met volg 1R: −0,15 tot +0,08 · zelfde met midden: −0,14 tot +1,27 · 5m na
grote doorbraak, rand, nu: +0,02 tot +0,42 · volg 1R: +0,11 tot +0,40 · later: +0,13 tot
+0,75.

Hoe trades eindigen (BTC + ETH, instap op de rand):

| Opzet | stop | eerste stop-loss | op de instapprijs | meeschuivende stop (winst) |
|---|---|---|---|---|
| 5m | nu | 49% | 16% | 34% |
| 5m | volg 1R | 50% | 0% | 50% |
| 1d | nu | 54% | 34% | 12% |
| 1d | volg 1R | 51% | 0% | 49% |
| 1d | later | 66% | 21% | 13% |

## 5. Conclusies die ik eruit trek

1. **Midden van de band**: op 5m t/m 4h geen verschil (de band is daar smal; op 5m gaat het
   om enkele dollars per BTC). Op de dagkaart slechter: de stop staat dichter bij de instap
   en wordt vaker geraakt. Na een echt grote dagdoorbraak iets beter, binnen de foutmarge.
2. **Stop die de prijs volgt**: haalt de trades "terug op de instap" weg en brengt het
   winstpercentage naar ongeveer 50%, maar het gemiddelde wordt niet beter. Op 4h en 1d
   verdwijnt de winst, omdat de enkele grote trend die daar het geld verdient er vroeg uit
   wordt gestopt (grootste BTC-dagtrade: +16,7R wordt +0,2R).
3. **Later naar de instap** (bij +2R): gelijk of iets beter dan nu op 4h, 1d en na een grote
   doorbraak; geen enkel verschil valt buiten de foutmarge.
4. De gewone retest op 5m, 15m en 1h blijft in elke variant rond of onder nul. Het probleem
   zit daar in de instappen, niet in de stop.

## 6. Zwakke punten die ik zelf zie

1. Dit is de zevende testronde op dezelfde zeven jaar data; elke extra variant vergroot de
   kans op een toevalstreffer.
2. De varianten hebben niet dezelfde trades. Er is één positie tegelijk per timeframe, dus
   een trade die eerder sluit laat meer nieuwe trades toe (bij *volg* 30% tot 150% meer).
   De gemiddelden per trade zijn daardoor niet gepaard.
3. Limietorder: gevuld zodra de low (high) van een 5m-candle het niveau raakt. Geen
   wachtrij, geen gedeeltelijke vulling.
4. Bij *midden* op de dagkaart is de stop korter, dus 1R is een kleinere prijsbeweging.
   Resultaten in R zijn vergelijkbaar bij vast risico per trade, niet in procenten.
5. De winst op de dagkaart komt uit weinig trades (bij "grote dagtop als doel" zijn 5
   trades samen 630 van de 987 R over 14 munten) en vooral uit 2020–2022; sinds 2023 is de gewone dag-retest +0,05R.
6. "Echt grote dagdoorbraak": BTC 16 en ETH 10 gebeurtenissen in zeven jaar; de drempels
   zijn gekozen na het bekijken van twee voorbeelden van de gebruiker.
7. Het winstpercentage telt elke trade boven 0R als winst, ook +0,05R.

## 7. Wat ik graag gecontroleerd zie

1. **Vooruitkijken**: de volgende stop gebruikt de high van een 5m-candle en geldt pas vanaf
   de volgende candle. Zit er toch ergens informatie in die op dat moment nog niet bekend
   was? (zie `simulate_two_step`, het blok met `peak_trail_r`)
2. **Instap in het midden**: is het redelijk om een retest pas te tellen als de prijs het
   midden raakt, of moet de order blijven staan nadat de rand is geraakt en later alsnog
   gevuld kunnen worden? (zie het blok met `entry_depth` in de hoofdlus van `run_stream`)
3. **Vergelijking**: is het eerlijk om varianten met verschillende aantallen trades op
   gemiddelde R per trade te vergelijken? Is totale R, of R per maand, een betere maat?
4. **Conclusie 2**: klopt de redenering dat een strakkere stop op de dagkaart de winst
   weghaalt, of is er een stopregel die de kleine winsten vasthoudt zónder de grote trends
   af te kappen (bijvoorbeeld strak voor helft 1 en ruim voor helft 2, of een stop op basis
   van ATR)? De variant "strak voor helft 1, ruim voor helft 2" is de huidige; "helft 2 op
   50% van het doel vastzetten" en "alles op het doel" zijn eerder getest en waren op 1d
   slechter (`docs/STRATEGIE.md`, hoofdstuk "Uitstappen").
5. **Conclusie 3**: is "pas bij +2R naar de instap" een echte verbetering of ruis?
6. **Statistiek**: is het maand-geclusterde interval streng genoeg, gegeven dat de winst
   uit weinig trades komt?
7. Zie je fouten in de regels van hoofdstuk 1 ten opzichte van wat een band-retest
   normaal is?
