# Dagkaart band-retest: fix van de doorbraakregel en vijf modules één voor één (2026-12-10)

*Backtest op papier, Binance USDT-perps, 2020-01-01 tot en met 2026-12-05. Uitvoering op
5m-candles, stop vóór doel binnen dezelfde candle, maker 0,02% / taker 0,06%, slippage 0,03%,
echte funding. Dit is de elfde testronde op dezelfde data; 2024–2026 is dus geen ongezien
stuk data meer, ook al zijn deze modules er niet op afgesteld.*

## Go / No-Go

| Onderdeel | Oordeel | Waarom |
|---|---|---|
| Fix: pas een hele dagcandle voorbij de band is een doorbraak | **Go** (als regel) | Haalt de fakeout van ETH 4–5 nov 2026 weg en 25–30% van de trades. De totale winst blijft ongeveer gelijk; het is een schonere regel, geen bewezen winstverbetering. |
| A — stop op 2,5 × ATR | **No-Go** | Totaal 2020–2023 van +456R naar +83R. De stop wordt 10–15% in plaats van 2–7%, dus elke winnaar telt veel minder R en veel trades halen het doel van 1R niet meer. |
| B — niet bij een te brede band | **No-Go** | Geen vaste richting: slechter op de primaire munten, iets beter op de controle in 2024–2026. |
| C — funding-filter | **No-Go** | Haalt juist de grote winnaars van 2020–2021 weg (in een sterke stijging is de funding hoog): +456R → +259R. Na 2023 doet het filter bijna niets. |
| D — ALT/BTC-filter | **No-Go** | 2020–2023 van +456R naar +131R; op de controlemunten in beide periodes slechter. |
| E1 — alleen met EMA 200 mee | **No-Go** | Iets hogere R per trade en in 2024–2026 een kleinere terugval, maar minder totale winst in 2020–2023, en het vangt de bearmarkten níet op (zie hieronder). |
| E2 — tegen EMA 200 in met half risico | **No-Go** | Zelfde beeld als E1, iets zwakker. |
| Combinatie | **= baseline** | Geen enkele module haalt de vooraf vastgelegde regel. |
| Met echt geld handelen | **No-Go** | De winst hangt aan vijf trades per periode, en 2024–2026 zonder ZEC is niet van nul te onderscheiden. |
| Papieren test voortzetten | **Go** | Dat is de enige meting op data die nog niemand gezien heeft. |

De drie feiten die het oordeel dragen:

1. **De winst is een handvol trades.** Primaire munten, 2020–2023: +456R over 200 trades,
   waarvan +409R uit de beste vijf. Zonder die vijf: +47R. In 2024–2026: +179R, de beste
   vijf samen +201R; zonder die vijf −22R. De grootste trades hebben allemaal de minimale
   stop van 2% en liepen 5 tot 8 maanden.
2. **2024–2026 is ZEC.** Met ZEC +179R, zonder ZEC +31R over 153 trades (+0,21R per trade,
   interval −0,12 tot +0,64). Eén ZEC-long uit september 2025 is +156R.
3. **Cyclus 2 herhaalt cyclus 1 niet.** Longs in de bullfase, zonder ZEC: 2020–2021 +290R
   (50 trades), 2024–2025 +11R (53 trades).

Doet de EMA 200 wat we hoopten? Nee. De baseline verdient in de bearjaren al aan de shorts
(2022: +51R, 2026: +10R, primaire munten). E1 haalt de verliezende longs in 2026 weg (−7,5R
→ +4,0R), maar blokkeert ook de eerste shorts na een top, omdat de prijs dan nog boven de
EMA 200 staat. Daardoor is 2022 +28R in plaats van +51R en 2026 +6R in plaats van +10R. De
bullfases blijven wel heel.

## De fix

De motor kon dit al (`breakout_mode="full_candle"`, en `first_retest_needs_gap` voor een
extra losse candle); de dagopzet stond alleen ingesteld op "slot voorbij de band". Wat er nu
is veranderd:

