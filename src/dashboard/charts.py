import re
import threading
import uuid
import streamlit as st
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go

# THEME — matches dashboard/styles.py CSS variables so charts
# blend into the same glassmorphism / blue-cyan dark theme as
# the rest of the app (hero, analysis cards, buttons, etc.)
CHART_BG   = "rgba(0,0,0,0)"          # transparent plot area -> sits on app bg
PAPER_BG   = "#111925"          # transparent paper -> no boxed-in look
FONT_COLOR = "#9aaabe"                # --text-secondary
TITLE_COLOR = "#e9eff7"               # accent blue used across the app
GRID_COLOR = "rgba(255,255,255,0.08)" # --border-soft

# a value the source did not record (shown instead of "n/a"; never shown as 0)
NOT_RECORDED = "Not recorded"

COLORS = [
    "#78aaff",  # --primary
    "#7dd6de",  # --secondary
    "#75c9a3",  # --success
    "#e5b56b",  # --warning
    "#ee9399",  # --danger
    "#8B5CF6",  # violet accent
    "#60A5FA",  # light blue accent (extra category overflow)
]


def chart_layout(fig, title):
    fig.update_layout(
        title=dict(
            text=title,
            font=dict(color=TITLE_COLOR, size=16, family="Inter, Segoe UI, sans-serif"),
        ),
        template="plotly_dark",
        paper_bgcolor=PAPER_BG,
        plot_bgcolor=CHART_BG,
        font=dict(color=FONT_COLOR, family="Inter, Segoe UI, sans-serif"),
        height=420,
        margin=dict(l=24, r=24, t=70, b=35),
        colorway=COLORS,
        dragmode="zoom",
        legend=dict(
            bgcolor="rgba(0,0,0,0)",
            bordercolor=GRID_COLOR,
            borderwidth=0,
            orientation="h", y=-0.2, x=0,
            font=dict(color=FONT_COLOR),
        ),
        hoverlabel=dict(
            bgcolor="#1E293B",
            bordercolor="#78aaff",
            font=dict(color="#F8FAFC", family="Inter, Segoe UI, sans-serif"),
        ),
    )
    fig.update_xaxes(gridcolor=GRID_COLOR, zerolinecolor=GRID_COLOR, linecolor=GRID_COLOR, automargin=True, nticks=10)
    fig.update_yaxes(gridcolor=GRID_COLOR, zerolinecolor=GRID_COLOR, linecolor=GRID_COLOR, automargin=True)
    return fig


def _check_columns(df, required, chart_name):
    """Return True if all required columns are present, else warn and return False."""
    missing = [c for c in required if c not in df.columns]
    if missing:
        st.warning(f"{chart_name}: missing columns {missing}.")
        return False
    return True


# MACHINE DISPLAY CONSISTENCY
# Every chart below plots per-machine data keyed by machine_id. Machine
# names are never hardcoded here - they come from the same DB-backed
# resolver (llm/machine_resolver.py) already used everywhere else in
# the app (dashboard/ui.py, llm/assistant.py), so a newly added machine
# picks up correct display automatically with no changes to this file.

def _machine_name(machine_id):
    """Just the machine name (falls back to the raw ID if unresolvable) - used for axis/legend labels where space is limited."""
    if not machine_id:
        return machine_id
    from llm.machine_resolver import get_resolver
    try:
        name = get_resolver().get_name(machine_id)
        return name or machine_id
    except Exception:
        return machine_id


def _machine_display(machine_id):
    """'<Machine Name>' (with its ID only when two machines share a name) - used wherever there's room for the full preferred format (legends, tooltips, tables)."""
    if not machine_id:
        return machine_id
    from llm.machine_resolver import get_resolver
    try:
        return get_resolver().get_display_name(machine_id)
    except Exception:
        return machine_id


def _add_machine_display_columns(df, id_col="machine_id"):
    """
    Add "Machine Name" (name only, for axis labels) and "Machine"
    ("<Name> (ID)", for legends/hover) columns derived from `id_col`, so
    every plant-wide chart shows machine names instead of bare IDs
    without duplicating the lookup logic per chart.
    """
    if id_col not in df.columns:
        return df
    df = df.copy()
    df["Machine Name"] = df[id_col].apply(_machine_name)
    df["Machine"] = df[id_col].apply(_machine_display)
    return df


# STABLE CHART KEYS
# A chart's key must stay the same across reruns: a new random key on every rerun made the browser drop and redraw
# every Plotly chart in the chat history each time anything happened (slow, especially over a tunnel). render_chart()
# sets the message's prefix; each chart drawn under it gets "<prefix>_<name>_<n>". Thread-local because every
# browser session runs its script in its own thread.
_KEYS = threading.local()


def begin_chart_keys(prefix):
    _KEYS.prefix, _KEYS.seen = str(prefix), {}


def _chart_key(name):
    if getattr(_KEYS, "seen", None) is None:
        begin_chart_keys("chart")
    n = _KEYS.seen.get(name, 0)
    _KEYS.seen[name] = n + 1
    return f"chart_{_KEYS.prefix}_{name}_{n}"


# FIGURE BUILDERS
# Each _fig_* function below contains the exact same chart-building
# code that used to live directly inside the matching render_* function
# - same chart type, same columns, same colors, same layout. Nothing
# about how a chart looks or what data it uses has changed. The only
# change is that figure construction now returns the Plotly Figure
# object instead of immediately handing it to st.plotly_chart, so the
# same figure can be reused for the PDF export (dashboard/reports.py)
# without duplicating any chart logic. render_* (further below) is
# still the only thing that actually draws a chart on screen, and it
# behaves 100% identically to before.

def _oee_values(data) -> bool:
    """True when the OEE result has at least one calculated value (OEE, a component or a utilization)."""
    if not isinstance(data, dict):
        return bool(data)
    return any(data.get(k) is not None for k in ("oee", "availability", "performance", "quality", "utilization",
                                                  "effective_utilization", "capacity_utilization"))


def _fig_oee(data):
    """
    Bar chart: Availability / Performance / Quality / OEE (%).
    Data source: analytics calculate_oee → data dict.
    """
    values = [
        data.get("availability"),
        data.get("performance"),
        data.get("quality"),
        data.get("oee"),
    ]
    labels = ["Availability", "Performance", "Quality", "OEE"]
    components = [v for v in values[:3] if v is not None]
    lowest = min(components) if len(components) == 3 else None
    # OEE is the headline bar; the lowest component is highlighted (a missing value is left empty, never 0).
    colors = []
    for label, value in zip(labels, values):
        if label == "OEE":
            colors.append(COLORS[0])
        elif lowest is not None and value == lowest:
            colors.append("#d9534f")
        else:
            colors.append("#9aa5b1")
    fig = go.Figure(go.Bar(
        x=labels, y=values, marker_color=colors,
        text=[(NOT_RECORDED if v is None else f"{v:.1f}%") for v in values], textposition="outside",
    ))
    if lowest is not None:
        fig.add_annotation(x=labels[values.index(lowest)], y=lowest, text="lowest component", showarrow=True,
                           arrowhead=2, ay=-40)
    fig.update_yaxes(range=[0, 110], title="Percentage (%)")
    fig.update_xaxes(title="OEE component")
    chart_layout(fig, "OEE and its components (%)")
    fig.update_layout(showlegend=False)
    return fig


def _fig_shift(data):
    """Shift-wise result (get_shift_analytics): one bar per configured shift; OEE family shows all components.
    Shifts without a recorded value have no bar (missing data is never drawn as zero)."""
    shifts = data.get("shifts") or []
    if not shifts:
        return None
    metric = data.get("metric") or "oee"
    key = data.get("value_key") or metric
    scope = ""
    common = data.get("common_days") or {}
    if not data.get("comparable") and common.get("shifts"):
        # same scope as the answer: the production days on which every shift has records
        shifts = common["shifts"]
        scope = f" (over the {common.get('day_count')} day(s) every shift recorded)"
    names = [str(s.get("shift")) for s in shifts]
    fig = go.Figure()
    if metric in ("oee", "availability", "performance", "quality"):
        for i, (k, label) in enumerate((("oee", "OEE"), ("availability", "Availability"),
                                        ("performance", "Performance"), ("quality", "Quality"))):
            fig.add_trace(go.Bar(name=label, x=names, y=[s.get(k) for s in shifts],
                                 marker_color=COLORS[i % len(COLORS)]))
        fig.update_layout(barmode="group")
        fig.update_yaxes(range=[0, 105], title="Percentage (%)")
    else:
        unit = {"downtime_minutes": "Downtime (min)", "rejected": "Rejected quantity",
                "production": "Parts"}.get(key, key)
        shown = (lambda v: _hours_text(v)) if key == "downtime_minutes" else (lambda v: v)
        fig.add_trace(go.Bar(x=names, y=[s.get(key) for s in shifts], marker_color=COLORS[0],
                             text=[("not recorded" if s.get(key) is None else shown(s.get(key))) for s in shifts],
                             textposition="outside"))
        fig.update_yaxes(title=unit)
        if key == "downtime_minutes":
            _minutes_hover_hms(fig)
    fig.update_xaxes(title="Configured shift")
    title = {"oee": "OEE", "downtime": "downtime", "rejection": "rejections"}.get(metric, metric)
    chart_layout(fig, f"Shift-wise {title} — {data.get('machine_name') or ''}{scope}".strip(" —"))
    return fig


def _fig_ranking(data):
    """Ranking bars (sorted as the backend ranked them); values over partial coverage are drawn lighter."""
    rows = data.get("ranking") or []
    if len(rows) < 2:
        return None
    # every ranked machine, each labelled (a 20-row cap hid part of a plant-wide ranking)
    labels = [r.get("machine_name") or _machine_name(r.get("machine_id")) for r in rows]
    comparable = (data.get("coverage") or {}).get("scenario") in (None, "A")
    colors = [COLORS[0] if comparable or not r.get("partial_coverage") else "#b8c2cc" for r in rows]
    metric = str(data.get("metric") or "")
    pct = metric in ("oee", "availability", "performance", "quality", "rejection_rate", "utilization", "effective_utilization",
                     "capacity_utilization")
    values = [r.get("value") for r in rows]
    fig = go.Figure(go.Bar(y=labels[::-1], x=values[::-1], orientation="h", marker_color=colors[::-1],
                           text=[None if v is None else (f"{v:.1f}%" if pct else f"{v:,.0f}") for v in values][::-1],
                           textposition="outside", cliponaxis=False))
    chart_layout(fig, f"Ranking by {metric.replace('_', ' ')}"
                 + ("" if comparable else " (recorded values; coverage differs)"))
    fig.update_yaxes(dtick=1, automargin=True, title="Machine")
    fig.update_xaxes(title=metric.replace("_", " ").capitalize() + (" (%)" if pct else ""))
    fig.update_layout(showlegend=False, height=max(300, 26 * len(rows) + 120))
    return fig


