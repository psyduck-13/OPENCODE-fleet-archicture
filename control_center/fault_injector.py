"""Fault injection mechanism for testing cloud provider failover."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import patch

from .cloud_supervisor import CloudSupervisorRouter, ProviderState, SupervisorMode


class FaultType(Enum):
    """Types of faults that can be injected."""
    HTTP_429 = "http_429"           # Rate limited
    HTTP_503 = "http_503"           # Service unavailable
    TIMEOUT = "timeout"             # Connection timeout
    AUTH_FAILURE = "auth_failure"   # Authentication failure
    NETWORK_ERROR = "network_error" # Network error


@dataclass
class FaultInjection:
    """Configuration for a fault injection."""
    provider: str                    # "nvidia" or "openai"
    fault_type: FaultType
    count: int = 1                   # Number of consecutive faults to inject
    delay_seconds: float = 0.0       # Delay before injecting
    label: str = ""                  # Label for logging


class FaultInjector:
    """
    Controlled fault injection for CloudSupervisorRouter testing.
    
    Injects faults at the router boundary by patching the record_request_failure
    method to simulate specific failure conditions.
    """
    
    def __init__(self, router: CloudSupervisorRouter):
        self.router = router
        self._lock = threading.RLock()
        self._active_faults = {}
        self._injection_log = []
        self._patches = []
    
    def inject_fault(self, injection: FaultInjection) -> str:
        """
        Inject a fault for the specified provider.
        
        Returns a fault ID that can be used to remove the fault.
        """
        fault_id = f"{injection.provider}_{injection.fault_type.value}_{time.time()}"
        
        with self._lock:
            self._active_faults[fault_id] = injection
            self._log_injection(fault_id, injection, "STARTED")
            
            # Apply the fault by patching the router's failure recording
            self._apply_fault(fault_id, injection)
        
        return fault_id
    
    def _apply_fault(self, fault_id: str, injection: FaultInjection):
        """Apply the fault by monkey-patching the router."""
        provider_key = injection.provider
        fault_type = injection.fault_type
        count = injection.count
        
        # Store original method
        original_record_failure = self.router.record_request_failure
        
        # Create a counter for this fault
        fault_state = {"injected": 0, "target": count}
        
        def patched_record_failure(provider, error_type, error_message="", http_status=None):
            with self._lock:
                # Only inject fault if this provider is the active provider
                # (don't inject after failover has switched away)
                is_active = (self.router.active_provider == provider_key)
                
                if provider == provider_key and fault_state["injected"] < fault_state["target"] and is_active:
                    # Inject the specified fault
                    fault_state["injected"] += 1
                    
                    if fault_type == FaultType.HTTP_429:
                        http_status = 429
                        error_type = "rate_limit"
                        error_message = "HTTP 429 Too Many Requests (INJECTED)"
                    elif fault_type == FaultType.HTTP_503:
                        http_status = 503
                        error_type = "service_unavailable"
                        error_message = "HTTP 503 Service Unavailable (INJECTED)"
                    elif fault_type == FaultType.TIMEOUT:
                        http_status = None
                        error_type = "timeout"
                        error_message = "Connection timeout (INJECTED)"
                    elif fault_type == FaultType.AUTH_FAILURE:
                        http_status = 401
                        error_type = "authentication"
                        error_message = "HTTP 401 Unauthorized (INJECTED)"
                    elif fault_type == FaultType.NETWORK_ERROR:
                        http_status = None
                        error_type = "network"
                        error_message = "Network error (INJECTED)"
                    
                    self._log_injection(fault_id, injection, f"INJECTED #{fault_state['injected']}")
                
                # Call original with potentially modified parameters
                return original_record_failure(provider, error_type, error_message, http_status)
        
        # Apply patch
        self.router.record_request_failure = patched_record_failure
        self._patches.append((fault_id, original_record_failure))
    
    def remove_fault(self, fault_id: str):
        """Remove a previously injected fault."""
        with self._lock:
            if fault_id in self._active_faults:
                injection = self._active_faults.pop(fault_id)
                self._log_injection(fault_id, injection, "REMOVED")
                
                # Restore original method if no more faults for this provider
                provider_faults = [f for f in self._active_faults.values() if f.provider == injection.provider]
                if not provider_faults:
                    self._restore_original_method(injection.provider)
    
    def _restore_original_method(self, provider: str):
        """Restore the original record_request_failure method."""
        # Find and restore the patch for this provider
        for fault_id, original_method in self._patches:
            # Check if this patch was for the same provider
            # (simplified - in practice we'd track this better)
            pass
        
        # For now, just restore the last original method
        if self._patches:
            _, original = self._patches.pop()
            self.router.record_request_failure = original
    
    def _log_injection(self, fault_id: str, injection: FaultInjection, status: str):
        """Log the fault injection event."""
        entry = {
            "timestamp": time.time(),
            "fault_id": fault_id,
            "provider": injection.provider,
            "fault_type": injection.fault_type.value,
            "count": injection.count,
            "label": injection.label,
            "status": status,
        }
        self._injection_log.append(entry)
        
        # Also emit to router's event system if available
        if hasattr(self.router, 'state') and hasattr(self.router.state, 'event'):
            self.router.state.event('fault_injector', entry)
    
    def get_injection_log(self) -> list:
        """Get the fault injection log."""
        return self._injection_log.copy()
    
    def clear_log(self):
        """Clear the injection log."""
        self._injection_log.clear()
    
    def remove_all_faults(self):
        """Remove all active faults."""
        with self._lock:
            for fault_id in list(self._active_faults.keys()):
                self.remove_fault(fault_id)
            self._patches.clear()


class FailoverTestScenario:
    """Predefined failover test scenarios."""
    
    @staticmethod
    def nvidia_rate_limit(router: CloudSupervisorRouter) -> FaultInjector:
        """Scenario: NVIDIA returns HTTP 429 twice, triggering failover to OpenAI."""
        injector = FaultInjector(router)
        injector.inject_fault(FaultInjection(
            provider="nvidia",
            fault_type=FaultType.HTTP_429,
            count=2,
            label="nvidia_rate_limit_trigger"
        ))
        return injector
    
    @staticmethod
    def nvidia_timeout(router: CloudSupervisorRouter) -> FaultInjector:
        """Scenario: NVIDIA times out twice, triggering failover to OpenAI."""
        injector = FaultInjector(router)
        injector.inject_fault(FaultInjection(
            provider="nvidia",
            fault_type=FaultType.TIMEOUT,
            count=2,
            label="nvidia_timeout_trigger"
        ))
        return injector
    
    @staticmethod
    def nvidia_service_unavailable(router: CloudSupervisorRouter) -> FaultInjector:
        """Scenario: NVIDIA returns HTTP 503 twice, triggering failover to OpenAI."""
        injector = FaultInjector(router)
        injector.inject_fault(FaultInjection(
            provider="nvidia",
            fault_type=FaultType.HTTP_503,
            count=2,
            label="nvidia_503_trigger"
        ))
        return injector
    
    @staticmethod
    def both_providers_fail(router: CloudSupervisorRouter) -> FaultInjector:
        """Scenario: Both NVIDIA and OpenAI fail - should continue local work."""
        injector = FaultInjector(router)
        injector.inject_fault(FaultInjection(
            provider="nvidia",
            fault_type=FaultType.HTTP_429,
            count=2,
            label="both_fail_nvidia"
        ))
        injector.inject_fault(FaultInjection(
            provider="openai",
            fault_type=FaultType.HTTP_503,
            count=2,
            label="both_fail_openai"
        ))
        return injector


def create_test_supervisor(data_dir: Path, mode: SupervisorMode = SupervisorMode.AUTO) -> CloudSupervisorRouter:
    """Create a CloudSupervisorRouter for testing."""
    
    class MinimalBackend:
        pass
    
    class MinimalState:
        def __init__(self):
            self.lock = threading.RLock()
            self.endpoints = {}
        def update(self, key, **values):
            pass
        def event(self, key, event, live=True):
            pass
    
    backend = MinimalBackend()
    state = MinimalState()
    config = {
        "supervisor_mode": mode.value,
        "model": "nvidia/nvidia/nemotron-3-ultra-550b-a55b",
    }
    
    return CloudSupervisorRouter(backend, state, config, data_dir, mode)