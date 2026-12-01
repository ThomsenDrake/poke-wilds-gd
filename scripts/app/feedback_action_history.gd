extends RefCounted

const LIMIT := 100
const ACTIONS := [&"move_up", &"move_down", &"move_left", &"move_right",
	&"action_a", &"action_b", &"run", &"start", &"build_toggle"]

var _entries: Array[Dictionary] = []
var _next := 0


func record(event: InputEvent, tile: Vector2i) -> void:
	for action in ACTIONS:
		if event.is_action_pressed(action):
			var entry := {"action": String(action), "t_ms": Time.get_ticks_msec(),
				"tile": [tile.x, tile.y]}
			if _entries.size() < LIMIT:
				_entries.append(entry)
			else:
				_entries[_next] = entry
			_next = (_next + 1) % LIMIT


func snapshot() -> Array:
	return (_entries.slice(_next) + _entries.slice(0, _next)).duplicate(true)
