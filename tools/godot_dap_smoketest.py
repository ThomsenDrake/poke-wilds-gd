#!/usr/bin/env python3
"""Run named Godot DAP smoke scenarios and assert required trace events."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import sys
import time
from typing import Any

FORCE_HEADLESS_ENV = "PLAYTEST_FORCE_HEADLESS"


def _apply_cloud_env() -> None:
    # start.sh is a child of environment.json `start`; inherit DISPLAY here.
    spec = importlib.util.spec_from_file_location(
        "cloud_env", Path(__file__).resolve().with_name("cloud_env.py"))
    if spec is None or spec.loader is None:
        return
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.load_cloud_env()


_apply_cloud_env()

# Error markers BOTH transports treat as a scenario exception. push_error prints
# "ERROR: <message>" (followed by an unmarked "at:" backtrace line), so the
# "ERROR: " prefix captures every scripted failure reason the old
# ("SCRIPT ERROR", "Parse Error") pair silently discarded — the silent-fail
# class behind the nav_audit false-red (miss-postmortems.json miss-002).
# Single-sourced here; run_playtests.py imports it so the transports agree.
ERROR_MARKERS = ("SCRIPT ERROR", "Parse Error", "ERROR: ")

# Scenarios that need a real resizable window (editor-managed DAP game windows
# reject programmatic resize) — the playtest runner launches them as standalone
# windowed subprocesses. Single-sourced here; run_playtests.py imports it.
WINDOWED_SUBPROCESS_SCENARIOS = {"display_matrix", "ui_render_audit",
                                 "visual_sweep", "visual_sweep_update",
                                 "visual_sweep_camping", "visual_sweep_camping_update",
                                 "visual_sweep_storage", "visual_sweep_storage_update",
                                 "visual_sweep_pokemon", "visual_sweep_pokemon_update",
                                 "visual_sweep_overworld", "visual_sweep_overworld_update",
                                 "visual_sweep_fishing", "visual_sweep_fishing_update",
                                 "visual_sweep_world_depth", "visual_sweep_world_depth_update",
                                 "visual_sweep_farfield", "visual_sweep_farfield_update",
                                 "showcase_capture", "temporal_flow", "play_agent",
                                 "play_agent_loop"}

# The windowed-only subset: these have no in-engine headless fallback, so under
# PLAYTEST_FORCE_HEADLESS both harnesses report them skipped-with-reason and
# exit 0 instead of failing them for missing pass events (transport honesty —
# captures need a real window and renderer). display_matrix is deliberately NOT
# here: it self-skips its pixel work in-engine when headless
# (display_matrix.gd:44-47) and still emits display_matrix_passed, so it stays
# runnable under force-headless. temporal_flow is windowed-only: it needs real
# pixels + frame_presented ordering (same reason as visual_sweep), and under
# PLAYTEST_FORCE_HEADLESS both transports skip-with-reason (transport honesty).
# play_agent is windowed-only too: it drives the real title/creation screens
# through injected input phases and earns snapshot_captured off a real
# readback, so a headless run is a skip-with-reason, never a red.
WINDOWED_ONLY_SCENARIOS = {"visual_sweep", "visual_sweep_update",
                           "visual_sweep_camping", "visual_sweep_camping_update",
                           "visual_sweep_storage", "visual_sweep_storage_update",
                           "visual_sweep_pokemon", "visual_sweep_pokemon_update",
                           "visual_sweep_overworld", "visual_sweep_overworld_update",
                           "visual_sweep_fishing", "visual_sweep_fishing_update",
                           "visual_sweep_world_depth", "visual_sweep_world_depth_update",
                           "visual_sweep_farfield", "visual_sweep_farfield_update",
                           "showcase_capture", "temporal_flow", "play_agent",
                           "play_agent_loop"}

# Quarantined scenarios (the scenario-level mirror of the vision-review
# quarantine tier): known-flaky lanes that still RUN every pass and keep their
# full failure payload in the report, but whose red does not flip the suite red.
# run_playtests retries a quarantined red ONCE (a flake class, so an immediate
# re-run distinguishes the race from a real break); a still-red result prints
# as QUAR and counts under summary.quarantined_flakes — loud and tracked, never
# a silent green and never a skip. Every entry MUST name the flake class and
# where it is tracked so the quarantine cannot rot into a permanent blind spot;
# removing an entry requires the flake fixed or a miss-postmortem entry.
QUARANTINED_SCENARIOS = {
    "storage_flow": ("camp/overflow race (shots 56/57 at ce1571b): full-party "
                     "capture routing vs the campsite hold intermittently drops "
                     "the overflow witness — Track D triage item"),
}

# R4 regional pixel-oracle scope (audit Major #2). The explainable per-region diff
# (visual_region_diff.run_region_diff — RED-tier ink/canary/string/label) runs for the
# main sweep AND the world-depth satellite that carries the R4 coded-region
# sidecars (shots 31/32/34 + the legendary-dungeon pair 44/45; the chained 35/36 retired
# with world chaining). Single-sourced here; run_playtests.py imports it so the two
# transports gate the same families. The other satellites (camping/storage/pokemon/
# overworld) carry no R4 coded regions and keep the in-engine global gate; update-mode
# variants stay excluded (region diff is meaningless right after a baseline rewrite).
REGION_ORACLE_SCENARIOS = frozenset((
    "visual_sweep", "visual_sweep_world_depth",
))


def force_headless() -> bool:
    return os.environ.get(FORCE_HEADLESS_ENV, "").lower() not in ("", "0", "false", "no", "off")


def windowed_skip_reason() -> str:
    return (
        f"windowed-only scenario skipped under {FORCE_HEADLESS_ENV} "
        "(captures need a real window and renderer)"
    )


SCENARIO_REQUIREMENTS = {
    "boot": {
        "all": ["boot_started", "boot_ready", "world_rebuilt"],
        "any": [["session_loaded", "session_created"]],
    },
    "overworld_step": {
        "all": ["boot_started", "boot_ready", "world_rebuilt", "save_written"],
        "any": [["session_loaded", "session_created"]],
    },
    "menu_save": {
        "all": ["menu_opened", "menu_closed", "save_written"],
        "any": [["session_loaded", "session_created"]],
    },
    "wild_battle": {
        "all": ["encounter_started", "battle_finished", "wild_battle_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "biome_probe": {
        "all": ["boot_started", "boot_ready", "world_rebuilt", "biome_probe_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "biome_traverse": {
        "all": ["boot_started", "boot_ready", "world_rebuilt", "encounter_started", "battle_finished"],
        "any": [["biome_entered", "traversal_blocked"], ["session_loaded", "session_created"]],
    },
    "field_move": {
        "all": ["boot_started", "boot_ready", "world_rebuilt", "field_move_used", "field_move_scenario_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "save_migration": {
        "all": ["boot_started", "boot_ready", "save_migration_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "content_scatter": {
        "all": ["boot_started", "boot_ready", "content_scatter_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "seed_choice": {
        "all": ["boot_started", "boot_ready", "seed_choice_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "new_game_flow": {
        "all": ["boot_started", "boot_ready", "new_game_flow_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "update_flow": {
        "all": ["boot_started", "boot_ready", "update_flow_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "waystone_selector": {
        "all": ["boot_started", "boot_ready", "waystone_registered", "teleport_used",
                "waystone_selector_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "playtest_journey": {
        "all": ["boot_started", "boot_ready", "playtest_journey_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "playtest_soak": {
        "all": ["boot_started", "boot_ready", "playtest_soak_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "visual_sweep": {
        "all": ["visual_sweep_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "visual_sweep_update": {
        "all": ["visual_sweep_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Camping-state sweep (shots 15-17, shared baseline dir). Windowed-only like
    # visual_sweep: under PLAYTEST_FORCE_HEADLESS both transports skip-with-reason.
    "visual_sweep_camping": {
        "all": ["visual_sweep_camping_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "visual_sweep_camping_update": {
        "all": ["visual_sweep_camping_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Storage-state sweep (shots 18-19, shared baseline dir). Windowed-only like
    # the other sweeps: under PLAYTEST_FORCE_HEADLESS both transports skip-with-reason.
    "visual_sweep_storage": {
        "all": ["visual_sweep_storage_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "visual_sweep_storage_update": {
        "all": ["visual_sweep_storage_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Phase 3 storage box + party-management proof (storage-and-party.md): the
    # all-list pins the DOMAIN events, not just the pass marker.
    "storage_flow": {
        "all": ["boot_started", "boot_ready", "box_opened", "mon_deposited",
                "mon_withdrawn", "mon_released", "storage_flow_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "nav_audit": {
        "all": ["nav_audit_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "texture_audit": {
        "all": ["texture_audit_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "data_audit": {
        "all": ["data_audit_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "layout_audit": {
        "all": ["layout_audit_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "world_consistency_audit": {
        "all": ["world_consistency_audit_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "overworld_collision": {
        "all": ["overworld_mon_spawned", "overworld_collision_passed"],
        "any": [],
    },
    "ui_render_audit": {
        "all": ["ui_render_audit_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Agent-neutral integration Phase 2: the ui_tree_dump accessibility-snapshot
    # analog (per-screen Control-tree JSON under .godot-smoke/ui_tree/). The
    # symmetric ui_tree_dump_failed marker rides failed_event_entry (miss-002
    # loudness; single-sourced mirror in run_playtests' PLAYTEST_SCENARIOS;
    # miss-002 re-stamp).
    "ui_tree_dump": {
        "all": ["ui_tree_dump_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Agent-surface completion sprint (Workstream F): the legibility_soak
    # agreement gate — drives the same five screens as ui_tree_dump and asserts
    # the ui_tree dumps, the game/* Performance monitors, and the trace
    # lifecycle AGREE. The symmetric legibility_soak_failed marker rides
    # failed_event_entry (miss-002 loudness; single-sourced mirror in
    # run_playtests' PLAYTEST_SCENARIOS).
    "legibility_soak": {
        "all": ["legibility_soak_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "feedback_flow": {
        "all": ["feedback_capture_requested", "feedback_report_sent", "feedback_flow_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "battle_anim": {
        "all": ["battle_anim_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "display_matrix": {
        "all": ["display_matrix_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "harvest_flow": {
        "all": ["harvest_flow_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "placement_flow": {
        "all": ["placement_flow_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Same-press input double-fire regression (exec plan Part A5): real input-
    # phase injection through the Main polls, never direct runtime calls.
    "input_gate": {
        "all": ["boot_started", "boot_ready", "input_gate_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Battle-END same-press leak (the latch's battle arm): a press that ends a
    # battle (RUN / capture) must not re-fire the overworld context action the
    # same frame; a fresh deliberate press next frame still harvests.
    "battle_end_input": {
        "all": ["boot_started", "boot_ready", "encounter_started", "battle_finished",
                "field_move_used", "battle_end_input_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Dig-silence QoL guard + C-toggle build entry: A/B/C keep the silence
    # witnesses; D/E/F prove Z never opens build on a diggable tile, C opens
    # the overlay without placing, and overlay Z places. Pin build_mode_entered
    # so a C-path skip cannot hide behind dig_silence_passed. The symmetric
    # dig_silence_failed marker rides failed_event_entry (miss-002 loudness).
    "dig_silence": {
        "all": ["dig_silence_passed", "build_mode_entered"],
        "any": [["session_loaded", "session_created"]],
    },
    # Phase 2 camping / crafting / night-survival proofs (camping-crafting-survival.md).
    # The all-lists pin the DOMAIN events each scenario must emit, not just the
    # pass marker (single-sourced mirror in run_playtests' PLAYTEST_SCENARIOS).
    "camp_survival": {
        "all": ["boot_started", "boot_ready", "rested", "campsite_established",
                "battle_finished", "camp_survival_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "craft_flow": {
        "all": ["boot_started", "boot_ready", "item_crafted", "craft_refused",
                "craft_flow_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "night_cycle": {
        "all": ["boot_started", "boot_ready", "night_hazard_spawned",
                "retreat_blocked", "night_cycle_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "time_evolution": {
        "all": ["boot_started", "boot_ready", "evolution_time_gate",
                "time_evolution_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Phase 4 field-move completion (field-moves.md): the all-list pins the eight
    # Phase-4 domain traces + the pass marker, not just the pass event.
    "field_moves_flow": {
        "all": ["boot_started", "boot_ready", "flash_lit", "teleport_used",
                "waystone_registered", "mount_summoned", "fly_used", "overworld_attack",
                "charm_used", "repel_active", "field_moves_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Building playtest (field-moves.md addition B): harvest -> build a house WITH a
    # door -> demolish with full refund, driven by the all-field-moves party.
    "build_house_flow": {
        "all": ["boot_started", "boot_ready", "field_move_used", "structure_placed",
                "materials_consumed", "structure_demolished", "materials_refunded",
                "build_house_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Field-move soak (self-guarded playtest_ scenario, like journey/soak).
    "playtest_field_soak": {
        "all": ["boot_started", "boot_ready", "playtest_field_soak_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Breeding/drops/fishing soak (self-guarded playtest_ scenario; Workstream L.6).
    "playtest_breed_soak": {
        "all": ["boot_started", "boot_ready", "playtest_breed_soak_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Phase 5 breeding / shinies / habitat drops / fishing proofs
    # (breeding-shinies-drops-fishing.md). The all-lists pin the DOMAIN traces
    # each scenario must emit, not just the pass marker (craft_flow precedent).
    "breed_flow": {
        "all": ["boot_started", "boot_ready", "egg_laid", "egg_hatched",
                "evolution_stone_used", "breed_flow_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "shiny_odds": {
        "all": ["boot_started", "boot_ready", "shiny_rolled", "shiny_odds_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "habitat_drops": {
        "all": ["boot_started", "boot_ready", "habitat_happiness_changed",
                "item_dropped", "habitat_drops_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "fishing_flow": {
        "all": ["boot_started", "boot_ready", "fish_hooked", "fishing_flow_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Pokemon-state sweep (shots 20-21, shared baseline dir). Windowed-only like
    # the other sweeps: under PLAYTEST_FORCE_HEADLESS both transports skip-with-reason.
    "visual_sweep_pokemon": {
        "all": ["visual_sweep_pokemon_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "visual_sweep_pokemon_update": {
        "all": ["visual_sweep_pokemon_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Phase 6 overworld mons (overworld-pokemon.md): the all-list pins the SEVEN
    # plan-mandated domain traces + the pass marker, not just the pass event
    # (single-sourced mirror in run_playtests' PLAYTEST_SCENARIOS; miss-002 re-stamp).
    "overworld_mons": {
        "all": ["boot_started", "boot_ready", "overworld_mon_spawned",
                "overworld_mon_despawned", "recruit_attempted", "recruit_succeeded",
                "nest_found", "egg_stolen", "alpha_provoked", "overworld_mons_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Configurable encounters: collision-only default + opt-in modes + save round-trip.
    "encounter_config": {
        "all": ["boot_started", "boot_ready", "encounter_config_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Comprehensive world-gen audit: the enforcing tier gates on world_gen_audit_passed; the
    # future-fix gaps ride the warning-tier world_gen_audit_advisory event (never in "all").
    "world_gen_audit": {
        "all": ["boot_started", "boot_ready", "world_gen_audit_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Overworld sweep (shots 22-23, shared baseline dir). Windowed-only like the
    # other sweeps: under PLAYTEST_FORCE_HEADLESS both transports skip-with-reason.
    "visual_sweep_overworld": {
        "all": ["visual_sweep_overworld_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "visual_sweep_overworld_update": {
        "all": ["visual_sweep_overworld_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Phase 7 Build 1 landmarks (world-depth.md): the Mansion puzzle solved on seed
    # 2026072907 — the all-list pins the two frozen plan traces Build 1 emits plus
    # the auxiliary key_item_used + the symmetric pass marker (the *_failed marker
    # rides failed_event_entry; single-sourced mirror in run_playtests'
    # PLAYTEST_SCENARIOS; miss-002 re-stamp). Joins the double-run lane.
    "landmark_flow": {
        "all": ["boot_started", "boot_ready", "landmark_entered",
                "puzzle_state_changed", "key_item_used", "landmark_entity_spawned",
                "alpha_provoked", "landmark_flow_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Phase 7 Build 2 legendaries (world-depth.md § Legendaries): the ring-gated
    # spawn proof — the all-list pins the registry-REQUIRED battle-start trace
    # (legendary_encounter, emitted ONLY for a battle_kind "legendary" forced
    # battle), the KO despawn + battle_finished + the symmetric pass marker (the
    # *_failed marker rides failed_event_entry; single-sourced mirror in
    # run_playtests' PLAYTEST_SCENARIOS; miss-002 re-stamp). Joins the double-run
    # lane (self-pinned: seed_for_smoke -> new_game -> rebuild; stamping is pure
    # _mix, NO rng — the breed_flow precedent).
    "legendary_spawn": {
        "all": ["boot_started", "boot_ready", "legendary_encounter",
                "overworld_mon_despawned", "battle_finished", "legendary_spawn_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Legendary-dungeon slice: the dungeon-LOOP gate (the legendary_spawn sibling; same
    # self-pin). The all-list pins the four registry-REQUIRED dungeon events (dungeon_
    # entered/exited/entry_refused off the warp lanes, tablet_claimed off the catch lane)
    # + the symmetric pass marker (the *_failed marker rides failed_event_entry; single-
    # sourced mirror in run_playtests' PLAYTEST_SCENARIOS; miss-002 re-stamp).
    "legendary_dungeon": {
        "all": ["boot_started", "boot_ready", "dungeon_entered", "dungeon_exited",
                "dungeon_entry_refused", "tablet_claimed", "legendary_dungeon_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # (world_chain + beacon_selector requirement rows RETIRED with world chaining —
    # infinite-world slice: the seamless plane has no edge to cross and no edge beacons.)
    # World-depth sweep (shots 31/32/34; shot 33 beacons retired with chaining). Windowed-only
    # like the other sweeps: under PLAYTEST_FORCE_HEADLESS both transports skip-with-reason.
    "visual_sweep_world_depth": {
        "all": ["visual_sweep_world_depth_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "visual_sweep_world_depth_update": {
        "all": ["visual_sweep_world_depth_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Far-field infinite-world sweep (shot 42, seed 2026072908): distant scatter.
    # Windowed-only like the other sweeps: under PLAYTEST_FORCE_HEADLESS both transports skip-with-reason.
    "visual_sweep_farfield": {
        "all": ["visual_sweep_farfield_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "visual_sweep_farfield_update": {
        "all": ["visual_sweep_farfield_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Showcase capture (NOT a baseline sweep): crafts the coolest locales + saves evocative frames to
    # docs/generated/showcase/. Windowed-only (skip-with-reason under PLAYTEST_FORCE_HEADLESS). The
    # symmetric showcase_capture_failed marker rides failed_event_entry (miss-002 loudness); the pass
    # marker is showcase_capture_passed. Deliberately outside the sidecar-seed / region-diff gates.
    "showcase_capture": {
        "all": ["showcase_capture_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Pre-Phase-7 joint-RNG determinism pin (deep-dive suite expansion): one
    # seed_for_smoke seed drives a FIXED interleaving of encounter draws + fishing
    # casts (fishing shares game_runtime._rng) + harvest dig steps; the scenario
    # itself byte-compares the exact species/item sequence across two in-scenario
    # runs, so the requirements pin the boot events + the self-guarded pass marker
    # (playtest_-style symmetry; the comparison is internal, miss-002-compliant).
    "rng_joint_pin": {
        "all": ["boot_started", "boot_ready", "rng_joint_pin_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Pre-Phase-7 v4 save-stability pin: scripted v4-surface mutations -> save ->
    # reload -> save -> byte-compare canonicalized save JSON, plus a committed
    # golden v4 fixture load + canonical-stability proof. Pins the boot events +
    # the save_written domain trace (the scenario saves at least twice) + marker.
    "save_stability": {
        "all": ["boot_started", "boot_ready", "save_written", "save_stability_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # On-demand golden-regeneration variant (mode=update): rewrites the committed
    # golden fixture from the live canonical save. Run ONLY after an intentional
    # save-surface change; the verify-mode scenario then pins against it.
    "save_stability_update": {
        "all": ["boot_started", "boot_ready", "save_written", "save_stability_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Pre-Phase-7 entity soak (playtest_bot_entity.gd, extracted from the at-budget
    # playtest_bot.gd): steal-egg/provoke-Alpha/charm-recruit/flee-despawn loops
    # over hundreds of seeded iterations with bounded-sprite / NaN-y-sort /
    # disarmed-pending-seam / despawn-hygiene postconditions. Self-guarded playtest_
    # scenario, so the requirements mirror playtest_field_soak (boot + pass marker).
    "playtest_entity_soak": {
        "all": ["boot_started", "boot_ready", "playtest_entity_soak_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Fishing satellite sweep (shots 26_fishing_cast + 27_fishing_bite, seed
    # 2026072804, fixed Beach water tile, Old Rod via the real resolver,
    # encounter_chance 0, pending seam disarmed). Windowed-only like the other
    # sweeps: under PLAYTEST_FORCE_HEADLESS both transports skip-with-reason.
    "visual_sweep_fishing": {
        "all": ["visual_sweep_fishing_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    "visual_sweep_fishing_update": {
        "all": ["visual_sweep_fishing_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Bounded temporal capture (battle/seam adapters) — windowed-only: needs real
    # pixels + frame_presented ordering, same as visual_sweep. Symmetric
    # temporal_flow_passed / temporal_flow_failed pair: the _passed marker is the
    # required trace (all), the _failed marker rides failed_event_entry (miss-002
    # loudness) so a red always carries its reasons.
    "temporal_flow": {
        "all": ["temporal_flow_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Live-play drive (tools/commandcode_play_agent.py): the all-list pins the
    # GRANULAR witness events, not just the pass marker — title_shown +
    # creation_confirmed + world_rebuilt are the game's own traces the scenario
    # asserts against, overworld_step + inventory_checked are the scenario's
    # domain emissions. The symmetric play_agent_failed marker rides
    # failed_event_entry (miss-002 loudness).
    "play_agent": {
        "all": ["boot_started", "boot_ready", "title_shown", "title_new_game_chosen",
                "creation_confirmed", "world_rebuilt", "overworld_step",
                "inventory_checked", "play_agent_passed"],
        "any": [["session_loaded", "session_created"]],
    },
    # Optional closed-loop play (tools/play_agent_loop.py). Windowed-only.
    # play_agent_loop_passed rides missing-any so a headless/fail exit that
    # still emitted play_agent_loop_started is not a silent all-list miss.
    "play_agent_loop": {
        "all": ["play_agent_loop_started"],
        "any": [["play_agent_loop_passed"]],
    },
}


def send(sock: socket.socket, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, separators=(",", ":"))
    packet = f"Content-Length: {len(body)}\r\n\r\n{body}".encode("utf-8")
    sock.sendall(packet)


def recv_messages(sock: socket.socket, timeout: float) -> list[dict[str, Any]]:
    sock.settimeout(timeout)
    data = b""
    messages: list[dict[str, Any]] = []
    end_time = time.time() + timeout

    while time.time() < end_time:
        try:
            chunk = sock.recv(8192)
            if not chunk:
                break
            data += chunk
            while True:
                split = data.find(b"\r\n\r\n")
                if split < 0:
                    break
                header = data[:split]
                match = re.search(rb"Content-Length:\s*(\d+)", header, re.IGNORECASE)
                if not match:
                    data = data[split + 4 :]
                    continue
                body_len = int(match.group(1))
                if len(data) < split + 4 + body_len:
                    break
                body = data[split + 4 : split + 4 + body_len]
                data = data[split + 4 + body_len :]
                messages.append(json.loads(body.decode("utf-8", "replace")))
        except socket.timeout:
            break

    return messages


def parse_trace_lines(output: str) -> list[dict[str, Any]]:
    traces: list[dict[str, Any]] = []
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "event" in parsed:
            traces.append(parsed)
    return traces


def failed_event_entry(trace: dict[str, Any]) -> dict[str, Any] | None:
    """Symmetric with the <scenario>_passed contract: any trace event ending in
    "_failed" is a structured scenario failure carrying its reasons payload, so
    a red can never surface as a blank 'missing required events' again. Both
    transports record these identically (run_playtests imports this helper)."""
    event = str(trace.get("event", ""))
    if not event.endswith("_failed"):
        return None
    payload = trace.get("payload", {})
    if not isinstance(payload, dict):
        payload = {"value": payload}
    return {"event": event, "payload": payload}


def error_envelope(code: str, retryable: bool, hint: str) -> dict[str, Any]:
    """The error-as-directive triple (agent-integration.md § Error-as-directive):
    a stable machine-matchable code, whether re-running as-is can succeed, and an
    imperative hint naming the exact next action. Plain JSON on every agent-facing
    failure surface — scenario results, verify_all refusals — never a vendor
    channel. Single-sourced here; run_playtests.py and verify_all.py import it so
    both harnesses and the gate speak the same codes."""
    return {"code": code, "retryable": retryable, "hint": hint}


def dap_unreachable_error(host: str, port: int, fallback_hint: str) -> dict[str, Any]:
    """The canonical envelope (the agent-integration.md worked example): the
    editor's DAP endpoint is not listening. BOTH harnesses build it here so the
    directive keeps one phrasing; `fallback_hint` is the caller's own fallback —
    run_playtests passes its PLAYTEST_FORCE_HEADLESS env toggle, the DAP-only
    smoke runner its headless/windowed re-run command (it has no in-process
    fallback transport to name)."""
    return error_envelope(
        "dap_endpoint_unreachable", True,
        f"Start the Godot editor with this project open (DAP listens on {host}:{port}), "
        f"then re-run; or {fallback_hint}")


def scenario_failure_error(result: dict[str, Any]) -> dict[str, Any] | None:
    """Derive the stable error envelope for a RED scenario result (None when green).

    Shared by both harnesses so the DAP and headless/windowed transports classify
    failures identically. Priority: a captured exception outranks a
    <scenario>_failed trace, which outranks bare missing events — the most
    upstream cause names the red (miss-002: a silent script error must never
    surface as a flat 'missing required events').

    These three derive cases are the ONLY ones. Every ok-flipping post-step gate
    (region diff, sidecar seeds, contrast, anchors, soak tripwire, vision review)
    sets its own envelope at the flip site, so a red that matches none of them
    returns None rather than string-guessing at field names that may not exist
    on this transport. `exceptions_captured` names script errors/timeouts only —
    a deterministic gate red carries its own non-retryable gate code instead.
    """
    if result.get("ok"):
        return None
    scenario = str(result.get("scenario", "?"))
    rerun = f"python3 tools/run_playtests.py --scenario {scenario}"
    if result.get("exceptions"):
        return error_envelope(
            "exceptions_captured", True,
            f"Read the result's exceptions array — each entry names the script error or "
            f"timeout; re-run once to rule out a flake: {rerun}.")
    if result.get("failed_events"):
        return error_envelope(
            "scenario_failed", False,
            f"Read the result's failed_events payload (the {scenario}_failed trace carries "
            f"its reasons); fix the named failure, then re-run: {rerun}.")
    if result.get("missing_all") or result.get("missing_any"):
        return error_envelope(
            "missing_required_events", True,
            f"Re-run once (event timing is a known flake class): {rerun}; if it persists, "
            f"diff missing_all/missing_any against events_seen and investigate the missing emitters.")
    return None


def write_smoke_request(project_path: Path, scenario: str) -> Path:
    request_path = project_path / ".godot-smoke" / "scenario.json"
    request_path.parent.mkdir(parents=True, exist_ok=True)
    request_path.write_text(json.dumps({"scenario": scenario}), encoding="utf-8")
    return request_path


def result_summary(
    scenario: str,
    events: set[str],
    had_exception: bool,
    failed_events: list[dict[str, Any]] | None = None,
    exceptions: list[str] | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Total-run summary: a red ALWAYS names its cause — a missing required
    event, a DAP/ERROR exception, or a structured <scenario>_failed trace
    (failed_event_entry). The failed_events/exceptions fields mirror the
    run_playtests report so both transports report identically. The optional
    `error` envelope mirrors run_playtests.finalize's parameter: explicit at
    the call site (dap_endpoint_unreachable), else derived from the named cause."""
    requirements = SCENARIO_REQUIREMENTS[scenario]
    missing_all = sorted(event for event in requirements["all"] if event not in events)
    missing_any = [group for group in requirements["any"] if not any(event in events for event in group)]
    failed_events = failed_events or []
    exceptions = exceptions or []
    summary = {
        "scenario": scenario,
        "events_seen": sorted(events),
        "missing_all": missing_all,
        "missing_any": missing_any,
        "had_exception": had_exception or bool(exceptions),
        "failed_events": failed_events,
        "exceptions": exceptions,
        "ok": not had_exception and not exceptions and not missing_all and not missing_any and not failed_events,
        "error": None,
    }
    if error is not None:
        summary["error"] = error
    elif not summary["ok"]:
        summary["error"] = scenario_failure_error(summary)
    return summary