* de baseline van deze ronde is de dagopzet van de papieren test met alleen
  `breakout_mode="full_candle"`: een dagcandle die door de band snijdt telt niet, de eerste
  hele candle voorbij de band wel, en pas daarna telt een retest;
* `tests/test_bandretest_v3.py` legt dat gedrag op de dagkaart vast (drie tests);
* de papieren test zelf is **niet** aangepast: die regels staan vast sinds 2026-12-09.

Effect van de fix (oud → met fix):

| Groep | 2020–2023 trades | 2020–2023 totaal R | 2024–2026 trades | 2024–2026 totaal R |
|---|---|---|---|---|
| Primair, met ZEC | 290 → 200 | +444,8 → +456,0 | 239 → 209 | +77,7 → +179,3 |
| Primair, zonder ZEC | 232 → 162 | +459,1 → +452,9 | 177 → 153 | +54,8 → +31,4 |
| Controle | 558 → 403 | +371,6 → +358,8 | 435 → 345 | +86,9 → +97,6 |

De sprong bij "met ZEC" in 2024–2026 is die ene ZEC-trade (oud: +23R op ZEC, met fix: +148R).
Zonder ZEC is de fix in 2024–2026 iets slechter. Grafiek:
`docs/voorbeelden/r_ETH_1d_fix_2026-11-04.png` (boven de oude regel met de long van 5 nov op
−1,1R, onder de fix zonder die trade).

## De modules

| Module | Regel | Vaste waarden |
|---|---|---|
| A | stop = 2,5 × ATR(14) vanaf de instap | minimaal 1,5%, maximaal 15% |
| B | geen trade als de dagband breder is dan het 75%-kwantiel van de laatste 90 dagen | 90 dagen, 0,75 |
| C | geen long als de funding gemiddeld over 3 dagen boven +0,05% per 8 uur ligt; geen short onder −0,05% | 72 uur, 5 bps |
| D | alleen alts: long alleen als ALT/BTC boven zijn eigen band sloot, short alleen eronder | EMA 34 / SMA 21 |
| E1 | long alleen boven de EMA 200 van de dagkaart, short alleen eronder | 200 dagen |
| E2 | met de EMA 200 mee: normaal. Ertegenin: half risico, geen loper, alles uit op het doel; zonder doel geen trade | 0,5× |

Het risico per trade is in elke variant vast (1R = 1% van de rekening), dus module A
verandert alleen de afstand van de stop. Alle filters gebruiken alleen data tot en met de
laatst gesloten dagcandle vóór de instap (`src/bandretest/filters.py`). De test
`test_cut_off_...` knipt de data af en verandert alles wat erna komt: de filters en de trades
tot aan de knip blijven gelijk. Zolang een filter nog te weinig data heeft doet het niets.

Wat niet klopt met de opdracht of wat je moet weten:

* De funding-data loopt tot 30 november 2026; module C doet dus niets op 1–5 december.
* SOL had in 2020–2021 enkele weken funding om de 2 of 4 uur. Daarom rekent module C met
  de som over 72 uur gedeeld door 9; bij 8-uurs funding is dat precies het gemiddelde van
  de laatste 9 periodes.
* Trades die op 5 december 2026 nog open stonden tellen mee op de laatste slotkoers.
* XRP zit in geen van beide groepen en is niet getest.
* `config/macro_events.json` en `src/bandretest/macro_events.py` zijn een lege template met
  parser (half risico op SOL en ZEC op de UTC-dag van een FOMC- of CPI-moment). Er staan
  geen momenten in en de backtest gebruikt het niet.

De tabellen hieronder komen ongewijzigd uit `ablation_1d_v3.py report`.

## Keuze van de combinatie (regel vooraf vastgelegd)

Een module "werkt" als hij de totale R van 2020–2023 op de primaire munten verhoogt, zowel met als zonder ZEC. De controlemunten en 2024–2026 tellen bij die keuze niet mee.

