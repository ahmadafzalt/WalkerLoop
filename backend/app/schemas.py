from pydantic import BaseModel, Field, field_validator

from .config import MAX_DISTANCE_KM, MIN_DISTANCE_KM


class LoopRequest(BaseModel):
    start_lat: float = Field(..., ge=-90, le=90, description="Latitude of the start/end pin")
    start_lon: float = Field(..., ge=-180, le=180, description="Longitude of the start/end pin")
    target_distance_km: float = Field(5.0, description="Desired loop length in km")
    shade_preference: float = Field(0.5, ge=0, le=1, description="0 = ignore canopy, 1 = maximise shade")
    trail_preference: float = Field(0.5, ge=0, le=1, description="0 = ignore trails, 1 = maximise trails")
    crowd_preference: float = Field(0.0, ge=0, le=1, description="0 = ignore counters, 1 = avoid busy segments")

    @field_validator("target_distance_km")
    @classmethod
    def clamp_distance(cls, v: float) -> float:
        return min(max(float(v), MIN_DISTANCE_KM), MAX_DISTANCE_KM)


class HealthResponse(BaseModel):
    status: str
    graph_loaded: bool
    nodes: int
    edges: int
