# Heizkörper-Räume nehmen in der Halte-Phase Wärme ab (Design, kurz)

## Warum

Nach dem ersten langen Brennerlauf eines Blocks ist das Haus „voll“: der Kessel (≥ 7,3 kW) hält nur noch, in Ketten
von 14–28-min-Läufen etwa einmal pro Stunde (06.–13.12.: 16–30 Starts/Tag). Die Lauflänge hängt an der Abnahme der
Kreise. Gelernt (`cycling`): 0,62 Starts je Blockstunde mit allen Heizkörper-Räumen offen, 1,51 mit allen zu. Die
BT-Räume stehen in der Halte-Phase meist auf ihrer Untergrenze (Ladeziel nur bei Bedarf/Komfort bald) → zu.

Feste Grenzen des Maintainers: FBH-Vorlauf ≤ 45 °C (keine größere Hysterese), Taktsperre ≤ 45 min, Warmwasser bleibt
unverändert. Alle Heizkörper-Räume dürfen tagsüber im Block etwas wärmer werden.

## Ziel / Nicht-Ziel

- Ziel: in der Halte-Phase eines Blocks stehen die BT-Räume auf ihrer **Obergrenze** (`zone_high`) → Ventile offen,
  längere Läufe, weniger Starts.
- Nicht-Ziel: Ruhezeiten ändern (nachts keine Motorbewegung), Fenster offen, Handeingriff, Fail-safe – dort gilt alles
  wie bisher. Kein Laden von Räumen, die weder Komfort haben noch bald bekommen (Vorladen-Fenster).
- Nicht-Ziel (diese Stufe): Planer/Rollout kennen die Halte-Phase nicht (rechnen weiter mit dem bisherigen Deckel, also
  konservativ); die gelernte Taktrate sieht die offeneren Räume von selbst.

## Ansätze

1. **Gewählt:** Heizkörper-Räume als Abnehmer in der Halte-Phase (BT-Sollwert auf Obergrenze).
2. Planer „Laden statt Halten“ – verworfen vorerst: das Haus kommt bei ≤ 45 °C nach einem Block meist nur 1–2 h aus.
3. Kessel (Hysterese, Taktsperre, Pumpe) bzw. Warmwasser-Huckepack – vom Maintainer ausgeschlossen.

## Umsetzung

- Halte-Phase = im laufenden Block hat es einen langen Heizlauf gegeben (`BurnerRuns.done[0] ≥ Blockbeginn`), egal ob
  der Brenner gerade läuft. Neu `BurnerRuns.charged(block_since) -> bool`.
- Neue Option (Haus) `soak_radiators` „Heizkörper nehmen nach dem langen Lauf Wärme ab“, Standard aus, braucht
  `burner_active_entity` (wie `end_block_on_burner_off`, aber unabhängig davon schaltbar).
- `zone_charge_target(z, when, soak=False)`: mit `soak` gilt die Obergrenze, wenn jetzt Komfort ist oder er innerhalb
  von `precharge_h` beginnt – ohne die Regeln „nur bei Bedarf“ (`charge_need`) und „nicht kurz vor Komfortende“.
  Sonst wie bisher.
- Zonen-Aktor bekommt `soak` vom Coordinator (Option an, Block läuft, `charged`, kein Fail-safe) und setzt damit das
  Ladeziel. BT-Regeln (0,5-K-Schritte, ≤ 24 Schreibvorgänge/Tag, Handeingriff, Ruhezeit, Fenster) unverändert.
- Panel: BT-Grund `soak` (de „Nimmt Wärme ab (Halte-Phase)“, en „Taking heat (holding phase)“).
- Tests: Kern (`charged`: Anlauf zählt nicht, langer Lauf voriger Block zählt nicht), `zone_charge_target` mit `soak`
  (Komfortzeit ohne Bedarf → Obergrenze; kein Komfort und keiner bald → Untergrenze), HA (Option an: nach langem Lauf
  BT auf Obergrenze, Ruhezeit-Zone unberührt; Option aus: unverändert).
- Auswertung an der Anlage: Starts/Tag und Lauflängen in der Halte-Phase vor/nach, Raumtemperaturen der BT-Räume.