def apply_region_step(project_path: Path, scenario: str, summary: dict[str, Any]) -> dict[str, Any]:
    """Mirror of run_playtests.apply_region_gate for the DAP transport.

    The canonical region gate lives in run_playtests.py (the windowed-subprocess
    transport); DAP is currently down. This mirror closes that documented gap so a
    revived DAP path cannot pass visual_sweep event-only (SCENARIO_REQUIREMENTS
    all=["visual_sweep_passed"]) without the explainable region gate. It is a
    no-op for every other scenario and under force-headless, loads the region diff
    lazily (run_playtests' import of this module is unaffected), and records the
    verdict into the result file only; red-tier failures flip ok. Audit Major #2: the
    scope is REGION_ORACLE_SCENARIOS (main + the world_depth satellite
    that owns the R4 coded-region sidecars for shots 31-34), not "visual_sweep" alone —
    so a revived DAP path region-gates the same families as the windowed transport.
    """
    if scenario not in REGION_ORACLE_SCENARIOS or force_headless():
        return summary
    try:
        spec = importlib.util.spec_from_file_location(
            "visual_region_diff", Path(__file__).resolve().with_name("visual_region_diff.py"))
        if spec is None or spec.loader is None:
            raise RuntimeError("cannot locate visual_region_diff.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        verdict = module.run_region_diff(
            project_path / ".godot-smoke" / "shots",
            project_path / "docs" / "generated" / "visual-baselines",
            project_path / ".godot-smoke" / "region-diff",
        )
    except Exception as exc:  # a broken region tool must not silently pass
        summary["had_exception"] = True
        summary["ok"] = False
        summary["region_error"] = str(exc)
        if summary.get("error") is None:
            summary["error"] = error_envelope(
                "region_gate_failed", True,
                f"The region diff tool crashed: {exc}; re-run once to rule out a "
                f"transient load failure, else investigate tools/visual_region_diff.py.")
        return summary
    summary["region_failures"] = verdict["region_failures"]
    summary["region_quarantine"] = verdict["quarantine"]
    summary["clusters_explained"] = verdict["clusters_explained"]
    summary["clusters_unexplained"] = verdict["clusters_unexplained"]
    summary["region_artifacts"] = verdict["artifacts"]
    summary["region_global_backstop"] = verdict["global_backstop"]
    if verdict["errors"]:
        summary["had_exception"] = True
        summary["ok"] = False
        summary["region_errors"] = verdict["errors"]
        if summary.get("error") is None:
            summary["error"] = error_envelope(
                "region_gate_failed", True,
                "Read the result's region_errors — the region diff tool reported errors; "
                "re-run once to rule out a transient failure, else investigate "
                "tools/visual_region_diff.py.")
    if verdict["region_failures"]:
        summary["ok"] = False
        if summary.get("error") is None:
            summary["error"] = error_envelope(
                "region_gate_failed", False,
                "Read the result's region_failures (RED-tier ink/canary/string/label diffs "
                "per shot) and the artifacts under .godot-smoke/region-diff/; fix the "
                "rendering regression or deliberately accept new baselines: python3 "
                f"tools/run_playtests.py --scenario {scenario}_update, then review and commit.")
    return summary


