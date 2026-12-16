import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine

from . import config
from .graph import RouteGraph
from .routing import RoutingError, build_loop
from .schemas import HealthResponse, LoopRequest

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
LOG = logging.getLogger("navigator")


def _load_graph(app: FastAPI) -> bool:
    """Load the graph from PostGIS. On failure the current graph stays in use."""
    try:
        graph = RouteGraph.load(app.state.engine)
    except Exception as exc:  # database not ready or tables missing
        LOG.warning("graph load failed: %s", exc)
        return False
    if not graph.is_ready:
        LOG.warning("graph has no edges; run scripts/etl_pipeline.py then POST /api/graph/reload")
    app.state.graph = graph
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.engine = create_engine(config.DATABASE_URL, pool_pre_ping=True)
    app.state.reload_lock = threading.Lock()
    app.state.graph = None
    await run_in_threadpool(_load_graph, app)
    yield
    app.state.engine.dispose()


app = FastAPI(
    title="KW Micro-Climate Navigator API",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[config.FRONTEND_ORIGIN, "http://127.0.0.1:3000"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


async def _graph_or_503(request: Request) -> RouteGraph:
    """Return the loaded graph, lazily (re)loading it from PostGIS if it is empty.

    Covers the case where the ETL finished after the API started: the first
    routing request pulls the graph in instead of failing until a manual reload.
    """
    graph: RouteGraph | None = request.app.state.graph
    if graph is None or not graph.is_ready:
        lock: threading.Lock = request.app.state.reload_lock
        if lock.acquire(blocking=False):
            try:
                await run_in_threadpool(_load_graph, request.app)
            finally:
                lock.release()
        graph = request.app.state.graph
    if graph is None or not graph.is_ready:
        raise HTTPException(
            status_code=503,
            detail=(
                "Routing graph is empty. Run `docker compose --profile etl run --rm etl` "
                "to load the Kitchener-Waterloo network, then try again."
            ),
        )
    return graph


@app.get("/api/health", response_model=HealthResponse)
def health(request: Request) -> HealthResponse:
    graph: RouteGraph | None = request.app.state.graph
    loaded = graph is not None and graph.is_ready
    return HealthResponse(
        status="ok" if loaded else "waiting_for_data",
        graph_loaded=loaded,
        nodes=graph.G.number_of_nodes() if graph else 0,
        edges=graph.G.number_of_edges() if graph else 0,
    )


@app.post("/api/graph/reload", response_model=HealthResponse)
async def reload_graph(request: Request) -> HealthResponse:
    lock: threading.Lock = request.app.state.reload_lock
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Reload already in progress")
    try:
        loaded = await run_in_threadpool(_load_graph, request.app)
    finally:
        lock.release()
    if not loaded:
        raise HTTPException(
            status_code=503,
            detail="Could not read the graph from the database; the previous graph (if any) is still in use.",
        )
    return health(request)


@app.post("/api/route/loop")
async def route_loop(body: LoopRequest, request: Request) -> JSONResponse:
    graph = await _graph_or_503(request)
    try:
        fc = await run_in_threadpool(
            build_loop,
            graph,
            body.start_lat,
            body.start_lon,
            body.target_distance_km,
            body.shade_preference,
            body.trail_preference,
            body.crowd_preference,
        )
    except RoutingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(fc)
