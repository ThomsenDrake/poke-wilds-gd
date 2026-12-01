extends RefCounted

const ActionHistory := preload("res://scripts/app/feedback_action_history.gd")
const SmokeTap := preload("res://scripts/app/smoke_tap.gd")

var _failures: Array[String] = []
var _game: Dictionary = {}


func run(controller: Node, dialog: Control, tree: SceneTree) -> Array[String]:
	_check_ring()
	var runtime := tree.root.get_node("GameRuntime")
	var view: Control = controller.get_node("../UI/BattleView")
	var catalog = runtime.catalog
	var rules = runtime.pokemon_rules
	var lead: Dictionary = rules.create_pokemon_instance(catalog.get_species("MACHOP"), 12, catalog.get_move)
	var wild: Dictionary = rules.create_pokemon_instance(catalog.get_species("GEODUDE"), 12, catalog.get_move)
	runtime.session.party = [lead]
	runtime.start_wild_battle(wild)
	runtime.battle_runtime.perform_move(0)
	var live: Dictionary = runtime.battle_runtime.get_snapshot()
	var tile: Vector2i = runtime.session.player_tile
	view.visible = true
	controller.smoke_set_build_info({"feedback_mode": "public", "tester_id": "PUBLIC-ALPHA",
		"build_id": "diagnostics", "commit_sha": "unknown", "channel": "public",
		"feedback_endpoint": "https://feedback.invalid"})
	controller.smoke_set_transport(Callable(self, "_read_bundle"))
	await SmokeTap.tap(tree, "move_right")
	await SmokeTap.tap_key(tree, Key.KEY_J)
	await SmokeTap.tap(tree, "feedback_report")
	_check(dialog.visible, "diagnostics report did not open from battle")
	await controller.smoke_submit("Live battle diagnostics", runtime)
	await SmokeTap.tap_key(tree, Key.KEY_ESCAPE)
	view.visible = false
	runtime.battle_runtime.run_from_battle()
	var actions: Array = _game.get("recent_actions", [])
	var last: Dictionary = actions.back() if not actions.is_empty() else {}
	var last_tile: Array = last.get("tile", [])
	_check((last.get("action") == "move_right" and last_tile.size() == 2
		and last_tile[0] == tile.x and last_tile[1] == tile.y
		and float(last.get("t_ms", -1)) >= 0 and last.size() == 3),
		"bundle did not capture only mapped actions before F: last=%s expected_tile=%s" % [last, tile])
	var battle: Dictionary = _game.get("battle", {}) if _game.get("battle") is Dictionary else {}
	_check(_game.get("battle_active") == true and battle.get("type") == "wild" and battle.get("turn") == 1,
		"bundle did not capture an active wild battle after one turn")
	_check_side(battle.get("player", {}), live["player_mon"])
	_check_side(battle.get("enemy", {}), live["enemy_mon"])
	return _failures


func _check_ring() -> void:
	var history := ActionHistory.new()
	var event := InputEventAction.new()
	event.action = &"move_left"
	event.pressed = true
	for i in range(105):
		history.record(event, Vector2i(i, -i))
	var actions := history.snapshot()
	_check((actions.size() == 100 and actions.front().get("tile") == [5, -5]
		and actions.back().get("tile") == [104, -104]), "action history did not keep the newest 100 entries in order")
	history.record(event, Vector2i(105, -105))
	_check(actions.front().get("tile") == [5, -5], "captured action history changed after capture")


func _read_bundle(prepared: Dictionary) -> Dictionary:
	var reader := ZIPReader.new()
	if reader.open(prepared["bundle_path"]) != OK:
		return {"status": "blocked", "reason": "scenario_zip_open"}
	var report = JSON.parse_string(reader.read_file("report.json").get_string_from_utf8())
	reader.close()
	_game = report.get("game", {}) if report is Dictionary else {}
	_check(_game == JSON.parse_string(JSON.stringify(prepared["metadata"]["game"])),
		"bundle diagnostic fields differed from relay metadata")
	return {"status": "sent", "issue_number": 4321}


func _check_side(actual: Dictionary, live: Dictionary) -> void:
	var expected_moves: Array = []
	for move in live.get("moves", []):
		expected_moves.append({"move_id": move["move_id"], "pp": move["pp"], "max_pp": move["max_pp"]})
	_check((not expected_moves.is_empty() and actual.get("moves") == JSON.parse_string(JSON.stringify(expected_moves))
		and actual.get("species_id") == live["species_id"] and actual.get("level") == live["level"]
		and actual.get("hp") == live["current_hp"] and actual.get("max_hp") == live["max_hp"]
		and actual.get("status") == live["status"]), "bundle combatant did not match live battle state")


func _check(ok: bool, message: String) -> void:
	if not ok:
		_failures.append(message)