| Variant | totaal R 2020–2023, met ZEC | zonder ZEC | werkt? |
|---|---|---|---|
| Oud (slot voorbij de band) | +444,8 | +459,1 | – |
| Baseline (met fix) | +456,0 | +452,9 | – |
| +A | +82,7 | +80,8 | nee |
| +B | +407,2 | +424,4 | nee |
| +C | +258,7 | +264,2 | nee |
| +D | +130,9 | +143,5 | nee |
| +E1 | +424,9 | +416,6 | nee |
| +E2 | +434,0 | +428,3 | nee |

Combinatie = baseline + niets: geen enkele module haalt de regel. De combinatie is dus de baseline zelf en staat niet apart in de tabellen.

## Baseline tegen elke module

R = resultaat in keren het risico per trade, na kosten en funding; 1R = 1% van de rekening. Max DD = grootste terugval van de opgetelde R. Het interval is een maand-geclusterde bootstrap.

### Primair, met ZEC (5 munten)

| Variant | 2020–2023: trades | 2020–2023: gem. R | 2020–2023: totaal R | 2020–2023: max DD (R) | 2020–2023: 95%-interval gem. R | 2024–2026: trades | 2024–2026: gem. R | 2024–2026: totaal R | 2024–2026: max DD (R) | 2024–2026: 95%-interval gem. R |
|---|---|---|---|---|---|---|---|---|---|---|
| Oud (slot voorbij de band) | 290 | +1,53 | +444,8 | 42,6 | +0,30 tot +3,06 | 239 | +0,33 | +77,7 | 25,8 | +0,05 tot +0,70 |
| Baseline (met fix) | 200 | +2,28 | +456,0 | 23,2 | +0,50 tot +4,55 | 209 | +0,86 | +179,3 | 25,8 | −0,07 tot +2,80 |
| +A | 99 | +0,84 | +82,7 | 7,8 | +0,25 tot +1,53 | 73 | +0,21 | +15,5 | 8,5 | −0,11 tot +0,56 |
| +B | 200 | +2,04 | +407,2 | 18,9 | +0,27 tot +4,25 | 207 | +0,74 | +153,6 | 29,6 | −0,19 tot +2,70 |
| +C | 210 | +1,23 | +258,7 | 16,7 | +0,17 tot +2,74 | 206 | +0,89 | +182,4 | 22,9 | −0,06 tot +2,88 |
| +D | 187 | +0,70 | +130,9 | 28,2 | −0,17 tot +2,22 | 155 | +1,23 | +190,0 | 18,0 | −0,06 tot +3,88 |
| +E1 | 179 | +2,37 | +424,9 | 21,6 | +0,44 tot +4,77 | 143 | +1,25 | +178,2 | 15,8 | −0,02 tot +4,08 |
| +E2 | 259 | +1,68 | +434,0 | 18,7 | +0,32 tot +3,47 | 225 | +0,75 | +168,0 | 20,0 | −0,07 tot +2,50 |

### Primair, zonder ZEC (4 munten)

