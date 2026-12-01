extends Node

const SmokeScenarioRunner := preload("res://scripts/runtime/smoke_scenario_runner.gd")
const OverworldMonsProbe := preload("res://scripts/runtime/overworld_mons_probe.gd")
const SEED := 2026080703
const TICKS := 16
const MAP := [
	"########",
	"########",
	"##.T####",
	"##W.####",
	"##....##",
	"##....##",
	"########",
	"########",
]
const WALL := Vector2i(2, 3)
const WATCH_TILE := Vector2i(5, 5)
const SPECIES := "JUMPLUFF"

var _runner := SmokeScenarioRunner.new()
var _probe := OverworldMonsProbe.new()
var _failures: Array = []
var _world: Node
var _player: Node
var _runtime: Node
var _battle_view: Node
var _mons
var _sim
var _checks := 0


func run(ctx: Dictionary) -> void:
	_world = ctx["world"]
	_player = ctx["player"]
	_runtime = ctx["runtime"]
	_battle_view = ctx["battle_view"]
	_mons = _runtime.overworld_mons_runtime
	_sim = _mons._sim
	_runtime.seed_for_smoke(SEED)
	_runtime.new_game(SEED)
	var runtime_gen = _runtime._world_gen
	var view_gen = _world._generator
	var runtime_resolver: Callable = runtime_gen.landmark_resolver
	_expect(runtime_gen.add_placement(WALL, "wall", "fixture", 0), "could not place the fixture wall")
	_world.rebuild(SEED)
	var view_resolver: Callable = view_gen.landmark_resolver
	runtime_gen.landmark_resolver = _fixture_tile
	view_gen.landmark_resolver = _fixture_tile
	_mons._entities.clear()
	_mons._removed.clear()
	_mons.active = true
	_player.encounter_chance = 0.0
	_runner.teleport_player(_world, _player, _runtime, WATCH_TILE)

	_check_ticks()
	if _failures.is_empty():
		await _check_player_steps()

	_mons.active = false
	runtime_gen.landmark_resolver = runtime_resolver
	view_gen.landmark_resolver = view_resolver
	if _failures.is_empty():
		_runtime.emit_trace("overworld_collision_passed", "SmokeScenarios", {
			"seed": SEED, "ticks": TICKS, "occupancy_checks": _checks})
	else:
		_runtime.emit_trace("overworld_collision_failed", "SmokeScenarios", {"seed": SEED, "failures": _failures})
		push_error("Overworld collision failed: %s" % "; ".join(PackedStringArray(_failures)))


func _fixture_tile(tile: Vector2i, logic: Dictionary) -> Dictionary:
	var cell: String = MAP[tile.y][tile.x] if Rect2i(0, 0, MAP[0].length(), MAP.size()).has_point(tile) else "#"
	var open := cell == "." or cell == "W"
	logic.merge({
		"biome": "PLAINS", "walkable": open, "encounter": false,
		"block_reason": "Fixture obstacle." if not open else "", "requires_field_move": "",
		"base_path": "res://assets/source/ground1.png", "base_region": null,
		"prop_path": "res://assets/source/tiles/tree1.png" if cell == "T" else "",
		"prop_region": null, "tall_grass_path": "", "tall_grass_key_color": "",
	}, true)
	return logic


func _check_ticks() -> void:
	_sim._spawn_slot(Vector2i.ZERO, "DAY")
	_expect(_mons._entities.has("mon_0,0"), "spawn: the pinned slot did not materialize")
	_check_occupancy("spawn")
	if not _failures.is_empty():
		return

	_mons._entities.clear()
	var roam := _add_mon("roam", Vector2i(3, 3), "idle")
	var chase := _add_mon("chase", Vector2i(2, 4), "chasing")
	var flee := _add_mon("flee", Vector2i(5, 4), "fleeing")
	flee["flee_steps"] = TICKS + 1
	_mons._entities["egg"] = _sim.new_egg("egg", 0, Vector2i.ZERO, SPECIES, roam.tile)
	_check_occupancy("initial movers (intentional mon/egg overlap)")
	var moved := {"roam": false, "chase": false, "flee": false}
	for tick in range(1, TICKS + 1):
		var chase_before: Vector2i = chase.tile
		var flee_before: Vector2i = flee.tile
		_sim.step_chase_flee(tick, WATCH_TILE)
		_check_occupancy("chase/flee tick %d" % tick)
		moved["chase"] = moved["chase"] or chase.tile != chase_before
		moved["flee"] = moved["flee"] or flee.tile != flee_before
		var roam_before: Vector2i = roam.tile
		_sim.step_roam(tick, WATCH_TILE)
		_check_occupancy("roam tick %d" % tick)
		moved["roam"] = moved["roam"] or roam.tile != roam_before
		if not _failures.is_empty():
			return
	for mover in moved:
		_expect(moved[mover], "%s: no movement observed in the fixture" % mover)


