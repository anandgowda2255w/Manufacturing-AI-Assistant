"""Source of Dashboard-contract rows: the existing DigiFAC PostgreSQL database.

Rows have EXACTLY the DigiFAC Dashboard columns (``dashboard_contract``), so the status logic above them
(``live_provider``) stays independent of where the rows come from.

There is NO MQTT code here and none is required: the current state is written into ``machinerealtime`` by
DigiFAC ingestion (on the database server, the machine simulator); COSMOS only reads it.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Protocol


@dataclass
class DashboardFetch:
    rows: List[Dict[str, Any]]
    source: str
    observed_at: Optional[datetime] = None


class DashboardSource(Protocol):
    source_name: str

    def fetch(self, machine_id: Optional[str] = None) -> DashboardFetch: ...


class PostgresDashboardSource:
    """Runs the DigiFAC dashboard query against the existing database (read-only)."""
    source_name = "digifac:dashboard-query (machinerealtime)"

    def __init__(self, repo):
        self._repo = repo

    def fetch(self, machine_id: Optional[str] = None) -> DashboardFetch:
        rows = self._repo.dashboard_rows(machine_id)
        return DashboardFetch(rows, self.source_name, None)
