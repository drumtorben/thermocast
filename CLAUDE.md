# CLAUDE.md – Thermocast

Projektkontext für Claude-Code-Sessions. Sprache mit dem Maintainer: **Deutsch**. Code, Kommentare,
Commit-Messages, Entitäts-/Config-Keys: **Englisch**. UI-Texte zweisprachig (en + de).

---

## 1. Ziel

Eigene Home-Assistant-Integration (Custom Component, Config Flow, später HACS), die die
**Raumheizung vorausschauend freigibt**:

- pro Zone vorhersagen, wie warm es **ohne Heizen** wird (Außentemperatur, Sonne auf Fenster
  *und* Dachflächen, Nachbarräume, innere Gewinne, Estrich-Trägheit),
- den Kessel nur dann und in **langen Blöcken** freigeben, wenn eine führende Zone sonst
  unter ihr Komfortband fällt,
- Modelle **online** lernen (RLS, kein periodisches Neutraining; RL bewusst verworfen –
  zu wenig Daten, Exploration = frieren),
- später dieselbe Logik für eine **Wärmepumpe** nutzen (Kostenfunktion austauschen: COP,
  EPEX-Strompreis, PV-Überschuss).

Hauptproblem heute: Gaskessel ist stark überdimensioniert und **taktet** (min. Leistung
≈ 7,3 kW vs. 1–2 kW Bedarf in der Übergangszeit). Blöcke über die Estrich-Speichermasse
sollen Starts von ~35/Tag auf 5–10/Tag senken.

Entscheidung: **Python direkt in HA**
(Rechenlast trivial, Recorder/Entitäten nativ, HACS-tauglich). Rust nicht für dieses Projekt.

---

## 2. Referenzinstallation (allgemein)

Hausspezifisches (Familie, Räume, Verbrauch, Ort, Zonenplan) steht in **`CLAUDE.local.md`** und
`docs/local/` – beides bewusst **nicht im Repo** (öffentlich auf GitHub). Für die Entwicklung reicht:

- Gedämmtes EFH (Bj. ~2000er), Gas-Brennwertkessel mit **Modulationsuntergrenze ≫ Bedarf** in der
  Übergangszeit (≈ 7 kW vs. 1–2 kW) → taktet; Regelung **Buderus RC310** witterungsgeführt,
  angebunden über **EMS-ESP** (MQTT). ⚠️ RC310-Einstellungen liegen im EEPROM → Schreibzugriffe begrenzen.
- **EG + Bad OG:** Fußbodenheizung ohne Verteiler/Stellantriebe (Rücklaufbegrenzer je Raum) →
  eine FBH-Zone ohne Stellglied, führt die Freigabe.
- **OG/Dachboden:** Heizkörper mit Zigbee-TRVs (Better Thermostat). Thermocast stellt TRVs **nie direkt**;
  optional (je Zone) setzt es den **BT-Sollwert** (Laden im Block, sonst Untergrenze, Ruhezeiten).
- **Warmwasser** über denselben Kessel: WW-Ladungen heben den Vorlauf → Heiz-Proxy nur bei laufender
  **Heizungspumpe**, nicht über den Vorlauf allein.
- **Recorder** ohne include-Filter (sonst bricht u. a. das Energie-Dashboard), Langzeitstatistiken
  werden für Warmstart und KPIs genutzt.
- Später evtl. Wärmepumpe → Kostenfunktion austauschbar halten.

---

## 3. Architektur

```
custom_components/thermocast/
├── core/                 # reines Python + numpy, KEIN HA-Import (Notebook/Test-tauglich)
│   ├── model.py          # OnlineZoneModel: ARX-Grey-Box + RLS, SurfaceSpec, ZoneSpec, HourRecord
│   ├── forecast.py       # Open-Meteo: temperature_2m + global_tilted_irradiance je (tilt, azimuth);
│   │                     #   nacheinander + 429-Retry (5/20 s) – parallel gab es alle paar Stunden 429;
│   │                     #   models=best_match,ecmwf_ifs025: T_out = Mittel, |ICON−ECMWF| → σ (T_out + Sonne je Fläche)
│   ├── weather.py        # OutdoorBias: Fühler − Prognose je UTC-Stunde (EMA ~7 Tage), weather_summary() fürs Panel
│   ├── planner.py        # Blockplaner: kein Block | Start 0..H × Länge {2,…,12} h, Ober-/Untergrenze,
│   │                     #   Lade-Deckel (charge_cap), CostFn(cand, K·h kalt, K·h warm, Zehrzeit, zu-Anteil) → Komponenten
│   ├── bt.py             # Better-Thermostat-Sollwert als reine Entscheidung (Laden/Untergrenze/Ruhezeit)
│   ├── rules.py          # Aktor-Regeln als reine Funktionen (Live-Aktor + Rollout)
│   ├── rollout.py        # Regler-Rollout bis morgen 24:00 (stündlich planen + Regeln anwenden)
│   ├── explain.py        # Begründungs-Codes, Robustheit (knapp/σ-getrieben), Planänderung
│   ├── series.py         # Stundenmittel / An-Anteil aus Zustandsfolgen (Recorder)
│   ├── view.py           # Panel-View-Vertrag v1 (Fenster, Tageskarten, Kandidaten)
│   ├── quality.py        # Stunden-/Prognose-Log, Hindcast, Fehlermaße, Parameter lesen, zone_quality()
│   ├── kpi.py            # Tages-KPIs aus Stundenstatistiken (Starts, kWh/HGT, Komfort), vorher/nachher
│   └── vacation.py       # Urlaub: Zeitraum, Phase away/preheat, Untergrenze, Vorlauf
├── coordinator.py        # 15-min-Loop: Sensoren → Stunden-Sample → RLS-Update → Prognose → Plan → Aktor
│                         #   + Stunden-Log, Param-Snapshots, control_since (alles im Store)
├── actuator.py           # Freigabe schalten: Mindestblock/-pause, Tagesbudget, Fail-safe
├── zone_actuator.py      # BT-Sollwerte je Zone (opt-in): schreiben, Handeingriff erkennen, Fail-safe
├── view_builder.py       # Panel-Daten neben dem Regelpfad (Historie, Rollout, Schatten-Aktor, Snapshots,
│                         #   Prognose-Log, Hindcast-Ursachen, WW-Anteil)
├── model_view.py, kpi_view.py  # Tab „Modell“ (+ JSON-Export), Tab „KPIs“ (Recorder-Langzeitstatistik)
├── history.py, events.py # Recorder-Abfragen (States + Statistiken); Ereignis-Ringpuffer (im Store)
├── websocket_api.py      # thermocast/subscribe (push), thermocast/model|kpis|export (on demand)
├── panel.py, frontend/   # Seitenpanel mit Tabs: Lit vendort (kein Build), tc-*.js, tc-chart.js, i18n.js, dev/
├── config_flow.py        # Haus (Main Entry), Zonen (Config Subentries), Options
├── entity.py, sensor.py, binary_sensor.py, switch.py
├── strings.json, translations/{en,de}.json
└── manifest.json         # numpy>=1.26; dependencies: frontend/http/panel_custom/websocket_api; after: recorder
tests/
├── synthetic.py          # Testhaus: Luft + versteckter Estrich, Ostfenster, Süddach (verzögert)
├── core_helpers.py       # trainiertes Modell, Zukunfts-Records (Kern-Tests importieren `core.*`)
├── test_core.py, test_model_contrib.py, test_planner.py, test_rules.py, test_rollout.py,
│   test_explain.py, test_series.py, test_view.py, test_quality.py, test_kpi.py   # Kern ohne HA
└── test_init.py, test_config_flow.py, test_events.py, test_view_builder.py, test_panel.py,
    test_view_history.py + test_kpi_ha.py (Recorder-Fixture)                    # HA
scripts/sample_view.py    # frontend/dev/sample-{view,model,kpis}.json aus synthetischen Daten
docs/superpowers/         # Specs + Pläne Panel A und B/C
```

