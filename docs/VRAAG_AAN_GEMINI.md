# Ter controle: algoritme, denkwijze, uitkomsten en kritiek (stand 2026-12-09)

*Dit document is geschreven om door een tweede AI (Gemini) of een mens te laten nakijken.
Het staat op zichzelf. Het is een backtest op papier; er wordt niet echt gehandeld.
Schrijver: de AI-assistent die de code heeft gebouwd. Lees het dus als het werk van iemand
die zijn eigen huiswerk nakijkt, en zoek vooral naar wat hier níet klopt.*

Repository: <https://github.com/furkanHisto/crypto-trading-bot>, branch
`claude/band-retest-strategy`.

| Onderdeel | Bestand |
|---|---|
| Simulator | `src/bandretest/engine.py` (`run_stream`, `decide`, `simulate_two_step`) |
| Niveaus (toppen, bodems, weekzones) | `src/bandretest/levels.py` |
| "Echt grote" dagdoorbraak en de volatiliteitsregels | `scripts/research/btc_setup_score.py` (`day_ctx`, `build_gates`) |
| De tests van dit document | `scripts/research/entry_stop_variants.py` |
| Alle regels op 1h en 4h, vier munten (5.7) | `scripts/research/htf_all_rules.py` |
| Eerdere tests | `scripts/research/filter_check.py`, `scripts/research/big_break.py` |
| Automatische tests van de code | `tests/test_bandretest.py` |
| Alle eerdere uitkomsten | `docs/STRATEGIE.md`, `docs/REVIEW_VOOR_GEMINI.md` (63 genummerde zwakke punten) |
| Voorbeeldgrafieken | `docs/voorbeelden/` |

Inhoud: 1 wat de gebruiker wil · 2 het algoritme · 3 hoe er getest is · 4 mijn denkwijze ·
5 uitkomsten · 6 conclusies · 7 kritiek op mijn eigen werk · 8 wat er beter kan ·
9 vragen voor de controleur · 10 zelf narekenen.

## 1. Wat de gebruiker wil (in zijn woorden samengevat)

* Hij handelt op een **band**: de zone tussen de EMA 34 en de SMA 21 ("MWhalekiller").
* De prijs breekt door de band, komt terug (**retest**), en dan opent hij een trade in de
  richting van de doorbraak.
* Stop-loss achter de band. Take-profit op een bekend weerstands- of steunniveau.
* Positie sluiten in twee helften.
* Zijn opmerkingen van 9 december 2026, die in dit document getest zijn:
  1. niet instappen bij het aanraken van de band, maar in het **midden** van de band;
  2. de stop beter bijwerken: te veel trades vallen terug naar de instapprijs;
  3. **zodra het eerste doel is gehaald, beweegt de stop mee met de band en staat hij in
     het midden van de band**; hij mag dan niet meer onder de band blijven hangen;
  4. **5m-trades alleen als het die dag heel volatiel is**. Niet: eerst een grote pump, en
     dan in het zijwaartse stuk erna nog 5m-trades openen.

  5. (later op 9 december) **winst nemen in drie stappen**: 50% van de positie sluiten op
     +1R, 25% op +2R, de rest op het steun- of weerstandsniveau; en de bot tekent
     **te veel zones**.

## 2. Het algoritme, stap voor stap

Alles gebeurt op gesloten candles. De instap-timeframe (TF) is 5m, 15m, 1h, 4h of 1d.

**Stap 1 — band.** Bovenrand = de hoogste van EMA 34 en SMA 21 van de slotkoers,
onderrand = de laagste.

**Stap 2 — doorbraak.**
* 5m t/m 4h: een candle ligt helemaal boven de band (long) of helemaal eronder (short),
  lonten inbegrepen. Een candle die door de band heen snijdt telt niet; de eerste hele
  candle erna wel.
* 1d: een dagcandle sluit aan de andere kant van de band.

**Stap 3 — retest en instap.** Na de doorbraak ligt er een limietorder op de dichtste rand
van de band van de laatst gesloten candle. Raakt een 5m-candle dat niveau, dan is de order
gevuld. Hooguit 3 retests per doorbraak; op 5m–4h vervalt de opzet na 12 candles, op 1d
pas als de band de andere kant op breekt. Eén positie tegelijk per TF.
*Variant "midden"*: de order ligt een halve bandbreedte dieper (`entry_depth=0.5`).

**Stap 4 — eerste stop.** Net achter de andere kant van de band (0,1% buffer), met een
minimum en maximum afstand tot de instap: 5m–4h vast 2%; 1d tussen 2% en 10%.
Die afstand is **1R** (het bedrag dat de trade riskeert).

**Stap 5 — doel.** Het dichtste bekende niveau in de richting van de trade: de band van een
hogere TF, een top/bodem op 4h of 1d, of een weekzone (zone rond weektoppen en -bodems die
minstens twee keer geraakt zijn).
*Variant "grote dagtop als doel"* (alleen 1d): alleen grote toppen en bodems van de dagkaart
tellen (de prijs is er minstens 2 dag-ATR van weggelopen); weekzones blokkeren de trade niet.

**Stap 6 — filters (trade wordt overgeslagen).**
* Het doel ligt dichterbij dan 1R.
* Er ligt een weekzone binnen 2% vóór de instap.
* De prijs zit ín de band van de hogere TF (alleen 5m–4h).
* Er loopt al een trade op deze TF.

**Stap 7 — uitstappen in twee helften.**
* Helft 1 sluit op het doel, of op een strakke meeschuivende stop achter de band van de
  instap-TF.