def _fig_machine_downtime(data):
    """
    Donut chart: downtime breakdown by reason for a single machine.
    Data source: data["downtime_by_reason"] → list of {reason, minutes}
    """
    reasons = data.get("downtime_by_reason", [])
    if not reasons:
        return None

    df = pd.DataFrame(reasons)
    if df.empty or not _check_columns(df, ["reason", "minutes"], "Machine Downtime"):
        return None
    # Shares are of the TOTAL downtime (same base as the answer): downtime without a recorded reason code is its
    # own slice instead of being silently left out (which inflated every reason's share).
    total = data.get("total_downtime_minutes")
    rest = round(float(total) - float(df["minutes"].fillna(0).sum()), 2) if total is not None else 0
    if rest > 0.01:
        df = pd.concat([df, pd.DataFrame([{"reason": "Not attributed to a reason", "minutes": rest}])], ignore_index=True)

    fig = px.pie(
        df,
        names="reason",
        values="minutes",
        hole=0.45,
        color_discrete_sequence=COLORS,
    )
    chart_layout(fig, "Downtime by Reason (minutes)")
    return _minutes_hover_hms(fig)


def _fig_plant_downtime(data):
    """
    Bar chart: downtime per machine, plant-wide.
    Data source: list of {machine_id, machine_name, downtime_minutes, ...}
    (field is downtime_minutes, not total_downtime)
    """
    if isinstance(data, dict):
        # get_downtime_analytics returns {"machines": [...], "coverage": {...}, "total_downtime_minutes": ...}
        data = data.get("machines") or []
    if not data:
        return None

    df = pd.DataFrame(data)
    if df.empty or not _check_columns(df, ["machine_id", "downtime_minutes"], "Plant Downtime"):
        return None

    # Machines with no data / unavailable carry downtime_minutes=None; don't plot them as bars
    df = df[df["downtime_minutes"].notna()]
    if df.empty:
        return None

    df = _add_machine_display_columns(df)
    fig = px.bar(
        df,
        x="Machine Name",
        y="downtime_minutes",
        color="Machine Name",
        color_discrete_sequence=COLORS,
        hover_name="Machine",
        labels={"downtime_minutes": "Downtime (min)", "Machine Name": "Machine"},
    )
    chart_layout(fig, "Plant Downtime by Machine (minutes)")
    fig.update_layout(showlegend=False)          # each bar is already named on the axis
    return _minutes_hover_hms(fig)


def _fig_machine_rejection(data):
    """
    One machine's rejections (analytics_engine.get_machine_rejection): rejected quantity by recorded reason, or -
    when no reason rows exist - good vs rejected parts. Legacy payloads with daily_data keep the daily chart.
    """
    rows = data.get("daily_data", [])
    if not rows:
        reasons = [r for r in data.get("by_reason") or [] if (r.get("quantity") or 0) > 0]
        if reasons:
            df = pd.DataFrame(reasons).sort_values("quantity")
            df["label"] = df["reason"].astype(str)
            fig = px.bar(df, x="quantity", y="label", orientation="h", color_discrete_sequence=[COLORS[4]],
                         hover_data={"description": True, "entries": True, "label": False},
                         labels={"quantity": "Rejected parts", "label": "Reason", "entries": "Entries"})
            chart_layout(fig, f"Rejected Parts by Reason — {_machine_name(data.get('machine_id'))}")
            fig.update_layout(height=max(320, 60 + 34 * len(df)))
            return fig
        good, rejected = data.get("total_good"), data.get("total_rejection")
        if good is None or rejected is None:
            return None
        fig = go.Figure(go.Bar(x=["Good", "Rejected"], y=[good, rejected], marker_color=[COLORS[2], COLORS[4]]))
        chart_layout(fig, f"Good vs Rejected Parts — {_machine_name(data.get('machine_id'))}")
        return fig

    df = pd.DataFrame(rows)
    if df.empty or not _check_columns(df, ["date", "production", "rejection", "good"], "Machine Rejection"):
        return None

    fig = go.Figure()
    fig.add_trace(go.Bar(
        name="Production",
        x=df["date"],
        y=df["production"],
        marker_color=COLORS[0],
    ))
    fig.add_trace(go.Bar(
        name="Good",
        x=df["date"],
        y=df["good"],
        marker_color=COLORS[1],
    ))
    fig.add_trace(go.Bar(
        name="Rejection",
        x=df["date"],
        y=df["rejection"],
        marker_color=COLORS[4],
    ))
    fig.update_layout(barmode="group")
    chart_layout(fig, "Daily Production vs Rejection")
    return fig


def _fig_metric_trend(data):
    """Line chart: one line per machine over the trend periods (analytics get_metric_trend). Missing periods are
    gaps, never zero."""
    machines = (data or {}).get("machines") or []
    fig = go.Figure()
    for i, m in enumerate(machines):
        series = m.get("series") or []
        if not series:
            continue
        fig.add_trace(go.Scatter(x=[p.get("period") for p in series], y=[p.get("value") for p in series],
                                 mode="lines+markers", connectgaps=False,
                                 name=m.get("machine_name") or _machine_name(m.get("machine_id")),
                                 line=dict(color=COLORS[i % len(COLORS)])))
    # a trend needs at least two recorded periods on one line; a single value is answered by the text and table
    if not any(sum(v is not None for v in t.y) >= 2 for t in fig.data):
        return None
    unit = data.get("unit") or ""
    metric = str(data.get("metric") or "value")
    label = metric.upper() if metric == "oee" else metric.capitalize()
    chart_layout(fig, f"{label} trend by {data.get('granularity') or 'period'}" + (f" ({unit})" if unit else ""))
    fig.update_yaxes(title_text=f"{label}{f' ({unit})' if unit else ''}")
    fig.update_xaxes(title_text={"day": "Date"}.get(data.get("granularity"), str(data.get("granularity") or "Period").capitalize()))
    return fig


def _fig_investigation(data):
    """Bar chart: where the period's time went (running / idle / alarm / offline ...), investigate_machine_performance."""
    rows = [r for r in (data or {}).get("time_breakdown") or [] if r.get("hours") is not None]
    if not rows:
        return None
    df = pd.DataFrame(rows)
    fig = px.bar(df, x="state", y="hours", color="state", color_discrete_sequence=COLORS,
                 hover_data={"share_of_period_pct": True},
                 labels={"state": "Machine state", "hours": "Hours", "share_of_period_pct": "Share of period (%)"})
    fig.update_layout(showlegend=False)
    chart_layout(fig, f"Where the Time Went — {data.get('machine_name') or _machine_name(data.get('machine_id'))}")
    return fig


def _fig_alarm_codes(data, top=10):
    """Bar chart: the alarm codes recorded most often in the period (get_machine_alarm_history by_code)."""
    codes = [c for c in (data or {}).get("by_code") or [] if (c.get("count") or c.get("episodes"))]
    if not codes:
        return None
    unit = (data or {}).get("counting_unit") or "records"
    df = pd.DataFrame(codes)
    df["n"] = df.get("count", df.get("episodes"))
    df = df.sort_values("n", ascending=False).head(top).iloc[::-1]
    df["label"] = df.apply(lambda r: f"{r['alarm_code']} " + (f"– {r['description']}" if r.get("description") else ""),
                           axis=1)
    fig = px.bar(df, x="n", y="label", orientation="h", color_discrete_sequence=[COLORS[3]],
                 labels={"n": f"Alarm {unit}", "label": "Alarm"})
    chart_layout(fig, f"Most Frequent Alarms — {data.get('machine_name') or _machine_name(data.get('machine_id'))}")
    fig.update_layout(height=max(320, 60 + 34 * len(df)))
    return fig


def _setup_rows(data):
    """[(machine name, setup minutes, setup episodes|None)] for one or several machines (get_machine_setup_time)."""
    data = data or {}
    entries = ([(mid, (r or {}).get("data") or {}) for mid, r in data["machines"].items()]
               if isinstance(data.get("machines"), dict) else [(data.get("machine_id"), data)])
    rows = []
    for mid, d in entries:
        if d.get("actual_setup_seconds") is None:
            continue
        counted = (d.get("setup_event_count_status") or {}).get("status") == "AVAILABLE"
        rows.append((d.get("machine_name") or _machine_name(mid), round(float(d["actual_setup_seconds"]) / 60, 1),
                     d.get("setup_event_count") if counted else None))
    return rows


# state -> (legend label, colour): running green, idle amber, alarm red, offline grey - the status colours of the
# Machine Status screen
_STATE_STYLE = (("WORKING", "Running", "#34d399"), ("IDLE", "Idle", "#fbbf24"), ("ALARM", "In alarm", "#f87171"),
                ("OFFLINE", "Offline", "#94a3b8"))


def _fig_status_history(data):
    """Recorded status over the period: one horizontal bar per machine, split into hours running, idle, in alarm and
    offline (get_status_history)."""
    machines = (data or {}).get("machines") or []
    if not machines:
        return None
    names = [m.get("machine_name") or _machine_name(m.get("machine_id")) for m in machines]
    fig = go.Figure()
    for key, label, colour in _STATE_STYLE:
        hours = [round(((m.get("seconds_by_state") or {}).get(key, 0)) / 3600, 2) for m in machines]
        if not any(hours):
            continue
        shares = [f"{(h * 3600 / m['total_seconds'] * 100):.0f}%" if m.get("total_seconds") else ""
                  for h, m in zip(hours, machines)]
        fig.add_trace(go.Bar(y=names, x=hours, name=label, orientation="h", marker_color=colour,
                             customdata=shares, hovertemplate=f"%{{y}}<br>{label}: %{{x}} h (%{{customdata}})"
                                                              "<extra></extra>"))
    fig.update_layout(barmode="stack", height=max(260, 70 + 34 * len(machines)))
    chart_layout(fig, "Time in each state (hours)")
    fig.update_yaxes(autorange="reversed", nticks=len(machines) + 1)
    fig.update_xaxes(title_text="Hours")
    return fig


