from .backend_lenovo import ServiceManagerLenovo


class LenovoServiceDisplay:
    """Display logic for Lenovo services in the StatusView GUI."""

    def __init__(self):
        self.manager = ServiceManagerLenovo()

    def render_service_unit_state(self, host: str, status_view):
        """Render the service unit state for the given host.

        Args:
            host: The host identifier.
            status_view: The GUI component that exposes a `set_service_unit_state`
                method. The actual GUI framework is not defined here.
        """
        # In a real implementation we would query systemctl or similar.
        # For this placeholder we simply set a default string.
        state = "unknown"
        status_view.set_service_unit_state(state)

    def render_ssh_auth(self, host: str, status_view):
        """Render whether SSH authentication is available for the host."""
        ssh_auth = self.manager.capability(host).get("ssh_auth", False)
        status_view.set_ssh_auth(ssh_auth)

    def render_management_detail(self, host: str, status_view):
        """Render the management detail string for the host."""
        detail = self.manager.capability(host).get("management_detail", "")
        status_view.set_management_detail(detail)