func _add_mon(id: String, tile: Vector2i, state: String) -> Dictionary:
	var mon: Dictionary = _sim.new_mon(id, "roaming", 0, Vector2i.ZERO, SPECIES, tile, 5, "FRIENDLY")
	mon["state"] = state
	_mons._entities[id] = mon
	return mon


func _check_occupancy(phase: String) -> void:
	_checks += 1
	var failures := _probe.tile_overlap_failures(_mons, Vector2i(4, 4), 8)
	for entity in _probe.live(_mons, Vector2i(4, 4), 8):
		failures.append_array(_probe.solid_tile_failures(_world, entity))
		if entity.tile == WATCH_TILE:
			failures.append({"kind": "entity_on_player", "entity_id": entity.id, "tile": WATCH_TILE})
	for failure in failures:
		_failures.append("%s: %s" % [phase, str(failure)])


func _check_player_steps() -> void:
	_mons._entities.clear()
	_mons._removed["mon_0,0"] = "fixture"
	_runner.teleport_player(_world, _player, _runtime, Vector2i(2, 4))
	_check_blocked_step(Vector2i.UP, "wall")
	if not _failures.is_empty():
		return
	_runner.teleport_player(_world, _player, _runtime, Vector2i(3, 3))
	_check_blocked_step(Vector2i.UP, "tree")
	if not _failures.is_empty():
		return
	if not await _check_open_step(Vector2i.DOWN, Vector2i(3, 4), "open ground"):
		return
	_mons._entities["egg"] = _sim.new_egg("egg", 0, Vector2i.ZERO, SPECIES, Vector2i(4, 4))
	if not await _check_open_step(Vector2i.RIGHT, Vector2i(4, 4), "egg"):
		return
	_expect(not _runtime.battle_runtime._active and not _battle_view.visible and _player.input_enabled,
		"egg contact started a battle or disabled input")
	_expect(_mons._entities.has("egg"), "egg contact picked up the egg")
	if not _failures.is_empty():
		return
	_add_mon("contact", Vector2i(5, 4), "idle")
	if await _check_open_step(Vector2i.RIGHT, Vector2i(5, 4), "roamer"):
		_expect(_runtime.battle_runtime._active and _battle_view.visible and not _player.input_enabled,
			"roamer contact did not open battle and hand off input")
		_expect(str(_runtime.battle_runtime._enemy_mon.get("species_id", "")) == SPECIES
			and _mons._entities.get("contact", {}).get("state") == "engaged", "roamer contact did not engage the expected wild mon")


func _check_blocked_step(direction: Vector2i, label: String) -> void:
	var start: Vector2i = _player.tile_position
	var cursor := _runner.trace_log_line_count()
	if not _expect(not _player.smoke_step(direction), "%s accepted a step" % label):
		return
	var target := start + direction
	_expect(_player.tile_position == start and _runtime.get_player_tile() == start
		and _runner.trace_log_has_since("traversal_blocked", cursor, {"tile": [target.x, target.y]}),
		"%s did not block in place with a traversal trace" % label)


func _check_open_step(direction: Vector2i, target: Vector2i, label: String) -> bool:
	if not _expect(_player.smoke_step(direction), "%s rejected a step" % label):
		return false
	await _player.tile_changed
	await get_tree().process_frame
	return _expect(_player.tile_position == target and _runtime.get_player_tile() == target,
		"%s step did not land at %s" % [label, str(target)])


func _expect(ok: bool, failure: String) -> bool:
	if not ok:
		_failures.append(failure)
	return ok