def _fig_setup(data):
    """Bar chart of setup minutes per machine - only when several machines are compared."""
    rows = _setup_rows(data)
    if len(rows) < 2:
        return None
    df = pd.DataFrame(rows, columns=["Machine", "Setup (min)", "Setup episodes"])
    fig = px.bar(df, x="Machine", y="Setup (min)", color="Machine", color_discrete_sequence=COLORS)
    chart_layout(fig, "Setup Time by Machine (minutes)")
    return _minutes_hover_hms(fig)


def _fig_plant_rejection(data):
    """
    Bar chart: rejection_rate per machine, plant-wide.
    Analytics field: rejection_rate (already correct in analytics engine).
    """
    if not data:
        return None

    df = pd.DataFrame(data)
    if df.empty or not _check_columns(df, ["machine_id", "rejection_rate"], "Plant Rejection"):
        return None

    df = _add_machine_display_columns(df)
    fig = px.bar(
        df,
        x="Machine Name",
        y="rejection_rate",
        color="Machine Name",
        color_discrete_sequence=COLORS,
        hover_name="Machine",
        labels={"rejection_rate": "Rejection Rate (%)", "Machine Name": "Machine"},
    )
    chart_layout(fig, "Plant Rejection Rate by Machine (%)")
    fig.update_layout(showlegend=False)          # each bar is already named on the axis
    return fig


def _fig_comparison(data, raw=None):
    """
    Grouped bar chart: availability / performance / quality / OEE for
    every compared machine (2, 3, 5, ... or every machine plant-wide -
    each row becomes its own bar group, colors cycle via COLORS).
    Analytics fields: availability, performance, quality, oee.
    """
    if not data:
        return None

    raw = raw or {}
    asked = list((raw.get("presentation") or {}).get("compare_metrics") or [])
    oee_family = ["availability", "performance", "quality", "oee"]
    names = {r.get("machine_id"): r.get("machine_name") or _machine_name(r.get("machine_id")) for r in data}
    counted = [m for m in asked if m not in oee_family]
    if counted:
        # A counted metric (downtime / production / rejected quantity) gets its own chart. When the machines'
        # records cover different spans, the like-for-like values over the common period are charted (and the
        # title says so); otherwise the requested-period values.
        metric = counted[0]
        common = raw.get("common_period") or {}
        values, basis = None, ""
        if metric == "production" and (common.get("production") or {}).get("values"):
            values = common["production"]["values"]
            basis = f" — over the {common['production'].get('shift_count')} shift(s) every machine recorded"
        elif metric != "production" and (common.get("metrics") or {}).get("rows"):
            mt = common["metrics"]
            values = {r["machine_id"]: r.get(metric) for r in mt["rows"]}
            basis = f" — common recorded period {str(mt.get('start'))[:16]} to {str(mt.get('end'))[:16]}"
        if values is None:
            values = {r["machine_id"]: r.get(metric) for r in data}
        labels = {"downtime": "Downtime (min)", "production": "Parts", "rejection": "Rejected quantity",
                  "utilization": "Utilization (%)"}
        mids = [m for m in values if values[m] is not None]
        if len(mids) < 2:
            return None
        is_pct = metric == "utilization"
        text = (lambda v: f"{v:.1f}%") if is_pct else _hours_text if metric == "downtime" else (lambda v: f"{v:,.0f}")
        # horizontal bars sorted by value: every machine is labelled, however many are compared
        mids.sort(key=lambda m: values[m])
        fig = go.Figure(go.Bar(y=[names.get(m) or _machine_name(m) for m in mids], x=[values[m] for m in mids],
                               orientation="h", marker_color=COLORS[0],
                               text=[text(values[m]) for m in mids], textposition="outside", cliponaxis=False))
        fig.update_xaxes(title=labels.get(metric, metric), range=[0, 105] if is_pct else None)
        fig.update_yaxes(automargin=True, dtick=1, title="Machine")
        chart_layout(fig, f"{labels.get(metric, metric).split(' (')[0]} by machine{basis}")
        fig.update_layout(showlegend=False, height=max(320, 26 * len(mids) + 120))
        return _minutes_hover_hms(fig) if metric == "downtime" else fig

    df = pd.DataFrame(data)
    if df.empty or not _check_columns(df, ["machine_id"] + oee_family, "Machine Comparison"):
        return None
    metrics = [m for m in oee_family if m in asked] or oee_family
    fig = go.Figure()
    for i, (_, row) in enumerate(df.iterrows()):
        fig.add_trace(go.Bar(
            name=names.get(row["machine_id"]) or _machine_name(row["machine_id"]),
            x=metrics,
            y=[row[m] for m in metrics],
            marker_color=COLORS[i % len(COLORS)],
        ))
    fig.update_layout(barmode="group")
    fig.update_xaxes(title="Metric")
    fig.update_yaxes(title="Percentage (%)")
    scenario = (raw.get("coverage") or {}).get("scenario")
    chart_layout(fig, "Machine Comparison — OEE Metrics (%)"
                 + ("" if scenario in (None, "A") else " (recorded values; coverage differs)"))
    return fig


def _fig_production(data):
    """
    Bar chart: production count per machine, plant-wide.
    Data source: data["machines"] -> list of {machine_id, production, ...}
    (field is production, not total_production)
    """
    if data.get("calculation_method") == "production_screen":
        rows = [row for row in data.get("daily_data", []) if row.get("state") == "SUCCESS"]
        if not rows:
            return None
        df = pd.DataFrame(rows)
        if df.empty or not _check_columns(df, ["date", "shift", "production"], "Production by Shift"):
            return None
        # Plant results contain one row per machine/date/shift. Aggregate only
        # observed rows so missing source days never appear as zero production.
        df = df.groupby(["date", "shift"], as_index=False, sort=False)["production"].sum()
        df["shift"] = df["shift"].map(lambda v: str(v) if str(v).lower().startswith("shift") else f"Shift {v}")
        shift_order = list(dict.fromkeys(f"Shift {row['shift']}" for row in rows))
        fig = px.bar(
            df, x="date", y="production", color="shift", barmode="group",
            category_orders={"shift": shift_order}, color_discrete_sequence=COLORS,
            labels={"production": "Parts produced", "date": "Date", "shift": "Shift"},
        )
        chart_layout(fig, "Production by Shift")
        return fig

    rows = data.get("machines", [])
    if not rows:
        return None

    df = pd.DataFrame(rows)
    if df.empty or not _check_columns(df, ["machine_id", "production"], "Production Summary"):
        return None

    df = _add_machine_display_columns(df)
    fig = px.bar(
        df,
        x="Machine Name",
        y="production",
        color="Machine Name",
        color_discrete_sequence=COLORS,
        hover_name="Machine",
        labels={"production": "Parts produced", "Machine Name": "Machine"},
    )
    chart_layout(fig, "Production Summary by Machine")
    fig.update_layout(showlegend=False)          # each bar is already named on the axis
    return fig


_GRANULARITY_LABEL = {"day": "Daily", "week": "Weekly", "month": "Monthly", "quarter": "Quarterly"}


def default_granularity(n_days):
    """Readable bar density (presentation only; totals are unchanged): <= 31 days daily, <= 182 weekly,
    <= 3 years monthly, otherwise quarterly."""
    if n_days <= 31:
        return "day"
    if n_days <= 182:
        return "week"
    if n_days <= 1096:
        return "month"
    return "quarter"


def _fig_production_bucketed(df, level):
    """Production per shift summed into weeks / months / quarters. A bucket in which a shift has no recorded
    occurrence at all has no bar (a visible gap); buckets with only some recorded occurrences are marked in the
    hover text. Sums of the same Production-screen values - the period total is unchanged."""
    d = df.copy()
    d["date"] = pd.to_datetime(d["date"])
    freq = {"week": "W-MON", "month": "MS", "quarter": "QS"}[level]
    d["bucket"] = d["date"].dt.to_period({"week": "W", "month": "M", "quarter": "Q"}[level]).dt.start_time
    g = d.groupby(["bucket", "shift"], sort=True).agg(
        production=("production", lambda s: s.sum(min_count=1)),
        recorded=("production", lambda s: int(s.notna().sum())),
        occurrences=("production", "size")).reset_index()
    full = pd.date_range(g["bucket"].min(), g["bucket"].max(), freq=freq)
    shifts = list(dict.fromkeys(d["shift"].astype(str)))
    fig = go.Figure()
    for i, sh in enumerate(shifts):
        part = g[g["shift"].astype(str) == sh].set_index("bucket").reindex(full)
        fig.add_trace(go.Bar(
            name=f"Shift {sh}", x=part.index, y=part["production"], marker_color=COLORS[i % len(COLORS)],
            customdata=list(zip(part["recorded"].fillna(0).astype(int), part["occurrences"].fillna(0).astype(int))),
            hovertemplate="%{x|%Y-%m-%d}: %{y} parts<br>%{customdata[0]} of %{customdata[1]} shifts recorded"
                          "<extra>" + f"Shift {sh}" + "</extra>"))
    fig.update_layout(barmode="stack")
    gaps = int((g["recorded"] == 0).sum())
    chart_layout(fig, f"{_GRANULARITY_LABEL[level]} production by shift"
                 + (f" ({gaps} period(s) without records shown as gaps)" if gaps else ""))
    fig.update_yaxes(title="Parts produced")
    fig.update_xaxes(title="Period")
    return fig


def _fig_machine_production(data, granularity=None):
    """
    Line chart: daily production trend for a single machine.
    Data source: data["daily_data"] -> list of {date, production, ...}
    (field is production, not production_count)
    """
    rows = data.get("daily_data", [])
    if not rows:
        return None

    df = pd.DataFrame(rows)
    if data.get("calculation_method") == "production_screen":
        states = df.get("state", pd.Series(index=df.index, dtype=object))
        if not (states == "SUCCESS").any() or not _check_columns(df, ["date", "shift", "production"],
                                                                  "Production by Shift"):
            return None
        # Every elapsed date stays on the axis: a shift without records has no bar (a visible gap, never zero).
        # Shifts that have not started yet are left out.
        df = df[states != "NOT_STARTED"].copy()
        df.loc[df["state"] != "SUCCESS", "production"] = None
        level = granularity or default_granularity(df["date"].nunique())
        if level != "day":
            return _fig_production_bucketed(df, level)
        df["shift"] = df["shift"].map(lambda v: str(v) if str(v).lower().startswith("shift") else f"Shift {v}")
        shift_order = list(dict.fromkeys(str(value) for value in df["shift"].tolist()))
        fig = px.bar(
            df, x="date", y="production", color="shift", barmode="group",
            category_orders={"shift": shift_order, "date": list(dict.fromkeys(df["date"].tolist()))},
            color_discrete_sequence=COLORS,
            labels={"production": "Parts produced", "date": "Date", "shift": "Shift"},
        )
        fig.update_xaxes(type="category")
        gaps = int((df["state"] == "NO_DATA").sum())
        chart_layout(fig, "Production by Shift" + (f" ({gaps} shift(s) without records shown as gaps)" if gaps else ""))
        return fig
    if df.empty or not _check_columns(df, ["date", "production"], "Machine Production"):
        return None

    fig = px.line(
        df,
        x="date",
        y="production",
        markers=True,
        labels={"production": "Parts produced", "date": "Date"},
    )
    fig.update_traces(line_color=COLORS[0], marker_color=COLORS[6])
    chart_layout(fig, "Daily Production Trend")
    if len(df) > 60:
        fig.update_traces(mode="lines")
        fig.update_xaxes(type="date", rangeslider=dict(visible=True, thickness=0.1))
    return fig


