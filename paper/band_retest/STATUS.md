# Papieren test band-retest

Stand na de candles tot en met **2027-01-01** (UTC). Bijgewerkt op 2027-01-02 12:53 UTC.

Dit is een test op papier: er worden geen orders geplaatst en er is geen echt geld mee gemoeid.

De regels staan vast sinds 2026-12-09. De test telt trades vanaf 2026-12-06: de eerste candle die in geen enkele backtest is gebruikt. Dat is nu 27 dagen.

## De twee opzetten

* **A — 5m na een echt grote dagcandle.** Retest van de 5m-band, alleen in de eerste 24 uur nadat de dagbeweging "echt groot" werd. 50% winst nemen op 1R, 25% op 2R, de rest op het steun- of weerstandsniveau. Stop bij 1R naar de instap, daarna in het midden van de band.
* **B — dag-retest.** Retest van de dagband met de dichtste grote dagtop of -bodem als doel. Eerste helft daar uit, tweede helft loopt door met een ruime stop achter de weekband.

BTC en ETH zijn de eigenlijke test. De 12 andere munten lopen mee als controle.

## Stand

| Opzet | Munten | Gesloten trades | Winst | Som | Gemiddeld | Bij $50 risico per trade | Open |
|---|---|---|---|---|---|---|---|
| A (5m na grote dagcandle) | BTC + ETH | 0 | – | – | – | – | 0 |
| A (5m na grote dagcandle) | 12 andere munten | 1 | 100% | +1,21R | +1,21R | +$61 | 0 |
| B (dag-retest) | BTC + ETH | 1 | 0% | −1,00R | −1,00R | −$50 | 1 |
| B (dag-retest) | 12 andere munten | 4 | 25% | −1,20R | −0,30R | −$60 | 4 |

Wat de backtest gaf (2020 tot en met 5 dec 2026), om mee te vergelijken:

| Opzet | Munten | Trades per jaar | Gemiddeld per trade |
|---|---|---|---|
| A | BTC + ETH | ongeveer 7 | +0,43R |
| A | 12 andere munten | ongeveer 53 | +0,02R |
| B | BTC + ETH | ongeveer 25 | +0,94R |
| B | 12 andere munten | ongeveer 221 | +0,54R |

Let op: opzet A geeft op BTC + ETH maar ongeveer 7 trades per jaar. Het duurt dus lang voor deze test iets zegt; een paar trades bewijzen niets, in geen van beide richtingen.

## Venster van opzet A

Dicht voor alle munten: er was de laatste 24 uur nergens een echt grote dagcandle.

## Open posities (5)

| Opzet | Munt | Kant | Instap (UTC) | Prijs | Eerste stop | Doel | Stop nu | Al gesloten | Stand nu |
|---|---|---|---|---|---|---|---|---|---|
| B | TRX | short | 2026-12-16 03:45 | 0,2807 | 0,2889 | 0,2537 | 0,2889 | 0% | −0,46R |
| B | BNB | short | 2026-12-22 21:10 | 458,35 | 499,84 | 398,55 | 499,84 | 0% | +0,21R |
| B | ZEC | long | 2026-12-28 06:35 | 780,64 | 719,00 | 985,00 | 780,64 | 50% | +3,37R |
| B | DOT | short | 2026-12-31 01:00 | 0,5501 | 0,5904 | 0,4593 | 0,5501 | 0% | +0,95R |
| B | ETH | long | 2026-12-31 16:25 | 1.586 | 1.502 | 2.450 | 1.502 | 0% | −0,46R |

## Gesloten trades (6)

| Opzet | Munt | Kant | Instap (UTC) | Prijs | Eerste stop | Doel | Uit (UTC) | Laatste uitstap | Resultaat |
|---|---|---|---|---|---|---|---|---|---|
| B | ZEC | short | 2026-12-24 08:30 | 733,19 | 775,11 | 451,54 | 2026-12-24 14:55 | eerste stop-loss | −1,02R |
| A | ZEC | long | 2026-12-23 09:20 | 714,99 | 700,69 | 735,93 | 2026-12-23 13:10 | doel | +1,21R |
| B | ZEC | long | 2026-12-23 00:00 | 778,08 | 735,19 | 985,00 | 2026-12-23 02:30 | eerste stop-loss | −1,02R |
| B | ETH | short | 2026-12-18 16:25 | 1.500 | 1.621 | 1.243 | 2026-12-25 10:40 | eerste stop-loss | −1,00R |
| B | DOT | short | 2026-12-17 14:50 | 0,5784 | 0,6363 | 0,4593 | 2026-12-24 16:20 | stop op de instap | −0,02R |
| B | ZEC | short | 2026-12-09 13:25 | 798,64 | 878,50 | 662,49 | 2026-12-22 22:05 | stop op de instap | +0,86R |

## Liepen al vóór de start (9; tellen niet mee)

| Opzet | Munt | Kant | Instap (UTC) | Prijs | Eerste stop | Doel | Stand nu |
|---|---|---|---|---|---|---|---|
| B | ADA | short | 2026-10-13 03:30 | 0,2373 | 0,2498 | 0,1901 | +6,47R |
| B | AVAX | short | 2026-10-17 02:00 | 9,97 | 10,71 | 7,17 | +5,00R |
| B | LTC | short | 2026-10-21 00:05 | 61,70 | 64,23 | 50,13 | +6,86R |
| B | XRP | short | 2026-10-21 14:50 | 1,39 | 1,41 | 1,25 | +14,64R |
| B | SOL | short | 2026-10-21 15:30 | 108,79 | 111,50 | 95,72 | +11,83R |
| B | LINK | short | 2026-10-21 15:50 | 12,69 | 13,11 | 10,61 | +9,34R |
| B | DOGE | short | 2026-10-29 16:05 | 0,08108 | 0,08334 | 0,0676 | +11,37R |
| B | BTC | short | 2026-11-04 15:05 | 80.424 | 82.032 | 74.909 | +12,17R |
| B | BCH | short | 2026-11-27 02:05 | 216,68 | 232,18 | 180,61 | +2,30R |

Zolang zo'n positie open staat, opent de bot op die munt en timeframe geen nieuwe.
