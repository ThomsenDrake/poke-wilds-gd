Status: current
Last verified: 2026-09-07
Review cadence days: 21
Source paths: scripts/runtime/battle_runtime.gd, scripts/domain/battle_rules.gd, scripts/domain/battle_effect_tables.gd, scripts/domain/battle_status.gd, scripts/domain/battle_text.gd, scripts/domain/type_chart.gd, scripts/domain/pokemon_rules.gd, scripts/domain/day_phase.gd, scripts/ui/battle_view.gd, scripts/ui/battle_surface.gd, scripts/app/time_evolution_scenario.gd

# Battle And Capture

Source review (2026-09-07): the listed battle sources are unchanged since the previous review. The time-evolution scenario and field-storage implementation were checked directly, and the obsolete claims below were corrected. Runtime revalidation is recorded separately by the canonical `wild_battle`, `time_evolution`, and `storage_flow` lanes in `tools/run_playtests.py`.

## Supported behavior

- A wild battle can start from an encounter tile, playing the wild species' cry and the wild-battle theme.
- Battle presentation uses a native-resolution Crystal-style battle surface that scales to the largest INTEGER factor that fits, centered — fractional scales alias the pixel font.
- Move turns play their source animation sets (per-frame layer scripts, sprite translations, and per-move sound) when one exists for the move — 157 of 299 catalog moves — with a synthesized lunge/flash fallback for the rest; each played animation emits an `attack_animation_played` trace.
- The player may select one of up to four moves, use a Poke Ball, use a Potion, or run.
- The private feedback snapshot reports a zero-based turn counter for live battles.
  It starts at zero and advances for a resolved move round or an item use that
  triggers an enemy counterattack. Rejected commands do not advance it.