* Helft 2 ("de loper") heeft geen doel. Zijn stop schuift ruim mee achter de band van een
  hogere TF (5m→1h, 15m en 1h→4h, 4h→1d, 1d→1w).
* Bij +1R gaan beide stops naar de instapprijs.
* Een stop gaat nooit achteruit.

**Stap 7b — nieuwe stopregel van de gebruiker (`tp_band_stop=0.5`).** Zodra helft 1 op het
doel is gesloten, gaat de stop van helft 2 naar het **midden van de band van de
instap-TF** (band van de laatst gesloten candle). Na elke volgende gesloten candle schuift
hij mee met dat midden. Hij gaat nooit achteruit, dus hij blijft minstens op de instapprijs.

**Stap 7c — winst nemen in drie stappen ("trap", `ladder_r=(1, 2)`,
`ladder_frac=(0.5, 0.25)`).** In plaats van stap 7:
* 50% van de positie sluit op +1R, 25% op +2R, de laatste 25% op het doel van stap 5. Alle
  drie zijn limietorders (0,02% kosten, geen slippage).
* Ligt het doel dichterbij dan 2R, dan vervalt de stap op 2R en sluit het doel alles wat er
  nog staat. Is er geen doel, dan loopt de laatste 25% door op de stop.
* Eén stop voor de hele positie: bij +1R naar de instapprijs. Daarna volgt hij het midden
  van de band van de instap-TF (*trap, stop midden band*) of de ruime stop van de loper uit
  stap 7 (*trap, ruime stop*).
* Binnen één 5m-candle telt eerst de stop, dan de stappen in volgorde van afstand, dan het
  doel.

**Stap 5b — minder weekzones (`zone_touch=False`).** De weekzones komen uit twee bronnen:
(1) minstens twee weektoppen of -bodems binnen 2% van elkaar; (2) twee weeklonten binnen
0,25% van elkaar, 4 tot 52 weken uit elkaar, geldig tot 26 weken na de laatste aanraking.
"Minder zones" laat bron 2 weg. Gemiddeld aantal zones binnen 25% van de prijs: BTC 5,6 →
1,9; ETH 6,3 → 2,2.

**Stap 8 — alleen voor 5m en 15m: "echt grote dagdoorbraak".** De gewone retest op 5m/15m
verliest geld (zie 5.1). Daarom is eerder een strengere opzet gemaakt: 5m/15m-trades
alleen in de richting van een dagcandle die
* in één keer door de dagband ging (gisteren sloot de dag aan de andere kant), **en**
* minstens zo groot is als de 5% grootste dagcandles van de afgelopen 365 dagen, **en**
* minstens 1,5 × de ATR van 14 dagen.

Beide drempels zijn bekend vóór de dag begint. Tijdens de dag telt de beweging sinds het
slot van gisteren, gemeten op elke gesloten 5m-candle; "de beweging werd groot" is de
eerste 5m-slotkoers voorbij de dagband waarop de beweging die drempel haalt.
* *Oud venster*: vanaf dat moment en de 5 dagen na de dagcandle.
* *Nieuw, "24 uur"* (`big_24h`): alleen de eerste 24 uur na dat moment. Is er intussen een
  dagcandle gesloten, dan moet die nog aan de goede kant van de band liggen.
* *Nieuw, "nog in beweging"* (`big_hot`): het oude venster, maar alleen op momenten waarop
  de laatste 2 uur (24 gesloten 5m-candles) samen minstens 0,5 × dag-ATR bewogen. Een
  normale 2 uur beweegt ongeveer 0,22 dag-ATR; 0,5 komt in 9% van de tijd voor.
* *Nieuw, "24 uur én nog in beweging"* (`big_24h_hot`): beide.

## 3. Hoe er getest is

* Data: Binance USDT-perpetuals, 5m-candles, 2020-01 t/m 2026-12-05, 14 munten
  (BTC, ETH, SOL, XRP, BNB, ZEC, ADA, DOGE, LINK, LTC, AVAX, DOT, BCH, TRX).
* De afwikkeling loopt candle voor candle op 5m, ook voor trades op hogere TF's.
* Pessimistische volgorde: raakt een 5m-candle zowel de stop als het doel, dan telt de
  stop. In de candle waarin de order gevuld wordt kan alleen de stop nog geraakt worden.
* Kosten: 0,02% (limiet) of 0,06% (markt/stop) per kant, 0,03% slippage op markt- en
  stoporders, plus funding.
* Uitkomst per trade in R, na kosten.
* Foutmarge: 95%-interval met een bootstrap die hele kalendermaanden samen trekt. Bij
  minder dan ongeveer 30 trades geef ik geen interval; dan is het getal alleen een
  aanwijzing.
* BTC en ETH staan apart van de 12 andere munten, omdat de gebruiker vooral BTC/ETH
  handelt en de andere 12 als controle dienen.

## 4. Mijn denkwijze

1. **Eerst precies nabouwen wat de gebruiker zegt, dan pas oordelen.** Eerder heb ik
   varianten getest die ik zelf bedacht ("stop volgt de beste prijs op 1R"). Dat was niet
   wat hij bedoelde. Nu staat zijn regel er letterlijk in (stap 7b en stap 8).
2. **Eén ding tegelijk veranderen.** Elke variant verschilt op één punt van de basis, zodat
   het verschil aan die ene regel toe te schrijven is.
3. **Altijd een controlegroep.** Een regel die op BTC/ETH werkt maar op 12 andere munten
   niet, vertrouw ik minder.
