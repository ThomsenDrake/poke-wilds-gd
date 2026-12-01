extends RefCounted

# World-generation AUDIT family — DUNGEONS (spec: world-depth.md § Landmarks /
# § Legendaries; the successor infinite-world.md lands in slice 5). Pure measurement of biome SITE availability, spawn-disc
# exclusion and spawn/landmark reachability. NO rng, NO I/O: a pure deterministic function
# of a live WorldGenerator `gen` (setup(seed)) + the int `seed` (chain frozen at origin —
# the seamless infinite plane retired chaining).
#
# TIER RULE: only structural invariants that HOLD TODAY ride `enforcing_failures` (red on
# regression): the dungeon-map invariants (hand-authored const maps make them structural —
# flood-fill spawn->chamber/spawn->exit, exactly one spawn/exit/chamber, no orphan walkable
# cells, nonempty catalog-present/battle-viable nonlegendary scopes) + the per-seed entrance
# presence/distinctness, and
# the spawn flood reaching a minimum region. Every gap that needs a FUTURE fix
# rides `advisory` and NEVER gates: spawn-disc intrusion and the gen-time landmark
# reachability gate (spec §19(c), unimplemented). (Infinite-world slice 2: LAVA now
# GENERATES under the climate field, so the LAVA-site and legendary NO_ANCHOR gaps
# closed — both stay measured as advisories so a threshold regression re-opens them LOUDLY.)

const WorldGenAudit := preload("res://scripts/domain/world_gen_audit.gd")
const ContentScatter := preload("res://scripts/domain/content_scatter.gd") # the chunk rolls (slice 3)
const LandmarkScatter := preload("res://scripts/domain/landmark_scatter.gd") # the scattered-instance derivation (slice 3)
const Landmarks := preload("res://scripts/domain/landmarks.gd")
const LegendaryPlacement := preload("res://scripts/domain/legendary_placement.gd")
const DungeonMaps := preload("res://scripts/domain/dungeon_maps.gd") # the enforcing map-invariant lane (legendary-dungeon slice)


