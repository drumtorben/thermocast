# Block endet mit Brenner-Aus – jedes Brenner-Aus nach dem langen Lauf (Design, kurz)

## Warum

Option `end_block_on_burner_off` (v0.12.0) entscheidet nur beim Ende des *langen* Laufs (≥ 30 min) neu; der nächste
Brennerstart löscht `BurnerRuns.done`. Seit der Ausschalthysterese 5 K (04.12.) folgt auf den langen ersten Lauf eine
Kette kurzer Läufe (05.12. Nacht: 89 min, dann 17 Läufe à 2–26 min über 8 h; Abend: 6-min-Läufe alle 45 min nach der
Taktsperre). Die zählen nie → der Block läuft ohne erneute Prüfung weiter. Lauflänge ist kein guter Maßstab: auch nach
40 min Pause nur 6 min.

## Ziel / Nicht-Ziel

- Ziel: nach dem ersten langen Lauf eines Blocks ist **jedes** Ende eines Heizlaufs ein Entscheidungspunkt (Planer ohne
  Gratis-Fortsetzung, Block darf vor dem Mindestblock enden). Weiterheizen heißt dort ohnehin Neustart.
- Nicht-Ziel: kurze Anläufe *vor* dem langen Lauf lösen nichts aus (sonst endet ein frischer Block nach 6 min und startet
  später neu – ein Start extra). Keine gelernte Schwelle (`RUN_DONE_MIN` bleibt 30 min).
- Budget, Mindestpause, Überbrücken, Fail-safe gelten unverändert.

## Ansätze

1. **Gewählt:** nach dem langen Lauf zählt jedes Brenner-Aus.
2. Jedes Brenner-Aus ohne Mindestlänge – verworfen (Anlauf direkt nach Freigabe würde den Block beenden).
3. Gelernte Schwelle (Anteil des typischen ersten Laufs) – verworfen (hilft gegen die 6-min-Kette nicht).

## Umsetzung

- `BurnerRuns`: `done` (langer Lauf des Blocks) wird beim nächsten Start **nicht** mehr gelöscht; die Zuordnung zum
  Block macht weiter `ended(block_since)` (`done[0] ≥ block_since`). Neu `last`: (Start, Ende) des letzten Heizlaufs
  beliebiger Länge ohne WW. `feed` meldet True bei jedem Heizlauf-Ende, sobald ein langer Lauf vorliegt.
- `ended()` damit: Brenner aus und langer Lauf im Block → auch in den Pausen zwischen kurzen Läufen plant jedes Update
  mit `running=False`. WW-Läufe ändern `last` nicht.
- Ereignisse einmal je Heizlauf-Ende (Schlüssel `last`), Detail = Länge dieses Laufs: `block_run_end` bzw.
  `block_run_continue`.
- Tests: Kern (`BurnerRuns`: kurzer Anlauf zählt nicht, kurzer Lauf nach langem zählt, WW-Lauf nicht, neuer Block ohne
  langen Lauf nicht) und HA (kurzer Lauf nach langem → zweites Ereignis bzw. Blockende).