4. **Voorbeelden bewijzen niets.** De gebruiker beoordeelt op grafieken. Dat is nuttig om
   fouten in de uitvoering te vinden (zo zijn er twee gevonden), maar een regel die in vijf
   voorbeelden beter is kan over 3.000 trades slechter zijn. Daarom staan bij elk voorbeeld
   ook de cijfers over alle trades.
5. **Gemiddelde per trade én waar de winst vandaan komt.** Op de dagkaart verdienen enkele
   lange trends bijna alles. Een regel die "netter" uitstapt kan juist die trends afkappen.
6. **Wantrouwen tegenover mijn eigen uitkomsten.** Dit is de negende testronde op dezelfde
   zeven jaar data. Hoe meer varianten, hoe groter de kans dat er één toevallig goed
   uitkomt. Een positieve uitkomst met weinig trades behandel ik als "nog niet weerlegd",
   niet als "bewezen".

## 5. Uitkomsten

Gemiddeld resultaat per trade in R na kosten. Eerste getal BTC + ETH, tussen haakjes de
12 andere munten.

### 5.1 De basis (instap op de rand, stop zoals in stap 7)

| Opzet | Gem. R | Trades BTC+ETH | 95%-marge BTC+ETH |
|---|---|---|---|
| 5m | −0,06 (−0,05) | 2.910 | −0,10 tot −0,02 |
| 15m | −0,03 (−0,05) | 1.677 | −0,10 tot +0,04 |
| 1h | −0,03 (+0,02) | 853 | −0,13 tot +0,08 |
| 4h | −0,02 (+0,07) | 461 | −0,21 tot +0,23 |
| 1d | +0,44 (+0,54) | 176 | −0,20 tot +1,48 |
| 1d, grote dagtop als doel | +0,94 (+0,54) | 173 | +0,14 tot +2,12 |
| 5m na echt grote dagdoorbraak (5 dagen) | +0,21 (−0,06) | 66 | +0,02 tot +0,42 |
| 15m na echt grote dagdoorbraak (5 dagen) | +0,30 (−0,10) | 47 | −0,04 tot +0,75 |

### 5.2 Instap in het midden van de band

| Opzet | rand | midden |
|---|---|---|
| 5m | −0,06 (−0,05) | −0,06 (−0,04) |
| 15m | −0,03 (−0,05) | −0,03 (−0,06) |
| 1h | −0,03 (+0,02) | −0,04 (0,00) |
| 4h | −0,02 (+0,07) | −0,03 (+0,10) |
| 1d | +0,44 (+0,54) | +0,37 (+0,40) |
| 1d, grote dagtop als doel | +0,94 (+0,54) | +0,39 (+0,48) |
| 5m na grote doorbraak | +0,21 (−0,06) | +0,31 (+0,06) |
| 15m na grote doorbraak | +0,30 (−0,10) | +0,44 (−0,09) |

### 5.3 Stopregels (instap op de rand)

*nu* = stap 7 · *later* = pas bij +2R naar de instap · *na doel: midden band* = stap 7b
(de regel van de gebruiker) · *na doel: achterkant band* = hetzelfde met de verre rand ·
*volg 1R / 0,5R* = stop volgt vanaf +1R de beste prijs op die afstand (mijn eerdere poging).

| Opzet | nu | later | na doel: midden band | na doel: achterkant | volg 1R | volg 0,5R |
|---|---|---|---|---|---|---|
| 5m | −0,06 (−0,05) | −0,06 (−0,04) | −0,06 (−0,05) | −0,06 (−0,05) | −0,06 (−0,05) | −0,06 (−0,05) |
| 15m | −0,03 (−0,05) | −0,02 (−0,05) | −0,04 (−0,04) | −0,04 (−0,04) | −0,04 (−0,05) | −0,04 (−0,05) |
| 1h | −0,03 (+0,02) | −0,07 (+0,04) | −0,01 (0,00) | −0,01 (0,00) | −0,06 (−0,03) | −0,07 (−0,04) |
| 4h | −0,02 (+0,07) | +0,01 (+0,11) | −0,07 (+0,04) | −0,07 (+0,04) | −0,11 (−0,02) | −0,09 (−0,03) |
| 1d | +0,44 (+0,54) | +0,48 (+0,69) | 0,00 (+0,23) | −0,02 (+0,21) | −0,08 (+0,04) | −0,02 (+0,01) |
| 1d, grote dagtop als doel | +0,94 (+0,54) | +0,98 (+0,66) | +0,26 (+0,28) | +0,27 (+0,27) | −0,03 (+0,04) | 0,00 (+0,01) |
| 5m na grote doorbraak | +0,21 (−0,06) | +0,41 (−0,03) | +0,30 (0,00) | +0,30 (0,00) | +0,25 (+0,02) | +0,21 (0,00) |
| 15m na grote doorbraak | +0,30 (−0,10) | +0,39 (−0,09) | +0,35 (+0,06) | +0,37 (+0,05) | +0,28 (+0,03) | +0,24 (+0,02) |

Regel van de gebruiker (*na doel: midden band*) tegenover *nu*, met aantallen en marges
(BTC + ETH):

| Opzet | nu | na doel: midden band |
|---|---|---|
| 1h | 853 trades · −0,03 (−0,13 tot +0,08) | 970 trades · −0,01 (−0,09 tot +0,08) |
| 4h | 461 · −0,02 (−0,21 tot +0,23) | 550 · −0,07 (−0,20 tot +0,07) |
| 1d | 176 · +0,44 (−0,20 tot +1,48) | 220 · 0,00 (−0,22 tot +0,28) |
| 1d, grote dagtop als doel | 173 · +0,94 (+0,14 tot +2,12) | 280 · +0,26 (−0,04 tot +0,61) |
| 5m na grote doorbraak | 66 · +0,21 (+0,02 tot +0,42) | 67 · +0,30 (+0,10 tot +0,51) |
| 15m na grote doorbraak | 47 · +0,30 (−0,04 tot +0,75) | 53 · +0,35 (+0,03 tot +0,73) |