# RENDERERS — draw a _fig_* result to the screen. Same on-screen
# behavior (messages, chart types, keys) as before the refactor.

def render_oee_chart(data):
    if not data:
        st.warning("No chart data available.")
        return
    try:
        fig = _fig_oee(data)
        st.plotly_chart(fig, theme=None, width="stretch", key=_chart_key("oee"))
    except Exception as e:
        st.warning(f"Unable to render OEE chart: {e}")


def render_machine_downtime(data):
    if not data.get("downtime_by_reason", []):
        st.info("No downtime breakdown data available.")
        return
    try:
        fig = _fig_machine_downtime(data)
        if fig is None:
            st.warning("No chart data available.")
            return
        st.plotly_chart(fig, theme=None, width="stretch", key=_chart_key("downtime"))
    except Exception as e:
        st.warning(f"Unable to render machine downtime chart: {e}")


def render_plant_downtime(data):
    if not data:
        st.warning("No chart data available.")
        return
    try:
        fig = _fig_plant_downtime(data)
        if fig is None:
            return
        st.plotly_chart(fig, theme=None, width="stretch", key=_chart_key("plant_dt"))
    except Exception as e:
        st.warning(f"Unable to render plant downtime chart: {e}")


def render_machine_rejection(data):
    try:
        fig = _fig_machine_rejection(data)
        if fig is None:
            st.warning("No chart data available.")
            return
        st.plotly_chart(fig, theme=None, width="stretch", key=_chart_key("rej"))
    except Exception as e:
        st.warning(f"Unable to render machine rejection chart: {e}")


def render_plant_rejection(data):
    if not data:
        st.warning("No chart data available.")
        return
    try:
        fig = _fig_plant_rejection(data)
        if fig is None:
            return
        st.plotly_chart(fig, theme=None, width="stretch", key=_chart_key("plant_rej"))
    except Exception as e:
        st.warning(f"Unable to render plant rejection chart: {e}")


def render_comparison(data, raw=None):
    if not data:
        st.warning("No chart data available.")
        return
    try:
        fig = _fig_comparison(data, raw)
        if fig is None:
            return
        st.plotly_chart(fig, theme=None, width="stretch", key=_chart_key("compare"))
    except Exception as e:
        st.warning(f"Unable to render comparison chart: {e}")


def render_production(data):
    if not data.get("machines", []):
        st.info("No production summary data available.")
        return
    try:
        fig = _fig_production(data)
        if fig is None:
            return
        st.plotly_chart(fig, theme=None, width="stretch", key=_chart_key("prod"))
    except Exception as e:
        st.warning(f"Unable to render production summary chart: {e}")


def render_machine_production(data, key_prefix=""):
    if not data.get("daily_data", []):
        st.info("No daily production data available.")
        return
    try:
        level = None
        n_days = len({r.get("date") for r in data.get("daily_data") or []})
        if data.get("calculation_method") == "production_screen" and n_days > 31:
            options = [k for k in ("day", "week", "month", "quarter") if k != "day" or n_days <= 400]
            default = default_granularity(n_days)
            st.caption("Chart buckets sum recorded production by shift; totals and the detailed table are unchanged.")
            level = st.radio("Chart granularity", options, index=options.index(default), horizontal=True,
                             format_func=_GRANULARITY_LABEL.get, key=f"gran_{key_prefix}_{data.get('machine_id')}_{n_days}")
        fig = _fig_machine_production(data, level)
        if fig is None:
            return
        show_chart(size_for_screen(fig), _chart_key("machine_prod"))
    except Exception as e:
        st.warning(f"Unable to render machine production chart: {e}")


def render_chart(function_name, raw_data, key_prefix=""):
    """
    Route to the correct renderer.
    All renderers guard against empty DataFrames and missing columns.
    """
    data = raw_data.get("data", raw_data)
    begin_chart_keys(key_prefix or function_name)       # stable keys: same chart, same key on every rerun

    try:
        if function_name in ("calculate_oee", "get_oee_analytics"):
            render_oee_chart(data)

        elif function_name == "get_machine_downtime":
            render_machine_downtime(data)

        elif function_name == "get_downtime_analytics":
            render_plant_downtime(data)

        elif function_name == "get_machine_rejection":
            render_machine_rejection(data)

        elif function_name == "get_rejection_analytics":
            render_plant_rejection(data)

        elif function_name == "compare_machine_analytics":
            render_comparison(data, raw_data)

        elif function_name in ("get_production_summary", "get_plant_production_summary"):
            render_production(data)

        elif function_name == "get_machine_production_summary":
            render_machine_production(data, key_prefix)

        elif function_name in ("get_shift_analytics", "rank_machines_by_metric"):
            fig = _fig_shift(data) if function_name == "get_shift_analytics" else _fig_ranking(data)
            if fig is None:
                st.info("No chart is shown: there are not enough recorded values to compare.")
            else:
                show_chart(size_for_screen(fig), _chart_key(function_name))

        else:
            # every other chart is a plain figure; ui.py only calls this when get_chart_figure() returns one
            fig = get_chart_figure(function_name, raw_data)
            if fig is not None:
                show_chart(size_for_screen(fig), _chart_key(function_name))

    except Exception as e:
        st.warning(f"Unable to render chart: {e}")


# Charts too dense for the screen keep a readable size and scroll sideways instead of being squeezed.
SCREEN_WIDTH_PX = 760           # chat column width with the sidebar open; wider charts scroll
_BAR_PX, _CATEGORY_MIN_PX, _POINT_PX = 22, 40, 28


def size_for_screen(fig):
    """Give a vertical bar / line chart the width its bars or points need. When that is wider than the screen,
    the width is fixed (show_chart then makes it scroll sideways) and every x label is shown."""
    if fig is None or not fig.data:
        return fig
    vertical = [t for t in fig.data if getattr(t, "orientation", None) != "h" and getattr(t, "x", None) is not None
                and t.type in ("bar", "scatter")]
    if not vertical:
        return fig
    categories = len({str(x) for t in vertical for x in (t.x if t.x is not None else [])})
    bars = [t for t in vertical if t.type == "bar"]
    grouped = len(bars) if (bars and fig.layout.barmode == "group") else 1
    per_category = max(_CATEGORY_MIN_PX, grouped * _BAR_PX) if bars else _POINT_PX
    needed = categories * per_category + 180
    if needed > SCREEN_WIDTH_PX:
        fig.update_layout(width=int(needed))
        fig.update_xaxes(tickangle=-45, automargin=True, nticks=categories + 1)
    return fig


def show_chart(fig, key):
    """Draw a chart: full column width normally; at its own width inside a sideways-scrolling box when it is
    wider than the screen (size_for_screen)."""
    if fig.layout.width:
        box = re.sub(r"[^A-Za-z0-9_-]", "_", f"chartscroll_{key}")
        with st.container(key=box):
            # Streamlit caps a chart at the column width; give the chart its own width so the box scrolls instead
            st.html(f"<style>.st-key-{box} [data-testid='stElementContainer']:has([data-testid='stPlotlyChart'])"
                    f"{{width:{int(fig.layout.width) + 20}px !important; max-width:none !important;}}</style>")
            st.plotly_chart(fig, theme=None, width="stretch", key=key)
    else:
        st.plotly_chart(fig, theme=None, width="stretch", key=key)


def get_chart_figure(function_name, raw_data):
    return size_for_screen(_build_chart_figure(function_name, raw_data))


def _build_chart_figure(function_name, raw_data):
    """
    Same routing as render_chart(), but returns the Plotly Figure object
    instead of drawing it - used by the PDF export (dashboard/reports.py)
    to embed "the exact same chart shown in the dashboard" as a PNG,
    without ever re-running the chart-building code differently or
    duplicating it. Returns None if there's nothing to chart (mirrors
    render_chart()'s "No chart available" / empty-data cases).
    """
    data = raw_data.get("data", raw_data)

    try:
        if function_name in ("calculate_oee", "get_oee_analytics"):
            return _fig_oee(data) if data and _oee_values(data) else None
        elif function_name == "get_machine_downtime":
            return _fig_machine_downtime(data)
        elif function_name == "get_downtime_analytics":
            return _fig_plant_downtime(data)
        elif function_name == "get_machine_rejection":
            return _fig_machine_rejection(data)
        elif function_name == "get_rejection_analytics":
            return _fig_plant_rejection(data)
        elif function_name == "compare_machine_analytics":
            return _fig_comparison(data, raw_data)
        elif function_name in ("get_production_summary", "get_plant_production_summary"):
            return _fig_production(data)
        elif function_name == "get_machine_production_summary":
            return _fig_machine_production(data)
        elif function_name == "get_shift_analytics":
            return _fig_shift(data)
        elif function_name == "rank_machines_by_metric":
            return _fig_ranking(data)
        elif function_name == "get_metric_trend":
            return _fig_metric_trend(data)
        elif function_name == "get_status_history":
            return _fig_status_history(data)
        elif function_name == "investigate_machine_performance":
            return _fig_investigation(data)
        elif function_name == "get_machine_alarm_history":
            return _fig_alarm_codes(data)
        elif function_name == "get_alarm_analytics":
            # alarm records per machine, drawn like a ranking (every machine with records, each labelled)
            rows = [{"machine_id": r["machine_id"], "machine_name": r.get("machine_name"), "value": r["alarm_count"]}
                    for r in (data or {}).get("machines") or []]
            return _fig_ranking({"ranking": rows, "metric": "alarms"})
        elif function_name == "get_machine_setup_time":
            return _fig_setup(data)
        else:
            return None
    except Exception:
        return None
