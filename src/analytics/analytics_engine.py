"""Analytics entry points used by the function registry, the REST API and the dashboard.

Every function is a thin adapter over ``factory_data.service.ManufacturingService`` (reached through
``backend.manufacturing_source``), which calculates from the existing FactoryDB PostgreSQL database with
the FactoryDB business rules. Function names, arguments and the ``{"status","data","message"}`` envelope
are kept so the chatbot's orchestration, function schemas and UI keep working.

Rules
-----
* Dates (``YYYY-MM-DD``) mean FactoryDB *production days*: a day starts at the first enabled shift's start.
  If no shift is configured the period cannot be resolved and the call fails explicitly.
* If the database is not configured or unreachable the call returns / raises a controlled error. There is
  no fallback to any other data.
* Production rankings and comparisons use the FactoryDB Production-screen calculation for their production
  values.
* Only the legacy keys that FactoryDB can supply are returned; keys with no FactoryDB equivalent
  (planned/actual runtime in minutes, target count) are omitted, never faked. FactoryDB-native fields
  (seconds-based inputs, state, reason codes, warnings) are added under ``factory``.

Layout
------
The code lives in ``analytics/engine/``, one module per topic. This module only re-exports every name,
so existing imports (``from analytics.analytics_engine import calculate_oee``) keep working.

* ``_common.py`` - Shared helpers: result envelopes, the source-unavailable guard, production-day periods, machine and scope resolution.
* ``catalogue.py`` - What data exists: the history date range (plant and per machine) and the configured machines.
* ``oee.py`` - OEE: one machine (with FactoryDB's daily average for multi-day periods) and plant-wide.
* ``production.py`` - Production: one machine and plant-wide (FactoryDB Production screen / Part Count Query by default).
* ``downtime.py`` - Downtime: one machine and plant-wide.
* ``rejections.py`` - Rejections: one machine and plant-wide, with the processed-parts denominator rule.
* ``metrics.py`` - Shared by comparison and ranking: the per-machine metric table, coverage assessment and common-period values.
* ``comparison.py`` - Machine comparison (compare_machine_analytics).
* ``ranking.py`` - Machine ranking by one metric (rank_machines_by_metric).
* ``shifts.py`` - Shift-wise analytics entry point (the calculation is in analytics/shift_analytics.py).
* ``performance.py`` - The machine performance investigation (where time and output were lost).
* ``work_orders.py`` - Part-wise OEE, operator-wise OEE and the machine-recorded Work Order report.
"""
from __future__ import annotations

from analytics.engine._common import (  # noqa: F401
    _canonical_ids,
    _day_windows,
    _err,
    _from_result,
    _guard,
    _minutes,
    _period,
    _prefetch_fleet,
    _resolve_machine,
    _scope,
    _to_date,
    get_service,
)
from analytics.engine.catalogue import (  # noqa: F401
    get_all_machines,
    get_db_date_range,
    get_machine_db_date_range,
)
from analytics.engine.oee import (  # noqa: F401
    _DAILY_COMPONENTS,
    _apply_daily_average,
    _oee_payload,
    calculate_oee,
    get_oee_analytics,
)
from analytics.engine.production import (  # noqa: F401
    get_machine_production_summary,
    get_production_summary,
)
from analytics.engine.downtime import (  # noqa: F401
    get_downtime_analytics,
    get_machine_downtime,
)
from analytics.engine.rejections import (  # noqa: F401
    COUNTER_COVERAGE_COMPLETE,
    _processed_count_denominator,
    get_machine_rejection,
    get_rejection_analytics,
)
from analytics.engine.metrics import (  # noqa: F401
    UTILIZATION_METRICS,
    _COVERAGE_ONLY_REASONS,
    _OEE_FEATURE,
    _PrefetchedBounds,
    _RANKING_METRICS,
    _common_period_comparison,
    _common_period_ranking,
    _comparison_coverage,
    _coverage_prefetched,
    _effective_scenario,
    _metric_table,
    _non_coverage_partial,
    _per_machine,
    _production_screen_rank_values,
    _rank_rows,
    _warm_machine_clocks,
)
from analytics.engine.comparison import (  # noqa: F401
    compare_machine_analytics,
)
from analytics.engine.ranking import (  # noqa: F401
    rank_machines_by_metric,
)
from analytics.engine.shifts import (  # noqa: F401
    get_shift_analytics,
)
from analytics.engine.performance import (  # noqa: F401
    investigate_machine_performance,
)
from analytics.engine.work_orders import (  # noqa: F401
    _breakdown_envelope,
    _granularity,
    _work_order_scope,
    get_operator_wise_oee,
    get_part_wise_oee,
    get_work_order_production,
)
