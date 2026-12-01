extends RefCounted

# World-generation AUDIT harness — shared contract (spec: bootstrap-and-overworld.md;
# the comprehensive world-gen workflow). Pure measurement, NO rng, NO I/O: every result is
# a pure function of (code, catalog, seed) so the audit is deterministic and its findings
# are the regression net for the later world-gen fix slices (blending, stat-aware spawns,
# dungeon sites). Three families fold into ONE findings dict here:
#   world_gen_cohesion.gd  — determinism, biome distribution, adjacency, region fragmentation
#   world_gen_spawns.gd    — type↔biome coherence, BST-by-biome, level-band↔strength
#   world_gen_dungeons.gd  — biome site availability, chunk-hash content density, reachability
# (Infinite-world slice 2 retired the radial ring model's admission/seam/bands/extent checks.)
# Each family returns {enforcing_failures: Array[String], advisory: Array[Dictionary],
# metrics: Dictionary}; the runner folds them via fold() + finalize(). TIER RULE: only
# structural invariants that hold TODAY enforce (red on regression); every gap that needs
# a future fix rides `advisory` (warning-tier, never gates) — see the plan's promotion path.

# --- scan geometry ---
const SCAN_RADIUS := 110 # cohesion disc (Manhattan); ~24.4k tiles
const SITE_SCAN_RADIUS := 96 # dungeon site scan window (a bounded sample of the infinite plane; decoupled from any world extent since the infinite-world slice)
const SITE_SCAN_STRIDE := 2 # site-scan sampling step (keeps the footprint sweep cheap)

# --- spawn disc ---
const SPAWN_DISC := 24 # world_generator.SPAWN_SEARCH_RADIUS — footprints must stay outside

# --- analysis constants ---
const REACH_BUDGET := 5000 # BFS flood budget for spawn connectivity
const LANDMARK_REACH_RADIUS := 96 # Manhattan disc covering all origin landmarks + detour margin (matches SITE_SCAN_RADIUS)
const LANDMARK_REACH_BUDGET := 19000 # > 18,625 tiles in the radius-96 disc (never truncates inside the disc)
const DUNGEON_REACH_BUDGET := 8000 # bounded greedy best-first expansion cap for distant dungeon entrances (ring <= 512)
const ORTHO_DIRS := [Vector2i.UP, Vector2i.DOWN, Vector2i.LEFT, Vector2i.RIGHT]
const SPAWN_REACH_MIN := 12 # mirrors world_invariants.SPAWN_REACH_MIN
const SPECK_THRESHOLD := 8 # a biome region smaller than this is a salt-and-pepper speck
const LAVA_WINDOWS_MIN := 6 # cross-seed LAVA presence contract: the rare joint tail must appear in at least this many of the audit's 9 seed windows (a cold-climate window may legitimately lack it)
const BST_HIGH := 540 # provisional "strong mon" base-stat-total (re-pin when the spawn fix lands)

const BIOMES := ["WATER", "SAND", "PLAINS", "GRASSLAND", "FOREST", "SAVANNA", "DESERT", "SWAMP", "ROCK", "SNOW", "LAVA"]
# The land biomes (WATER/SAND are the elevation bands and never site a dungeon). The
# retired radial TIER_BY_BIOME depth table is gone with the ring model — biomes carry
# no spatial depth under the climate field (infinite-world slice 2).
const LAND_BIOMES := ["PLAINS", "GRASSLAND", "FOREST", "SAVANNA", "DESERT", "SWAMP", "ROCK", "SNOW", "LAVA"]
# Hard-hostile adjacencies a cohesive world should avoid (the blending fix's target contract).
const HOSTILE_PAIRS := [["SNOW", "LAVA"], ["LAVA", "WATER"], ["DESERT", "SNOW"], ["LAVA", "GRASSLAND"], ["SNOW", "SAVANNA"]]
const EXTREME_BIOMES := ["SNOW", "LAVA"] # the quantization-tail biomes whose reachability is the headline measurement

const SCHEMA := "world-gen-audit/1"


# --- findings builder ---

static func new_findings(seeds: Array, scan_radius: int) -> Dictionary:
	return {
		"schema": SCHEMA, "seeds": seeds.duplicate(), "scan_radius": scan_radius, "tiles_checked": 0,
		"goals": {"cohesion": {"enforcing": {}, "advisory": {}, "metrics": {}},
			"spawns": {"enforcing": {}, "advisory": {}, "metrics": {}},
			"dungeons": {"enforcing": {}, "advisory": {}, "metrics": {}}},
		"enforcing_failures": [], "advisory_findings": [],
	}


