"""Adaptive polling intervals for backend telemetry collection."""

from __future__ import annotations
import time
from dataclasses import dataclass
from typing import Optional


@dataclass
class BackendIntervals:
    """Adaptive polling intervals for backend telemetry."""
    health_interval: float = 15.0        # Idle health check interval (seconds)
    active_health_interval: float = 2.0  # Active health check interval (seconds)
    idle_graph_interval: float = 5.0     # Idle graph update interval (seconds)
    graph_interval: float = 1.0          # Active graph update interval (seconds)
    
    # Internal state
    _last_health_check: dict[str, float] = None
    _last_graph_update: dict[str, float] = None
    _is_active: bool = False
    
    def __post_init__(self):
        self._last_health_check = {}
        self._last_graph_update = {}
    
    def health_interval(self, key: str) -> float:
        """Get the appropriate health check interval for an endpoint."""
        if self._is_active:
            return self.active_health_interval
        return self.health_interval
    
    def graph_interval(self, key: str) -> float:
        """Get the appropriate graph update interval for an endpoint."""
        if self._is_active:
            return self.graph_interval
        return self.idle_graph_interval
    
    def should_poll_health(self, key: str, now: float) -> bool:
        """Check if it's time to poll health for an endpoint."""
        last = self._last_health_check.get(key, 0)
        interval = self.health_interval(key)
        return (now - last) >= interval
    
    def should_poll_graph(self, key: str, now: float) -> bool:
        """Check if it's time to update graph for an endpoint."""
        last = self._last_graph_update.get(key, 0)
        interval = self.graph_interval(key)
        return (now - last) >= interval
    
    def mark_health_polled(self, key: str, now: float):
        """Mark that health was polled for an endpoint."""
        self._last_health_check[key] = now
    
    def mark_graph_updated(self, key: str, now: float):
        """Mark that graph was updated for an endpoint."""
        self._last_graph_update[key] = now
    
    def set_active(self, active: bool):
        """Set the active state and reset timers if transitioning."""
        if active != self._is_active:
            self._is_active = active
            # Reset timers on transition to avoid immediate polls
            now = time.time()
            for key in self._last_health_check:
                self._last_health_check[key] = now
            for key in self._last_graph_update:
                self._last_graph_update[key] = now
    
    @property
    def is_active(self) -> bool:
        return self._is_active