### Modell (pro Zone, Zeitschritt 1 h)

```
T[t+1] − T[t] = b0 + a·(T_out − T)
              + Σ_s Σ_l b_{s,l} · I_s[t−l]     # Fenster l∈{0,1}, Dach {1,2,3,4,6}, Wand {2,4,6}
              + Σ_k c_k · Q[t−k]               # FBH k∈{0,1,2,3,4,6}, Heizkörper {0,1}
              + Σ_n d_n · (T_n − T)            # Nachbarzonen
              + Σ_g e_g · G_g                  # innere Gewinne
```

- `I_s`: Open-Meteo GTI für die Ausrichtung der Fläche (Kompass-Azimut → Open-Meteo: 0=S, −90=O).
  Fläche × g-Wert × Verschattung steckt im gelernten Koeffizienten.
- `Q` (Heiz-Proxy): `max(0, Vorlauf − T_raum)` solange Heizungspumpe läuft und keine WW-Ladung (Option),
  **zeitgewichtet** über State-Changes von Vorlauf/Pumpe/WW/Ventil/Raumfühler (`HourlyIntegral`, Wert hält ≤ 30 min;
  < 15 min Abdeckung → die 15-min-Stichproben). Anlass: taktender Brenner, 4 Stichproben/h lagen in Takt-Stunden
  um bis zu +75 % daneben (12-Uhr-Stunde: 13,3 statt 9,0). Pumpen-Anteil für `q_on` ebenso;
  Heizkörper × Ventilanteil – bevorzugt `hvac_action` des TRV-Thermostats (heating/idle), denn der TRVZB
  meldet keine echte Ventilstellung (`valve_opening_degree` ist nur eine Grenze).
- **Frostschutz** (v0.9.7): das RC310 lässt die Pumpe unter seiner Frostgrenze (hier außen 5 °C) laufen, Brenner aus. Pumpe
  zählt daher nicht als Heizen, wenn die Freigabe sicher aus **und** der Vorlauf < `IDLE_FLOW_MAX` 28 °C ist (live, Panel,
  Warmstart; Stundenmittel ohne WW-Ladungen, die heben es sonst darüber). Heißer Vorlauf zählt weiter: bei Freigabe „Auto“
  heizt das RC310 unter der Schwelle trotz Sperre. `q_on` wird einmalig aus Log + Recorder neu gerechnet (`q_on_repaired`).
- `q_on` (Heiz-Proxy, den der Planer je Blockstunde annimmt): EMA (α 0,2) nur über Stunden mit Pumpe ≥ 75 % der
  Stunde, auf die Pumpenzeit normiert (`block_q`/`update_q_on`), live und im Warmstart (zeitlich geordnet).
  Vorher Mittel aller Stunden mit q > 1 → im Warmstart dominierte der alte Dauerbetrieb mit wenig Vorlauf
  (WZ 3,2 statt ~15 in Blöcken) und der Planer unterschätzte Blöcke um Faktor 4–5.
- RLS: Vergessensfaktor 0,996/h (~10 Tage), Vorzeichen-Projektion (alles außer Bias ≥ 0),
  Huber-Clipping (3σ), Kovarianz-Deckel (normierte Spur ≤ 50) gegen Wind-up im Sommer.
- **Gewinne normiert** (v0.8.4–0.8.6): Modell sieht `G / gain_scale` (größter bisher gesehener |G|, ≥ 1, Store
  `gain_max`), θ = Effekt beim Maximum in K/h. Wächst die Skala, bleibt θ (**nicht** mitskalieren: v0.8.4/0.8.5 taten
  das – ein bei 1,5 W Standby gelernter Effekt wäre linear auf 300 W hochgerechnet worden, ~10 K/h). Varianz je Gewinn
  nach jedem Schritt ≤ Prior `GAIN_PRIOR_VAR` 0,1 (`_cap_gain_variance`). Vorhersage sättigt beim Maximum
  (`_gain_feature`; sonst blähte eine frische Skala 1 bei 300 W das σ auf ±20 K). `params()`/Tab „Modell“: „K/h pro
  Einheit“. Anlass: W-Sensor mit Prior 1e-3, 14 Tage 0 W → aufgezogene Varianz, die erste Stunde mit 154 W gab dem
  Gewinn den ganzen Fehler (0,0147 K/h/W → Prognose 120 °C). Stores ohne `gain_max` setzen die Gewinne beim Laden
  zurück (Tests: `tests/test_gains.py`, u. a. Standby-dann-Volllast).
- **Gewinn-Prognose** (`gain_path`): aktueller Wert klingt (τ 3 h) zum typischen Wert der Tagesstunde ab
  (`typical_gains` aus dem 14-Tage-Stunden-Log; fehlende Stunde → Gesamtmittel; ohne Log konstant wie früher).
  Stunden mit offenem Fenster/Datenlücke: nicht lernen, nur Historie fortschreiben.