# Fold one family's result ({enforcing_failures, advisory, metrics}) into the findings.
static func fold(findings: Dictionary, goal: String, result: Dictionary) -> void:
	var bucket: Dictionary = findings["goals"][goal]
	bucket["enforcing"] = result.get("enforcing", {})
	bucket["metrics"] = result.get("metrics", {})
	for failure in result.get("enforcing_failures", []):
		findings["enforcing_failures"].append("[%s] %s" % [goal, str(failure)])
	for item in result.get("advisory", []):
		var entry: Dictionary = item.duplicate(true)
		entry["goal"] = goal
		findings["advisory_findings"].append(entry)
		bucket["advisory"][str(entry.get("kind", "finding"))] = entry.get("value", null)


static func finalize(findings: Dictionary, tiles_checked: int) -> Dictionary:
	findings["tiles_checked"] = tiles_checked
	findings["ok"] = (findings["enforcing_failures"] as Array).is_empty()
	findings["enforcing_failure_count"] = (findings["enforcing_failures"] as Array).size()
	findings["advisory_count"] = (findings["advisory_findings"] as Array).size()
	return findings


# --- geometry helpers (pure) ---

static func ring_of(pos: Vector2i) -> int:
	return absi(pos.x) + absi(pos.y)


# Manhattan disc of all tiles with |x|+|y| <= radius (a bounded sample window of the infinite plane).
static func disc_positions(radius: int) -> Array:
	var positions: Array = []
	for y in range(-radius, radius + 1):
		var span := radius - absi(y)
		for x in range(-span, span + 1):
			positions.append(Vector2i(x, y))
	return positions


# Unordered biome-pair key for adjacency tabulation (SNOW|LAVA == LAVA|SNOW).
static func pair_key(a: String, b: String) -> String:
	return "%s|%s" % [a, b] if a < b else "%s|%s" % [b, a]


static func is_hostile_pair(a: String, b: String) -> bool:
	for pair in HOSTILE_PAIRS:
		if (pair[0] == a and pair[1] == b) or (pair[0] == b and pair[1] == a):
			return true
	return false


# The 9 probe points of a footprint (center + 4 corners + 4 edge midpoints) — mirrors
# landmarks._fits_on_land's 9-probe sampling through the PUBLIC tile-logic seam.
static func footprint_probes(center: Vector2i, size: Vector2i) -> Array:
	var half := size / 2
	var x0 := center.x - half.x; var x1 := center.x + half.x
	var y0 := center.y - half.y; var y1 := center.y + half.y
	var mx := (x0 + x1) / 2; var my := (y0 + y1) / 2
	return [Vector2i(mx, my), Vector2i(x0, y0), Vector2i(x1, y0), Vector2i(x0, y1), Vector2i(x1, y1),
		Vector2i(mx, y0), Vector2i(mx, y1), Vector2i(x0, my), Vector2i(x1, my)]


# "Land" for footprint siting, read off the public tile-logic results (NOT raw noise): not
# WATER (elevation < -0.30) and not an unwalkable smash-gate. CONSERVATIVE PROXY: the public
# seam cannot distinguish an elevation>0.55 rock CLIFF from a ROCK-biome rock PROP (both are
# walkable=false + requires_field_move="smash", identical texture), so BOTH read as non-land
# here, whereas landmarks._fits_on_land (elevation-only; footprints stamp OVER props) counts
# rock props as land — ROCK site counts are therefore a LOWER BOUND (~12% under on measured
# seeds). Cut-gated blocking props (trees) DO count as land (footprints stamp over them).
static func is_land(logic: Dictionary) -> bool:
	if str(logic.get("biome", "")) == "WATER":
		return false
	if str(logic.get("requires_field_move", "")) == "smash" and not bool(logic.get("walkable", false)):
		return false
	return true


# A footprint FITS at center when >= 7 of its 9 probes are land (the landmarks 7-of-9 rule).
static func footprint_fits(gen, center: Vector2i, size: Vector2i) -> bool:
	var land := 0
	for probe in footprint_probes(center, size):
		if is_land(gen.get_tile_logic(probe)):
			land += 1
	return land >= 7


static func key(pos: Vector2i) -> String:
	return "%d,%d" % [pos.x, pos.y]


# --- reachability helpers (pure, deterministic, NO rng/I/O) ---

