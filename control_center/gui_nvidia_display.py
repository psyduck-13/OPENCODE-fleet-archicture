"""
gui_nvidia_display.py – NVIDIA display helpers for StatusView.

Provides the NVIDIADisplay class that renders the NVIDIA model name,
authentication status, and live metrics (request_count, latency_ms,
token_usage, rate_limit_remaining) inside a StatusView.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any


@dataclass
class NVIDIAStatusView:
    """
    Lightweight view object used by StatusView to display NVIDIA
    supervisor information and live metrics.
    """

    model_name: str = ""
    auth_status: str = "disconnected"
    request_count: int = 0
    latency_ms: float = 0.0
    token_usage: int = 0
    rate_limit_remaining: int = 0
    supervisor: str = "NVIDIA Nemotron 3 Ultra"

    def to_dict(self) -> dict[str, Any]:
        """Serialize the view for JSON transport or logging."""
        return {
            "model_name": self.model_name,
            "auth_status": self.auth_status,
            "request_count": self.request_count,
            "latency_ms": self.latency_ms,
            "token_usage": self.token_usage,
            "rate_limit_remaining": self.rate_limit_remaining,
            "supervisor": self.supervisor,
        }

    def __str__(self) -> str:
        parts = [
            f"Supervisor: {self.supervisor}",
            f"Model: {self.model_name}",
            f"Auth: {self.auth_status}",
            f"Requests: {self.request_count}",
            f"Latency: {self.latency_ms:.1f} ms",
            f"Tokens: {self.token_usage}",
            f"Rate Limit Remaining: {self.rate_limit_remaining}",
        ]
        return "\n".join(parts)


class NVIDIADisplay:
    """
    Display adapter that bridges NVIDIAPoll metrics into a
    StatusView-friendly NVIDIAStatusView.

    Guarantees:
      - model_name is always populated from the registered entry.
      - auth_status is explicitly 'authenticated' or 'disconnected'
        (never silently falls back to another provider).
      - All metric fields are present even when disconnected.
    """

    MODEL_NAME = "NVIDIA Nemotron 3 Ultra"
    MODEL_ID = "nemotron-3-ultra-550b-a55b"

    def __init__(
        self,
        model_name: str | None = None,
        opencode_path: str | None = None,
    ) -> None:
        self._model_name = model_name or self.MODEL_NAME
        self._opencode_path = opencode_path

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def render_status_view(
        self, metrics: Any
    ) -> NVIDIAStatusView:
        """
        Convert raw metrics (from NVIDIAPoll) into a
        NVIDIAStatusView ready for StatusView rendering.

        Parameters
        ----------
        metrics : Any
            An object with at least these attributes:
              - authenticated (bool)
              - request_count (int)
              - latency_ms (float)
              - token_usage (int)
              - rate_limit_remaining (int)
              - model (str)
              - display_name (str)

        Returns
        -------
        NVIDIAStatusView
            Fully populated status view.
        """
        authenticated = getattr(metrics, "authenticated", False)
        auth_status = "authenticated" if authenticated else "disconnected"

        view = NVIDIAStatusView(
            model_name=getattr(metrics, "model", self._model_name),
            auth_status=auth_status,
            request_count=getattr(metrics, "request_count", 0),
            latency_ms=getattr(metrics, "latency_ms", 0.0),
            token_usage=getattr(metrics, "token_usage", 0),
            rate_limit_remaining=getattr(
                metrics, "rate_limit_remaining", 0
            ),
        )

        # Ensure the supervisor label is always the NVIDIA one
        view.supervisor = self._model_name

        return view

    def render_disconnected(self) -> NVIDIAStatusView:
        """
        Return an explicit disconnected status view without any
        fallback to OpenAI or other providers.
        """
        return NVIDIAStatusView(
            model_name=self._model_name,
            auth_status="disconnected",
            supervisor=self._model_name,
        )


# Convenience for direct CLI usage
if __name__ == "__main__":
    from backend_nvidia import NVIDIAPoll

    poller = NVIDIAPoll()
    metrics = poller.poll_nvidia()

    display = NVIDIADisplay()
    view = display.render_status_view(metrics)
    print(view)