- Prognose liefert Mittelwert + σ; Planer nutzt `mean − z·σ` (z = Option, Standard 1).
- **Wetter (v0.8.0):** T_out der Prognose = Mittel ICON (best_match) + ECMWF IFS **+ Fühler-Offset** (`OutdoorBias`,
  je UTC-Stunde, EMA α 1/7, < 3 Tage zu 0 geschrumpft; live aus dem Außenfühler-Stundenmittel vs. `t_out_raw`, beim
  Setup aus 30 Tagen Recorder, auch für schon trainierte Zonen). Anlass: Fühler an der Garage 1,2–1,9 K wärmer als
  jedes Modell (mittags ~2 K), Modelle lernten mit dem Fühler → Planer rechnete zu kalt. Sonne bleibt best_match
  (Lerneingang). Wetter-σ: `t_out_sd = hypot(0,6·Rampe(6 h), 0,5·|ICON−ECMWF|)`, `irr_sd = 0,5·|ICON−ECMWF|`;
  im Modell `w ← (1−a−Σd)·w + a·t_out_sd + Σ b·irr_sd` (korreliert → linear, `OnlineZoneModel.weather_std`),
  σ = √(Modellvarianz + w²); Rollout trägt `var0` (ohne Wetter) und `w0` getrennt. Auswertung 14 Tage (Previous-Runs-
  API): MAE Tag+1 1,33 K, davon ~1,2 K Bias; ohne Bias ICON 0,73 / ECMWF 0,61 / Mittel 0,60 K; Spread nur schwach
  aussagekräftig (rms 0,6 K bei Spread < 0,5, 1,3 K bei > 2 K).

### Planer / Kosten (Gaskessel)

Live und im Rollout: `charge_cost(w)` („Laden & Zehren“, Spec `docs/superpowers/specs/2026-10-06-charge-and-coast-design.md`),
`w` = Option „Wenige Brennerstarts ↔ wenig Gas“ / 100 (Standard 0,8):
`20·K·h unter Untergrenze (führende Zonen) + 4·K·h über Obergrenze (alle) + [(1+9w) + (0,5−0,35w)·Länge]·24/(Start+Länge+Zehrzeit)`.
- **Pro Tag ab jetzt** (v0.7.4): Nenner = Stunden *ab jetzt* bis zum nächsten Bedarf, nicht ab Blockbeginn – ein früher
  Block kauft keine Pause, die das Haus ohnehin hatte; bei gleichem nächsten Bedarf gewinnt der spätere Block (die
  alte Strafe `0,01·Start` bevorzugte frühe Starts, trotz Kommentar). Anlass: Block 17–21 Uhr für den Bedarf am
  nächsten Mittag, ein 2-h-Block am Vormittag reichte. Synthetisch: bei milden Tagen weniger Starts *und* Gas.
- Untergrenze = Komfort − Band in der Komfortzeit, sonst Grundwert; Obergrenze je Zone (Standard Komfort ± 1/2 K).
- **Zehrzeit** = Stunden nach Blockende bis zur nächsten Unterschreitung (darüber hinaus aus der Abkühlrate
  extrapoliert, ≤ 48 h). Auch 48 h erreicht ein langsam auskühlendes Wohnzimmer → alle Startzeiten kosten exakt
  gleich. **Gleichstand** (`_rank`): unter Blöcken, die bis Horizontende nichts übrig lassen (`covers`), gewinnt
  der spätere Start (v0.7.8; vorher 5 h Vorlauf für einen Bedarf, den 2 h ab 10 Uhr deckten); sonst bleibt die
  Suchreihenfolge (früh) – „später“ für Blöcke, die eine Unterschreitung an den nächsten Block weiterreichen, legte
  bei −10 °C den Block so spät, dass der nächste wegen der Mindestpause zu spät kam (1 K drunter).
  Unterschreitungen nach der Zehrzeit sind Sache des nächsten Blocks (außer Pause < 2 h).
  Ohne das sah der Ein-Block-Planer den nächsten Start nie, und der Regler wirkte nicht.
- Läuft ein Block schon (`running`), kostet Weiterheizen keinen Start (sonst bricht die Neuplanung Blöcke ab).
- BT-gesteuerte Zonen sind gedeckelt (`charge_cap`): q = 0, sobald die Zone ihr Ladeziel (Ruhezeit: Grundwert) erreicht;
  würde eine Heizstunde darüber enden, heizt sie nur anteilig (Modell linear in q, Planer + Rollout, `CAP_TOLERANCE`).
  Verzögerte Wärme (`heat:1`) schießt weiter über – die steckt schon im Heizkörper.
  Ladeziel Obergrenze nur bei **Bedarf** (`ZoneRuntime.charge_need` je Stunde, in `build_plan_inputs`): der freie Verlauf
  (mean − z·σ) fällt in den nächsten `CHARGE_NEED_H` 24 h unter die Untergrenze; sonst Untergrenze (unbekannt = Bedarf).
  Anlass: Raum bei 20,6 °C, nachts nie unter 20,0, wurde im Block eines anderen Raums auf 21 geladen (Prognose 21,26).
  Ladeziel (`zone_charge_target`) = Obergrenze in der Komfortzeit oder wenn sie bald beginnt (Option `precharge_hours`, Standard 12 h);
  in der Komfortzeit nur, wenn in ≥ 3 h noch/wieder Komfort ist (`CHARGE_MIN_COMFORT_H`, sonst lädt der Block kurz vor
  Komfortende für den leeren Abend; vor einem kurzen Fenster, z. B. 1 h zur Bettzeit, wird weiter vorgeladen), sonst
  Untergrenze (Komfort − Band bzw. Grundwert) – Anlass: ein Raum ohne Komfort am Wochenende wurde in den Blöcken anderer Zonen bis zur Obergrenze geladen.
- **Wenig Abnehmer** (`cycling`): jede Blockstunde kostet `(1+9w)·24/(Start+Länge+Zehrzeit)·(r0 + r1·zu)` –
  `zu` = Anteil der BT-Räume, die in der Stunde zu sind; mit wenigen offenen Kreisen taktet der Brenner im Block.
  Legt Blöcke in Stunden, in denen viele Räume Wärme nehmen (z. B. vor einer Ruhezeit). `r0, r1` (v0.11.0,
  `core/cycling.py`, `coordinator.cycle`): Startwert `0, 60/Taktsperre` (Option; aus = 45 min, vorher fest 60/45),
  gelernt per RLS (Vergessen 0,99 je Stunde, Varianz ≤ Prior) aus Starts-Zähler-Zuwächsen in Blockstunden (Heizanteil
  ≥ 75 %, nicht die erste Blockstunde – deren Start zählt extra –, ohne WW), `zu` aus Ventil-Entität bzw. BT-Thermostat
  (`hvac_action`) zeitgewichtet; Warmstart aus 14 Tagen Recorder (≥ 12 Stunden), solange nichts gelernt ist bzw. per
  Button. Referenzanlage 11.–25.11.: 46 Stunden → r0 ≈ 0,04, r1 ≈ 1,31 (≥ 2 von 4 Heizkörpern offen: 0,2 Starts/h,
  Brenner 95 %; ≤ 2: 1,0/h, 73 %). Panel: Regel-Karte nennt die Rate.
`default_cost` (alt, ohne Obergrenze/Zehrzeit) bleibt für Tests/Vergleich. Die Kostenfunktion ist injizierbar –
für die Wärmepumpe später COP(T_out, Vorlauf), Strompreis, PV-Überschuss.

### Aktor-Regeln (Sicherheit zuerst)