# Follow-up (transport divergence): the QUARANTINE-TIER visual_sweep post-steps are
# intentionally NOT mirrored here -- Slice-4's apply_contrast_cvd and Slice-5's
# apply_vision_review both live only in run_playtests.py. apply_region_step exists
# because red-tier region failures can flip ok, so a revived DAP path must not skip
# them; contrast/CVD and Lane-4 vision-review findings are report-tier quarantine
# evidence that never flips ok, so skipping them on a (currently down) DAP path
# cannot hide a failure. DAP is down at landing; when it is revived, mirror
# apply_contrast_cvd and apply_vision_review here so a revived DAP visual_sweep
# produces the same quarantine evidence and .godot-smoke/vision-review.json as the
# windowed-subprocess transport.


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6006)
    parser.add_argument("--project", required=True)
    parser.add_argument("--scene", default="res://scenes/app/Main.tscn")
    parser.add_argument("--scenario", choices=sorted(SCENARIO_REQUIREMENTS), default="boot")
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--result-file")
    args = parser.parse_args()

    project_path = Path(args.project).expanduser().resolve()
    result_file = Path(args.result_file) if args.result_file else project_path / ".godot-smoke" / f"result-{args.scenario}.json"

    # Transport honesty: a windowed-only scenario asked to run under
    # PLAYTEST_FORCE_HEADLESS is a skip-with-reason (exit 0), never red.
    if force_headless() and args.scenario in WINDOWED_ONLY_SCENARIOS:
        reason = windowed_skip_reason()
        print(f"SKIP: {args.scenario}: {reason}")
        summary = {
            "scenario": args.scenario,
            "events_seen": [],
            "missing_all": [],
            "missing_any": [],
            "had_exception": False,
            "ok": True,
            "error": None,
            "skipped_reason": reason,
        }
        result_file.parent.mkdir(parents=True, exist_ok=True)
        result_file.write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
        return 0

    request_path = write_smoke_request(project_path, args.scenario)
    had_exception = False
    events_seen: set[str] = set()
    failed_events: list[dict[str, Any]] = []
    exceptions: list[str] = []
    seq = 1

    try:
        sock = socket.create_connection((args.host, args.port), timeout=3)
    except OSError as exc:
        # Error-as-directive: an unreachable endpoint used to die as a bare
        # traceback with no result file; now the red lands as a structured
        # envelope in result-<scenario>.json. Exit code stays 1, as the
        # unhandled OSError produced before.
        if request_path.exists():
            request_path.unlink()
        exceptions.append(f"Could not connect to the DAP endpoint at {args.host}:{args.port}: {exc}")
        summary = result_summary(
            args.scenario, events_seen, had_exception, failed_events, exceptions,
            error=dap_unreachable_error(
                args.host, args.port,
                f"drive the scenario over the headless/windowed transport: "
                f"python3 tools/run_playtests.py --scenario {args.scenario}."))
        result_file.parent.mkdir(parents=True, exist_ok=True)
        result_file.write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
        print("RESULT: FAIL")
        print(f"error[{summary['error']['code']}]: {summary['error']['hint']}")
        return 1

    try:
        with sock:
            send(
                sock,
                {
                    "seq": seq,
                    "type": "request",
                    "command": "initialize",
                    "arguments": {
                        "clientID": "codex",
                        "clientName": "codex",
                        "adapterID": "godot",
                        "pathFormat": "path",
                        "linesStartAt1": True,
                        "columnsStartAt1": True,
                        "supportsVariableType": True,
                        "supportsVariablePaging": True,
                        "supportsRunInTerminalRequest": False,
                    },
                },
            )
            seq += 1
            send(
                sock,
                {
                    "seq": seq,
                    "type": "request",
                    "command": "launch",
                    "arguments": {"project": str(project_path), "scene": args.scene},
                },
            )
            seq += 1
            send(sock, {"seq": seq, "type": "request", "command": "configurationDone", "arguments": {}})
            seq += 1

            end = time.time() + args.timeout
            while time.time() < end:
                for msg in recv_messages(sock, timeout=0.6):
                    if msg.get("type") != "event":
                        continue
                    event = msg.get("event")
                    body = msg.get("body", {})
                    if event == "output":
                        output = body.get("output", "")
                        if output.strip():
                            print(output.strip())
                        for line in output.splitlines():
                            if any(marker in line for marker in ERROR_MARKERS):
                                exceptions.append(line.strip())
                        for trace in parse_trace_lines(output):
                            events_seen.add(str(trace.get("event", "")))
                            entry = failed_event_entry(trace)
                            if entry is not None:
                                failed_events.append(entry)
                    elif event == "stopped" and body.get("reason") == "exception":
                        had_exception = True
                        # Name the cause in exceptions too, so the envelope
                        # deriver classifies this red as exceptions_captured
                        # (a silent had_exception flip would otherwise leave
                        # the result's error envelope null).
                        exceptions.append(str(body.get("text", "Unknown debugger exception")))
                        print(f"Exception: {body.get('text', 'Unknown debugger exception')}")
                    elif event == "terminated":
                        end = min(end, time.time() + 0.2)

                summary = result_summary(args.scenario, events_seen, had_exception, failed_events, exceptions)
                if summary["ok"]:
                    end = min(end, time.time() + 0.5)
                time.sleep(0.1)

            send(
                sock,
                {
                    "seq": seq,
                    "type": "request",
                    "command": "disconnect",
                    "arguments": {"terminateDebuggee": True},
                },
            )
    finally:
        if request_path.exists():
            request_path.unlink()

    summary = result_summary(args.scenario, events_seen, had_exception, failed_events, exceptions)
    summary = apply_region_step(project_path, args.scenario, summary)
    result_file.parent.mkdir(parents=True, exist_ok=True)
    result_file.write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")

    if summary["ok"]:
        print("RESULT: OK")
        return 0

    print("RESULT: FAIL")
    if summary.get("error"):
        print(f"error[{summary['error']['code']}] retryable={summary['error']['retryable']}: "
              f"{summary['error']['hint']}")
    if summary["missing_all"]:
        print("Missing required events:", ", ".join(summary["missing_all"]))
    if summary["missing_any"]:
        print("Missing alternative event groups:", summary["missing_any"])
    for failure in summary.get("failed_events", [])[:5]:
        print(f"Failed event {failure['event']}: {failure['payload']}")
    for exception in summary.get("exceptions", [])[:5]:
        print(f"Exception: {exception}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
