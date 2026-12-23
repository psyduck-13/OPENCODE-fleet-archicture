"""Optimized timer intervals configuration for GUI-05C."""

# Timer intervals optimized for low idle resource usage
IDLE_HEALTH_INTERVAL = 15          # seconds between health checks when idle
ACTIVE_HEALTH_INTERVAL = 2         # seconds between health checks when active
IDLE_GRAPH_INTERVAL = 5            # seconds between graph updates when idle
GRAPH_INTERVAL = 1                 # seconds between graph updates when active
ENGAGEMENT_WEIGHTS = [0.5, 0.3, 0.2]  # active_fraction, rate, context

# Resource thresholds
IDLE_CPU_TARGET = 1.0      # Target idle CPU percentage (<1% preferred)
IDLE_RAM_TARGET = 200      # Target idle RAM in MiB (<200 MiB)