| Variant | 2020–2023: trades | 2020–2023: gem. R | 2020–2023: totaal R | 2020–2023: max DD (R) | 2020–2023: 95%-interval gem. R | 2024–2026: trades | 2024–2026: gem. R | 2024–2026: totaal R | 2024–2026: max DD (R) | 2024–2026: 95%-interval gem. R |
|---|---|---|---|---|---|---|---|---|---|---|
| Oud (slot voorbij de band) | 232 | +1,98 | +459,1 | 26,3 | +0,39 tot +4,04 | 177 | +0,31 | +54,8 | 23,9 | +0,01 tot +0,72 |
| Baseline (met fix) | 162 | +2,80 | +452,9 | 14,8 | +0,54 tot +5,68 | 153 | +0,21 | +31,4 | 23,9 | −0,12 tot +0,64 |
| +A | 79 | +1,02 | +80,8 | 6,6 | +0,31 tot +1,93 | 51 | +0,26 | +13,0 | 5,3 | −0,15 tot +0,73 |
| +B | 145 | +2,93 | +424,4 | 12,5 | +0,47 tot +5,84 | 163 | +0,01 | +1,8 | 27,9 | −0,25 tot +0,38 |
| +C | 171 | +1,55 | +264,2 | 11,6 | +0,24 tot +3,37 | 152 | +0,21 | +32,5 | 22,9 | −0,11 tot +0,67 |
| +D | 144 | +1,00 | +143,5 | 18,5 | −0,10 tot +2,88 | 112 | +0,39 | +43,6 | 13,3 | −0,02 tot +1,00 |
| +E1 | 149 | +2,80 | +416,6 | 20,7 | +0,38 tot +5,78 | 102 | +0,27 | +27,8 | 10,1 | −0,03 tot +0,63 |
| +E2 | 221 | +1,94 | +428,3 | 19,7 | +0,32 tot +4,02 | 169 | +0,11 | +18,4 | 16,6 | −0,08 tot +0,34 |

### Controle (8 munten)

| Variant | 2020–2023: trades | 2020–2023: gem. R | 2020–2023: totaal R | 2020–2023: max DD (R) | 2020–2023: 95%-interval gem. R | 2024–2026: trades | 2024–2026: gem. R | 2024–2026: totaal R | 2024–2026: max DD (R) | 2024–2026: 95%-interval gem. R |
|---|---|---|---|---|---|---|---|---|---|---|
| Oud (slot voorbij de band) | 558 | +0,67 | +371,6 | 31,8 | +0,05 tot +1,57 | 435 | +0,20 | +86,9 | 44,0 | −0,09 tot +0,51 |
| Baseline (met fix) | 403 | +0,89 | +358,8 | 34,5 | +0,13 tot +2,07 | 345 | +0,28 | +97,6 | 44,8 | −0,04 tot +0,67 |
| +A | 196 | +0,40 | +77,5 | 18,6 | −0,13 tot +1,13 | 124 | +0,13 | +15,8 | 19,4 | −0,16 tot +0,42 |
| +B | 378 | +0,87 | +329,7 | 40,0 | +0,05 tot +2,11 | 305 | +0,37 | +112,4 | 22,6 | +0,04 tot +0,78 |
| +C | 360 | +1,06 | +380,2 | 22,8 | +0,20 tot +2,48 | 340 | +0,28 | +96,7 | 44,8 | −0,04 tot +0,68 |
| +D | 296 | +0,18 | +52,0 | 43,8 | −0,16 tot +0,57 | 285 | +0,13 | +36,5 | 56,4 | −0,20 tot +0,52 |
| +E1 | 320 | +0,95 | +302,7 | 25,4 | +0,05 tot +2,43 | 247 | +0,34 | +84,4 | 35,2 | −0,06 tot +0,85 |
| +E2 | 426 | +0,77 | +325,9 | 29,1 | +0,08 tot +1,86 | 370 | +0,24 | +87,9 | 36,4 | −0,03 tot +0,56 |

## Per munt: totaal R (aantal trades)