# --- public entry -----------------------------------------------------------------
static func audit(gen, seed: int, species: Dictionary, is_viable: Callable, harvest_action_fn: Callable = Callable()) -> Dictionary:
	var enforcing: Dictionary = {}
	var failures: Array = []
	var advisory: Array = []

	# (1) ADVISORY site availability: stride-scan the audit window for a representative footprint
	# (RUINS_SIZE) per land biome. LAVA generates under the climate field (slice 2), so the
	# LAVA-site count is now expected nonzero-but-rare; a zero count re-flags the gap LOUDLY.
	var site_size: Vector2i = Landmarks.RUINS_SIZE
	var sites := _site_scan(gen, site_size)
	advisory.append({"kind": "site_availability", "value": sites.duplicate(),
		"detail": "Audit-window centers (stride %d) whose biome fits a %dx%d dungeon footprint (conservative: ROCK counts rock props as non-land, so ROCK is a lower bound — see WorldGenAudit.is_land)." % [WorldGenAudit.SITE_SCAN_STRIDE, site_size.x, site_size.y]})
	if int(sites.get("LAVA", 0)) == 0:
		advisory.append({"kind": "lava_site_gap", "value": 0,
			"detail": "zero LAVA-dungeon sites in the window — the climate field should make LAVA generate (a threshold/frequency regression re-opened the retired radial gap)."})

	# Landmarks placed in this world (all three host; chain frozen at origin).
	var landmarks := Landmarks.landmarks_in_world(seed, Vector2i.ZERO)

	# (2) ADVISORY legendary anchors: species whose reach box lacks an affinity pocket
	# resolve NO_ANCHOR (under the climate field the SNOW three always resolve and the
	# LAVA four resolve on most seeds; a nonempty list flags an anchor-scan regression).
	var legend := _legendary_anchors(seed)
	advisory.append({"kind": "legendary_no_anchor", "value": legend["no_anchor"],
		"detail": "Legendary species resolving NO_ANCHOR on this seed (the reach box lacks an affinity pocket; rare under the climate field)."})

	# (1b) ADVISORY content density (infinite-world slice 3): the chunk-hash scattering,
	# measured over the chunks whose centers sit BEYOND the origin core out to ring ~512 —
	# scattered landmark instances. (The legendary-lair and dungeon-site measurements are
	# RETIRED with the lairs/site predicates — the legendary-dungeon slice replaces them.)
	advisory.append({"kind": "content_density", "value": _content_density(seed),
		"detail": "Scattered landmarks across the beyond-core chunk sample (the infinite plane's landmark content rate)."})

	# (4) ADVISORY spawn_disc_exclusion: a landmark footprint CAN intrude within SPAWN_DISC of
	# origin (measured: the ring-34 Ruins reach manhattan <=24 on some seeds — its footprint's
	# inner edge lands inside the spawn disc). This is a placement gap for the dungeon-placement
	# fix slice (add a gen-time spawn-disc exclusion); NOT gated today (the world does not yet
	# guarantee it). The count stays in `enforcing` as an informational metric.
	var in_disc := 0
	for landmark in landmarks:
		var footprint: Rect2i = landmark.get("footprint", Rect2i())
		if _footprint_touches_disc(footprint, WorldGenAudit.SPAWN_DISC):
			in_disc += 1
	enforcing["footprints_in_spawn_disc"] = in_disc
	if in_disc > 0:
		advisory.append({"kind": "spawn_disc_intrusion", "value": in_disc,
			"detail": "%d landmark footprint(s) intrude within manhattan %d of origin on this seed (spawn-disc exclusion is not guaranteed by world gen — the dungeon slice adds a placement-time gate)." % [in_disc, WorldGenAudit.SPAWN_DISC]})

	# (5) ENFORCE dungeon maps (legendary-dungeon slice): the seven hand-authored const maps
	# are STRUCTURAL — every DungeonMaps.validate_all() issue gates (ragged/unknown chars,
	# exactly one spawn/exit/chamber, flood-fill spawn->chamber + spawn->exit, no orphan
	# walkable cells, and nonempty catalog-present/battle-viable nonlegendary scopes).
	# Plus the per-seed ENTRANCE lane:
	# every anchored species' entrance serves its warp cell through the resolver (presence)
	# and no two entrances share a warp tile (distinctness — the sibling-exclusion chain).
	var map_issues: Dictionary = DungeonMaps.validate_all()
	var scope_issues: Dictionary = DungeonMaps.DungeonLayouts.validate_encounter_scopes(species, is_viable)
	var maps_clean := 0
	for dungeon_id in DungeonMaps.DUNGEON_IDS: # the pinned roster order (never dict iteration)
		var issues: Array = (map_issues.get(dungeon_id, ["missing from validate_all()"]) as Array).duplicate()
		issues.append_array(scope_issues.get(dungeon_id, ["missing from validate_encounter_scopes()"]))
		if issues.is_empty():
			maps_clean += 1
			continue
		for issue in issues:
			failures.append("dungeon_map: %s: %s" % [dungeon_id, str(issue)])
	enforcing["dungeon_maps_valid"] = maps_clean
	var entrance_warps: Dictionary = {}
	for entrance in DungeonMaps.entrances_for_world(seed):
		var warp_tile: Vector2i = entrance["warp_tile"]
		var species_id := str(entrance["species_id"])
		if entrance_warps.has(warp_tile):
			failures.append("dungeon_entrance: %s shares its warp tile %s with %s" % [species_id, str(warp_tile), str(entrance_warps[warp_tile])])
		entrance_warps[warp_tile] = species_id
		var cell: Dictionary = DungeonMaps.entrance_cell_for(seed, warp_tile)
		if not bool(cell.get("warp", false)) or str(cell.get("dungeon_id", "")) != str(entrance["dungeon_id"]):
			failures.append("dungeon_entrance: %s anchor %s does not resolve to its own warp cell (facade overlap swallowed it)" % [species_id, str(warp_tile)])
	enforcing["dungeon_entrances"] = entrance_warps.size()

	# (6) ENFORCE spawn_reach: the spawn flood reaches a minimum walkable region.
	var spawn: Vector2i = gen.find_walkable_spawn(seed)
	var reachable := int(gen.reachable_walkable_count(spawn, WorldGenAudit.REACH_BUDGET))
	enforcing["spawn_reachable"] = reachable
	if reachable < WorldGenAudit.SPAWN_REACH_MIN:
		failures.append("spawn_reach: spawn flood reached %d walkable tiles (< %d)" % [reachable, WorldGenAudit.SPAWN_REACH_MIN])

	# (7) LANDMARK & DUNGEON-ENTRANCE REACHABILITY: flood-fill from spawn with the live-equivalent
	# overworld resolver (origin landmarks + scattered landmarks + dungeon entrance facades) and
	# live HarvestResolver cut/smash passability (so props like savanna cactus1.png in TREE_PROPS
	# match live GameRuntime.harvest_tile).
	# - Origin landmarks: classified per-instance as "reachable" (on foot), "field_move_only"
	#   (requires cut/smash/surf), or "unreachable" (blocked even with all field moves). Unreachable
	#   origin landmarks are ENFORCING (27/27 hold across the 9 audit seeds today); field_move_only
	#   instances ride the advisory tier (6/27 today).
	# - Dungeon entrances: ENFORCING — every anchored entrance warp tile must be reachable from
	#   spawn (on foot or via field moves); 45/45 hold across the audit seeds today.
	var reach_gen = _make_reach_generator(gen, seed)
	var reach_spawn: Vector2i = reach_gen.find_walkable_spawn(seed)
	var landmark_reach := _audit_landmark_reachability(reach_gen, reach_spawn, landmarks, harvest_action_fn)
	advisory.append({"kind": "landmark_reachability", "value": landmark_reach["verdicts"],
		"detail": "Flood-fill reachability from spawn to each origin landmark (reachable = on foot; field_move_only = requires cut/smash/surf; unreachable = blocked even with all field moves)."})
	var fm_only_keys: Array = landmark_reach["field_move_only"]
	if not fm_only_keys.is_empty():
		var fm_only_tagged: Array = []
		for k in fm_only_keys:
			fm_only_tagged.append("seed %d: %s" % [seed, str(k)])
		advisory.append({"kind": "landmark_field_move_only", "value": fm_only_tagged, "merge": "union",
			"detail": "Origin landmark(s) reachable from spawn only with field moves (cut/smash/surf)."})
	var unreachable_keys: Array = landmark_reach["unreachable"]
	enforcing["landmarks_unreachable"] = unreachable_keys.size()
	if not unreachable_keys.is_empty():
		var unreachable_tagged: Array = []
		for k in unreachable_keys:
			unreachable_tagged.append("seed %d: %s" % [seed, str(k)])
			failures.append("landmark_reach: %s is unreachable from spawn %s even with field moves" % [str(k), str(reach_spawn)])
		advisory.append({"kind": "landmark_unreachable", "value": unreachable_tagged, "merge": "union",
			"detail": "Origin landmark(s) unreachable from spawn even with all field moves (e.g., impassable non-field-move prop sealing the sole entry)."})

	var dungeon_unreachable := _audit_dungeon_entrance_reachability(reach_gen, reach_spawn, DungeonMaps.entrances_for_world(seed), failures, harvest_action_fn)
	enforcing["dungeon_entrances_unreachable"] = dungeon_unreachable.size()

	var metrics := {
		"landmarks_placed": landmarks.size(),
		"landmarks_field_move_only": fm_only_keys.size(),
		"landmarks_unreachable": unreachable_keys.size(),
		"dungeon_entrances_unreachable": dungeon_unreachable.size(),
		"legendaries_anchored": int(legend["anchored"]),
		"legendaries_no_anchor": (legend["no_anchor"] as Array).size(),
	}
	return {"enforcing": enforcing, "enforcing_failures": failures, "advisory": advisory, "metrics": metrics}