Hoe trades eindigen (BTC + ETH, aandeel van de trades):

| Opzet | stop | eerste stop-loss | op de instapprijs | stop in het midden van de band | ruime meeschuivende stop |
|---|---|---|---|---|---|
| 5m | nu | 49% | 16% | – | 34% |
| 5m | na doel: midden band | 49% | 14% | 16% | 21% |
| 1d | nu | 54% | 34% | – | 12% |
| 1d | na doel: midden band | 51% | 29% | 18% | 2% |
| 1d, grote dagtop | nu | 51% | 34% | – | 15% |
| 1d, grote dagtop | na doel: midden band | 51% | 31% | 12% | 6% |
| 5m na grote doorbraak | nu | 33% | 30% | – | 36% |
| 5m na grote doorbraak | na doel: midden band | 33% | 25% | 16% | 25% |

Waar de winst op de dagkaart vandaan komt (alle 14 munten, "grote dagtop als doel"):

| Stop | Trades | Totaal | Waarvan de 5 beste trades |
|---|---|---|---|
| nu | 1.703 | +987R | +630R |
| na doel: midden band | 2.564 | +718R | +256R |

Per periode (alle 14 munten, gemiddeld R):

| Opzet | stop | 2020–2022 | 2023–2026 |
|---|---|---|---|
| 1d | nu | +1,10 | +0,05 |
| 1d | na doel: midden band | +0,33 | +0,08 |
| 1d, grote dagtop | nu | +1,05 | +0,28 |
| 1d, grote dagtop | na doel: midden band | +0,38 | +0,22 |

Twee voorbeelden waarin de regel van de gebruiker beter uitpakt (grafieken `h1` en `h3`):

* BTC dag-retest van 9 sep 2026: nu +0,5R (de loper viel op 29 okt terug naar de instap);
  met de nieuwe regel +1,2R (de loper ging er op 8 okt uit op 82.691).
* BTC 5m op 1 mrt 2022 ("foto 1" van de gebruiker): nu +0,8R; met de nieuwe regel +1,5R.

### 5.4 5m/15m alleen zolang het volatiel is (stap 8)

Hoeveel tijd mag de bot dan 5m-trades openen? BTC, over zeven jaar: oud venster 80 dagen ·
eerste 24 uur 22 dagen · nog in beweging 12 dagen · beide 5 dagen.

BTC + ETH, gemiddeld R (aantal trades):

| Opzet | stop *nu* | stop *na doel: midden band* |
|---|---|---|
| 5m, oud venster (5 dagen) | +0,21 (66) · marge +0,02 tot +0,42 | +0,30 (67) · marge +0,10 tot +0,51 |
| 5m, eerste 24 uur | +0,21 (38) · marge −0,15 tot +0,64 | +0,28 (39) · marge −0,09 tot +0,70 |
| 5m, nog in beweging | +0,39 (17) | +0,49 (17) |
| 5m, 24 uur én nog in beweging | +0,50 (11) | +0,53 (11) |
| 15m, oud venster (5 dagen) | +0,30 (47) | +0,35 (53) |
| 15m, eerste 24 uur | −0,30 (22) | −0,21 (22) |
| 15m, nog in beweging | −0,53 (11) | −0,51 (11) |
| 15m, 24 uur én nog in beweging | −0,90 (7) | −0,90 (7) |

De 12 andere munten:

| Opzet | stop *nu* | stop *na doel: midden band* |
|---|---|---|
| 5m, oud venster | −0,06 (512) | 0,00 (550) |
| 5m, eerste 24 uur | −0,06 (279) | −0,02 (289) |
| 5m, nog in beweging | −0,02 (152) | +0,06 (156) |
| 5m, 24 uur én nog in beweging | +0,03 (109) | +0,12 (111) |
| 15m, oud venster | −0,10 (278) | +0,06 (299) |
| 15m, eerste 24 uur | −0,04 (111) | −0,01 (111) |
| 15m, nog in beweging | −0,23 (67) | +0,05 (68) |
| 15m, 24 uur én nog in beweging | −0,45 (20) | −0,36 (20) |

Geen enkele marge van de 12 andere munten ligt boven nul. Per periode (alle 14 munten,
stop *nu*): 5m 24 uur én nog in beweging 2020–22 +0,13 (91 trades), 2023–26 −0,09 (29).

Afgeleid (BTC + ETH, 5m, stop *nu*): de 38 trades in de eerste 24 uur halen gemiddeld
+0,21R; de ongeveer 28 trades in de dagen erna ("het zijwaartse stuk") halen ook ongeveer
+0,21R. De trades die de gebruiker weg wil hebben waren in deze test dus niet slechter dan
de trades die blijven.

Voorbeelden (grafieken `i1`–`i3`, alle 5m-trades na één grote dagcandle, drie regels onder
elkaar): na 28 feb 2022 oud venster 2 trades (+1,7R), eerste 24 uur 1 trade (+1,5R), nog
in beweging 0 trades. Na 20 jan 2026: oud 3 trades (+0,6R), eerste 24 uur 1 trade (+0,2R),
nog in beweging 0 trades.

### 5.5 Winst nemen in drie stappen (stap 7c)