# True when a player can traverse `logic`: either directly walkable or clearable/crossable
# via a field move (cut/smash/surf) — including props cleared by `harvest_action_fn`
# (`HarvestResolver.action_for_tile`, e.g. `cactus1.png` in `TREE_PROPS` cuttable via CUT
# even when `biome_defs.gd` leaves `field_move` empty) — when `allow_field_moves` is enabled.
static func is_passable(logic: Dictionary, allow_field_moves: bool, harvest_action_fn: Callable = Callable()) -> bool:
	if bool(logic.get("walkable", false)):
		return true
	if not allow_field_moves:
		return false
	if str(logic.get("requires_field_move", "")) != "":
		return true
	if harvest_action_fn.is_valid():
		var act := str(harvest_action_fn.call(logic))
		return act == "cut" or act == "smash"
	return false


# Classify tile passability: 2 = walkable, 1 = field-move clearable/crossable, 0 = blocked.
static func _tile_pass_class(gen, pos: Vector2i, cache: Dictionary, harvest_action_fn: Callable = Callable()) -> int:
	if cache.has(pos):
		return int(cache[pos])
	var logic: Dictionary = gen.get_tile_logic(pos)
	var cls := 0
	if bool(logic.get("walkable", false)):
		cls = 2
	elif str(logic.get("requires_field_move", "")) != "":
		cls = 1
	elif harvest_action_fn.is_valid():
		var act := str(harvest_action_fn.call(logic))
		if act == "cut" or act == "smash":
			cls = 1
	cache[pos] = cls
	return cls


# Bounded 4-neighbor BFS from `start` over tiles within Manhattan `max_radius` of origin.
# Returns visited set ({Vector2i: true}); deterministic ORTHO_DIRS order, O(1) index queue.
static func flood_reachable(gen, start: Vector2i, max_radius: int, max_tiles: int, allow_field_moves: bool, cache: Dictionary = {}, harvest_action_fn: Callable = Callable()) -> Dictionary:
	var min_cls := 1 if allow_field_moves else 2
	var visited: Dictionary = {}
	if _tile_pass_class(gen, start, cache, harvest_action_fn) < min_cls:
		return visited
	visited[start] = true
	var frontier: Array = [start]
	var head := 0
	while head < frontier.size() and visited.size() < max_tiles:
		var current: Vector2i = frontier[head]
		head += 1
		for dir in ORTHO_DIRS:
			var next: Vector2i = current + (dir as Vector2i)
			if visited.has(next) or ring_of(next) > max_radius:
				continue
			if _tile_pass_class(gen, next, cache, harvest_action_fn) >= min_cls:
				visited[next] = true
				frontier.append(next)
				if visited.size() >= max_tiles:
					break
	return visited


# Bounded greedy best-first search from `start` to `goal` using Manhattan-distance buckets.
# Used for distant destinations (e.g., legendary dungeon entrances out to ring 512) where a
# full radial BFS would touch hundreds of thousands of tiles. Deterministic ORTHO_DIRS order.
static func can_reach_tile(gen, start: Vector2i, goal: Vector2i, allow_field_moves: bool, max_expansions: int, harvest_action_fn: Callable = Callable()) -> bool:
	if not is_passable(gen.get_tile_logic(start), allow_field_moves, harvest_action_fn):
		return false
	if not is_passable(gen.get_tile_logic(goal), allow_field_moves, harvest_action_fn):
		return false
	if start == goal:
		return true
	var visited: Dictionary = {start: true}
	var h0 := absi(start.x - goal.x) + absi(start.y - goal.y)
	var buckets: Dictionary = {h0: [start]}
	var min_h := h0
	var expanded := 0
	while expanded < max_expansions:
		while not buckets.has(min_h) or (buckets[min_h] as Array).is_empty():
			buckets.erase(min_h)
			if buckets.is_empty():
				return false
			min_h = 1 << 30
			for k in buckets.keys():
				if int(k) < min_h:
					min_h = int(k)
		var current: Vector2i = (buckets[min_h] as Array).pop_back()
		expanded += 1
		for dir in ORTHO_DIRS:
			var next: Vector2i = current + (dir as Vector2i)
			if next == goal:
				return true
			if visited.has(next):
				continue
			if is_passable(gen.get_tile_logic(next), allow_field_moves, harvest_action_fn):
				visited[next] = true
				var h := absi(next.x - goal.x) + absi(next.y - goal.y)
				if not buckets.has(h):
					buckets[h] = []
				(buckets[h] as Array).append(next)
				if h < min_h:
					min_h = h
	return false