- The action box uses the baked `battle_screen2.png` command text for `FIGHT`, disabled `PKMN`, `ITEM`, and `RUN`.
- Battle menu selection supports both directional input plus `Z`/`X` and direct mouse clicks.
- HUD name plates show the full species display name when it fits at the battle font, falling back to the base-species first token for long alternate-form names; the `:L` level marker is redrawn dynamically after the measured name width, and a visible status tag reserves its width so level and status never collide.
- The programmatic HP bars sit flush on the HP tracks baked into the GSC battle art: the enemy bar spans stage x32..79 at y18..21 and the player bar spans stage x96..143 at y74..77 (48x4 stage px each, fill flush at the track origin, width-scaled by `floor(48 * ratio)`). The art-anchored render model (`ui_render_art.gd`, `battle_surface_layout.gd`) encodes no bar rects, so the live bar position rides the shot sidecars' `draw_order` and the audits match it automatically.
- Battle sprites render the first frame of the source vertical strip sheets (frame cropping keyed by texture shape), with an intentional `?` placeholder when a species has no sprite art.
- The item box lists bag items single-column, GSC-style, so long item names can no longer overlap a second column.
- Move info text that is too wide for the baked side box's first row (`TYPE/<type>`) drops to the box's second row instead of crossing the border.
- Both HUD name plates show the active status condition (`BRN`/`PSN`/`PAR`/`SLP`/`FRZ`) when one is applied.
- Move mode uses `attack_screen1.png`, shows only learned moves plus `BACK`, and fills the side info box from the existing move `TYPE` and `PP current/max` snapshot data; the player HP bar and numbers stay visible (the name/level plate yields to the side window), and the HUD stays up during move animations.
- Item mode remains the current single-box layout; ball and potion counts reflect the live bag.
- Damage follows the mainline formula with STAB, an 18-type effectiveness chart (Gen VI+, including Fairy), critical hits, accuracy/evasion and stat stages (`-6..+6`), and a burn attack penalty. Turn order uses effective speed with paralysis applied.
- Status conditions are modeled end to end: poison and burn deal end-of-turn damage, paralysis can block movement and quarters speed, sleep lasts 1-3 turns, freeze thaws at 20% per turn. Volatile conditions are modeled too: confusion (2-5 turns, 33% self-hit), infatuation (50% immobilize against opposite gender), and partial trap (2-5 turns of residual damage that blocks escape).
- Move side effects (`effect`/`effect_chance` from the source move data) are applied for the status-hit, stat-stage, multi-hit, recoil, drain, heal, trap, rampage, protect, fury-cutter, encore, attract, and one-hit-KO families; turn order respects priority moves before speed; unhandled effects degrade to a plain hit and emit a `warning` trace with the effect id.
- Capture uses the mainline-style formula with species catch rate, ball modifier, and status bonus; captured Pokemon join the party when there is room. When the party is full, a successful capture is NON-LOSING: the overflow Pokemon is relocated to the player's campsite (a HOLD anchored at the last campsite, defaulting to spawn), the catch is still reported (`caught_box_full`), a `mon_relocated` trace fires with the species and campsite tile, and the Pokemon is retrievable later from the party screen. No Pokemon is ever dropped on a full-party capture.
- Victory awards EXP from the species base-exp yield and may level up the active party member; level-ups apply growth-rate curves and learn moves. Since Phase 2 a victory/capture of a type-matched species additionally grants its interim material drop (magnet/hard_shell/metal_coat/silky_thread/soft_feather, 100%, pure/no-rng — `material_dropped`; the fuel for campfire crafting, retired by the Phase-5 habitat drops); the drop table NEVER contains log or hard_stone, preserving the demolition-witness invariant. See [camping-crafting-survival.md](camping-crafting-survival.md) § Ingredient source.
- A level-up that meets an evolution requirement evolves the party member in place (species identity, types, stats rebuilt with HP percentage preserved) and reports `evolved` in the battle response. Since Phase 2 the battle caller passes real time context — `check_level_evolution(..., {"time_of_day": _session.time_of_day_label()})` (a same-line argument edit reading the session's one-line delegation to `DayPhase`; `pokemon_rules.gd` stays untouched at its budget) — so the time-gated evolutions work: Espeon (`TR_MORNDAY`, DAY — dawn/day/dusk all map to DAY), Umbreon and Frosmoth (`TR_NITE`, NIGHT = minutes >= 1230 or < 270). Every check emits `evolution_time_gate {species_id, time_of_day, evolved}` proving the gate in both directions. The legacy empty-context pass stays fail-open by design (documented guarantee: future callers MUST pass `time_of_day`); the one-line `_move_priority` moved into `battle_rules.gd` (static `BattleRules.move_priority`) to keep `battle_runtime.gd` within its budget.
- Running ends the battle immediately — EXCEPT in a shadow battle (a night ghost encounter flagged by the night system): an injected `retreat_check` callable (wired to `night_system.retreat_allowed()`; battle_runtime never imports the night system — the layering holds) blocks retreat for the battle's duration (`retreat_blocked`, once per battle; the escapes are victory, capture, or blackout — time freezes mid-battle in the port, so "until dawn" ports as "for the whole shadow battle"). Ordinary battles and the trap-based "Can't escape!" path are unchanged. See [camping-crafting-survival.md](camping-crafting-survival.md) § Night danger.
- If the active party member faints, the next healthy party member is sent out. If none remain, the runtime heals the party — restoring HP AND clearing every member's status condition and `sleep_turns` — and returns the player to the CAMPSITE tile (the rest-established anchor, defaulting to spawn pre-first-rest; before Phase 2 this was the world origin), so a blackout always yields a clean party at camp. The defeat toast keeps its "You were returned to your campsite."-equivalent wording ("You were returned to the start.", `main.gd:113` — the destination changed, not the string; the only `main.gd` edit in Phase 2 is the same-line `_field_router.setup` argument passing `$UI/CampMenu`).

## Intentional limits

- Attack animation playback is a fixed first pass: frames and sounds play, but layer-script coverage may not match every original effect, and 142 moves use the synthesized fallback. (Infinite-world slice 2: playback frame waits ride a `FrameTicker` child whose `_exit_tree` pulse lets suspended animations resume + unwind during scene teardown — the 'resources still in use at exit' flake class is closed at the source. Slice 3 hardened the ordering: the ticker's `exit_hook` bumps the turn player's generation BEFORE the teardown pulse — the parent `battle_view._exit_tree` fires after its child's and would bump too late, letting a teardown-resumed playback emit `battle_finished` mid-quit — and `_exit_tree` keeps a backstop bump for a pulse-less path.)
- No abilities, weather, held items, or trainer battles.
- Field storage boxes have a deposit/withdraw/release UI, described in [storage-and-party.md](storage-and-party.md). Full-party captures still place overflow at the campsite for retrieval from the party screen; captures do not automatically route into a field box.
- No move learning UI beyond replacing the oldest move when a fifth move would be learned.

## Smoke validation

- `wild_battle` opens a battle, drives the same menu navigation methods used by live input, performs one move if possible, and exits cleanly. It additionally asserts the Phase-0 data-integrity behaviors: a full-party capture relocates the overflow Pokemon to the campsite (party unchanged, `mon_relocated` fired, mon retrievable) instead of losing it, and the defeat/blackout path leaves the party with a clean status (no residual status condition or `sleep_turns` after the heal).
- `time_evolution` proves EEVEE evolves to ESPEON during DAY (600 minutes) and UMBREON at NIGHT (1380 minutes), both at happiness 255. SNOM provides the negative DAY witness (no evolution) and evolves to FROSMOTH at NIGHT. Each seeded battle checks `evolution_time_gate` with the actual time label and target; `night_cycle` covers shadow-retreat refusal.


## Phase 5 Pokemon systems co-modification (cross-subsystem)

Phase 5 (spec: [breeding-shinies-drops-fishing.md](breeding-shinies-drops-fishing.md)) touches this subsystem's code only:
- `scripts/domain/pokemon_rules.gd` gains the additive `is_shiny` instance field: `roll_shiny` (1/256 on the injected rng; the original FAQ's user-adjustable-odds hook rides `Breeding.set_shiny_odds`), `create_pokemon_instance`'s optional rng parameter, and `normalize_loaded_mon`'s absent->false backfill + evolution preservation.
- `scripts/ui/battle_surface.gd` (+ layout) gains the shiny battle frame (front.pal -> shiny.pal exact-match remap over the full strip before the AtlasTexture crop) + the one-shot sparkle overlay; overworld shinies render identically to normals for wild mons (faithful — battle/status surfaces only).

## Phase 6 integration note (overworld Pokémon)

Phase 6 (`overworld-pokemon.md`) consumes the provoked-mon buff in `battle_runtime.start_wild_battle`: an entry-stamped `attack_stages` (set by `overworld_mons_runtime._force_battle` — chase-catch/provoked +3 per :284; player-initiated Attack 0 per :280) becomes `stages.atk` AFTER `reset_stages`, so ordinary encounters are unchanged. The forced battle itself rides the pending-encounter seam through `game_runtime.generate_wild_encounter` (the fishing precedent) and the normal presentation path.

## Phase 0 static-gate cleanup (extraction-only co-modification note)

`scripts/domain/battle_rules.gd` co-mods by EXTRACTION only (the house extract-before-edit pattern; the file had blown the 320 domain budget at 326): the pure-data move-effect tables (`HIT_STATUS_EFFECTS`, `PURE_STATUS_EFFECTS`, `MULTI_HIT_EFFECTS`, `SELF_TARGET_EFFECTS` — plus the `OHKO_EFFECT` id constant, the same pure-data family, needed to land at exactly 320/320) move to the NEW `scripts/domain/battle_effect_tables.gd`, which `battle_rules.gd` preloads as `EffectTables`. Every roll, accuracy/protect gate, and branch is untouched; the `BattleRules` public API (`apply_attack`/`execute_attack`/`calculate_damage`/`attempt_capture`/`move_priority`) and all trace payloads are unchanged, so the seeded battle scenarios stay byte-identical. The new module is registered on the `battle_loop` subsystem in [../registry/subsystems.toml](../registry/subsystems.toml).

## Strict-review remedy F2 (battle-scenario fixture extraction co-modification note)

`wild_battle_scenario.gd` co-mods by EXTRACTION only (no behavior change): its verbatim `_guaranteed_capture_mon` copy moves to the NEW shared `scripts/app/battle_scenario_fixtures.gd` (`BattleScenarioFixtures.guaranteed_capture_mon(runtime)`), the single canonical home for the 1 HP + SLP + catch_rate >= 192 capture-certainty pin. The campsite-capture and defeat-clean-heal assertions, the smoke-battle driver, and the `wild_battle_passed` payload are unchanged.

## Smoke creation-order determinism (2026-08-11)

Probabilistic gender resolution uses `PokemonRules`' per-instance creation nonce when no RNG is injected. `GameRuntime.seed_for_smoke(seed)` therefore resets that nonce along with the shared RNGs: cold scenario boot (which creates a starter before dispatch) and loaded boot now craft identical battle/save fixtures. `save_stability` poisons creation order before reseeding and still matches the unchanged v4 golden, mechanically pinning the reset. This is a smoke-only reproducibility seam; normal battle and creation order are unchanged.