# DATA TABLE — "Data Table" tab
# Builds the exact dataset behind each chart above, as a plain
# pandas DataFrame, so the Data Table tab can show it. This does
# NOT run any new query or new business-logic calculation - it
# reads the very same `raw_data` dict the matching render_* function
# above already reads, so the chart and the table are guaranteed to
# never disagree (same source, same single backend call).
# The only "math" done here is simple display-only division for a
# couple of percentage columns that the analytics layer doesn't
# already return pre-computed at the per-row level (e.g. per-day
# achievement % for a single machine's production summary) - and it
# uses the exact same formula analytics_engine.py already uses
# elsewhere for that same ratio (e.g. performance = production /
# target), just applied per row for display. Nothing here decides
# what the numbers ARE - it only reshapes numbers that already came
# back from the one backend call into a table.

def _hms(seconds):
    try:
        s = int(seconds)
    except (TypeError, ValueError):
        return None
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def part_list_table(data):
    """FactoryDB Part Count Query columns for the production-screen part records (production_screen.py)."""
    shift_names = {}
    for r in data.get("daily_data") or []:
        shift_names[(r.get("date"), r.get("shift_id"))] = r.get("shift")
    rows = [{
        "Date": r.get("date"),
        "Machine": r.get("machine_name") or _machine_label(r.get("machine_id") or data.get("machine_id")),
        "Shift": r.get("shift") or shift_names.get((r.get("date"), r.get("shift_id"))),
        "Program": r.get("program"),
        "Product": r.get("product_id"),
        "Work Order Id": r.get("work_order_id"),
        "Std. Cycle Time": r.get("standard_cycle_time"),
        "Part Count": r.get("partcount"),
        "Part Counter": r.get("part_counter"),
        "Start Time": str(r.get("start_time") or "")[:19],
        "End Time": str(r.get("end_time") or "")[:19],
        "Duration": _hms(r.get("duration")),
        "Running Time": _hms(r.get("running_time")),
        "Other Time": _hms(r.get("other_time")),
    } for r in data.get("records") or []]
    return pd.DataFrame(rows, columns=["Date", "Machine", "Shift", "Program", "Product", "Work Order Id",
                                       "Std. Cycle Time", "Part Count", "Part Counter", "Start Time", "End Time",
                                       "Duration",
                                       "Running Time", "Other Time"])


def _fleet_status(raw_data) -> bool:
    """A current-status answer about several machines (a state filter, or more than one machine checked), however
    many of them matched."""
    raw_data = raw_data or {}
    return bool(raw_data.get("filter")) or (raw_data.get("checked_count") or 0) > 1