- Standard: **Beobachtungsmodus** (`switch.…_steuerung_aktiv` aus) → nichts wird geschaltet.
- AN (Heizen erlaubt) ist immer erlaubt; AUS nur nach Mindestblock und im Tagesbudget
  (Standard ≤ 12 Wechsel/Tag); erneutes AN erst nach Mindestpause.
- **Überbrücken** (`bridge`): will der Planer AUS, plant aber den nächsten Block vor Ende der Mindestpause, bleibt
  die Heizung an (live, Schatten-Aktor und Rollout). Anlass: nach einer Optionsänderung AUS, 18 min später wollte der
  Planer wieder heizen → 2 h gesperrt trotz geplantem Block. Panel nennt bei Mindestpause/-block die Uhrzeit (`hold_until`).
- Gleicher Zustand wird nicht erneut geschrieben (EEPROM).
- Fail-safe → AN: Update-Exception, Prognose > 2 h alt, fehlender Sensor einer führenden Zone,
  Integration entladen, Steuerung ausgeschaltet.
- Fail-safe ist ein erzwungenes AN: wirkt auch in der Mindestpause und hinterlässt keine Mindestblock-Pflicht.
- Anlaufphase: in den ersten 5 min nach dem Start halten fehlende Sensoren/Prognose den gespeicherten Zustand
  (Prüfung jede Minute, Override `startup`) – MQTT/Zigbee kommen nach einem HA-Neustart oft verzögert.
- Selbst-Neuladen nach Konfigurationsänderung (Update-Listener) gibt nicht frei; Deaktivieren/Entfernen schon.
- Empfohlene Freigabe-Entität: **RC310-Sommer/Winter-Modus (`select`)**, Winter = erlaubt, Auto = gesperrt,
  Sommerschwelle fest 10 °C → ein Block heizt sicher auch an milden Tagen, Pumpe steht zwischen den Blöcken,
  bei HA-Ausfall heizt das RC310 spätestens unter 10 °C. (Schwelle 16/10 allein wirkt nur bei Modus Auto
  und nur unter 16 °C draußen; „Sommer“ als Sperre nur mit Absicherung außerhalb von HA.)
- **Offenes Fenster** (Fenster-Entitäten der Zone): Zone führt nicht (löst keinen Block aus), ist im Planer auf den
  Grundwert gedeckelt und der BT-Aktor hält den Grundwert. Fensterwechsel per State-Change-Listener
  (`async_track_windows`); nach dem Schließen 1 h **Nachlauf** (`WINDOW_RECOVERY`): Planer startet ab
  `max(gemessen, Temperatur vor dem Öffnen)` (`window_recovery_temp`, Ereignis `window_recovery`), Stunden mit
  Lüften oder Nachlauf werden nicht gelernt (Warmstart: Stunde davor/danach auch nicht). Anlass: 10 min Stoßlüften
  −1 K, nach 40 min wieder +0,5 K – ohne Nachlauf plante die Zone sofort einen Block.