| Opzet | zoals het was | trap, stop midden band | trap, ruime stop |
|---|---|---|---|
| 5m | −0,06 (−0,05) | −0,05 (−0,04) | −0,04 (−0,03) |
| 15m | −0,03 (−0,05) | −0,03 (−0,04) | −0,03 (−0,04) |
| 1h | −0,03 (+0,02) | −0,04 (−0,02) | −0,04 (−0,01) |
| 4h | −0,02 (+0,07) | −0,07 (−0,02) | −0,07 (−0,03) |
| 1d | +0,44 (+0,54) | −0,05 (+0,02) | −0,03 (+0,03) |
| 1d, grote dagtop als doel | +0,94 (+0,54) | −0,01 (+0,06) | 0,00 (+0,06) |
| 5m na grote doorbraak (5 dagen) | +0,21 (−0,06) | +0,27 (+0,02) | +0,28 (+0,02) |
| 15m na grote doorbraak (5 dagen) | +0,30 (−0,10) | +0,28 (+0,04) | +0,37 (+0,03) |
| 5m na grote doorbraak (eerste 24 uur) | +0,21 (−0,06) | +0,36 (0,00) | +0,30 (0,00) |

Aantallen, marges en winstpercentage, BTC + ETH:

| Opzet | zoals het was | trap, stop midden band |
|---|---|---|
| 5m | 2.910 trades · 50% winst · −0,10 tot −0,02 | 4.147 · 50% · −0,08 tot −0,02 |
| 1h | 853 · 40% · −0,13 tot +0,08 | 1.054 · 50% · −0,10 tot +0,01 |
| 1d | 176 · 30% · −0,20 tot +1,48 | 254 · 50% · −0,17 tot +0,08 |
| 1d, grote dagtop als doel | 173 · 24% · +0,14 tot +2,12 | 356 · 50% · −0,13 tot +0,11 |
| 5m na grote doorbraak (5 dagen) | 66 · 65% · +0,02 tot +0,42 | 101 · 66% · +0,14 tot +0,39 |
| 5m na grote doorbraak (eerste 24 uur) | 38 · 66% · −0,15 tot +0,64 | 44 · 70% · +0,13 tot +0,58 |

* 5m, eerste 24 uur, trap: BTC +0,44 (22 trades), ETH +0,28 (22); 2020–22 +0,45 (25),
  2023–26 +0,25 (19); beste trade +1,6R, slechtste −1,1R. Uitstap: 50% op de stop in het
  midden van de band, 30% eerste stop-loss, 18% op het doel, 2% op de instap.
* Kosten per trade: 0,052R → 0,040R (5m na grote doorbraak); overal ongeveer 20% lager.
* Dagkaart, BTC + ETH, zoals het was: één ETH-trade uit 2020–22 is +79,3R waard, meer dan
  de hele som van +77,4R. Met de trap is de beste dagtrade +2,6R.
* Voorbeeld `m03` (BTC short van 4 nov 2026): was +13,4R, met de trap +1,9R.
* Voorbeelden `l01–l08` (dezelfde acht 5m-trades als `j01–j08`): met de trap zes van de acht
  op +0,7R of meer, samen +3,1R; zonder trap vier rond +0,2R en één van +5,5R, samen +5,4R.

### 5.6 Minder weekzones (stap 5b)

Stop zoals het was; BTC + ETH (12 andere munten):

| Opzet | zones zoals nu | minder zones |
|---|---|---|
| 5m | −0,06 (−0,05) | −0,05 (−0,05) |
| 15m | −0,03 (−0,05) | −0,03 (−0,06) |
| 1h | −0,03 (+0,02) | −0,05 (0,00) |
| 4h | −0,02 (+0,07) | −0,09 (+0,07) |
| 1d | +0,44 (+0,54) | +0,69 (+0,49) |
| 5m na grote doorbraak (5 dagen) | +0,21 (−0,06) | +0,18 (−0,03) |
| 5m na grote doorbraak (eerste 24 uur) | +0,21 (−0,06) | +0,30 (−0,03) |

Met de trap en minder zones samen, 5m eerste 24 uur, BTC + ETH: 50 trades, +0,43R (marge
+0,22 tot +0,61). Grafieken: `n_BTC_zones_nu_vs_minder.png`, `n_ETH_zones_nu_vs_minder.png`.

### 5.7 Alle regels samen op 1h en 4h, alleen BTC, ETH, SOL en BNB

De gebruiker handelt alleen deze vier munten. Script: `scripts/research/htf_all_rules.py`.
Volledig kruis: venster (altijd · 5 dagen na een echt grote dagcandle · eerste 24 uur) ×
doel (zones zoals nu · minder zones · grote dagtop) × uitstap (zoals het was · stop naar het
midden van de band na het doel · trap met stop in het midden · trap met ruime stop) × instap
(rand · midden) × wachttijd op de retest (12 candles · geen limiet): 144 combinaties per
timeframe.

Regel voor regel opgeteld:

| Stap | 1h: trades | 1h: gem. R | 4h: trades | 4h: gem. R |
|---|---|---|---|---|
| Zoals het was | 1.864 | +0,05 (−0,04 tot +0,14) | 896 | +0,04 (−0,14 tot +0,25) |
| + minder zones | 2.074 | +0,04 | 1.010 | −0,01 |
| + trap, stop in het midden van de band | 2.583 | −0,02 (−0,07 tot +0,02) | 1.353 | −0,08 (−0,15 tot −0,01) |
| + alleen 5 dagen na een echt grote dagcandle | 36 | +0,46 (+0,04 tot +0,73) | 3 | te weinig |
| + alleen de eerste 24 uur | 4 | te weinig | 3 | te weinig |
| 5 dagen, zonder wachtlimiet | 90 | +0,25 (−0,06 tot +0,49) | 30 | +0,53 (+0,16 tot +0,89) |

