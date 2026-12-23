"""
registry_nvidia.py – NVIDIA model registration helper for opencode.json.

Registers the NVIDIA Nemotron 3 Ultra model entry into the opencode.json
configuration so that the control center can discover and route requests
to the NVIDIA endpoint.
"""

import json
import os
import sys

_DEFAULT_OPENCODE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..",
    "opencode.json",
)


def _resolve_opencode_path(path: str | None = None) -> str:
    """Return the absolute path to opencode.json."""
    if path:
        return os.path.abspath(path)
    return os.path.abspath(_DEFAULT_OPENCODE_PATH)


def register_nvidia_model(
    opencode_path: str | None = None,
    model_id: str = "nemotron-3-ultra-550b-a55b",
    display_name: str = "NVIDIA Nemotron 3 Ultra",
    endpoint: str = "https://integrate.api.nvidia.com/v1",
    enabled: bool = True,
) -> dict:
    """
    Register (or update) the NVIDIA model entry in opencode.json.

    Parameters
    ----------
    opencode_path : str, optional
        Override the default opencode.json location.
    model_id : str
        The model identifier key.
    display_name : str
        Human-readable name shown in the UI.
    endpoint : str
        NVIDIA API endpoint URL.
    enabled : bool
        Whether the model is active.

    Returns
    -------
    dict
        The full opencode.json data after registration.
    """
    path = _resolve_opencode_path(opencode_path)

    # Load existing config or start fresh
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    else:
        data = {}

    # Ensure the nested structure exists
    if "nvidia" not in data:
        data["nvidia"] = {}
    if "nvidia" not in data["nvidia"]:
        data["nvidia"]["nvidia"] = {}

    # Register / update the model entry
    data["nvidia"]["nvidia"][model_id] = {
        "provider": "nvidia",
        "model": model_id,
        "display_name": display_name,
        "endpoint": endpoint,
        "auth_required": True,
        "enabled": enabled,
    }

    # Write back
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)

    return data


def get_registered_nvidia_model(opencode_path: str | None = None) -> dict | None:
    """
    Read back the registered NVIDIA model entry from opencode.json.

    Returns
    -------
    dict | None
        The model config dict, or None if not found.
    """
    path = _resolve_opencode_path(opencode_path)

    if not os.path.exists(path):
        return None

    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    try:
        return data["nvidia"]["nvidia"]["nemotron-3-ultra-550b-a55b"]
    except (KeyError, TypeError):
        return None


# Module-level convenience: register on import if opencode.json exists
if __name__ == "__main__":
    result = register_nvidia_model()
    print(json.dumps(result, indent=2))