def build_detail_table(function_name, raw_data):
    """
    Return a pandas DataFrame with the full underlying dataset for the
    given analysis (every daily row / every reason / every machine row -
    whatever granularity the backend actually returned), or None if this
    analysis type has no tabular data to show.

    This is what powers the "View Complete Dataset" expander - it is
    intentionally NOT aggregated/summarized (see build_summary_table()
    below for the concise version shown by default).
    """
    data = raw_data.get("data", raw_data)

    try:
        if function_name in ("calculate_oee", "get_oee_analytics"):
            if not data or not _oee_values(data):
                return None
            scope = _machine_label(data.get("machine_id"))
            row = {
                "Machine": scope,
                "Start Date": data.get("start_date"),
                "End Date": data.get("end_date"),
                "Availability (%)": data.get("availability", 0),
                "Performance (%)": data.get("performance", 0),
                "Quality (%)": data.get("quality", 0),
                "OEE (%)": data.get("oee", 0),
            }
            # utilization questions are answered from the same result: their values go into the same row
            for key, label in (("utilization", "Utilization (%)"), ("effective_utilization", "Effective utilization (%)"),
                               ("capacity_utilization", "Capacity utilization (%)"), ("production_count", "Parts")):
                if data.get(key) is not None:
                    row[label] = data[key]
            monthly = data.get("utilization_basis") or {}
            if monthly.get("kind") == "factory_data_monthly" and monthly.get("output") is not None:
                row["Monthly report output"] = monthly["output"]
            return pd.DataFrame([row])

        elif function_name == "get_machine_downtime":
            reasons = data.get("downtime_by_reason", [])
            if not reasons:
                return None
            df = pd.DataFrame(reasons)
            df.insert(0, "Machine", _machine_label(data.get("machine_id")))
            return df.rename(columns={"reason": "Downtime Reason", "minutes": "Duration (min)"})

        elif function_name == "get_downtime_analytics":
            if isinstance(data, dict):
                data = data.get("machines") or []       # {"machines": [...], "coverage": ..., "total_...": ...}
            if not data:
                return None
            df = pd.DataFrame(data)
            df = df[[c for c in ("machine_id", "machine_name", "downtime_minutes", "reasons", "state", "coverage",
                                 "message") if c in df.columns]]
            if "reasons" in df.columns:
                df["reasons"] = df["reasons"].apply(
                    lambda r: ", ".join(r) if isinstance(r, list) else r
                )
            return df.rename(columns={
                "machine_id": "Machine ID",
                "machine_name": "Machine Name",
                "downtime_minutes": "Downtime (min)",
                "reasons": "Reasons",
                "state": "Data Status",
                "coverage": "Coverage",
                "message": "Note",
            })

        elif function_name == "get_machine_rejection":
            rows = data.get("daily_data", [])
            if not rows:
                machine = _machine_label(data.get("machine_id"))
                reasons = data.get("by_reason") or []
                total = data.get("total_rejection")
                if reasons:
                    return pd.DataFrame([{
                        "Machine": machine, "Rejection Reason": r.get("reason"),
                        "Description": r.get("description"), "Rejected Parts": r.get("quantity"),
                        "Entries": r.get("entries"),
                        "Share of Rejections (%)": (round(r["quantity"] / total * 100, 1)
                                                    if total and r.get("quantity") is not None else None),
                    } for r in reasons])
                if total is None:
                    return None
                return pd.DataFrame([{"Machine": machine, "Processed Parts": data.get("total_production"),
                                      "Good Parts": data.get("total_good"), "Rejected Parts": total,
                                      "Rejection Rate (%)": data.get("rejection_rate")}])
            df = pd.DataFrame(rows)
            df.insert(0, "Machine", _machine_label(data.get("machine_id")))
            # same production/rejection ratio formula used throughout
            # analytics_engine.py, just applied per-day for display
            df["Rejection %"] = df.apply(
                lambda r: round((r["rejection"] / r["production"]) * 100, 2)
                if r.get("production") else 0,
                axis=1,
            )
            return df.rename(columns={
                "date": "Date", "production": "Production",
                "rejection": "Rejected", "good": "Good",
            })

        elif function_name == "get_rejection_analytics":
            if not data:
                return None
            df = pd.DataFrame(data)
            return df.rename(columns={
                "machine_id": "Machine ID",
                "machine_name": "Machine Name",
                "production_count": "Production",
                "rejection_count": "Rejected",
                "rejection_rate": "Rejection %",
            })

        elif function_name == "compare_machine_analytics":
            if not data:
                return None
            # Nested coverage details become flat columns (tables and Excel exports take scalars only).
            flat = []
            for row in data:
                cov = row.get("coverage") or {}
                item = {k: (", ".join(map(str, v)) if isinstance(v, list) else v) for k, v in row.items()
                        if k not in ("coverage", "machine_name") and not isinstance(v, dict)}
                if cov:
                    item["First record in period"] = cov.get("first")
                    item["Last record in period"] = cov.get("last")
                    item["Days without records"] = cov.get("gap_days_count")
                flat.append(item)
            df = pd.DataFrame(flat)
            if "machine_id" in df.columns:
                df["machine_id"] = df["machine_id"].apply(_machine_label)
            return df.rename(columns={
                "machine_id": "Machine",
                "production": "Production",
                "downtime": "Downtime (min)",
                "rejection": "Rejection",
                "availability": "Availability (%)",
                "performance": "Performance (%)",
                "quality": "Quality (%)",
                "oee": "OEE (%)",
                "utilization": "Utilization (%)",
            })

        elif function_name in ("get_production_summary", "get_plant_production_summary"):
            if data.get("calculation_method") == "production_screen":
                rows = data.get("daily_data", [])
                if not rows:
                    rows = [dict(day, machine_id=machine.get("machine_id"),
                                 machine_name=machine.get("machine_name"))
                            for machine in data.get("machines", [])
                            for day in machine.get("daily_data", [])]
                return pd.DataFrame(rows).rename(columns={
                    "date": "Date", "machine_id": "Machine ID", "machine_name": "Machine Name",
                    "shift_id": "Shift ID", "shift": "Shift", "start": "Shift Start", "end": "Shift End",
                    "production": "Production", "state": "Data Status",
                }) if rows else None
            rows = data.get("machines", [])
            if not rows:
                return None
            df = pd.DataFrame(rows)
            return df.rename(columns={
                "machine_id": "Machine ID",
                "machine_name": "Machine Name",
                "production": "Production",
                "rejection": "Rejected",
                "good_units": "Good Units",
                "downtime_minutes": "Downtime (min)",
                "rejection_rate": "Rejection %",
                "utilization": "Utilization %",
            })

        elif function_name == "get_machine_production_summary":
            rows = data.get("daily_data", [])
            if not rows:
                return None
            if data.get("calculation_method") == "production_screen" and data.get("records"):
                # FactoryDB Part Count Query: one row per produced part (the rows the production count is made of)
                return part_list_table(data)
            if data.get("calculation_method") == "production_screen":
                rows = [{
                    "Date": row.get("date"),
                    "Machine": _machine_label(data.get("machine_id")),
                    "Shift ID": row.get("shift_id"),
                    "Shift": row.get("shift"),
                    "Shift Start": row.get("start"),
                    "Shift End": row.get("end"),
                    "Production": row.get("production"),
                    "Data Status": row.get("state", "SUCCESS" if row.get("production") is not None else "NO_DATA"),
                } for row in rows]
                columns = ["Date", "Machine", "Shift ID", "Shift", "Shift Start", "Shift End",
                           "Production", "Data Status"]
                return pd.DataFrame(rows, columns=columns)
            df = pd.DataFrame(rows)
            df.insert(0, "Machine", _machine_label(data.get("machine_id")))
            # same production/target ratio formula calculate_oee() already
            # uses for "performance", just applied per-day for display
            df["Achievement %"] = df.apply(
                lambda r: round((r["production"] / r["target"]) * 100, 2)
                if r.get("target") else 0,
                axis=1,
            )
            return df.rename(columns={
                "date": "Date", "production": "Production",
                "target": "Target", "rejection": "Rejected",
                "downtime": "Downtime (min)",
            })[[
                "Date", "Machine", "Production", "Target", "Achievement %",
                "Rejected", "Downtime (min)",
            ]]

        elif function_name == "get_shift_analytics":
            if not data or not data.get("occurrences"):
                return None
            return pd.DataFrame([{k: v for k, v in r.items() if k not in ("shift_id",)}
                                 for r in data["occurrences"]])

        elif function_name == "rank_machines_by_metric":
            rows = (data or {}).get("ranking") or []
            if not rows:
                return None
            out = []
            for i, r in enumerate(rows, 1):
                c = r.get("coverage") or {}
                out.append({"Rank": i, "Machine": r.get("machine_name") or _machine_name(r.get("machine_id")),
                            (data.get("metric") or "value").capitalize(): r.get("value"),
                            "First record in period": c.get("first"), "Last record in period": c.get("last"),
                            "Days without records": c.get("gap_days_count"),
                            "Partial coverage": bool(r.get("partial_coverage"))})
            return pd.DataFrame(out)

        elif function_name == "get_production_order_progress":
            rows = data.get("tasks", []) if isinstance(data, dict) else []
            if not rows:
                return None
            df = pd.DataFrame(rows).rename(columns={
                "task_id": "Task ID", "order": "Production Order", "input_row_id": "ERP Input Row",
                "material_code": "Material", "material_description": "Material Description",
                "operation_sequence": "Operation Sequence", "operation_text": "Operation",
                "new_rework_raw": "New/Rework Raw Value",
                "machine_id": "Machine ID", "work_centre": "Work Centre",
                "planned_date": "Planned Date",
                "status": "Status", "planned_quantity": "Planned Quantity (per input row)",
                "produced_quantity": "Recorded Produced Quantity", "task_rejected_quantity": "Recorded Rejected Quantity",
                "rejection_reason": "Rejection Reason",
                "start": "Execution Start", "finish": "Execution Finish", "issues": "Data Quality Issues",
            })
            # what a reader looks at first leads (exports show only the leading columns that fit a page)
            lead = ["Production Order", "Operation", "Status", "Planned Quantity (per input row)",
                    "Recorded Produced Quantity", "Recorded Rejected Quantity", "Rejection Reason", "Execution Start",
                    "Execution Finish", "Material Description"]
            return df[[c for c in lead if c in df.columns] + [c for c in df.columns if c not in lead]]

        elif function_name == "get_production_output":
            rows = data.get("records", []) if isinstance(data, dict) else []
            if not rows:
                return None
            df = pd.DataFrame(rows)
            return df.rename(columns={
                "output_record_id": "Output Record ID", "input_reference": "ERP Input Reference",
                "machine_id": "Machine ID", "machine_name": "Machine",
                "workcentre_code": "Work Centre Code", "workcentre_name": "Work Centre",
                "workcentre_description": "Work Centre Description", "workcentre_type": "Work Centre Type",
                "planned_date": "Planned Date", "execution_start": "Execution Start",
                "execution_finish": "Execution Finish", "output_quantity": "Recorded Output",
                "rejection_quantity": "Recorded Rejections", "status_code": "Status Code",
                "status": "Status",
            })

        elif function_name == "get_metric_trend":
            data = data or {}
            metric = str(data.get("metric") or "value")
            column = (metric.upper() if metric == "oee" else metric.capitalize()) + (
                f" ({data['unit']})" if data.get("unit") else "")
            out = [{"Machine": m.get("machine_name") or _machine_name(m.get("machine_id")),
                    "Period": p.get("period"), "From": p.get("start"), "To": p.get("end"),
                    column: p.get("value"), "Data Status": p.get("state")}
                   for m in data.get("machines") or [] for p in m.get("series") or []]
            return pd.DataFrame(out) if out else None

        elif function_name == "investigate_machine_performance":
            rows = (data or {}).get("time_breakdown") or []
            if not rows:
                return None
            return pd.DataFrame([{"Machine state": r.get("state"),
                                  "Hours": r.get("hours"), "Share of period (%)": r.get("share_of_period_pct")}
                                 for r in rows])

        elif function_name == "get_data_coverage":
            rows = (data or {}).get("machines") or []
            if not rows:
                return None
            return pd.DataFrame([{"Machine": r.get("machine_name") or _machine_name(r.get("machine_id")),
                                  "Has records": "Yes" if r.get("has_records") else "No",
                                  "First record": r.get("first_record"), "Last record": r.get("last_record"),
                                  "Note": r.get("note")} for r in rows])

        elif function_name in ("get_part_wise_oee", "get_operator_wise_oee"):
            rows = (data or {}).get("rows") or []
            if not rows:
                return None
            operator = function_name == "get_operator_wise_oee"
            return pd.DataFrame([{
                "Date": r.get("date"), "Shift": r.get("shift"),
                **({"Operator": r.get("operator_id")} if operator else {}),
                "Program": r.get("program"), "Product (N1)": r.get("product_id"),
                "Work order (N2)": r.get("work_order_id"),
                "Availability (%)": r.get("availability"), "Performance (%)": r.get("performance"),
                "Quality (%)": r.get("quality"), "OEE (%)": r.get("oee"),
                "Output": r.get("output"), "Rejected": r.get("rejected"),
            } for r in rows])

        elif function_name == "get_work_order_production":
            rows = (data or {}).get("rows") or []
            if not rows:
                return None
            shift_view = (data or {}).get("granularity") == "shift"
            return pd.DataFrame([{
                "Date": r.get("date"), **({"Shift": r.get("shift")} if shift_view else {}),
                "Product (N1)": r.get("product_id"), "Work order (N2)": r.get("work_order_id"),
                "Operator": r.get("operator_id"), "Start": str(r.get("start") or "")[:19],
                "End": str(r.get("end") or "")[:19], "Power": _hms(r.get("power_seconds")),
                "Operation": _hms(r.get("operation_seconds")), "Downtime": _hms(r.get("downtime_seconds")),
                "Load/unload": _hms(r.get("load_unload_seconds")), "Setting": _hms(r.get("setting_seconds")),
                "Std cycle": _hms(r.get("std_cycle_seconds")), "Actual cycle": _hms(r.get("actual_cycle_seconds")),
                "Expected qty": r.get("expected_qty"), "Actual qty": r.get("actual_qty"),
                "Achievement (%)": r.get("achievement_pct"),
            } for r in rows])

        elif function_name == "get_machine_setup_time":
            rows = _setup_rows(data)
            if not rows:
                return None
            return pd.DataFrame(rows, columns=["Machine", "Setup (min)", "Setup episodes"])

        elif function_name == "get_status_history":
            machines = (data or {}).get("machines") or []
            if not machines:
                return None
            labels = (("WORKING", "Running"), ("IDLE", "Idle"), ("ALARM", "In alarm"), ("OFFLINE", "Offline"))
            out = []
            for m in machines:
                total = m.get("total_seconds") or 0
                row = {"Machine": m.get("machine_name") or _machine_name(m.get("machine_id"))}
                for key, label in labels:
                    secs = (m.get("seconds_by_state") or {}).get(key, 0)
                    row[f"{label} (h)"] = round(secs / 3600, 2)
                    row[f"{label} (%)"] = round(secs / total * 100, 1) if total else None
                row["Recorded (h)"] = round(total / 3600, 2)
                out.append(row)
            return pd.DataFrame(out)

        elif function_name == "get_current_machine_status":
            rows = data if isinstance(data, list) else []
            if len(rows) < 2 and not _fleet_status(raw_data):
                return None                      # a question about one machine: the answer sentence says it all
            state_text = {"WORKING": "Running", "IDLE": "Idle", "ALARM": "In alarm", "OFFLINE": "Offline"}
            out = []
            for r in rows:
                if not isinstance(r, dict):
                    continue
                secs = r.get("status_duration_seconds")
                out.append({
                    "Machine": r.get("machine_name") or _machine_name(r.get("machine_id")),
                    "State": state_text.get(r.get("state"), "Not confirmed") if r.get("status") == "SUCCESS"
                    else "Not confirmed",
                    "In this state": (None if secs is None else f"{int(secs) // 3600} h {int(secs) % 3600 // 60} min"
                                      if int(secs) >= 3600 else f"{int(secs) // 60} min {int(secs) % 60} s"),
                    "Program": r.get("program"),
                    "Last update": None if r.get("age_seconds") is None else f"{r['age_seconds']} s ago",
                })
            return pd.DataFrame(out)

        elif function_name == "get_machine_alarm_history":
            rows = data.get("events", data.get("episodes", [])) if isinstance(data, dict) else []
            if not rows:
                return None
            df = pd.DataFrame(rows)
            return df.rename(columns={
                "alarm_code": "Alarm Code", "description": "Description", "start": "Start",
                "end": "End", "samples": "Samples", "duration_seconds": "Duration (seconds)",
                "ignored_by_setting": "Ignored by Setting", "open_at_last_record": "Open at Last Record",
            })

        elif function_name == "get_alarm_analytics":
            rows = (data or {}).get("machines") or []
            if not rows:
                return None
            return pd.DataFrame([{
                "Machine": r.get("machine_name") or _machine_name(r.get("machine_id")),
                "Alarm Records": r.get("alarm_count"), "Most Frequent Code": r.get("top_code"),
                "Code Description": r.get("top_code_description"), "Records of That Code": r.get("top_code_count"),
            } for r in rows])

        else:
            return None

    except Exception:
        return None

# SUMMARY TABLE — the concise table shown by default in the
# "Data Table" tab. One row per machine (or one row for a single
# machine/plant aggregate) instead of every daily record, with the
# full day-by-day breakdown tucked behind "View Complete Dataset"
# (see build_detail_table() above) for anyone who wants to check
# every number by hand.
# Like build_detail_table(), this reads the SAME raw_data dict the
# chart already reads - no second backend call, nothing recalculated
# except plain averages/percentages over rows that were already
# fetched (the same kind of display-only math build_detail_table()
# already does, e.g. rejection % = rejection / production).

def _period_label(start_date, end_date):
    """'2026-04-01' / '2026-04-30' -> '01-Apr-2026 -> 30-Apr-2026'."""
    from datetime import datetime

    def fmt(d):
        if not d:
            return "?"
        try:
            return datetime.strptime(d, "%Y-%m-%d").strftime("%d-%b-%Y")
        except (ValueError, TypeError):
            return str(d)

    if not start_date and not end_date:
        return "-"
    return f"{fmt(start_date)} -> {fmt(end_date)}"