# --- helpers (pure) ---------------------------------------------------------------

# The beyond-core chunk sample for the density metric: chunk centers with Manhattan ring in
# (ORIGIN_CORE_RADIUS, 512] — bounded, never the plane.
static func _content_density(seed: int) -> Dictionary:
	var landmarks_found: Array = []
	var chunks_sampled := 0
	for cy in range(-8, 9):
		for cx in range(-8, 9):
			var chunk := Vector2i(cx, cy)
			var ring := ContentScatter.ring_of(ContentScatter.chunk_center(chunk))
			if ring <= ContentScatter.ORIGIN_CORE_RADIUS or ring > 512:
				continue
			chunks_sampled += 1
			var instance := LandmarkScatter.instance_for_chunk(seed, chunk)
			if not instance.is_empty():
				landmarks_found.append(str(instance.get("instance_key", "")))
	return {"chunks": chunks_sampled, "landmarks": landmarks_found.size(), "landmark_keys": landmarks_found}


# The land biomes: WATER/SAND are the elevation bands and never site a dungeon.
static func _land_biomes() -> Array:
	return WorldGenAudit.LAND_BIOMES.duplicate()


# Stride-scan the playable disc (manhattan < SITE_SCAN_RADIUS): count centers per land biome whose
# biome matches AND whose representative footprint fits (>=7 of 9 probes land). Bounded by the stride.
static func _site_scan(gen, size: Vector2i) -> Dictionary:
	var counts := {}
	for biome in _land_biomes():
		counts[biome] = 0
	var radius := WorldGenAudit.SITE_SCAN_RADIUS
	var stride := WorldGenAudit.SITE_SCAN_STRIDE
	var y := -(radius - 1)
	while y < radius:
		var span := (radius - 1) - absi(y)
		var x := -span
		while x <= span:
			var center := Vector2i(x, y)
			var biome := str(gen.get_tile_logic(center).get("biome", ""))
			if counts.has(biome) and WorldGenAudit.footprint_fits(gen, center, size):
				counts[biome] = int(counts[biome]) + 1
			x += stride
		y += stride
	return counts


