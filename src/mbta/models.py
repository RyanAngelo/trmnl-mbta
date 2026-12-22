from datetime import time
from typing import List, Optional
from pydantic import BaseModel, Field, field_validator, model_validator

from src.mbta.constants import VALID_ROUTE_PATTERN

# Lines the commute display supports: one track with no branches
COMMUTE_ROUTES = ("Orange", "Blue", "Green-B", "Green-C", "Green-D", "Green-E")

class CommuteView(BaseModel):
    """One trip to show on the commute display"""
    station: str
    toward: str  # Any stop further along in your direction, usually the end of the line
    walk_minutes: int = Field(default=0, ge=0, le=120)  # 0 hides the "leave by" times
    start: time = time(3)  # Time of day this view takes over

class RouteConfig(BaseModel):
    """Configuration model for a single route"""
    route_id: str
    stops: List[str] = []  # Stop names to show, in order; empty shows the route's first 12

    views: List[CommuteView] = []  # Shows the commute display instead of the stop board

    @model_validator(mode="after")
    def validate_views(self):
        if self.views and self.route_id not in COMMUTE_ROUTES:
            raise ValueError(f"views only work with these routes: {', '.join(COMMUTE_ROUTES)}")
        for view in self.views:
            if view.station.casefold() == view.toward.casefold():
                raise ValueError("A view's station and toward must be different stops")
        return self

    @field_validator("route_id")
    @classmethod
    def validate_route_id(cls, v):
        """Validate route_id format"""
        if not VALID_ROUTE_PATTERN.match(v):
            raise ValueError("Invalid route_id format")
        return v

class Prediction(BaseModel):
    """Schedule prediction model"""
    route_id: str
    stop_id: str
    arrival_time: Optional[str]
    departure_time: Optional[str]
    direction_id: int
    status: Optional[str] 
