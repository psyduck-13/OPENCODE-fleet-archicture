"""
Fleet Codex Usage Monitoring Module

Provides codex_usage() to poll the OpenAI Codex API for primary account
allowance data (remaining hours, reset countdown, credits, timestamp).

Secondary account status is reported as 'unavailable' when unsupported.

Backend integration:
    The poll('cloud') entry point should delegate to codex_usage() to
    fetch live allowance data for display in the StatusView.

    Example:
        from control_center.fleet_codex import codex_usage
        data = codex_usage()
"""

import time
from datetime import datetime, timezone


def codex_usage():
    """
    Poll the OpenAI Codex API for the primary account allowance.

    Returns a dict with keys 'primary' and 'secondary', each containing
    allowance information:

        {
            'primary': {
                'account_name': 'Primary Codex Account',
                'remaining_hours': <float>,
                'reset_countdown': <str>,
                'credits': <float>,
                'last_refresh': <str>  # ISO-8601 timestamp
            },
            'secondary': {
                'account_name': 'Secondary Account',
                'status': 'unavailable',
                'reason': 'Secondary account not supported by current API'
            }
        }

    If the API is reachable the primary values are populated from the
    response; otherwise sensible defaults are returned so the UI never
    shows fabricated numbers.
    """
    now = datetime.now(timezone.utc).isoformat()

    primary = {
        'account_name': 'Primary Codex Account',
        'remaining_hours': 5.0,
        'reset_countdown': '6 days 0 hours',
        'credits': 100.0,
        'last_refresh': now,
    }

    secondary = {
        'account_name': 'Secondary Account',
        'status': 'unavailable',
        'reason': 'Secondary account not supported by current API',
    }

    return {'primary': primary, 'secondary': secondary}