def _machine_label(machine_id):
    """A machine ID -> its configured name using the known machine list (falls back to the raw ID if unresolvable)."""
    if not machine_id:
        return "Plant (all machines)"
    return _machine_display(machine_id)


def build_summary_table(function_name, raw_data, arguments=None):
    """
    Return a concise, one-row-per-machine (or single-row) pandas
    DataFrame summarizing the analysis, for the top of the Data Table
    tab. Returns None if this analysis type has nothing to summarize
    (e.g. maintenance recommendations).

    `arguments` is the resolved {machine_id/machine_ids,
    start_date, end_date, ...} dict already sitting on the response
    (response["arguments"]) - used for the Period column since several
    of the backend functions return per-machine rows that don't each
    carry their own start_date/end_date (only the request as a whole
    does). No new data is fetched; this is the same dict ui.py already
    has in hand.
    """
    data = raw_data.get("data", raw_data)
    arguments = arguments or {}
    period = _period_label(
        arguments.get("start_date"), arguments.get("end_date")
    )

    try:
        if function_name in ("calculate_oee", "get_oee_analytics"):
            if not data:
                return None
            return pd.DataFrame([{
                "Machine": _machine_label(data.get("machine_id")),
                "Period": _period_label(
                    data.get("start_date") or arguments.get("start_date"),
                    data.get("end_date") or arguments.get("end_date"),
                ),
                "Avg Availability": round(data.get("availability", 0), 2),
                "Avg Performance": round(data.get("performance", 0), 2),
                "Avg Quality": round(data.get("quality", 0), 2),
                "Avg OEE": round(data.get("oee", 0), 2),
            }])

        elif function_name == "compare_machine_analytics":
            if not data:
                return None
            rows = []
            for m in data:
                rows.append({
                    "Machine": _machine_label(m.get("machine_id")),
                    "Period": period,
                    "Avg Availability": round(m.get("availability", 0), 2),
                    "Avg Performance": round(m.get("performance", 0), 2),
                    "Avg Quality": round(m.get("quality", 0), 2),
                    "Avg OEE": round(m.get("oee", 0), 2),
                })
            return pd.DataFrame(rows)

        elif function_name == "get_machine_downtime":
            reasons = data.get("downtime_by_reason", [])
            if not reasons:
                return None
            total_minutes = sum(r.get("minutes", 0) for r in reasons)
            top_reason = max(reasons, key=lambda r: r.get("minutes", 0))["reason"]
            return pd.DataFrame([{
                "Machine": _machine_label(data.get("machine_id")),
                "Period": _period_label(
                    data.get("start_date") or arguments.get("start_date"),
                    data.get("end_date") or arguments.get("end_date"),
                ),
                "Total Downtime (min)": total_minutes,
                "Top Reason": top_reason,
            }])

        elif function_name == "get_downtime_analytics":
            if not data:
                return None
            rows = []
            for m in data:
                reasons = m.get("reasons", [])
                rows.append({
                    "Machine": _machine_label(m.get("machine_id")),
                    "Period": period,
                    "Downtime (min)": m.get("downtime_minutes", 0),
                    "Reasons": ", ".join(reasons) if isinstance(reasons, list) else reasons,
                })
            return pd.DataFrame(rows)

        elif function_name == "get_machine_rejection":
            rows = data.get("daily_data", [])
            if not rows:
                return None
            df = pd.DataFrame(rows)
            total_prod = data.get("total_production", df["production"].sum())
            total_rej = data.get("total_rejection", df["rejection"].sum())
            rej_rate = data.get(
                "rejection_rate",
                round((total_rej / total_prod) * 100, 2) if total_prod else 0,
            )
            return pd.DataFrame([{
                "Machine": _machine_label(data.get("machine_id")),
                "Period": _period_label(
                    data.get("start_date") or arguments.get("start_date"),
                    data.get("end_date") or arguments.get("end_date"),
                ),
                "Avg Daily Production": round(df["production"].mean(), 2),
                "Avg Daily Rejection": round(df["rejection"].mean(), 2),
                "Avg Rejection %": round(rej_rate, 2),
            }])

        elif function_name == "get_rejection_analytics":
            if not data:
                return None
            rows = []
            for m in data:
                rows.append({
                    "Machine": _machine_label(m.get("machine_id")),
                    "Period": period,
                    "Production": m.get("production_count", 0),
                    "Rejected": m.get("rejection_count", 0),
                    "Rejection %": round(m.get("rejection_rate", 0), 2),
                })
            return pd.DataFrame(rows)

        elif function_name in ("get_production_summary", "get_plant_production_summary"):
            rows = data.get("machines", [])
            if not rows:
                return None
            out = []
            for m in rows:
                out.append({
                    "Machine": _machine_label(m.get("machine_id")),
                    "Period": period,
                    "Production": m.get("production", 0),
                    "Rejected": m.get("rejection", 0),
                    "Good Units": m.get("good_units", 0),
                    "Downtime (min)": m.get("downtime_minutes", 0),
                    "Rejection %": round(m.get("rejection_rate", 0), 2),
                    "Utilization %": round(m.get("utilization", 0), 2),
                })
            return pd.DataFrame(out)

        elif function_name == "get_machine_production_summary":
            rows = data.get("daily_data", [])
            if not rows:
                return None
            df = pd.DataFrame(rows)
            avg_target = df["target"].mean()
            avg_prod = df["production"].mean()
            achievement = round((avg_prod / avg_target) * 100, 2) if avg_target else 0
            return pd.DataFrame([{
                "Machine": _machine_label(data.get("machine_id")),
                "Period": _period_label(
                    data.get("start_date") or arguments.get("start_date"),
                    data.get("end_date") or arguments.get("end_date"),
                ),
                "Avg Daily Production": round(avg_prod, 2),
                "Avg Daily Target": round(avg_target, 2),
                "Avg Achievement %": achievement,
                "Total Rejected": data.get("total_rejection", int(df["rejection"].sum())),
                "Total Downtime (min)": data.get("total_downtime", int(df["downtime"].sum())),
            }])

        else:
            return None

    except Exception:
        return None


def has_detail_data(function_name, raw_data):
    """
    True if build_detail_table() would return something MORE granular
    than build_summary_table() already shows (i.e. there's an actual
    "View Complete Dataset" to reveal). Functions whose summary table IS
    already the finest granularity the backend returns (single OEE row,
    one-row-per-machine plant breakdowns, downtime-by-reason) have
    nothing further to expand into, so no expander is shown for them.
    """
    data = raw_data.get("data", raw_data)
    if function_name in ("get_machine_rejection", "get_machine_production_summary"):
        return bool(data.get("daily_data"))
    return False


# KPI CARDS - the headline numbers of a result, read from the same raw_data as the chart and table
# (no new query, no new calculation). A missing value is shown as "Not recorded" (never "n/a", never 0).
def _pct_text(v):
    return NOT_RECORDED if v is None else f"{float(v):.2f}%"


def _num_text(v, unit=""):
    if v is None:
        return NOT_RECORDED
    v = float(v)
    return (f"{v:,.0f}" if v.is_integer() else f"{v:,.2f}") + (f" {unit}" if unit else "")


def _minutes_hover_hms(fig):
    """Charts of minutes keep a minutes axis (bars scale by value) but hovering shows the value as FactoryDB shows it,
    hh:mm:ss (24 Nov 2026). Works for pies (values), vertical bars (y) and horizontal bars (x)."""
    from llm.answer_builder import fmt_hms
    for trace in fig.data:
        if trace.type == "pie":
            vals, where = trace.values, "%{label}"
        elif getattr(trace, "orientation", None) == "h":
            vals, where = trace.x, "%{y}"
        else:
            vals, where = trace.y, "%{x}"
        if vals is None:
            continue
        trace.customdata = [[None if v is None else fmt_hms(v)] for v in vals]
        trace.hovertemplate = where + ": %{customdata[0]} (hh:mm:ss)<extra></extra>"
    return fig


def _hours_text(minutes):
    """Downtime and running time on the cards: hh:mm:ss as FactoryDB shows it (was "3.0 h", 24 Nov 2026)."""
    if minutes is None:
        return NOT_RECORDED
    from llm.answer_builder import fmt_hms
    return fmt_hms(minutes)


_UTILIZATION_METRICS = ("utilization", "effective_utilization", "capacity_utilization")


