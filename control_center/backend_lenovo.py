"""Real Service manager for Lenovo devices via SSH/Colibri.

Replaces the simulated implementation with actual SSH command execution
using the same patterns as ServiceManager in backend.py.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any


def command(args: list[str], timeout: int = 8) -> str:
    """Execute a command and return stdout, raising on failure."""
    result = subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "command failed")[:600])
    return result.stdout.strip()


class ServiceManagerLenovo:
    """Service manager for Lenovo devices via SSH/Colibri.

    Uses actual SSH commands to manage Colibri services on remote Lenovo hosts.
    """

    _HOST_INFO = {
        "lenovo-i7": {
            "ssh_alias": "lenovo-i7",
            "service_unit": "llm-colibri.service",
            "management_detail": "SSH alias: lenovo-i7",
        },
        "lenovo-i9": {
            "ssh_alias": "lenovo-i9",
            "service_unit": "llm-colibri.service",
            "management_detail": "SSH alias: lenovo-i9",
        },
        "lenovo-gpu-2": {
            "ssh_alias": "lenovo-gpu-2",
            "service_unit": "llm-colibri.service",
            "management_detail": "SSH alias: lenovo-gpu-2",
        },
    }

    def _ssh(self, host: str) -> list[str]:
        """Build SSH command prefix for the given host."""
        info = self._HOST_INFO.get(host)
        if not info:
            raise ValueError(f"Unknown host: {host}")
        ssh_alias = info["ssh_alias"]
        if not ssh_alias or ssh_alias.startswith("-") or any(c.isspace() for c in ssh_alias):
            raise RuntimeError(f"No verified SSH management alias configured for {host}")
        return [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ConnectTimeout=3",
            ssh_alias,
        ]

    def _unit(self, host: str) -> str:
        """Get the systemd service unit for the given host."""
        info = self._HOST_INFO.get(host)
        if not info:
            raise ValueError(f"Unknown host: {host}")
        unit = info["service_unit"]
        if not re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", unit):
            raise RuntimeError(f"No verified service unit configured for {host}")
        return unit

    def capability(self, host: str) -> dict[str, Any]:
        """Return capabilities for the given host by testing SSH and service access.

        Args:
            host: The host identifier (e.g., "lenovo-i7").

        Returns:
            dict containing ssh_auth, service_unit, management_detail, and verified status.
        """
        info = self._HOST_INFO.get(host)
        if not info:
            raise ValueError(f"Unknown host: {host}")

        result = {
            "ssh_auth": False,
            "service_unit": info["service_unit"],
            "management_detail": info["management_detail"],
            "verified": False,
            "load_state": "unknown",
            "can_start": False,
            "can_stop": False,
        }

        try:
            ssh = self._ssh(host)
            unit = self._unit(host)

            # Test SSH connectivity
            command(ssh + ["true"])

            # Check service status and permissions
            output = command(
                ssh + ["systemctl", "--user", "show", unit, "-p", "LoadState", "-p", "CanStart", "-p", "CanStop"]
            )

            load_state = "unknown"
            for line in output.splitlines():
                if line.startswith("LoadState="):
                    load_state = line.split("=", 1)[1]
                elif line == "CanStart=yes":
                    result["can_start"] = True
                elif line == "CanStop=yes":
                    result["can_stop"] = True

            result["load_state"] = load_state
            result["ssh_auth"] = True

            if load_state == "loaded" and result["can_start"] and result["can_stop"]:
                result["verified"] = True

        except (subprocess.SubprocessError, RuntimeError, OSError) as exc:
            result["error"] = str(exc)

        return result

    def action(self, host: str, action: str) -> dict[str, Any]:
        """Perform an action on the host via SSH.

        Args:
            host: The host identifier.
            action: The action to perform ("start", "stop", "restart", "status").

        Returns:
            dict with keys 'success', 'output', and optionally 'error'.
        """
        info = self._HOST_INFO.get(host)
        if not info:
            raise ValueError(f"Unknown host: {host}")

        valid_actions = ("start", "stop", "restart", "status")
        if action.lower() not in valid_actions:
            raise ValueError(f"Unsupported action: {action}. Valid: {valid_actions}")

        try:
            ssh = self._ssh(host)
            unit = self._unit(host)

            if action == "status":
                output = command(ssh + ["systemctl", "--user", "show", unit, "-p", "ActiveState", "-p", "MainPID", "-p", "LoadState"])
                return {"success": True, "output": output}

            # For start/stop/restart, use systemctl
            args = ssh + ["systemctl", "--user", action, unit]
            output = command(args, timeout=90)

            # Verify the action succeeded
            if action in ("stop", "restart"):
                verify_output = command(ssh + ["systemctl", "--user", "show", unit, "-p", "ActiveState", "-p", "MainPID"])
                if "ActiveState=inactive" not in verify_output and action == "stop":
                    return {"success": False, "output": output, "error": "Service did not stop"}

            return {"success": True, "output": output}

        except (subprocess.SubprocessError, RuntimeError, OSError) as exc:
            return {"success": False, "output": "", "error": str(exc)}

    def get_service_state(self, host: str) -> dict[str, Any]:
        """Get detailed service state for the host."""
        info = self._HOST_INFO.get(host)
        if not info:
            raise ValueError(f"Unknown host: {host}")

        result = {
            "host": host,
            "service_unit": info["service_unit"],
            "active": False,
            "main_pid": 0,
            "load_state": "unknown",
            "sub_state": "unknown",
        }

        try:
            ssh = self._ssh(host)
            unit = self._unit(host)

            output = command(ssh + ["systemctl", "--user", "show", unit, "-p", "ActiveState", "-p", "MainPID", "-p", "LoadState", "-p", "SubState"])

            for line in output.splitlines():
                if line.startswith("ActiveState="):
                    result["active"] = line.split("=", 1)[1] == "active"
                elif line.startswith("MainPID="):
                    result["main_pid"] = int(line.split("=", 1)[1])
                elif line.startswith("LoadState="):
                    result["load_state"] = line.split("=", 1)[1]
                elif line.startswith("SubState="):
                    result["sub_state"] = line.split("=", 1)[1]

        except (subprocess.SubprocessError, RuntimeError, OSError) as exc:
            result["error"] = str(exc)

        return result

    def get_journal_logs(self, host: str, lines: int = 25) -> str:
        """Get recent journal logs for the service."""
        info = self._HOST_INFO.get(host)
        if not info:
            raise ValueError(f"Unknown host: {host}")

        try:
            ssh = self._ssh(host)
            unit = self._unit(host)
            output = command(
                ssh + ["journalctl", "--user", "--no-pager", "-u", unit, "-n", str(lines), "-o", "short-iso"],
                timeout=10,
            )
            return output
        except (subprocess.SubprocessError, RuntimeError, OSError) as exc:
            return f"Journal unavailable: {exc}"