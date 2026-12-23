# Papieren test band-retest

Stand na de candles tot en met **2026-12-22** (UTC). Bijgewerkt op 2026-12-23 12:53 UTC.

Dit is een test op papier: er worden geen orders geplaatst en er is geen echt geld mee gemoeid.

De regels staan vast sinds 2026-12-09. De test telt trades vanaf 2026-12-06: de eerste candle die in geen enkele backtest is gebruikt. Dat is nu 17 dagen.

## De twee opzetten

* **A — 5m na een echt grote dagcandle.** Retest van de 5m-band, alleen in de eerste 24 uur nadat de dagbeweging "echt groot" werd. 50% winst nemen op 1R, 25% op 2R, de rest op het steun- of weerstandsniveau. Stop bij 1R naar de instap, daarna in het midden van de band.
* **B — dag-retest.** Retest van de dagband met de dichtste grote dagtop of -bodem als doel. Eerste helft daar uit, tweede helft loopt door met een ruime stop achter de weekband.

BTC en ETH zijn de eigenlijke test. De 12 andere munten lopen mee als controle.

## Stand

| Opzet | Munten | Gesloten trades | Winst | Som | Gemiddeld | Bij $50 risico per trade | Open |
|---|---|---|---|---|---|---|---|
| A (5m na grote dagcandle) | BTC + ETH | 0 | – | – | – | – | 0 |
| A (5m na grote dagcandle) | 12 andere munten | 0 | – | – | – | – | 0 |
| B (dag-retest) | BTC + ETH | 0 | – | – | – | – | 1 |
| B (dag-retest) | 12 andere munten | 1 | 100% | +0,85R | +0,85R | +$42 | 3 |

Wat de backtest gaf (2020 tot en met 5 dec 2026), om mee te vergelijken:

| Opzet | Munten | Trades per jaar | Gemiddeld per trade |
|---|---|---|---|
| A | BTC + ETH | ongeveer 7 | +0,43R |
| A | 12 andere munten | ongeveer 53 | +0,02R |
| B | BTC + ETH | ongeveer 25 | +0,94R |
| B | 12 andere munten | ongeveer 221 | +0,54R |

Let op: opzet A geeft op BTC + ETH maar ongeveer 7 trades per jaar. Het duurt dus lang voor deze test iets zegt; een paar trades bewijzen niets, in geen van beide richtingen.

## Venster van opzet A

Op dit moment mag de bot 5m-trades openen (binnen 24 uur na een echt grote dagcandle):

* ZEC: alleen long

## Open posities (4)

| Opzet | Munt | Kant | Instap (UTC) | Prijs | Eerste stop | Doel | Stop nu | Al gesloten | Stand nu |
|---|---|---|---|---|---|---|---|---|---|
| B | TRX | short | 2026-12-16 03:45 | 0,2807 | 0,2889 | 0,2537 | 0,2889 | 0% | −0,36R |
| B | DOT | short | 2026-12-17 14:50 | 0,5784 | 0,6363 | 0,4593 | 0,5784 | 0% | +0,33R |
| B | ETH | short | 2026-12-18 16:25 | 1.500 | 1.621 | 1.243 | 1.621 | 0% | −0,40R |
| B | BNB | short | 2026-12-22 21:10 | 458,35 | 499,84 | 398,55 | 499,84 | 0% | −0,09R |

## Gesloten trades (1)

| Opzet | Munt | Kant | Instap (UTC) | Prijs | Eerste stop | Doel | Uit (UTC) | Laatste uitstap | Resultaat |
|---|---|---|---|---|---|---|---|---|---|
| B | ZEC | short | 2026-12-09 13:25 | 798,64 | 878,50 | 662,49 | 2026-12-22 22:05 | stop op de instap | +0,85R |

## Liepen al vóór de start (9; tellen niet mee)

| Opzet | Munt | Kant | Instap (UTC) | Prijs | Eerste stop | Doel | Stand nu |
|---|---|---|---|---|---|---|---|
| B | ADA | short | 2026-10-13 03:30 | 0,2373 | 0,2498 | 0,1901 | +6,18R |
| B | AVAX | short | 2026-10-17 02:00 | 9,97 | 10,71 | 7,17 | +4,72R |
| B | LTC | short | 2026-10-21 00:05 | 61,70 | 64,23 | 50,13 | +6,16R |
| B | XRP | short | 2026-10-21 14:50 | 1,39 | 1,41 | 1,25 | +13,65R |
| B | SOL | short | 2026-10-21 15:30 | 108,79 | 111,50 | 95,72 | +11,42R |
| B | LINK | short | 2026-10-21 15:50 | 12,69 | 13,11 | 10,61 | +8,45R |
| B | DOGE | short | 2026-10-29 16:05 | 0,08108 | 0,08334 | 0,0676 | +9,67R |
| B | BTC | short | 2026-11-04 15:05 | 80.424 | 82.032 | 74.909 | +11,87R |
| B | BCH | short | 2026-11-27 02:05 | 216,68 | 232,18 | 180,61 | +2,17R |

Zolang zo'n positie open staat, opent de bot op die munt en timeframe geen nieuwe.
