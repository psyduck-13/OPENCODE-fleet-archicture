"""Multi-cloud supervisor router with adaptive failover and recovery."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from .backend import Backend
    from .core import SharedState


class ProviderState(Enum):
    READY = "ready"
    ACTIVE = "active"
    DEGRADED = "degraded"
    RATE_LIMITED = "rate_limited"
    COOLDOWN = "cooldown"
    RECOVERY_CHECK = "recovery_check"
    STANDBY = "standby"
    AUTH_FAILED = "auth_failed"
    UNAVAILABLE = "unavailable"


class SupervisorMode(Enum):
    AUTO = "auto"
    NVIDIA_ONLY = "nvidia_only"
    OPENAI_ONLY = "openai_only"


@dataclass
class CloudProvider:
    name: str
    model_id: str
    endpoint_type: str  # "nvidia" or "openai"
    state: ProviderState = ProviderState.READY
    consecutive_failures: int = 0
    last_success: float = 0.0
    last_failure: float = 0.0
    last_failure_reason: str = ""
    cooldown_until: float = 0.0
    cooldown_base: int = 300  # 5 minutes
    cooldown_max: int = 1800  # 30 minutes
    tasks_completed_during_fallback: int = 0
    recovery_probes_passed: int = 0
    total_requests: int = 0
    total_tokens: int = 0
    rate_limit_events: int = 0
    failover_events: int = 0


@dataclass
class WorkflowCheckpoint:
    project_objective: str
    architecture_decisions: list[str]
    current_phase: str
    dependency_graph: dict
    completed_tasks: list[str]
    pending_tasks: list[str]
    active_worker_assignments: dict
    accepted_artifacts: dict  # path -> hash
    failed_attempts: list[dict]
    unresolved_issues: list[str]
    next_supervisor_action: str
    provider_transition_history: list[dict]
    timestamp: float = field(default_factory=time.time)


class CloudSupervisorRouter:
    """Persistent cloud supervisor router with adaptive failover and recovery."""

    def __init__(
        self,
        backend: 'Backend',
        state: 'SharedState',
        config: dict,
        data_dir: Path,
        mode: SupervisorMode = SupervisorMode.AUTO,
    ):
        self.backend = backend
        self.state = state
        self.config = config
        self.data_dir = Path(data_dir)
        self.mode = mode
        self._lock = threading.RLock()

        # Initialize cloud providers
        self.providers = {
            "nvidia": CloudProvider(
                name="NVIDIA Nemotron",
                model_id="nvidia/nvidia/nemotron-3-ultra-550b-a55b",
                endpoint_type="nvidia",
            ),
            "openai": CloudProvider(
                name="OpenAI GPT",
                model_id="openai/gpt-6.2-sol",
                endpoint_type="openai",
            ),
        }

        # Current active supervisor
        self.active_provider: Optional[str] = None
        self._determine_initial_active()

        # Failover configuration
        self.failover_thresholds = {
            "consecutive_429": 2,
            "consecutive_503": 2,
            "consecutive_timeouts": 2,
            "ttft_threshold_seconds": 60,
            "stall_threshold_seconds": 90,
        }

        # Recovery configuration
        self.recovery_config = {
            "initial_cooldown": 300,      # 5 minutes
            "repeated_cooldown": 600,     # 10 minutes
            "further_cooldown": 1200,     # 20 minutes
            "cooldown_cap": 1800,         # 30 minutes
            "min_gpt_residency": 300,     # 5 minutes
            "reevaluate_after_tasks": 5,  # tasks
            "required_recovery_probes": 2,
            "probe_interval": 60,         # seconds
        }

        # Callbacks for state changes
        self.on_state_change: Optional[Callable[[str, ProviderState], None]] = None
        self.on_failover: Optional[Callable[[str, str, str], None]] = None
        self.on_recovery: Optional[Callable[[str], None]] = None

        # Load persisted state
        self._load_state()

    def _determine_initial_active(self):
        """Determine initial active provider based on mode and opencode.json."""
        if self.mode == SupervisorMode.NVIDIA_ONLY:
            self.active_provider = "nvidia"
        elif self.mode == SupervisorMode.OPENAI_ONLY:
            self.active_provider = "openai"
        else:
            # AUTO mode - check opencode.json default model
            try:
                opencode_path = Path("opencode.json")
                if opencode_path.exists():
                    config = json.loads(opencode_path.read_text())
                    model = config.get("model", "")
                    if model.startswith("nvidia/"):
                        self.active_provider = "nvidia"
                    elif model.startswith("openai/"):
                        self.active_provider = "openai"
            except Exception:
                pass

            # Default to NVIDIA
            if not self.active_provider:
                self.active_provider = "nvidia"

        # Set initial states
        if self.active_provider:
            self.providers[self.active_provider].state = ProviderState.ACTIVE
            other = "openai" if self.active_provider == "nvidia" else "nvidia"
            self.providers[other].state = ProviderState.STANDBY

    def _load_state(self):
        """Load persisted supervisor state."""
        state_file = self.data_dir / "cloud_supervisor_state.json"
        if state_file.exists():
            try:
                data = json.loads(state_file.read_text())
                for key, provider_data in data.get("providers", {}).items():
                    if key in self.providers:
                        p = self.providers[key]
                        p.state = ProviderState(provider_data.get("state", "ready"))
                        p.consecutive_failures = provider_data.get("consecutive_failures", 0)
                        p.last_success = provider_data.get("last_success", 0.0)
                        p.last_failure = provider_data.get("last_failure", 0.0)
                        p.last_failure_reason = provider_data.get("last_failure_reason", "")
                        p.cooldown_until = provider_data.get("cooldown_until", 0.0)
                        p.tasks_completed_during_fallback = provider_data.get("tasks_completed_during_fallback", 0)
                        p.recovery_probes_passed = provider_data.get("recovery_probes_passed", 0)
                        p.total_requests = provider_data.get("total_requests", 0)
                        p.total_tokens = provider_data.get("total_tokens", 0)
                        p.rate_limit_events = provider_data.get("rate_limit_events", 0)
                        p.failover_events = provider_data.get("failover_events", 0)

                self.active_provider = data.get("active_provider")
                self.mode = SupervisorMode(data.get("mode", "auto"))
            except Exception:
                pass

    def _save_state(self):
        """Persist supervisor state."""
        state_file = self.data_dir / "cloud_supervisor_state.json"
        data = {
            "providers": {},
            "active_provider": self.active_provider,
            "mode": self.mode.value,
        }
        for key, p in self.providers.items():
            data["providers"][key] = {
                "state": p.state.value,
                "consecutive_failures": p.consecutive_failures,
                "last_success": p.last_success,
                "last_failure": p.last_failure,
                "last_failure_reason": p.last_failure_reason,
                "cooldown_until": p.cooldown_until,
                "tasks_completed_during_fallback": p.tasks_completed_during_fallback,
                "recovery_probes_passed": p.recovery_probes_passed,
                "total_requests": p.total_requests,
                "total_tokens": p.total_tokens,
                "rate_limit_events": p.rate_limit_events,
                "failover_events": p.failover_events,
            }
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2))
            tmp.replace(state_file)
        except Exception:
            pass

    def set_mode(self, mode: SupervisorMode):
        """Set supervisor operating mode."""
        with self._lock:
            old_mode = self.mode
            self.mode = mode
            self._save_state()

            # If mode change requires active provider switch
            if mode == SupervisorMode.NVIDIA_ONLY and self.active_provider != "nvidia":
                self._switch_to_provider("nvidia", "mode_change: nvidia_only", is_recovery=True)
            elif mode == SupervisorMode.OPENAI_ONLY and self.active_provider != "openai":
                self._switch_to_provider("openai", "mode_change: openai_only", is_recovery=True)

    def get_active_provider(self) -> Optional[str]:
        """Get currently active cloud provider key."""
        return self.active_provider

    def get_provider_state(self, provider_key: str) -> ProviderState:
        """Get state of a specific provider."""
        return self.providers.get(provider_key, CloudProvider("", "", "")).state

    def get_all_provider_states(self) -> dict:
        """Get states of all providers."""
        return {k: v.state for k, v in self.providers.items()}

    def record_request_start(self, provider_key: str):
        """Record start of a cloud request."""
        with self._lock:
            p = self.providers.get(provider_key)
            if p:
                p.total_requests += 1
                if p.state == ProviderState.READY:
                    p.state = ProviderState.ACTIVE
                elif p.state == ProviderState.STANDBY:
                    p.state = ProviderState.ACTIVE
                self._notify_state_change(provider_key, p.state)
                self._save_state()

    def record_request_success(
        self,
        provider_key: str,
        tokens: int = 0,
        ttft: float = 0.0,
        duration: float = 0.0,
    ):
        """Record successful cloud request completion."""
        with self._lock:
            p = self.providers.get(provider_key)
            if not p:
                return

            p.last_success = time.time()
            p.consecutive_failures = 0
            p.total_tokens += tokens

            # Check for recovery probe success BEFORE changing state
            was_recovery_check = (p.state == ProviderState.RECOVERY_CHECK)
            if was_recovery_check:
                p.recovery_probes_passed += 1
                if p.recovery_probes_passed >= self.recovery_config["required_recovery_probes"]:
                    # Ready to switch back at next boundary
                    p.state = ProviderState.READY
                else:
                    # Still in recovery, stay in RECOVERY_CHECK
                    p.state = ProviderState.RECOVERY_CHECK
            elif p.state in (ProviderState.ACTIVE, ProviderState.DEGRADED):
                p.state = ProviderState.ACTIVE
            elif p.state == ProviderState.STANDBY:
                p.state = ProviderState.ACTIVE
            # If READY, COOLDOWN, AUTH_FAILED, UNAVAILABLE - don't change state on success

            self._notify_state_change(provider_key, p.state)
            self._save_state()

    def record_request_failure(
        self,
        provider_key: str,
        error_type: str,
        error_message: str = "",
        http_status: Optional[int] = None,
    ):
        """Record cloud request failure and evaluate failover."""
        with self._lock:
            p = self.providers.get(provider_key)
            if not p:
                return

            now = time.time()
            p.last_failure = now
            p.last_failure_reason = f"{error_type}: {error_message}"
            p.consecutive_failures += 1

            # Track specific failure types
            if http_status == 429:
                p.rate_limit_events += 1
            elif http_status == 503:
                pass  # counted in consecutive_failures

            # Evaluate failover conditions
            should_failover = self._evaluate_failover(p, error_type, http_status)

            failover_occurred = False
            if should_failover and provider_key == self.active_provider:
                is_auth = "auth" in error_type.lower() or http_status in (401, 403)
                self._failover(
                    "openai" if provider_key == "nvidia" else "nvidia",
                    p.last_failure_reason,
                    is_auth_failure=is_auth,
                )
                failover_occurred = True

            # Update state (skip if failover occurred, as _failover sets appropriate state)
            if not failover_occurred:
                if http_status == 429:
                    p.state = ProviderState.RATE_LIMITED
                elif http_status in (503, 502, 504):
                    p.state = ProviderState.DEGRADED
                elif "auth" in error_type.lower() or http_status in (401, 403):
                    p.state = ProviderState.AUTH_FAILED
                elif "timeout" in error_type.lower():
                    p.state = ProviderState.DEGRADED
                else:
                    p.state = ProviderState.UNAVAILABLE

                self._notify_state_change(provider_key, p.state)
            else:
                # Failover occurred, _failover already set states and notified
                self._save_state()

    def _evaluate_failover(self, provider: CloudProvider, error_type: str, http_status: Optional[int]) -> bool:
        """Evaluate if failover should be triggered."""
        # Only failover if this is the active provider
        if provider.name != self.providers.get(self.active_provider, CloudProvider("", "", "")).name:
            return False

        # Check failover thresholds
        if http_status == 429 and provider.consecutive_failures >= self.failover_thresholds["consecutive_429"]:
            return True
        if http_status == 503 and provider.consecutive_failures >= self.failover_thresholds["consecutive_503"]:
            return True
        if "timeout" in error_type.lower() and provider.consecutive_failures >= self.failover_thresholds["consecutive_timeouts"]:
            return True
        if "auth" in error_type.lower() or http_status in (401, 403):
            return True

        return False

    def _failover(self, new_provider_key: str, reason: str, is_auth_failure: bool = False):
        """Execute failover to new provider (failure-triggered).
        
        Args:
            new_provider_key: Provider to switch to
            reason: Reason for failover
            is_auth_failure: If True, this is an auth failure - old provider goes to AUTH_FAILED without cooldown
        """
        self._switch_to_provider(new_provider_key, reason, is_recovery=False, is_auth_failure=is_auth_failure)

    def _calculate_cooldown(self, provider: CloudProvider) -> int:
        """Calculate cooldown duration based on failure history."""
        config = self.recovery_config
        if provider.failover_events == 1:
            return config["initial_cooldown"]
        elif provider.failover_events == 2:
            return config["repeated_cooldown"]
        elif provider.failover_events == 3:
            return config["further_cooldown"]
        else:
            return config["cooldown_cap"]

    def tick(self):
        """Periodic tick for cooldown management and recovery checks."""
        with self._lock:
            now = time.time()
            changed = False

            for key, p in self.providers.items():
                # Handle cooldown expiration
                if p.state == ProviderState.COOLDOWN and now >= p.cooldown_until:
                    p.state = ProviderState.RECOVERY_CHECK
                    p.recovery_probes_passed = 0
                    self._notify_state_change(key, p.state)
                    changed = True

                # Handle recovery checks for standby providers
                elif p.state == ProviderState.RECOVERY_CHECK and key != self.active_provider:
                    # Only probe if enough time has passed
                    if now - p.last_failure >= self.recovery_config["probe_interval"]:
                        self._probe_recovery(key)

            if changed:
                self._save_state()

    def _probe_recovery(self, provider_key: str):
        """Send a recovery probe to check if provider is healthy."""
        p = self.providers.get(provider_key)
        if not p:
            return

        # This would be called by the backend poller
        # For now, just mark as ready for probe
        pass

    def record_cloud_task_completed(self, provider_key: str):
        """Record completion of a cloud-supervised task."""
        with self._lock:
            p = self.providers.get(provider_key)
            if p and provider_key != self.active_provider:
                p.tasks_completed_during_fallback += 1

                # Reevaluate recovery eligibility
                if p.tasks_completed_during_fallback >= self.recovery_config["reevaluate_after_tasks"]:
                    if p.state == ProviderState.RECOVERY_CHECK and p.recovery_probes_passed >= self.recovery_config["required_recovery_probes"]:
                        p.state = ProviderState.READY
                        self._notify_state_change(provider_key, p.state)

            self._save_state()

    def can_switch_back(self) -> bool:
        """Check if we can switch back to preferred provider (NVIDIA in AUTO mode)."""
        if self.mode != SupervisorMode.AUTO:
            return False

        if self.active_provider == "nvidia":
            return False

        nvidia = self.providers.get("nvidia")
        if not nvidia:
            return False

        # Must be in READY state with successful probes
        return nvidia.state == ProviderState.READY and nvidia.recovery_probes_passed >= self.recovery_config["required_recovery_probes"]

    def _switch_to_provider(self, new_provider_key: str, reason: str, is_recovery: bool = False, is_auth_failure: bool = False):
        """Switch active provider without treating as failure failover.
        
        Args:
            new_provider_key: Provider to switch to
            reason: Reason for switch
            is_recovery: If True, this is a recovery-triggered switch (not failure)
                        and the old provider should NOT be put into cooldown.
            is_auth_failure: If True, this is an auth failure - old provider goes to AUTH_FAILED without cooldown
        """
        old_provider = self.active_provider
        if not old_provider or old_provider == new_provider_key:
            return

        with self._lock:
            old_p = self.providers.get(old_provider)
            new_p = self.providers.get(new_provider_key)

            if not new_p:
                return

            # Record failover event for the old provider if it was a failure
            if old_p and not is_recovery:
                old_p.failover_events += 1

            # Set old provider state
            if old_p:
                if is_recovery:
                    # For recovery: old provider (fallback) goes to STANDBY, not COOLDOWN
                    old_p.state = ProviderState.STANDBY
                elif is_auth_failure:
                    # For auth failure: old provider goes to AUTH_FAILED, no cooldown
                    old_p.state = ProviderState.AUTH_FAILED
                else:
                    # For failure: old provider goes to STANDBY first, then COOLDOWN
                    old_p.state = ProviderState.STANDBY
                self._notify_state_change(old_provider, old_p.state)

            # Set new active
            self.active_provider = new_provider_key
            new_p.state = ProviderState.ACTIVE
            if not is_recovery:
                new_p.tasks_completed_during_fallback = 0
            self._notify_state_change(new_provider_key, new_p.state)

            # Calculate cooldown for failed provider (only for failure, not recovery or auth failure)
            if old_p and not is_recovery and not is_auth_failure:
                cooldown = self._calculate_cooldown(old_p)
                old_p.cooldown_until = time.time() + cooldown
                old_p.state = ProviderState.COOLDOWN
                self._notify_state_change(old_provider, old_p.state)
            elif old_p and is_auth_failure:
                # Auth failures stay in AUTH_FAILED, no cooldown
                pass

            # Notify callbacks
            if is_recovery:
                if self.on_recovery:
                    self.on_recovery(new_provider_key)
            else:
                if self.on_failover:
                    self.on_failover(old_provider or "none", new_provider_key, reason)

            self._save_state()

    def switch_back_at_boundary(self) -> bool:
        """Attempt to switch back to preferred provider at a safe boundary."""
        if not self.can_switch_back():
            return False

        self._switch_to_provider("nvidia", "recovery_completed", is_recovery=True)
        return True

    def create_workflow_checkpoint(self) -> WorkflowCheckpoint:
        """Create a provider-neutral workflow checkpoint for handover."""
        # This would be populated by the orchestrator
        return WorkflowCheckpoint(
            project_objective="",
            architecture_decisions=[],
            current_phase="",
            dependency_graph={},
            completed_tasks=[],
            pending_tasks=[],
            active_worker_assignments={},
            accepted_artifacts={},
            failed_attempts=[],
            unresolved_issues=[],
            next_supervisor_action="",
            provider_transition_history=[],
        )

    def get_provider_for_request(self) -> Optional[str]:
        """Get the provider to use for the next cloud request."""
        if self.mode == SupervisorMode.NVIDIA_ONLY:
            return "nvidia" if self.providers["nvidia"].state != ProviderState.AUTH_FAILED else None
        elif self.mode == SupervisorMode.OPENAI_ONLY:
            return "openai" if self.providers["openai"].state != ProviderState.AUTH_FAILED else None
        else:
            # AUTO mode
            if self.active_provider and self.providers[self.active_provider].state not in (
                ProviderState.RATE_LIMITED,
                ProviderState.COOLDOWN,
                ProviderState.AUTH_FAILED,
                ProviderState.UNAVAILABLE,
            ):
                return self.active_provider

            # Try preferred (NVIDIA) if available
            if self.providers["nvidia"].state == ProviderState.READY:
                return "nvidia"
            if self.providers["openai"].state == ProviderState.READY:
                return "openai"

            return None

    def _notify_state_change(self, provider_key: str, state: ProviderState):
        """Notify state change callback."""
        if self.on_state_change:
            try:
                self.on_state_change(provider_key, state)
            except Exception:
                pass

    def get_status_summary(self) -> dict:
        """Get summary of all provider states for GUI."""
        return {
            "mode": self.mode.value,
            "active": self.active_provider,
            "providers": {
                key: {
                    "name": p.name,
                    "model": p.model_id,
                    "state": p.state.value,
                    "consecutive_failures": p.consecutive_failures,
                    "last_success": p.last_success,
                    "last_failure": p.last_failure,
                    "last_failure_reason": p.last_failure_reason,
                    "cooldown_remaining": max(0, p.cooldown_until - time.time()),
                    "tasks_completed_fallback": p.tasks_completed_during_fallback,
                    "recovery_probes_passed": p.recovery_probes_passed,
                    "total_requests": p.total_requests,
                    "total_tokens": p.total_tokens,
                    "rate_limit_events": p.rate_limit_events,
                    "failover_events": p.failover_events,
                }
                for key, p in self.providers.items()
            },
        }