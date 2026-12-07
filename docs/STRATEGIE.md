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

## Opnieuw draaien

```bash
python scripts/fetch_binance_history.py --end 2026-12-05
python scripts/run_bandretest_backtest.py --period is
python -m pytest tests/test_bandretest.py
```