| Munt | Oud (slot voorbij de band), 2020–2023 | Oud (slot voorbij de band), 2024–2026 | Baseline (met fix), 2020–2023 | Baseline (met fix), 2024–2026 |
|---|---|---|---|---|
| BTC | +25,0 (52) | +29,0 (31) | +24,6 (41) | +26,9 (20) |
| ETH | +98,1 (59) | +11,2 (31) | +108,7 (44) | −6,8 (41) |
| SOL | +147,0 (49) | +18,1 (47) | +121,4 (29) | +17,1 (36) |
| BNB | +189,0 (72) | −3,4 (68) | +198,2 (48) | −5,8 (56) |
| ZEC | −14,3 (58) | +23,0 (62) | +3,1 (38) | +147,8 (56) |
| ADA | +220,1 (45) | −3,6 (63) | +225,3 (28) | −12,1 (45) |
| DOGE | +8,5 (72) | +34,9 (50) | +4,2 (53) | +42,5 (31) |
| LINK | +51,3 (60) | −3,9 (68) | +20,8 (59) | +4,9 (48) |
| LTC | +3,2 (79) | +23,0 (59) | +4,9 (57) | +12,6 (53) |
| AVAX | +32,3 (57) | −2,1 (59) | +27,2 (44) | +2,0 (40) |
| DOT | +50,9 (55) | +8,4 (35) | +59,1 (39) | −1,4 (48) |
| BCH | −13,0 (87) | +12,4 (71) | −1,6 (63) | +25,4 (54) |
| TRX | +18,5 (103) | +17,7 (30) | +19,1 (60) | +23,8 (26) |

## Hoeveel hangt aan een paar trades? (baseline)

| Groep | Periode | trades | totaal R | beste 5 trades samen | totaal zonder die 5 | grootste trade |
|---|---|---|---|---|---|---|
| Primair, met ZEC (5 munten) | 2020–2023 | 200 | +456,0 | +408,6 | +47,4 | BNB long 2020-12-23: +179,5R |
| Primair, met ZEC (5 munten) | 2024–2026 | 209 | +179,3 | +201,0 | −21,7 | ZEC long 2025-09-04: +155,6R |
| Primair, zonder ZEC (4 munten) | 2020–2023 | 162 | +452,9 | +408,6 | +44,3 | BNB long 2020-12-23: +179,5R |
| Primair, zonder ZEC (4 munten) | 2024–2026 | 153 | +31,4 | +51,5 | −20,1 | BTC short 2026-11-04: +13,4R |
| Controle (8 munten) | 2020–2023 | 403 | +358,8 | +310,1 | +48,7 | ADA long 2020-11-18: +215,0R |
| Controle (8 munten) | 2024–2026 | 345 | +97,6 | +82,6 | +15,0 | TRX long 2024-09-22: +24,3R |

## 4-jaarscyclus, long en short apart

**Primair, met ZEC (5 munten) — Baseline (met fix)**

| Fase | long: trades | long: gem. R | long: totaal R | short: trades | short: gem. R | short: totaal R |
|---|---|---|---|---|---|---|
| Bull / halving + ATH: 2020–2021 | 65 | +4,50 | +292,2 | 61 | −0,03 | −1,9 |
| Bull / halving + ATH: 2024–2025 | 70 | +2,40 | +168,0 | 72 | +0,01 | +1,1 |
| Bear / midterm: 2022 | 6 | −0,36 | −2,2 | 10 | +5,31 | +53,1 |
| Bear / midterm: 2026 | 36 | −0,21 | −7,5 | 31 | +0,57 | +17,7 |
| Herstel / pre-halving: 2023 | 29 | +4,19 | +121,6 | 29 | −0,24 | −6,8 |

**Primair, met ZEC (5 munten) — +E1**

| Fase | long: trades | long: gem. R | long: totaal R | short: trades | short: gem. R | short: totaal R |
|---|---|---|---|---|---|---|
| Bull / halving + ATH: 2020–2021 | 65 | +4,50 | +292,2 | 28 | −0,15 | −4,3 |
| Bull / halving + ATH: 2024–2025 | 59 | +2,95 | +174,2 | 46 | −0,04 | −1,9 |
| Bear / midterm: 2022 | 6 | −0,20 | −1,2 | 28 | +1,05 | +29,3 |
| Bear / midterm: 2026 | 15 | +0,26 | +4,0 | 23 | +0,08 | +1,9 |
| Herstel / pre-halving: 2023 | 28 | +4,35 | +121,7 | 24 | −0,54 | −12,9 |

**Primair, met ZEC (5 munten) — +E2**