Elke regel apart (alleen die ene regel veranderd): 1h minder zones +0,04 · dagtop +0,04 ·
stop midden na doel +0,06 · trap midden −0,02 · trap ruim 0,00 · instap midden +0,04 · geen
wachtlimiet +0,01 · venster 5 dagen +0,45 (24 trades). 4h: −0,01 · +0,08 · −0,04 · −0,05 ·
−0,06 · +0,06 · +0,14 · venster 5 dagen 2 trades.

Per munt, zoals het was: 1h BTC −0,10, ETH +0,01, SOL +0,15, BNB +0,08; 4h BTC −0,24, ETH
+0,17, SOL +0,19, BNB −0,02. Zonder de vijf beste trades is het totaal op beide timeframes
negatief (1h +97R totaal, beste vijf +143R; 4h +37R, beste vijf +136R).

Controle op tien munten die de gebruiker niet handelt (ADA, AVAX, BCH, DOGE, DOT, LINK, LTC,
TRX, XRP, ZEC), vier munten → tien andere:

| Opzet | vier munten | tien andere |
|---|---|---|
| 1h zoals het was | +0,05 (1.864) | 0,00 (5.801) |
| 1h trap, stop midden | −0,02 (2.321) | −0,02 (7.085) |
| 1h alle regels, venster 5 dagen | +0,46 (36) | −0,11 (100) |
| 1h idem, zonder wachtlimiet | +0,25 (90) | −0,03 (273) |
| 1h beste cel (5 dagen, dagtop, instap midden, geen limiet) | +0,71 (75) | −0,15 (255) |
| 4h zoals het was | +0,04 (896) | +0,06 (2.561) |
| 4h trap, stop midden | −0,05 (1.179) | −0,02 (3.353) |
| 4h alle regels, venster 5 dagen, zonder wachtlimiet | +0,53 (30) | −0,15 (103) |
| 4h zonder wachtlimiet (verder zoals het was) | +0,14 (1.268) | +0,03 (3.692) |

Dezelfde vier munten op de twee opzetten van de papieren test: 5m eerste 24 uur met de trap
85 trades, +0,39R; dag-retest met de grote dagtop als doel 409 trades, +1,26R.

### 5.8 Dagkaart: fix van de doorbraakregel en vijf modules (2026-12-10)

Volledig verslag met alle tabellen: `docs/ABLATION_1D_V3.md`. Kort: met de hele-candle-regel
op de dagkaart 25–30% minder trades en ongeveer dezelfde totale R; de modules ATR-stop,
band-breedte, funding, ALT/BTC en EMA 200 verhogen geen van alle de totale R van 2020–2023
op BTC, ETH, SOL, BNB, ZEC met én zonder ZEC. De baseline hangt aan vijf trades per periode
en is in 2024–2026 zonder ZEC niet van nul te onderscheiden (+0,21R, interval −0,12 tot
+0,64).

## 6. Conclusies die ik eruit trek

1. **Stop naar het midden van de band na het eerste doel** (regel van de gebruiker):
   * doet wat hij moet doen: 12–26% van de trades eindigt nu met winst op die stop in
     plaats van later terug te vallen;
   * op 5m en 15m na een grote doorbraak iets beter (+0,21 → +0,30 en +0,30 → +0,35),
     binnen de foutmarge; op 1h van −0,03 naar −0,01;
   * op 4h en vooral 1d **slechter**: 1d van +0,44 naar 0,00, "grote dagtop als doel" van
     +0,94 naar +0,26. De oorzaak is te zien in de tabel "waar de winst vandaan komt": de
     vijf beste trades leveren 630R → 256R. De lange trend wordt eerder afgesloten;
   * het lost het "terug naar de instap"-probleem maar deels op: de regel werkt pas ná het
     eerste doel. Trades die het doel nooit halen vallen nog steeds terug (14–36%).
2. **Midden of achterkant van de band** maakt geen verschil.
3. **5m alleen zolang het volatiel is**:
   * de regel doet wat de gebruiker vraagt: veel minder trades (66 → 38 → 17 → 11) en geen
     trades meer in het rustige stuk dagen later;
   * het gemiddelde wordt er niet aantoonbaar beter van. Bij "eerste 24 uur" is het gelijk
     (+0,21) en ligt nul binnen de marge. Bij "nog in beweging" is het hoger, maar met 11
     tot 17 trades in zeven jaar is dat geen bewijs;
   * op 15m draait het resultaat om naar verlies (22 trades of minder; ook geen bewijs);
   * "nog in beweging" botst met het idee van een retest: een retest ontstaat juist als de
     prijs rustig terugzakt naar de band. In beide BTC-voorbeelden blijft er met die regel
     geen enkele trade over, ook niet de trade van "foto 1".
4. **Instap in het midden van de band**: geen verschil op 5m–4h (de band is daar smal),
   slechter op de dagkaart.
5. **De gewone retest op 5m, 15m en 1h** blijft in elke variant rond of onder nul.
6. **Wat overeind blijft**: de dag-retest (vooral met een grote dagtop als doel) en,
   zwakker, 5m na een echt grote dagdoorbraak op BTC/ETH. Beide leunen op weinig trades.