- **Eingefrorener Fühler** (`silent_drift` in `core/rules.py`): je abgeschlossener Stunde summiert die Zone die vom
  Modell erwartete Änderung, solange keiner ihrer Fühler meldet (`last_reported`, auch gleicher Wert zählt); ab
  |Σ| ≥ `STALE_DRIFT_K` 0,6 K gilt der Fühler als eingefroren (Ereignis `sensor_stale`): nicht gelernt, führt nicht;
  alle führenden Zonen eingefroren → Fail-safe `stale_temperature`. Nächste Meldung beendet es (`sensor_back`).
  Erst ab 72 gelernten Stunden (Prior kann's nicht beurteilen); nicht gespeichert (Neustart = frisch).
  Anlass: Zigbee-Fühler eines Heizkörperraums 12 h auf 19,8 eingefroren → Block bis 01:06, Nachbarraum 21,8 °C;
  nachgespielt (14 Tage Log): erkannt nach 3 h, sonst nur echte Funk-Aussetzer eines anderen Fühlers, keine Fehlalarme.
- **Block endet mit Brenner-Aus** (Option `end_block_on_burner_off`, braucht `burner_active_entity`; `BurnerRuns` in
  `core/rules.py`, per State-Change): endet ein Heizlauf ≥ 30 min (`RUN_DONE_MIN`, ohne WW) im laufenden Block, plant
  der Coordinator mit `running=False` (Neustart kostet einen Start) und der Aktor darf vor dem Mindestblock aus
  (`apply_rules(run_done=True)`; Budget und Überbrücken gelten weiter). Nach dem langen Lauf ist **jedes** weitere
  Heizlauf-Ende (beliebig kurz, ohne WW) ein Entscheidungspunkt, auch die Updates in der Pause – Weiterheizen heißt
  ohnehin Neustart; ein kurzer Anlauf *vor* dem langen Lauf zählt nicht (sonst Blockende nach 6 min + Neustart).
  Ereignis je Heizlauf-Ende (Länge dieses Laufs): `block_run_end`, heizt der Planer weiter `block_run_continue`
  (sonst sah man nicht, ob die Option griff). Nicht gespeichert, nur live (Rollout/Schatten-Aktor kennen es nicht).
  Anlass: 08.11.–04.12. erster Lauf je Block Median 60–76 min, Folgeläufe ~15 min nach 11–18 min Pause (der Kreis ist
  noch warm, die Taktsperre griff nicht); nach ≥ 40 min Pause wieder 60–100 min. Ab Ausschalthysterese 5 K (04.12.)
  nach dem langen Lauf Ketten von 2–26-min-Läufen (05.12. abends 6 min alle 45 min = Taktsperre), die vorher nie zählten.
- **Halte-Phase: Heizkörper nehmen Wärme ab** (Option `soak_radiators`, v0.13.0, braucht `burner_active_entity`, unabhängig
  von `end_block_on_burner_off`): hatte der laufende Block seinen langen Lauf (`BurnerRuns.charged(last_change)`, auch
  während der nächste Lauf brennt; kein Fail-safe/erzwungenes AN), setzt der BT-Aktor das Ladeziel auf
  `zone_charge_target(soak=True)` = Obergrenze in der Komfortzeit oder innerhalb `precharge_h` davor – ohne „nur bei
  Bedarf“ und ohne „nicht kurz vor Komfortende“; Ruhezeit, Fenster, Handeingriff, Budget unverändert. Panel-Notiz
  (`bt[zone].soak`). Planer/Rollout kennen es nicht (rechnen mit dem alten Deckel; die gelernte Taktrate sieht die
  offeneren Räume). Anlass: 06.–13.12. 16–30 Starts/Tag, Blöcke = langer Lauf + Ketten von 14–28-min-Läufen ~1/h; gelernt
  0,62 Starts/Blockstunde mit allen Heizkörpern offen vs. 1,51 alle zu. Kessel-Hebel ausgeschlossen (FBH ≤ 45 °C, Taktsperre
  ≤ 45 min, Warmwasser bleibt).
- **Warmstart-Halten:** Zone mit Modell auf dem Prior (neu/zurückgesetzt) → bis der Warmstart nach dem Setup fertig
  ist (≤ 10 min), hält der Aktor den gespeicherten Zustand (Override `warmstart`). Anlass: Flächen geändert →
  Reset → Prior-Plan schaltete den Kessel ein, 3 s bevor der Warmstart fertig war (dann 1 h Mindestblock).
- **Taktsperre** (Option `anti_cycle_minutes` + Sensor Brennerstarts): endet die Sperre vor dem nächsten Update und
  liefe der folgende Neustart < 15 min bis Blockende, endet der Block jetzt (`trim_tail_restart`, Ereignis
  `block_trimmed`) – spart den kurzen letzten Start.
- BT-Aktor (opt-in je Zone): im Block Ladeziel (Obergrenze; fern vom Komfort oder kurz vor Komfortende Untergrenze), sonst Untergrenze; nur bei Änderung, 0,5-K-Schritte,
  15–24 °C, ≤ 24/Tag; Handeingriff → Zone ruht bis Blockende (≥ 3 h); Ruhezeit: 15 min vorher **BT aus**
  (`hvac_mode off`, v0.8.8 – BT schickt die Raumtemperatur bei jeder Änderung + alle 30 min an den TRVZB, der dann
  den Motor bewegt; Sollwert allein half nicht), dann nichts; Ausnahme: Raum < Grundwert − 1 K oder Temperatur
  unbekannt → an auf Grundwert, aus erst wieder ab Grundwert; von Hand eingeschaltet = Handeingriff;
  Steuerung aus/Entladen/Update-Fehler → an, Untergrenze (`hand_back`).
  **Ventil offen in der Ruhezeit** (Zonen-Option `quiet_open`, v0.10.0): statt „BT aus“ einmal vor der Ruhezeit
  entschieden (`BtZoneState.quiet_open`, bis Ruhezeitende fest): fällt der freie Verlauf in dieser Ruhezeit unter die
  Untergrenze (`z.quiet_open` je Stunde, `_quiet_open_plan`), BT auf 24 (gesättigter TRVZB bewegt den Motor nicht), sonst
  aus; danach nichts mehr – keine Kälte-Ausnahme, nur ein zu kalter Raum (< Grundwert − 1 K) öffnet einmal. Planer: offene
  Ruhezeit ungedeckelt (`charge_cap` None), laufende Ruhezeit nimmt die Aktor-Entscheidung (`z.quiet_decided`).
  Testnacht 06./07.11. (von Hand, 24 °C): keine Motorbewegung, Raum 20,0–20,6 statt 19,1–19,7, Preis 3 Nachtblöcke/4 Starts/
  ~23 kWh – die FBH-Zonen heizen mit.
  **Ventilöffnung in der Ruhezeit** (Zonen-Optionen `quiet_valve_entity` = TRV-Grenze `number.…_valve_opening_degree`,
  `quiet_valve_opening` %, Slider): 15 min vorher auf den Wert, in der Ruhezeit nicht verstellt (auch nicht nach
  Handänderung), danach 100 % (`BtZoneState.valve_limited`, Ereignis `valve_limit`); Rückgabe (Steuerung aus/Fail-safe)
  → 100 %. Nur mit BT-Steuerung und nicht im Beobachtungsmodus. Planer kennt die Grenze nicht (rechnet volle Wärme).

### Entitäten

House: `switch` Steuerung aktiv, `binary_sensor` Heizfreigabe (Planerwunsch),
`sensor` Nächster Heizblock (Timestamp, Attr. Ende/Prognose-Alter/Fail-safe-Grund),
Urlaub: `datetime` Abreise/Rückkehr, `number` Untergrenze/Vorlauf, `binary_sensor` Urlaub (Attr. `phase`).
Zone (Subentry-Device): `sensor` Prognose-Minimum (Attr. `forecast`: [{time, mean, lower,
comfort_low}] für eigene Dashboard-Karten), `binary_sensor` Heizbedarf, `sensor` Modellfehler (Diagnose,
Attr. Parameter + Sonnenantwort je Fläche).

---

## 4. Status (v0.13.0)

- ✅ Kern getestet auf synthetischen Daten: 1-Schritt-MAE ≈ 0,03 K/h, 24-h-Prognose-MAE ≈ 0,1 K,
  Ostfenster und Süddach werden getrennt gelernt, Planer heizt bei −5 °C, nicht bei 18 °C.
- ✅ HA-Schicht getestet gegen HA 2026.10 (`tests/test_config_flow.py`, `tests/test_init.py`):
  Config Flow inkl. Release-Werte, Options, Zonen-Subentries (anlegen/rekonfigurieren + Reload),
  Entitäten an Subentry-Devices, Beobachtungsmodus, Aktor (sperren/freigeben), Fail-safes
  (Sensor fehlt, keine Prognose, Entladen, Steuerung aus), Stundenabschluss → RLS-Update + Store.
- ✅ Panel A „Gestern · Heute · Morgen“ (Spec/Plan in `docs/superpowers/`): Story mit Begründung,
  Robustheit, Planänderung; Tageskarten; 72-h-Zeitachse mit Ursachen-Zerlegung, Ereignissen,
  Kandidaten-Overlay; in der Dev-Instanz im echten HA-Frontend geprüft (hell/dunkel, Handybreite).
- ✅ Panel B „Modell“ + C „KPIs“ (v0.3.0, autonom umgesetzt, Spec `…-panel-model-and-kpis-design.md`
  mit Umsetzungsnotizen): Hindcast, Prognosehorizonte mit ±σ-Kalibrierung, Parameter + 30-Tage-Verlauf,
  JSON-Export; KPIs aus Recorder-Langzeitstatistiken (Options: Brennerstarts, Heizenergie, WW aktiv).
  Befund (synthetisch): ±σ-Abdeckung ab 3 h nur ~45 % → σ der Prognose zu klein (Wetterfehler fehlt).
- `recorder` ist nur `after_dependencies` (ein kaputter Recorder soll Thermocast nicht blockieren);
  das Panel nutzt ihn optional für die Vergangenheit (`errors: ["no_recorder"]` ohne).
- Läuft seit Oktober 2026 an der Referenzinstallation (echte EMS-ESP-Entitäten); Dev-Instanz: `./scripts/develop`.
- Panel-Interna, die man kennen muss:
  - Story/Zeitachse zeigen den **Rollout**-Block (was passieren wird), die Kandidatentabelle die
    aktuelle Einblock-Wahl des Planers (`explanation.planner_block`) – die können abweichen (v. a. bei
    Gleichstand, Starts-Gewicht 0: die Tabelle nennt dann die gleich teuren Startzeiten). Sensor „Nächster
    Heizblock“ zeigt den Rollout-Block (`source: rollout`, Einblock-Wahl als `planner_block_*`), ohne View den Planer.
  - Im Beobachtungsmodus startet der Rollout vom **Schatten-Aktor** (`ViewBuilder._update_shadow`),
    sonst ignorierte er Mindestblock/-pause.
  - Periodische Coordinator-Refreshes sind Background-Tasks → in Tests
    `async_block_till_done(wait_background_tasks=True)`. Ebenso der Panel-View: **jedes** Coordinator-Update
    pusht sofort Entscheidung + Ereignisse und baut den View im Hintergrund neu (`ViewBuilder.async_schedule_refresh`,
    nur das jüngste wartende Update wird nach einem laufenden Bau gebaut – v0.7.5; vorher nur bei neuer Stunde/
    Prognose/Fail-safe, und ein Warmstart während eines Baus ging verloren). Prognose-Log nur beim ersten Bau der
    Stunde (`ForecastLog.has`). Setup/Reload warten nicht darauf; das Panel abonniert
    `ViewBuilder.async_add_listener`, nicht den Coordinator.
  - Planer: `ZonePlanInput.heating_batch` → `OnlineZoneModel.predict_batch` rechnet alle Kandidaten einer Zone als
    Matrix (Modell linear in T). Muss mit `predict` übereinstimmen (`tests/test_predict_batch.py`).
  - Reload übernimmt die Prognose (< 1 h, alle Flächen-Ausrichtungen enthalten) über `hass.data` (`FORECAST_CACHE`).
  - Recorder-Tests brauchen `recorder_mock` vor `hass` → eigenes Modul mit überschriebener
    autouse-Fixture (`tests/test_view_history.py`, `tests/test_kpi_ha.py`).
  - WebSocket-Tests nicht mit `freezer` in die Vergangenheit springen (Token wird ungültig) –
    Logs lieber direkt befüllen (siehe `tests/test_panel.py`).
  - Store-Inhalt je Zone: `model`, `q_on`, `log` (14 Tage), `flog` (Prognosen 1/3/6/12/24 h), `params`
    (30 Tages-Snapshots); HAs JSON-Store schreibt NaN als `null` → `HourRecord.from_dict` fängt das ab.
- ✅ v0.4.0 (autonom): EEPROM-Schutz im Aktor (Bestätigung, Backoff, 40 Schreibvorgänge/Tag, Repairs),
  Warmstart aus Recorder-Statistik + Open-Meteo-Vergangenheit (automatisch für neue Zonen, Button),
  σ-Kalibrierung je Horizont aus dem Prognose-Log (Option), laufende Stunde übersteht Neustarts,
  zwei Stores (kleiner Zustand debounced, Logs stündlich), Komfort aus `schedule`-Helfer,
  Diagnose-Download, Repair bei Fail-safe > 1 h, CI-Workflow (GitHub Actions: Tests, hassfest, HACS),
  `docs/INSTALLATION-CHECKLISTE.md`.
- ✅ v0.4.x (mit echter Anlage): Haus rekonfigurierbar, WW-Ladung aus dem Heiz-Proxy (Option), TRV-`hvac_action`
  als Ventilsignal, Gateway-Boolean-Formate (ON/true/an), Fail-safe ohne Blockpflicht, Ereignisse im Tooltip.
- ✅ v0.5.0 „Laden & Zehren“ Stufe 1 (Spec/Plan `…2026-10-06-charge-and-coast…`): Ober-/Untergrenze, Zehrzeit-
  Kosten mit Regler, BT-Aktor mit Ruhezeiten, Panel (Obergrenze, BT-Treppe, Ruhezeit, Starts je Block).
  Stufe 2 offen: Lade-Hebel (Vorlauf/Pumpe im Block) – erst nach Test des Hebels an der Anlage.
- ✅ v0.5.x–v0.7.1 (mit echter Anlage): Neuladen ohne Freigabe-Flip, 5-min-Anlaufphase, Panel-Pfad je Version,
  KPI Energie/Tag; v0.6: Kosten „wenig Abnehmer“; v0.6.1: Neulernen behält jüngste Live-Stunde (`merge_logs`);
  v0.7: fensterbewusst (Planer + BT), Blockende vor kurzem Taktsperre-Neustart; v0.7.1: Panel-Feinheiten;
  v0.7.2: Performance – Reload ohne View-Neubau/Prognose-Abruf, Planer vektorisiert (Rollout ~10× schneller);
  v0.7.3: Lüft-Nachlauf (1 h ab Temperatur vor dem Öffnen, Fenster per Listener), Warmstart-Halten nach Modell-Reset;
  v0.7.4: `q_on` nur aus Blockstunden (Pumpe ≥ 75 %), Kosten pro Tag ab jetzt → Blöcke so spät wie möglich;
  v0.7.5: Panel-View bei jedem Update neu (vorher stündlich; Warmstart während eines Baus ging verloren);
  v0.7.6: Zehrzeit hinter dem Horizont bis 48 h, Open-Meteo nacheinander mit 429-Retry;
  v0.7.7: Story – vom Rollout verhinderte Unterschreitung heißt „Block geplant“, nicht „in Kauf genommen“;
  v0.7.8: Gleichstand → späterer Start (nur Blöcke, die den Horizont abdecken);
  v0.7.9: Kandidaten-Tabelle – Summe vorn, Null-Spalten weg, für alle gleiche Anteile ausgegraut;
  v0.7.10: BT-Ladeziel außerhalb der Komfortzeit = Grundwert, außer Komfort beginnt bald (Option „Vorladen“, 12 h);
  v0.7.11: kein Laden in den letzten 3 h der Komfortzeit (Komfort − Band halten), kurze Fenster weiter vorgeladen;
  v0.8.0: Wetter – ICON + ECMWF gemittelt, Prognose auf den Außenfühler korrigiert, Wetter-σ aus dem Modellabstand
  (Tab „Modell“: Karte „Wetter & Außenfühler“); v0.8.1: Setup startet den Warmstart auch, wenn nur der Fühler-Offset
  fehlt (vorher nur bei neuen Zonen → bestehende Anlagen blieben unkorrigiert);
  v0.8.2: kurze Pausen überbrücken (nächster Block vor Ende der Mindestpause → an lassen), Panel nennt „bis wann“.
  v0.8.3: Heiz-Proxy zeitgewichtet per State-Change (taktender Brenner: 4 Stichproben/h lagen bis +75 % daneben).
  v0.8.4: innere Gewinne normiert gelernt (W-Sensor ließ eine Zonen-Prognose auf 120 °C laufen), Gewinn-Prognose
  klingt zum Tagesprofil ab; echtes Zonen-Log nachgespielt: 0,00017 K/h/W statt 0,0147, konstant 300 W → max. +1,1 K.
  v0.8.5: Gewinn-Eingang der Vorhersage sättigt beim größten gesehenen Wert (σ-Band nach Gewinn-Reset ±20 K → normal).
  v0.8.6: neues Maximum skaliert den Effekt nicht mehr hoch (Warmstart lernte bei 1,5 W Standby), Gewinn-Varianz ≤ Prior.
  v0.8.7: Ereignis `window_open` beim Öffnen (Listener) statt beim Stundenabschluss (Panel zeigte 1 h zu spät + Wiederholungen).
  v0.8.8: Ruhezeit schaltet BT aus (TRVZB bewegte den Motor nach BTs Temperatur-Updates, trotz unverändertem Sollwert).
  v0.8.9: Sensor „Nächster Heizblock“ = Rollout-Block; Kandidaten-Tabelle nennt gleich teure Startzeiten (Gleichstand).
  v0.8.10: KPI Heizgradtage Basis 16 °C (wie Zählerfit), kWh/HGT als Gerade kWh/Tag über HGT (Tage ≥ 1 K·d, ≥ 4 Tage,
  ≥ 2 K·d Spanne) + Streudiagramm – der Quotient ist in der Übergangszeit überhöht (Haus heizt über der Basis).
  Erkenntnis an der Anlage: an milden Tagen liefert die witterungsgeführte Kurve kaum Vorlauf → Fußpunkt anheben
  (README); längere Fenster-Verzögerungen (0–3 h) getestet und verworfen (MAE minimal schlechter).
  v0.9.0: Urlaubsmodus (Spec `…2026-10-15-vacation-mode-design.md`): Zeitraum + Untergrenze (15 °C) + Vorlauf (12 h)
  als House-Entitäten, `core/vacation.py`; `away` = kein Komfort, Grundwert `min(Grundwert, Urlaub)`, Obergrenze +1 K;
  `preheat` (Rückkehr − Vorlauf) = normaler Grundwert, kein Komfort. Wirkt nur über `zone_comfort/zone_base/zone_high`
  (letztere mit `when`; ohne `when` kein Urlaub). Refresh exakt an den Phasengrenzen, Ereignisse `vacation_*`,
  Panel-Banner + Hinterlegung. Synthetisch: 12 h Vorlauf reichen bei +5 °C, bei −5 °C fehlt bei Rückkehr ~1 K.
  Tests hängen `custom_components/thermocast` jetzt **hinten** an `sys.path` (Plattform `datetime.py` überdeckte sonst
  das stdlib-Modul).
  v0.9.2: Unterschreitungen, die kein Block verhindern kann (Raum in der Ruhezeit, auf den Grundwert gedeckelt, mit
  Nacht-Komfort), setzen weder den spätesten Start noch die Zehrzeit (`_reachable`: Heizen von jetzt bis Horizontende
  hebt die Stunde nicht an); Begründung nennt zuerst eine verhinderbare Unterschreitung. Anlass: Block 4–6 Uhr wegen
  einer Ruhezeit-Unterschreitung um 5 Uhr, gebraucht wurde er für das Wohnzimmer am Nachmittag.
  v0.9.3: `_reachable` heizt jede Stunde, deren Deckel über dem freien Verlauf liegt (ein Durchlauf) – nicht
  `heating_batch` über den ganzen Horizont: dessen erster Durchlauf überschoss den Deckel, das Ventil blieb für immer
  zu, und der Vormittagsbedarf einer nachts gedeckelten Zone galt als unverhinderbar.
  v0.9.5: BT-Zone lädt im Block nur bei Bedarf (freier Verlauf in 24 h unter der Untergrenze, sonst Untergrenze);
  Deckel schließt innerhalb der Stunde (anteiliges q statt voller Stunde ab 20,99 °C).
  v0.9.6: Unterschreitung, die kein späterer Block heizen kann (letzte offene Stunde der Zone vor Blockende, z. B.
  Raum in der Ruhezeit), zählt für den Block davor und beendet seine Zehrzeit nicht (`_last_open`). Anlass: Abend-Block
  lud einen Raum mit Ruhezeit 19–07 nur auf 20,6 °C, nachts 19,5 °C unter 20,0 – die Unterschreitung galt als Sache
  des nächsten Blocks und kostete keinen etwas.
  v0.9.7: Frostschutz-Pumpe ist kein Heizen (Panel zeigte Nacht-Block ohne Brenner, `q_on` fiel Wohnzimmer 19 → 5,4,
  der Planer rechnete mit viel zu schwachen Blöcken); einmalige `q_on`-Reparatur beim Start.
  v0.9.8: jeder Block vor einer Ruhezeit zahlt für die Nacht (`_later_lift` ersetzt `_last_open`): ein nächster Block
  beginnt frühestens `MIN_COAST_H` nach Blockende; ist die Zone zwischen dann und der Unterschreitung irgendwann zu,
  gilt nur der Teil als seine Sache, den Heizen in allen offenen Stunden ab dann anhebt, der Rest bleibt beim Block
  davor (ohne zu Stunde dazwischen wie bisher: nächster Block). Anlass: Block 16–18 Uhr (Ruhe ab 19) zahlte 0 K·h für
  die Nacht unter 20,0 – die eine offene Stunde galt als Sache des nächsten Blocks; 16–19 zahlte voll und verlor.
  Nachgerechnet (Raum mit Komfort 19–07 = Ruhezeit, Obergrenze 21): kein Block hält ihn über 20 (morgens ~19,2),
  Kalt-Gewicht ×3 oder Obergrenze 22 ändern < 0,1 K – das braucht Wärme in der Nacht (Idee: Ventil offen statt BT aus).
  v0.9.9: der gedachte nächste Block in `_later_lift` schließt am Deckel wie im Rollout (stündlich, anteilig; Modell
  linear in q → Wirkung je Heizstunde einmal per `predict_batch`). Ungedeckelt sahen 3 h Heizen vor der Ruhezeit wie eine
  ganze Nachtladung aus, ein laufender Block reichte die Nacht weiter und lief 2 h länger (12 → 14 Uhr) für nichts.
  `heating_batch` taugt dafür nicht als Maßstab: nach dem Überschießen bleibt dort das Ventil zu (s. v0.9.3).
  v0.10.0: Zonen-Option „Ventil in der Ruhezeit offen bei Bedarf“ (`quiet_open`, s. BT-Aktor): eine Entscheidung je
  Ruhezeit, offen = BT 24 und im Planer ungedeckelt, nachts keine Motorbewegung; Panel zeigt 24 und „Ventil offen“.
  v0.10.1: eingefrorener Fühler (nicht lernen, nicht führen, alle führenden → Fail-safe); Ventilöffnung in der Ruhezeit
  (TRV-Grenze vorher auf X %, danach 100 %).
  v0.10.2: Tooltip der Zeitachse zeigt Brennerminuten (Option `burner_active_entity`, z. B. EMS-ESP Gas, ohne WW) und
  Starts je Stunde – die Pumpe läuft in der Taktsperre weiter. v0.10.3: mit Brenner-Entität ist „Heizen“ die Brennerzeit.
  v0.10.4: Pumpenzeit gar nicht mehr angezeigt – Balkenhöhe, Tooltip und Heizstunden der Tageskarten = Brennerzeit
  (ohne Brenner-Entität Pumpenzeit); vergangene Blöcke bleiben Pumpe ≥ 50 %. Nur Anzeige; Modell/Planer
  bleiben beim Pumpen-Proxy (Vorlauf fällt in der Pause, das zeitgewichtete Q sinkt von selbst).
  v0.11.0: Takten im Block gelernt (`r0 + r1·zu` Starts je Blockstunde, s. Planer „Wenig Abnehmer“) statt fest 60/45.
  Anlass: Hysterese 10 K (FBH ≤ 45 °C gewünscht, Vorlauf lag bei 49–55) → ~26 Starts/Tag ab 22.11., Nachtblock
  7,5 h mit 14 Starts. Befund: der Planer hatte das schon ~richtig eingepreist (gelernt 1,31 ≈ 1,33) – der Hebel ist das
  Starts-Gewicht (seit 12.10. auf 0, am 25.11. auf 20 gestellt).
  v0.12.0: Option „Block endet mit Brenner-Aus“ (s. Aktor-Regeln): nach dem langen ersten Lauf (≥ 30 min) plant der
  Planer neu ohne Gratis-Fortsetzung, Block darf vor dem Mindestblock enden; Überbrücken fängt kalte Tage ab.
  v0.12.1: danach zählt jedes Heizlauf-Ende (Hysterese 5 K: 6-min-Läufe alle 45 min zählten nie), Ereignis
  `block_run_continue`, wenn der Planer weiterheizt (vorher keine Spur, ob die Option griff).
  v0.13.0: Option „Heizkörper-Räume nehmen nach dem langen Lauf Wärme ab“ (`soak_radiators`, s. Aktor-Regeln) – BT-Räume
  in der Halte-Phase eines Blocks auf die Obergrenze, damit der Kessel länger läuft statt in geschlossene Kreise zu takten.
- Bekannte Schwächen:
  - Prognose nutzt aktuelle Nachbartemperaturen als konstant über den Horizont (Gewinne: Tagesprofil, s. o.).
  - Ein Gerät, das kühlt (z. B. Klimagerät im Sommer), meldet als Leistungssensor positive Watt – Gewinne sind ≥ 0;
    dafür einen Template-Sensor nutzen, der nur im heizenden/entfeuchtenden Modus die Leistung meldet.
  - Planer kennt nur *einen* Block im Horizont (Rollout plant stündlich neu; die Zehrzeit bewertet den nächsten Start).
  - Im Block taktet der Brenner weiter, wenn das Haus < Mindestleistung abnimmt (→ Stufe 2, „Starts je Block“).
  - Warmstart nutzt Stundenmittel (leicht geglättete ΔT) und für den Heiz-Proxy den Stundenmittel-Vorlauf
    × Pumpen-Anteil – grober als live; der Vergessensfaktor wäscht das in Tagen aus.
  - Keine Anwesenheit (`zone.home`) im Komfort; nur Zeitplan.
  - Sonnen-Zuordnung bei ähnlich verlaufenden Flächen (z. B. Westfenster vs. Norddach) unscharf – das Modell
    ordnet „tagsüber, verzögert“ der Fläche mit passenden Verzögerungen zu.

---

## 5. Nächste Schritte (Priorität)

1. ~~Installation an der Referenzanlage, Zonen, Steuerung aktiv~~ ✅ (Okt. 2026) – jetzt auswerten: Starts/Tag,
   kWh/Start, Komfort (KPI-Tab, Tageskarten „Starts je Block“), Modellgüte je Zone.
2. Zwei-Zustands-Modell (Luft + Speichermasse, Kalman) bzw. τ-geglättetes Sonnensignal, falls ARX nicht reicht.
3. Kurvenanhebung während eines Blocks (Estrich gezielt laden) – vorerst statisch über den Fußpunkt gelöst.
4. Anwesenheit (`zone.home`) im Komfort.
5. Nachbartemperaturen über den Horizont prognostizieren statt konstant.
6. Wärmepumpen-Kostenfunktion (EPEX, PV, COP) vorbereiten.
7. ~~Gewinn-Prognose nach Tagesprofil~~ ✅ v0.8.4 (je Tagesstunde; offen: je Wochentag) – damit ist ein
   Hausstrom-Signal (Gesamtleistung) als innerer Gewinn jetzt möglich.

---

## 6. Konventionen

- `core/` bleibt HA-frei und vollständig per pytest testbar; HA-Code ist dünne Hülle.
- numpy-lastige Arbeit (Planer) via `hass.async_add_executor_job`; keine blockierenden Calls im Loop.
- Jede neue Steuerfunktion: Fail-safe-Richtung = „Heizen erlaubt“.
- Keine harten Entitäts-IDs im Code – alles über Config Flow.
- Umgebung: **uv** (`uv sync`, `uv run pytest`, `uv run ruff check`). Kein pip/requirements.txt.
  HA-Version über `homeassistant>=…,<…` in der dev-Gruppe auf stabile Releases pinnen
  (neueste `pytest-homeassistant-custom-component` zieht sonst Betas).
  `home-assistant-frontend` ist in der dev-Gruppe gepinnt (Version aus HAs frontend-Manifest): HA
  installiert Pakete zur Laufzeit nach (Dev-Instanz), `uv sync` entfernt sie wieder – ohne den Pin
  scheitern danach alle Tests, die `frontend`/`panel_custom` laden. Beim HA-Update mitziehen.
- Tests: `uv run pytest` (Kern + HA). Neue Modell-Features immer gegen `tests/synthetic.py` prüfen.
- Lokale HA-Instanz: `./scripts/develop` (Config in `config/configuration.yaml`, Fake-Sensoren).
- Panel-Frontend: Plain-JS-Module + `frontend/lit.js` (Lit 3.3.3 vendort), **kein Build, kein CDN**.
  Texte nur in `frontend/i18n.js` (de/en). Backend liefert Codes + Zahlen, nie fertige Sätze.
  Schnell iterieren über `frontend/dev/` (siehe README). Der View-Vertrag (`core/view.py`, Version 1)
  ist die Schnittstelle – Änderungen dort immer mit `tests/test_view.py`.
- Ruff, Zeilenlänge 120, Python ≥ 3.14.2 (wie aktuelles HA).