| Fase | long: trades | long: gem. R | long: totaal R | short: trades | short: gem. R | short: totaal R |
|---|---|---|---|---|---|---|
| Bull / halving + ATH: 2020–2021 | 65 | +4,50 | +292,2 | 65 | −0,02 | −1,5 |
| Bull / halving + ATH: 2024–2025 | 69 | +2,53 | +174,3 | 77 | −0,03 | −2,3 |
| Bear / midterm: 2022 | 21 | −0,14 | −2,9 | 32 | +1,08 | +34,5 |
| Bear / midterm: 2026 | 40 | −0,05 | −2,0 | 39 | −0,05 | −2,0 |
| Herstel / pre-halving: 2023 | 37 | +3,26 | +120,4 | 39 | −0,22 | −8,7 |

**Primair, zonder ZEC (4 munten) — Baseline (met fix)**

| Fase | long: trades | long: gem. R | long: totaal R | short: trades | short: gem. R | short: totaal R |
|---|---|---|---|---|---|---|
| Bull / halving + ATH: 2020–2021 | 50 | +5,79 | +289,5 | 46 | +0,15 | +6,9 |
| Bull / halving + ATH: 2024–2025 | 53 | +0,21 | +11,3 | 56 | +0,09 | +5,3 |
| Bear / midterm: 2022 | 5 | −0,43 | −2,1 | 6 | +6,96 | +41,7 |
| Bear / midterm: 2026 | 24 | −0,33 | −7,8 | 20 | +1,13 | +22,7 |
| Herstel / pre-halving: 2023 | 27 | +4,58 | +123,7 | 28 | −0,24 | −6,8 |

**Primair, zonder ZEC (4 munten) — +E1**

| Fase | long: trades | long: gem. R | long: totaal R | short: trades | short: gem. R | short: totaal R |
|---|---|---|---|---|---|---|
| Bull / halving + ATH: 2020–2021 | 50 | +5,79 | +289,5 | 19 | +0,02 | +0,4 |
| Bull / halving + ATH: 2024–2025 | 45 | +0,45 | +20,3 | 34 | +0,01 | +0,2 |
| Bear / midterm: 2022 | 5 | −0,23 | −1,1 | 26 | +0,65 | +16,9 |
| Bear / midterm: 2026 | 5 | +0,50 | +2,5 | 18 | +0,27 | +4,8 |
| Herstel / pre-halving: 2023 | 26 | +4,76 | +123,9 | 23 | −0,56 | −12,9 |

**Primair, zonder ZEC (4 munten) — +E2**

| Fase | long: trades | long: gem. R | long: totaal R | short: trades | short: gem. R | short: totaal R |
|---|---|---|---|---|---|---|
| Bull / halving + ATH: 2020–2021 | 50 | +5,79 | +289,5 | 50 | +0,10 | +5,2 |
| Bull / halving + ATH: 2024–2025 | 52 | +0,36 | +19,0 | 61 | +0,01 | +0,4 |
| Bear / midterm: 2022 | 20 | −0,14 | −2,8 | 28 | +0,81 | +22,6 |
| Bear / midterm: 2026 | 28 | −0,11 | −2,9 | 28 | +0,07 | +1,9 |
| Herstel / pre-halving: 2023 | 35 | +3,50 | +122,5 | 38 | −0,23 | −8,7 |

**Controle (8 munten) — Baseline (met fix)**

| Fase | long: trades | long: gem. R | long: totaal R | short: trades | short: gem. R | short: totaal R |
|---|---|---|---|---|---|---|
| Bull / halving + ATH: 2020–2021 | 134 | +2,14 | +286,6 | 98 | +0,04 | +4,3 |
| Bull / halving + ATH: 2024–2025 | 136 | +0,39 | +52,7 | 151 | +0,04 | +6,3 |
| Bear / midterm: 2022 | 24 | −0,39 | −9,3 | 38 | +0,43 | +16,4 |
| Bear / midterm: 2026 | 30 | −0,05 | −1,4 | 28 | +1,42 | +39,9 |
| Herstel / pre-halving: 2023 | 60 | +0,68 | +41,0 | 49 | +0,40 | +19,8 |

