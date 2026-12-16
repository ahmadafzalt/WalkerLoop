import os

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://navigator:navigator@localhost:5432/navigator"
)
FRONTEND_ORIGIN = os.environ.get("FRONTEND_ORIGIN", "http://localhost:3000")

# Routing knobs
MIN_DISTANCE_KM = 1.0
MAX_DISTANCE_KM = 20.0
# Edge cost = length * (1 + sum of penalties for what the edge lacks); see
# routing.make_cost_fn. Each penalty is <weight> * <slider> * <deficit 0..1>.
# An edge lacking everything at full sliders costs 1 + 1 + 1 + 3 = 6x its
# length; a shaded, quiet trail always costs exactly its length.
SHADE_PENALTY = 1.0
TRAIL_PENALTY = 1.0
# Shade deficit is 1 - min(1, canopy_pct / CANOPY_FULL_SHADE). canopy_pct is
# the measured canopy fraction of the +-8 m corridor; a path through a
# natural=wood polygon measures 0.79 against Kitchener LiDAR, so 0.8 is
# "as shaded as this region gets" and anything above it is not rewarded more.
CANOPY_FULL_SHADE = 0.8
# crowd_index 1.0 is ~600 pedestrians/day (Silver Lake Bridge on the Laurel
# Trail). Weighted 3x so that, at full sliders, a busy trail (+3) loses to a
# quiet unshaded street (+2): asking to avoid crowds means it.
CROWD_PENALTY = 3.0
# Extra cost per metre where the way back runs beside the way out. The return
# may never reuse an outbound edge, but OSM maps each sidewalk as its own edge,
# so without this many loops come home along the opposite side of the street.
# It is a cost, not a ban: a loop is still found where no other way back exists.
RETRACE_PENALTY = 1.0
# "Beside" = in the same or a neighbouring grid cell of this size, i.e. always
# within 25 m and never beyond 50 m. Wide enough for both sidewalks of an
# arterial, narrow enough that the next street over does not count.
RETRACE_CELL_M = 25.0
# Turnaround candidates are nodes whose outbound leg (the preference-weighted
# path, measured in walking metres) falls in this band around target / 2.
TURNAROUND_BAND = (0.75, 1.25)
# A dead-end start is walked out and back; that round trip may use at most
# this share of the requested distance.
MAX_STUB_FRACTION = 0.3
# Smallest 2-edge-connected component (in nodes) treated as loopable network;
# parking rings and roundabouts hanging off a bridge fall below this.
MIN_LOOP_COMPONENT = 200
# The search graph is limited to nodes within this share of the target distance.
SEARCH_RADIUS_FACTOR = 0.8
SECTORS = 8               # compass sectors used to spread candidate turnarounds
# The turnaround band is cut into this many equal outbound-length bins per
# sector; each (sector, bin) contributes the node whose preference-weighted
# outbound path has the lowest cost per metre. Fixed bins keep the candidate
# pool stable as sliders move (a good loop cannot silently drop out), while
# the pick inside each bin follows the sliders onto trail / shaded corridors.
DISTANCE_BINS = 5
MAX_CANDIDATES = 40        # = SECTORS * DISTANCE_BINS; the outbound legs are free
# Loop selection: score = cost / len + DISTANCE_PENALTY * err^2 with
# err = |len - target| / target. Quadratic: a 5 % miss costs 0.025, 10 %
# costs 0.1 (about the cost gap between an average and a good loop), 20 %
# costs 0.4, and anything beyond MAX_DISTANCE_ERROR is discarded.
DISTANCE_PENALTY = 10.0
MAX_DISTANCE_ERROR = 0.30
# When no preference-picked turnaround closes a loop (sparse fringe networks),
# a second pass uses distance-picked turnarounds and this looser tolerance.
FALLBACK_DISTANCE_ERROR = 0.50
