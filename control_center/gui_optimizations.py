"""GUI optimizations for reduced idle resource consumption."""

from __future__ import annotations
from dataclasses import dataclass
from typing import Any
import hashlib
import json
import time
from PySide6 import QtCore as C, QtWidgets as W


class GraphViewOptimized(W.QWidget):
    """Optimized GraphView with visibility-aware refresh - QWidget wrapper."""

    # Refresh intervals
    IDLE_REFRESH_MS = 5000      # 5 seconds when idle
    ACTIVE_REFRESH_MS = 1000    # 1 second when active

    def __init__(self, graph_view):
        super().__init__()
        self.graph_view = graph_view
        self._last_data_hash = None
        self._visible = True
        self.render_count = 0
        self._last_snapshot = None

        # Layout with the wrapped graph view
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(graph_view)

        self._timer = C.QTimer(self)
        self._timer.timeout.connect(self._conditional_refresh)
        self._refresh_interval = self.IDLE_REFRESH_MS
        self._timer.start(self._refresh_interval)

    def set_visible(self, visible: bool):
        """Update visibility and adjust refresh rate."""
        self._visible = visible
        if visible:
            self._timer.start(self._refresh_interval)
        else:
            self._timer.stop()

    def set_active(self, active: bool):
        """Adjust refresh rate based on activity."""
        interval = self.ACTIVE_REFRESH_MS if active else self.IDLE_REFRESH_MS
        if self._refresh_interval != interval:
            self._refresh_interval = interval
            if self._visible:
                self._timer.start(interval)

    def _conditional_refresh(self):
        """Only refresh if visible and data changed."""
        if not self._visible:
            return

        # Check if data actually changed
        current_hash = self._compute_data_hash()
        if current_hash == self._last_data_hash:
            return  # No change, skip refresh

        self._last_data_hash = current_hash
        self._perform_refresh()

    def _compute_data_hash(self) -> int:
        """Compute hash of current graph data from the last snapshot.

        Hashes the samples array which contains the actual telemetry data
        used for rendering graphs (engagement, rates, context, hardware metrics).
        """
        if self._last_snapshot is None:
            return 0

        samples = self._last_snapshot.get('samples', [])
        if not samples:
            return 0

        # Create a deterministic hash from the sample data
        # Include timestamp, endpoint, engagement, rate, context, cpu, gpu
        hash_data = []
        for sample in samples:
            # Only include fields that affect visual rendering
            hash_data.append((
                sample.get('ts', 0),
                sample.get('endpoint', ''),
                sample.get('engagement'),
                sample.get('rate'),
                sample.get('context'),
                sample.get('cpu'),
                sample.get('gpu'),
                sample.get('duration'),
            ))

        # Use JSON serialization for deterministic hashing
        try:
            data_str = json.dumps(hash_data, sort_keys=True, separators=(',', ':'))
            return int(hashlib.sha256(data_str.encode()).hexdigest()[:16], 16)
        except (TypeError, ValueError):
            # Fallback: hash the string representation
            return hash(str(hash_data))

    def _perform_refresh(self):
        """Perform the actual graph refresh."""
        if hasattr(self.graph_view, 'refresh') and self._last_snapshot is not None:
            self.graph_view.refresh(self._last_snapshot)
            self.render_count += 1

    def refresh(self, snapshot):
        """Public refresh method called by controller."""
        self._last_snapshot = snapshot
        self._last_data_hash = None  # Force refresh on explicit call
        self._perform_refresh()

    def __getattr__(self, name):
        """Delegate attribute access to wrapped graph_view."""
        return getattr(self.graph_view, name)

    def isVisible(self):
        """Delegate to wrapped graph view."""
        return self.graph_view.isVisible()

    # Delegate other QWidget methods to wrapped view
    def showEvent(self, event):
        self.set_visible(True)
        super().showEvent(event)

    def hideEvent(self, event):
        self.set_visible(False)
        super().hideEvent(event)


class StatusViewOptimized(W.QWidget):
    """Optimized StatusView with dirty-field tracking - QWidget wrapper."""

    def __init__(self, status_view):
        super().__init__()
        self.status_view = status_view
        self._last_snapshot = {}

        # Layout with the wrapped status view
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(status_view)

    def __getattr__(self, name):
        """Delegate attribute access to wrapped status_view."""
        return getattr(self.status_view, name)

    def refresh(self, snapshot: dict):
        """Only update changed fields by delegating to card update methods."""
        for key, ep in snapshot.get('endpoints', {}).items():
            if key not in self.status_view.rows:
                continue

            row = self.status_view.rows[key]
            # Check if the card has an update_from_snapshot method (new card-based layout)
            card = row.get('card')
            if card and hasattr(card, 'update_from_snapshot'):
                # New card-based layout - delegate to card's update method
                card.update_from_snapshot(ep)
                continue

            # Legacy row-based layout (fallback for tests)
            row = self.status_view.rows[key]
            if 'name' in row:
                self._update_if_changed(row['name'], ep.get('name'), f'name_{key}')
            if 'model' in row:
                model = ep.get('model', '—')
                backend = ep.get('backend', '—')
                self._update_if_changed(row['model'], f"{model} · {backend}", f'model_{key}')

            # Telemetry line - only update if changed
            telemetry = f"{ep.get('activity','—')}  ·  {self._fmt_value(ep.get('rate'),' tok/s')}  ·  ctx {self._fmt_value(ep.get('context'))} / {self._fmt_value(ep.get('capacity'))}"
            if 'telemetry' in row:
                self._update_if_changed(row['telemetry'], telemetry, f'telemetry_{key}')

            # Progress bar - only update if changed
            cap = ep.get('capacity')
            used = ep.get('context')
            known = used is not None and bool(cap)
            progress_value = int(1000 * max(0, min(1, used/cap))) if known else 0
            if 'bar' in row:
                self._update_progress_if_changed(row['bar'], progress_value, known, key)

    def _update_if_changed(self, widget, new_value, key: str):
        """Update widget only if value changed."""
        if self._last_snapshot.get(key) != new_value:
            widget.setText(str(new_value))
            self._last_snapshot[key] = new_value

    def _update_progress_if_changed(self, bar, value: int, known: bool, key: str):
        """Update progress bar only if value changed."""
        last_key = f'progress_value_{key}'
        last_known_key = f'progress_known_{key}'

        if self._last_snapshot.get(last_key) != value or self._last_snapshot.get(last_known_key) != known:
            bar.setValue(value)
            bar.setVisible(known)
            self._last_snapshot[last_key] = value
            self._last_snapshot[last_known_key] = known

    def isVisible(self):
        """Delegate to wrapped status view."""
        return self.status_view.isVisible()

    def _fmt_value(self, v, suffix=''):
        """Format value for display."""
        return '—' if v is None else (f'{v:.1f}' if isinstance(v, float) else str(v)) + suffix

    def showEvent(self, event):
        super().showEvent(event)

    def hideEvent(self, event):
        super().hideEvent(event)


def value(v, suffix=''):
    """Format value for display."""
    return '—' if v is None else (f'{v:.1f}' if isinstance(v, float) else str(v)) + suffix