**Controle (8 munten) — +E1**

| Fase | long: trades | long: gem. R | long: totaal R | short: trades | short: gem. R | short: totaal R |
|---|---|---|---|---|---|---|
| Bull / halving + ATH: 2020–2021 | 137 | +1,84 | +252,6 | 57 | −0,13 | −7,7 |
| Bull / halving + ATH: 2024–2025 | 94 | +0,47 | +44,3 | 110 | +0,05 | +5,7 |
| Bear / midterm: 2022 | 11 | −0,57 | −6,3 | 37 | +0,51 | +18,8 |
| Bear / midterm: 2026 | 18 | −0,36 | −6,5 | 25 | +1,64 | +41,0 |
| Herstel / pre-halving: 2023 | 42 | +0,74 | +30,9 | 36 | +0,40 | +14,5 |

**Controle (8 munten) — +E2**

| Fase | long: trades | long: gem. R | long: totaal R | short: trades | short: gem. R | short: totaal R |
|---|---|---|---|---|---|---|
| Bull / halving + ATH: 2020–2021 | 141 | +1,80 | +253,8 | 104 | +0,02 | +2,5 |
| Bull / halving + ATH: 2024–2025 | 146 | +0,32 | +46,3 | 158 | +0,05 | +8,6 |
| Bear / midterm: 2022 | 28 | −0,31 | −8,7 | 40 | +0,44 | +17,7 |
| Bear / midterm: 2026 | 34 | −0,03 | −1,1 | 32 | +1,07 | +34,1 |
| Herstel / pre-halving: 2023 | 63 | +0,67 | +42,5 | 50 | +0,36 | +18,2 |

## Wat de modules tegenhouden

| Variant | Groep | trades | retests tegengehouden door de module | trades tegen het regime in (half risico) | nog open op 5 dec 2026 |
|---|---|---|---|---|---|
| Oud (slot voorbij de band) | Primair, met ZEC (5 munten) | 529 | 0 | 0 | 2 |
| Oud (slot voorbij de band) | Controle (8 munten) | 993 | 0 | 0 | 6 |
| Baseline (met fix) | Primair, met ZEC (5 munten) | 409 | 0 | 0 | 2 |
| Baseline (met fix) | Controle (8 munten) | 748 | 0 | 0 | 5 |
| +A | Primair, met ZEC (5 munten) | 172 | 0 | 0 | 2 |
| +A | Controle (8 munten) | 320 | 0 | 0 | 5 |
| +B | Primair, met ZEC (5 munten) | 407 | 162 | 0 | 2 |
| +B | Controle (8 munten) | 683 | 228 | 0 | 3 |
| +C | Primair, met ZEC (5 munten) | 416 | 28 | 0 | 2 |
| +C | Controle (8 munten) | 700 | 55 | 0 | 5 |
| +D | Primair, met ZEC (5 munten) | 342 | 219 | 0 | 2 |
| +D | Controle (8 munten) | 581 | 379 | 0 | 4 |
| +E1 | Primair, met ZEC (5 munten) | 322 | 190 | 0 | 1 |
| +E1 | Controle (8 munten) | 567 | 280 | 0 | 5 |
| +E2 | Primair, met ZEC (5 munten) | 484 | 0 | 164 | 1 |
| +E2 | Controle (8 munten) | 796 | 0 | 235 | 4 |

## Opnieuw draaien

```bash
python -m pytest -q tests/test_bandretest.py tests/test_bandretest_v3.py
python scripts/research/ablation_1d_v3.py run --out abl_v3.csv
python scripts/research/ablation_1d_v3.py report --trades abl_v3.csv
python scripts/research/ablation_1d_v3.py plot-fix --out docs/voorbeelden
```