7. **Winst nemen in drie stappen**:
   * past bij de korte trades na een grote dagcandle: hoger en vooral stabieler (70% winst,
     geen trades meer "terug op de instap", resultaat hangt niet aan één uitschieter). Bij
     de 24-uursregel ligt de marge voor het eerst boven nul;
   * haalt de winst op 4h en 1d weg, om dezelfde reden als conclusie 1: de lange trend
     wordt niet meer meegenomen;
   * maakt de gewone retest op 5m, 15m en 1h niet winstgevend. Het winstpercentage wordt
     50%, het gemiddelde blijft onder nul;
   * de kosten dalen zoals de gebruiker verwachtte (ongeveer 20%), maar dat is 0,01R per
     trade en verklaart het verschil niet.
8. **Minder zones**: de gebruiker heeft gelijk dat het er veel zijn (BTC gemiddeld 5,6
   binnen 25% van de prijs). Het weglaten van de "lonten"-zones brengt dat naar 1,9. Het
   resultaat verandert niet in een vaste richting.
9. **Samengevat wijst alles dezelfde kant op**: snel winst nemen werkt voor de korte trades
   na een grote dagcandle; laten lopen werkt voor de dagkaart. Eén uitstapregel voor alle
   timeframes bestaat in deze data niet.
10. **1h en 4h op de vier munten van de gebruiker (5.7)**: de gewone retest is rond nul en
   hangt aan vijf trades; de trap en de stop in het midden van de band maken hem slechter
   (4h aantoonbaar); alleen "na een echt grote dagcandle" ziet er goed uit, maar met 24–90
   trades (1h) of 2–30 trades (4h) in zeven jaar, en op de tien controlemunten is het
   voordeel weg. Ik zie hier geen opzet die een papieren test waard is.

## 7. Kritiek op mijn eigen werk

1. **Te veel testrondes op dezelfde data.** Tien rondes, tientallen varianten, altijd
   dezelfde zeven jaar. Elke "beste variant" is daardoor te mooi voorgesteld. Er is geen
   stuk data dat ik nog nooit heb gezien.
2. **De varianten hebben niet dezelfde trades.** Er is één positie tegelijk per TF. Een
   trade die eerder sluit laat nieuwe trades toe (bij de nieuwe stopregel 10% tot 60% meer
   trades). "Gemiddeld per trade" vergelijkt dus niet dezelfde situaties.
3. **De drempels zijn achteraf gekozen.** "5% grootste dagcandles", "1,5 ATR", "24 uur",
   "2 uur", "0,5 ATR": ik heb ze gekozen na het bekijken van voorbeelden van de gebruiker.
   De 0,5 ATR heb ik beredeneerd (ruim twee keer een normale 2 uur), niet geoptimaliseerd,
   maar ook niet met andere waarden nagerekend.
4. **Heel weinig gebeurtenissen.** BTC heeft 16 "echt grote" dagdoorbraken in zeven jaar,
   ETH 10. Alles in 5.4 rust daarop.
5. **De winst op de dagkaart komt uit een handvol trades en vooral uit 2020–2022.** Sinds
   2023 is de gewone dag-retest +0,05R per trade: praktisch nul.
6. **Orders worden te mooi gevuld.** Een limietorder telt als gevuld zodra de prijs het
   niveau raakt (geen wachtrij). Slippage is vast 0,03%, terwijl de 5m-trades na een pump
   juist op momenten vallen waarop de werkelijke slippage hoger is.
7. **De weekzones zijn automatisch getekend** en liggen dichter op elkaar dan een mens ze
   zou tekenen (BTC: 12 zones tussen 60.000 en 100.000). Het doel en de filters hangen
   daarvan af. De gebruiker heeft nog niet bevestigd dat dit zijn niveaus zijn.
8. **Ik heb de regels van de gebruiker vertaald, en vertalen is kiezen.** "Heel volatiel
   die dag" heb ik op twee manieren ingevuld; "de stop beweegt mee met de indicator" heb ik
   ingevuld met de band van de instap-TF. Een andere lezing geeft andere cijfers.
9. **Het winstpercentage is geflatteerd**: elke trade boven 0R telt als winst, ook +0,05R.
10. **De trap maakt meer trades**, en die extra trades zijn herinstappen in dezelfde
    beweging (5m na grote dagcandle: 66 → 101). Ze tellen als losse trades maar zijn dat
    niet; de foutmarge is daardoor waarschijnlijk te smal.
11. **Limietorders op 1R en 2R worden te makkelijk gevuld**: raken telt als gevuld. In een
    snelle markt klopt dat niet altijd.
12. **De dagwinst van BTC + ETH is één trade** (+79,3R op ETH). Elke uitspraak over "de
    dagkaart werkt" is dus een uitspraak over die ene trend.
13. **Eerdere fout van mij**: een testtrade (een short) stond in een voorbeeldgrafiek alsof
    de bot hem zo handelde. Dat is rechtgezet, maar het laat zien dat de grafieken en de
    regels niet vanzelf overeenkomen.
14. **144 combinaties per timeframe in 5.7.** De beste cellen zijn deels toeval; de
    controle op tien andere munten laat het voordeel van het venster verdwijnen. De regel
    "wachten zonder limiet" is toegevoegd nadat het venster op 4h bijna geen trades gaf:
    bijsturen op de uitkomst.

## 8. Wat er beter kan

1. **Stoppen met bijschaven op oude data en vooruit testen.** De regels vastzetten en een
   paar maanden op papier laten meelopen op nieuwe candles. Dat is de enige meting die niet
   besmet is door alle eerdere rondes.
2. **Eerlijke vergelijking van stopregels**: dezelfde lijst instappen voor elke variant
   (overlappende posities toestaan of de instappen vastzetten), zodat alleen de uitstap
   verschilt.