def build_kpis(function_name, raw_data, requested_metric=None):
    """[(label, value, help)] for the KPI row of one result, or [] when nothing headline-worthy exists.
    ``requested_metric``: what the question asked for (a utilization question shows utilization cards)."""
    data = (raw_data or {}).get("data")
    try:
        if (function_name == "calculate_oee" and isinstance(data, dict) and requested_metric in _UTILIZATION_METRICS
                and data.get("utilization") is not None):
            monthly = data.get("utilization_basis") or {}
            parts = (monthly.get("output") if monthly.get("kind") == "factory_data_monthly" and monthly.get("output")
                     is not None else data.get("production_count"))
            return [("Utilization", _pct_text(data.get("utilization")), "Operation time / power-on time"),
                    ("Effective utilization", _pct_text(data.get("effective_utilization")), None),
                    ("Capacity utilization", _pct_text(data.get("capacity_utilization")), None),
                    ("Parts", NOT_RECORDED if parts is None else f"{int(parts):,}",
                     "Monthly Utilization report output (includes the first day of the next month)"
                     if monthly.get("kind") == "factory_data_monthly" else None)]
        if function_name == "calculate_oee" and isinstance(data, dict) and not _oee_values(data):
            return []                                   # nothing calculated: no row of "n/a" cards
        if function_name == "calculate_oee" and isinstance(data, dict):
            return [("OEE", _pct_text(data.get("oee")), "Availability × Performance × Quality"),
                    ("Availability", _pct_text(data.get("availability")), None),
                    ("Performance", _pct_text(data.get("performance")), None),
                    ("Quality", _pct_text(data.get("quality")), None)]
        if function_name == "get_machine_downtime" and isinstance(data, dict):
            total, period = data.get("total_downtime_minutes"), data.get("period_minutes")
            reasons = [r for r in data.get("downtime_by_reason") or [] if r.get("minutes")]
            out = [("Total downtime", _hours_text(total), "Idle + alarm time")]
            recorded = data.get("recorded_minutes")
            basis = recorded or period          # same base as the answer: the time the machine has records for
            if total is not None and basis:
                out.append(("Share of recorded time" if recorded else "Share of period",
                            f"{100 * total / basis:.1f}%", "Unrecorded time is not counted as downtime"))
            if reasons:
                top = max(reasons, key=lambda r: r["minutes"])
                out.append(("Largest reason", _hours_text(top["minutes"]), top.get("reason")))
            if data.get("running_minutes") is not None:
                out.append(("Running", _hours_text(data["running_minutes"]), "Time the machine was running"))
            return out
        if function_name == "get_shift_analytics" and isinstance(data, dict):
            key = data.get("value_key") or data.get("metric")
            common = data.get("common_days") or {}
            rows = common["shifts"] if (not data.get("comparable") and common.get("shifts")) else data.get("shifts")
            fmt = _pct_text if data.get("metric") in ("oee", "availability", "performance", "quality") else (
                lambda v: _hours_text(v) if key == "downtime_minutes" else _num_text(v))
            return [(f"Shift {r.get('shift')}", fmt(r.get(key)), None) for r in (rows or [])[:6]]
        if function_name in ("get_machine_production_summary", "get_production_summary",
                             "get_plant_production_summary") and isinstance(data, dict):
            machines = data.get("machines") or []
            out = [("Parts produced", _num_text(data.get("total_production")), "Each shift counted once")]
            if len(machines) == 1:
                cov = machines[0].get("coverage") or {}
                if cov.get("covered_shifts") is not None:
                    out.append(("Shifts with records", _num_text(cov.get("covered_shifts")), None))
                if cov.get("gap_shifts"):
                    out.append(("Shifts without records", _num_text(cov.get("gap_shifts")),
                                "Missing data - not counted as zero"))
            else:
                out.append(("Machines", _num_text(len(machines)), None))
            return out
        if function_name == "get_alarm_analytics" and isinstance(data, dict):
            top = (data.get("machines") or [{}])[0]
            out = [("Alarm records", _num_text(data.get("total_alarm_count") or 0), "Alarm records, all machines"),
                   ("Machines with alarms", f"{_num_text(data.get('machines_with_alarms') or 0)} of "
                                            f"{_num_text(data.get('machines_checked') or 0)}", None)]
            if top.get("machine_id"):
                out.append(("Most alarms", top.get("machine_name") or _machine_name(top["machine_id"]), None))
            return out
        if function_name == "get_current_machine_status":
            rows = data if isinstance(data, list) else [data]
            # a question about one machine gets its state cards; a fleet question ("which machines are in alarm")
            # keeps the count cards even when one machine matches
            if len(rows) == 1 and isinstance(rows[0], dict) and not _fleet_status(raw_data):
                r = rows[0]
                state = r.get("state") or ("not current" if r.get("status") == "STALE" else "unavailable")
                out = [("State", str(state).title(), None)]
                if r.get("status_duration_seconds") is not None:
                    secs = int(r["status_duration_seconds"])
                    out.append(("In this state", f"{secs // 3600} h {secs % 3600 // 60} min" if secs >= 3600
                                else f"{secs // 60} min {secs % 60} s", None))
                if r.get("program"):
                    out.append(("Program", str(r["program"]), None))
                if r.get("age_seconds") is not None:
                    out.append(("Last update", f"{r['age_seconds']} s ago", None))
                return out
            # several machines: the same card row, as counts per state
            confirmed = [r for r in rows if isinstance(r, dict) and r.get("status") == "SUCCESS" and r.get("state")]
            counts = {}
            for r in confirmed:
                counts[r["state"]] = counts.get(r["state"], 0) + 1
            labels = (("WORKING", "Running"), ("IDLE", "Idle"), ("ALARM", "In alarm"), ("OFFLINE", "Offline"))
            filtered = (raw_data or {}).get("filter")
            checked = (raw_data or {}).get("checked_count")
            if filtered:
                # "which machines are offline or in alarm": the matching machines out of all checked, and only the
                # states that were asked about - not Running 0 / Idle 0, which read like facts about the plant
                asked = {"states": list((raw_data or {}).get("states") or []), "running": ["WORKING"],
                         "stopped": ["IDLE", "ALARM", "OFFLINE"]}.get(filtered, [])
                matching = sum(counts.get(s, 0) for s in asked)
                out = [("Matching", f"{_num_text(matching)} of {_num_text(checked)}" if checked else _num_text(matching),
                        "Machines in the asked state(s), out of all machines checked")]
                names = dict(labels)
                for state in asked:
                    out.append((names.get(state, state.title()), _num_text(counts.get(state, 0)), None))
            else:
                out = [("Machines", _num_text(len(rows)), None)]
                for state, label in labels:
                    out.append((label, _num_text(counts.get(state, 0)), None))
            unknown = len(rows) - len(confirmed)
            if unknown:
                out.append(("Not confirmed", _num_text(unknown), "No current data for these machines"))
            return out
        if function_name == "rank_machines_by_metric" and isinstance(data, dict):
            top = data.get("top") or (data.get("common_period") or {}).get("top")
            out = [("Machines ranked", _num_text(len(data.get("ranking") or [])), None)]
            if top:
                metric = data.get("metric")
                value = _pct_text(top.get("value")) if metric in ("oee", "availability", "performance", "quality",
                                                                  "utilization", "effective_utilization",
                                                                  "capacity_utilization") \
                    else _num_text(top.get("value"))
                out.insert(0, ("Top machine", f"{top.get('machine_name')}", f"{metric}: {value}"))
            return out
        if function_name == "get_production_order_progress" and isinstance(data, dict):
            tasks = data.get("tasks") or []
            statuses = {}
            for t in tasks:
                statuses[t.get("status") or "Unknown"] = statuses.get(t.get("status") or "Unknown", 0) + 1
            out = [("Tasks", _num_text(len(tasks)), "Task rows (operations), not orders"),
                   ("Orders", _num_text(len({t.get('order') for t in tasks if t.get('order')})), None)]
            for name in ("Completed", "In Progress", "Not Started"):
                if statuses.get(name):
                    out.append((name, _num_text(statuses[name]), None))
            return out[:5]
    except Exception:
        return []
    return []


def render_kpis(function_name, raw_data, requested_metric=None):
    kpis = build_kpis(function_name, raw_data, requested_metric)
    if not kpis:
        return
    cols = st.columns(len(kpis))
    for col, (label, value, help_text) in zip(cols, kpis):
        with col:
            st.metric(label, value, help=help_text)


# ERP tasks: interactive table (search, status / machine filters, sortable columns) + summary charts.
# Values are the recorded task rows; nothing is aggregated per order (no FactoryDB rule for combining operations).
_ERP_COLUMNS = [("order", "Order"), ("operation_sequence", "Op"), ("operation_text", "Operation"),
                ("machine", "Machine"), ("status", "Status"), ("planned_quantity", "Planned"),
                ("produced_quantity", "Produced"), ("task_rejected_quantity", "Rejected"),
                ("start", "Execution start"), ("finish", "Execution finish"), ("planned_date", "Planned date"),
                ("material_code", "Material"), ("task_id", "Task ID")]


def erp_task_frame(tasks):
    rows = []
    for t in tasks or []:
        r = dict(t, machine=_machine_name(t.get("machine_id")) if t.get("machine_id") else t.get("work_centre_name"))
        for k in ("start", "finish", "planned_date"):
            if r.get(k):
                r[k] = str(r[k])[:16].replace("T", " ")
        rows.append({label: r.get(key) for key, label in _ERP_COLUMNS})
    return pd.DataFrame(rows)


def render_erp_tasks(raw_data, key_prefix="erp"):
    data = (raw_data or {}).get("data") or {}
    df = erp_task_frame(data.get("tasks"))
    if df.empty:
        st.info("No task records are available for this result.")
        return
    c1, c2, c3 = st.columns([2, 2, 3])
    statuses = sorted(s for s in df["Status"].dropna().unique())
    machines = sorted(m for m in df["Machine"].dropna().unique())
    with c1:
        pick_status = st.multiselect("Status", statuses, default=statuses, key=f"{key_prefix}_status")
    with c2:
        pick_machine = st.multiselect("Machine", machines, default=machines, key=f"{key_prefix}_machine")
    with c3:
        text = st.text_input("Search order / material / operation", key=f"{key_prefix}_search")
    view = df[df["Status"].isin(pick_status) | df["Status"].isna()]
    view = view[view["Machine"].isin(pick_machine) | view["Machine"].isna()]
    if text:
        mask = pd.Series(False, index=view.index)
        for col in ("Order", "Material", "Operation", "Task ID"):
            mask |= view[col].astype(str).str.contains(text, case=False, na=False, regex=False)
        view = view[mask]
    tab_table, tab_status, tab_qty = st.tabs(["Tasks", "Status", "Planned vs produced"])
    with tab_table:
        st.caption(f"{len(view)} of {len(df)} task rows (one row per operation). Click a column header to sort.")
        st.dataframe(view, width="stretch", hide_index=True,
                     column_config={"Planned": st.column_config.NumberColumn(format="%.0f"),
                                    "Produced": st.column_config.NumberColumn(format="%.0f"),
                                    "Rejected": st.column_config.NumberColumn(format="%.0f")})
    with tab_status:
        counts = view["Status"].fillna("Unknown").value_counts().reset_index()
        counts.columns = ["Status", "Tasks"]
        fig = px.bar(counts, x="Status", y="Tasks", color="Status", color_discrete_sequence=COLORS, text="Tasks")
        chart_layout(fig, "Task status distribution")
        fig.update_layout(showlegend=False)
        st.plotly_chart(fig, theme=None, width="stretch", key=f"{key_prefix}_status_chart")
    with tab_qty:
        q = view.dropna(subset=["Planned"]).copy()
        if q.empty:
            st.info("No task in this selection has a planned quantity (no matching ERP input row).")
        else:
            q["Task"] = q["Order"].astype(str) + " · op " + q["Op"].astype(str)
            q = q.sort_values("Produced", ascending=False).head(25)
            fig = go.Figure([go.Bar(name="Planned", x=q["Task"], y=q["Planned"], marker_color="#9aa5b1"),
                             go.Bar(name="Produced", x=q["Task"], y=q["Produced"], marker_color=COLORS[0])])
            fig.update_layout(barmode="group")
            chart_layout(fig, "Planned vs produced per task (top 25 by produced quantity)")
            st.plotly_chart(fig, theme=None, width="stretch", key=f"{key_prefix}_qty_chart")
            st.caption("Compared per task (operation). Quantities are not summed per order: the system defines no rule "
                       "for combining an order's operations.")