# True when any tile of the footprint rect lies within `radius` manhattan of origin (ring <= radius).
static func _footprint_touches_disc(footprint: Rect2i, radius: int) -> bool:
	for tile in _footprint_tiles(footprint):
		if WorldGenAudit.ring_of(tile) <= radius:
			return true
	return false


# Enumerate every tile of a footprint rect (bounded: footprints are <= 15x11).
static func _footprint_tiles(footprint: Rect2i) -> Array:
	var tiles: Array = []
	var x0 := footprint.position.x
	var y0 := footprint.position.y
	for y in range(y0, y0 + footprint.size.y):
		for x in range(x0, x0 + footprint.size.x):
			tiles.append(Vector2i(x, y))
	return tiles


# Legendary anchor outcomes on the infinite plane (chain frozen at origin): the anchored
# count + the NO_ANCHOR set (a species resolves NO_ANCHOR when its reach box lacks an
# affinity pocket — the SNOW three always anchor; the LAVA four anchor on most seeds).
static func _legendary_anchors(seed: int) -> Dictionary:
	var no_anchor: Array = []
	var anchored := 0
	for species in LegendaryPlacement.LEGENDARY_IDS:
		var anchor := LegendaryPlacement.anchor_for(seed, Vector2i.ZERO, str(species))
		if anchor == LegendaryPlacement.NO_ANCHOR:
			no_anchor.append(str(species))
			continue
		anchored += 1
	return {"no_anchor": no_anchor, "anchored": anchored}


# Build a fresh WorldGenerator wired with the live-equivalent overworld resolver (origin
# landmarks + scattered landmarks + dungeon entrance facades) so reachability checks see
# landmark walls/openings and entrance facades without perturbing bare-terrain scans.
static func _make_reach_generator(gen, seed: int):
	var reach_gen = gen.get_script().new()
	reach_gen.setup(seed)
	reach_gen.landmark_resolver = func(map_pos: Vector2i, base_logic: Dictionary) -> Dictionary:
		var logic: Dictionary = Landmarks.tile_logic_for(seed, Vector2i.ZERO, map_pos, base_logic)
		logic = LandmarkScatter.tile_logic_for_window(seed, map_pos, logic)
		var cell: Dictionary = DungeonMaps.entrance_cell_for(seed, map_pos)
		if cell.is_empty():
			return logic
		var out := logic.duplicate()
		out["walkable"] = bool(cell["walkable"])
		out["requires_field_move"] = ""
		out["prop_path"] = ""
		return out
	return reach_gen