3. **Eén keer een echte scheiding maken**: regels kiezen op 2020–2023 en daarna één keer,
   zonder nog iets aan te passen, nakijken op 2024–2026.
4. **De stopregel per timeframe**: de uitkomsten wijzen naar "midden van de band na het
   doel" op 5m/15m en de ruime stop op 1d. Dat is een keuze achteraf en moet dus eerst
   vooruit getest worden (punt 1) voordat het een regel wordt.
5. **De niveaus van de gebruiker zelf**: hij tekent voor twee of drie periodes zijn eigen
   steun en weerstand; daarmee is na te gaan of de automatische zones hetzelfde zien.
6. **"Volatiel" laten aanwijzen in plaats van raden**: de gebruiker noemt vijf tot tien
   dagen die hij volatiel genoeg vindt; daarop is de drempel te ijken zonder naar de
   uitkomst van trades te kijken.
7. **Strengere kosten voor de snelle trades**: de 5m-trades opnieuw rekenen met twee tot
   drie keer zoveel slippage.
8. **De gewone 5m/15m/1h-retest laten vallen** tot er een reden is om te denken dat hij
   werkt; nu kost hij alleen tijd en trades.

## 9. Wat ik graag gecontroleerd zie

1. **Vooruitkijken.** Gebruikt een regel ergens informatie die op dat moment nog niet
   bekend was? Let vooral op: `band_stop` in `simulate_two_step` (band van de laatst
   gesloten candle), en `build_gates` (de "live" dagband op elke 5m-slotkoers, de drempel
   `big_move`, de 2-uursrange `rng` en de dag-ATR `ctx.atr[lic]`).
2. **Stap 7b.** Is "midden van de band van de instap-TF, bijgewerkt na elke gesloten
   candle, nooit achteruit" een juiste lezing van "na het eerste doel beweegt de stop mee
   met de indicator, in het midden ervan"? Of hoort hier de band van een andere TF?
3. **Stap 8.** Is "de eerste 24 uur nadat de beweging groot werd" een redelijke lezing van
   "alleen als het die dag heel volatiel is"? Is er een betere maat voor "het is nu nog
   volatiel" die niet botst met het wachten op een rustige retest?
4. **Conclusie 1.** Klopt de redenering dat de nieuwe stop op de dagkaart de winst weghaalt
   doordat hij de lange trends afkapt, of zie je een andere oorzaak (bijvoorbeeld de extra
   trades uit punt 7.2)?
5. **Vergelijking.** Is gemiddelde R per trade de juiste maat als varianten verschillende
   aantallen trades hebben? Is totale R, of R per maand, beter?
6. **Statistiek.** Is een maand-geclusterde bootstrap streng genoeg nu de winst uit weinig
   trades komt en er zoveel varianten getest zijn? Welke correctie zou je toepassen?
7. **Het geheel.** Is er, gegeven 5.1 t/m 5.4, een reden om te geloven dat deze strategie
   na kosten winst maakt, of wijzen de cijfers op "geen aantoonbaar voordeel"? Waar ben ik
   te streng of te mild?
8. **Stap 7c.** Is "50% op 1R, 25% op 2R, 25% op het niveau; het niveau sluit alles als het
   vóór 2R ligt" een juiste lezing van het voorstel? Is de foutmarge van 5.5 nog te
   vertrouwen nu de trap extra herinstappen maakt (kritiekpunt 10)?
9. **Uitstap per timeframe.** De cijfers zeggen: trap op 5m na een grote dagcandle, ruime
   stop op de dagkaart. Is dat een echt patroon of het gevolg van negen rondes zoeken?
10. **Fouten in de regels** van hoofdstuk 2 ten opzichte van wat een band-retest hoort te
   zijn.
11. **5.7.** Is het verschil tussen de vier munten en de tien controlemunten bij het venster
   "na een echt grote dagcandle" een reden om het hele venster te wantrouwen, ook voor de
   5m-opzet van de papieren test? Daar is het beeld hetzelfde: vier munten +0,39R (85
   trades), tien andere −0,01R (329 trades). Daartegenover: de regels zijn afgesteld op BTC
   en ETH, en SOL (+0,29) en BNB (+0,37) zijn daar niet bij gebruikt en toch positief.

## 10. Zelf narekenen

```bash
python -m pytest -q tests/test_bandretest.py
python scripts/research/entry_stop_variants.py run --out trades.csv
python scripts/research/entry_stop_variants.py report --trades trades.csv
python scripts/research/entry_stop_variants.py plot --entry rand --stop na_tp_midden --prefix h --out docs/voorbeelden
python scripts/research/entry_stop_variants.py plot-hot --out docs/voorbeelden
python scripts/research/entry_stop_variants.py plot-trades --setup "5m groot 24u" --stop trap_midden --prefix l --out docs/voorbeelden
python scripts/research/entry_stop_variants.py plot-zones --out docs/voorbeelden
python scripts/research/htf_all_rules.py run --out htf.csv
python scripts/research/htf_all_rules.py report --trades htf.csv
python scripts/research/htf_all_rules.py run --symbols ADAUSDT,AVAXUSDT,BCHUSDT,DOGEUSDT,DOTUSDT,LINKUSDT,LTCUSDT,TRXUSDT,XRPUSDT,ZECUSDT --out htf_andere.csv
```

De data (Binance-archief, map `data/binance/`) staat niet in de repository; het
downloadscript staat beschreven in `docs/STRATEGIE.md`, hoofdstuk "Opnieuw draaien".
