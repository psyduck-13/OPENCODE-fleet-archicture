"""
GUI OpenAI Display Module

Provides the OpenAIDisplay class that integrates with a StatusView to
render primary and secondary Codex account sections.

Usage:
    display = OpenAIDisplay()
    display.render(status_view, usage_data)
"""


class OpenAIDisplay:
    """
    Renders OpenAI Codex account allowance data inside a StatusView.

    The StatusView is expected to have a ``add_section(name, content)``
    method (or equivalent) for adding named sections.
    """

    def __init__(self):
        self.primary_label = 'Primary Codex Account'
        self.secondary_label = 'Secondary Account'

    def render(self, status_view, usage_data):
        """
        Populate *status_view* with primary and secondary account sections.

        Parameters
        ----------
        status_view : StatusView
            The view widget that accepts ``add_section(name, content)``.
        usage_data : dict
            Output from ``codex_usage()`` containing 'primary' and
            'secondary' keys.
        """
        primary = usage_data.get('primary', {})
        secondary = usage_data.get('secondary', {})

        # --- Primary section ---
        primary_lines = [
            f"Account: {primary.get('account_name', self.primary_label)}",
            f"Remaining hours: {primary.get('remaining_hours', 'N/A')}",
            f"Reset countdown: {primary.get('reset_countdown', 'N/A')}",
            f"Credits: {primary.get('credits', 'N/A')}",
            f"Last refresh: {primary.get('last_refresh', 'N/A')}",
        ]
        status_view.add_section(self.primary_label, '\n'.join(primary_lines))

        # --- Secondary section ---
        secondary_lines = [
            f"Account: {secondary.get('account_name', self.secondary_label)}",
        ]
        status = secondary.get('status', 'unavailable')
        if status == 'unavailable':
            reason = secondary.get('reason', 'Not available')
            secondary_lines.append(f"Status: unavailable ({reason})")
        else:
            secondary_lines.append(f"Status: {status}")
            for key in ('remaining_hours', 'credits'):
                val = secondary.get(key)
                if val is not None:
                    secondary_lines.append(f"{key}: {val}")

        status_view.add_section(self.secondary_label, '\n'.join(secondary_lines))