# Flood-fill from `spawn` to every origin landmark's walkable footprint tiles. Runs the
# walkable-only BFS first; runs the field-move-assisted BFS only when at least one landmark
# was blocked on foot.
static func _audit_landmark_reachability(reach_gen, spawn: Vector2i, landmarks: Array, harvest_action_fn: Callable = Callable()) -> Dictionary:
	var tile_cache: Dictionary = {}
	var vis_walk := WorldGenAudit.flood_reachable(
		reach_gen, spawn, WorldGenAudit.LANDMARK_REACH_RADIUS, WorldGenAudit.LANDMARK_REACH_BUDGET, false, tile_cache, harvest_action_fn
	)
	var verdicts := {}
	var pending: Array = []
	for landmark in landmarks:
		var fp: Rect2i = landmark.get("footprint", Rect2i())
		var ikey := ContentScatter.instance_key(str(landmark.get("landmark_id", "")), fp.position + fp.size / 2)
		if _footprint_reached(reach_gen, vis_walk, fp):
			verdicts[ikey] = "reachable"
		else:
			pending.append([ikey, fp])
	var fm_only: Array = []
	var unreachable: Array = []
	if not pending.is_empty():
		var vis_fm := WorldGenAudit.flood_reachable(
			reach_gen, spawn, WorldGenAudit.LANDMARK_REACH_RADIUS, WorldGenAudit.LANDMARK_REACH_BUDGET, true, tile_cache, harvest_action_fn
		)
		for entry in pending:
			var ikey := str(entry[0])
			var fp: Rect2i = entry[1]
			if _footprint_reached(reach_gen, vis_fm, fp):
				verdicts[ikey] = "field_move_only"
				fm_only.append(ikey)
			else:
				verdicts[ikey] = "unreachable"
				unreachable.append(ikey)
	return {"verdicts": verdicts, "field_move_only": fm_only, "unreachable": unreachable}


# True when `visited` reaches any walkable tile inside `footprint` (a landmark's walls are
# non-walkable, so reaching a walkable interior/entry tile proves the player can enter it).
static func _footprint_reached(reach_gen, visited: Dictionary, footprint: Rect2i) -> bool:
	for tile in _footprint_tiles(footprint):
		if visited.has(tile) and bool(reach_gen.get_tile_logic(tile).get("walkable", false)):
			return true
	return false


# Verify every anchored dungeon entrance's warp tile is reachable from `spawn` (on foot or
# with field moves). Appends enforcing failures for any entrance unreachable even with field moves.
static func _audit_dungeon_entrance_reachability(reach_gen, spawn: Vector2i, entrances: Array, failures: Array, harvest_action_fn: Callable = Callable()) -> Array:
	var unreachable: Array = []
	for entrance in entrances:
		var warp_tile: Vector2i = entrance["warp_tile"]
		var species_id := str(entrance["species_id"])
		var reached := WorldGenAudit.can_reach_tile(reach_gen, spawn, warp_tile, false, WorldGenAudit.DUNGEON_REACH_BUDGET, harvest_action_fn)
		if not reached:
			reached = WorldGenAudit.can_reach_tile(reach_gen, spawn, warp_tile, true, WorldGenAudit.DUNGEON_REACH_BUDGET, harvest_action_fn)
		if not reached:
			unreachable.append("%s@%d,%d" % [species_id, warp_tile.x, warp_tile.y])
			failures.append("dungeon_entrance_reach: %s entrance warp %s is unreachable from spawn %s even with field moves" % [species_id, str(warp_tile), str(spawn)])
	return unreachable
