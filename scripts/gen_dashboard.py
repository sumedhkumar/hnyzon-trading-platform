"""Generate the Grafana safety dashboard (deploy/monitoring/grafana/dashboards/hnyzon-safety.json).

The panel list below is the source of truth; the JSON is generated so panels stay consistent and a test can check that every metric a
panel queries really exists (backend/tests/test_monitoring.py).  Run:  uv run python scripts/gen_dashboard.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OUT = (
    Path(__file__).resolve().parent.parent
    / "deploy"
    / "monitoring"
    / "grafana"
    / "dashboards"
    / "hnyzon-safety.json"
)
DS = {"type": "prometheus", "uid": "hnyzon-prom"}


def stat(
    title: str,
    expr: str,
    x: int,
    y: int,
    *,
    w: int = 4,
    h: int = 4,
    unit: str = "none",
    steps: list[tuple[Any, str]] | None = None,
    mappings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    thresholds = [{"color": c, "value": v} for v, c in (steps or [(None, "green")])]
    return {
        "type": "stat", "title": title, "datasource": DS, "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": [{"expr": expr, "refId": "A", "datasource": DS}],
        "fieldConfig": {"defaults": {"unit": unit, "thresholds": {"mode": "absolute", "steps": thresholds}, "mappings": mappings or []}, "overrides": []},
        "options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "background", "graphMode": "none"},
    }  # fmt: skip


def series(
    title: str,
    exprs: list[tuple[str, str]],
    x: int,
    y: int,
    *,
    w: int = 12,
    h: int = 8,
    unit: str = "none",
) -> dict[str, Any]:
    return {
        "type": "timeseries", "title": title, "datasource": DS, "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": [{"expr": e, "legendFormat": legend, "refId": chr(65 + i), "datasource": DS} for i, (e, legend) in enumerate(exprs)],
        "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
    }  # fmt: skip


YES_NO = [
    {
        "type": "value",
        "options": {"0": {"text": "no", "color": "red"}, "1": {"text": "yes", "color": "green"}},
    }
]
ENGAGED = [
    {
        "type": "value",
        "options": {
            "0": {"text": "off", "color": "green"},
            "1": {"text": "ENGAGED", "color": "red"},
        },
    }
]

PANELS: list[dict[str, Any]] = [
    stat(
        "Kill switch",
        "hnyzon_kill_switch_engaged",
        0,
        0,
        mappings=ENGAGED,
        steps=[(None, "green"), (1, "red")],
    ),
    stat(
        "Orders outside limits (24h)",
        "sum(increase(hnyzon_orders_outside_limits_total[24h]))",
        4,
        0,
        steps=[(None, "green"), (1, "red")],
    ),
    stat(
        "Reconciliation clean",
        "hnyzon_reconciliation_clean",
        8,
        0,
        mappings=YES_NO,
        steps=[(None, "red"), (1, "green")],
    ),
    stat(
        "Reasoned decisions",
        "hnyzon_journal_complete_ratio",
        12,
        0,
        unit="percentunit",
        steps=[(None, "red"), (0.9, "orange"), (0.95, "green")],
    ),
    stat(
        "LLM spend today",
        "hnyzon_llm_spend_usd_today",
        16,
        0,
        unit="currencyUSD",
        steps=[(None, "green"), (3, "orange"), (5, "red")],
    ),
    stat("Open positions", 'sum(hnyzon_open_positions{environment=~"PAPER|DEMO|LIVE"})', 20, 0),
    series(
        "Decisions by result (per hour)",
        [("sum by (result) (increase(hnyzon_decisions_total[1h]))", "{{result}}")],
        0,
        4,
    ),
    series(
        "Decision latency p50 / p95 (s)",
        [
            (
                "histogram_quantile(0.5, sum(rate(hnyzon_decision_duration_seconds_bucket[15m])) by (le))",
                "p50",
            ),
            (
                "histogram_quantile(0.95, sum(rate(hnyzon_decision_duration_seconds_bucket[15m])) by (le))",
                "p95",
            ),
        ],
        12,
        4,
        unit="s",
    ),
    series(
        "Calibration error (ECE) per strategy", [("hnyzon_calibration_ece", "{{strategy}}")], 0, 12
    ),
    series(
        "Supervised services (1 = current state)",
        [("hnyzon_service_state == 1", "{{name}}: {{state}}")],
        12,
        12,
    ),
    series(
        "Notification deliveries (per hour)",
        [
            (
                "sum by (channel, status) (increase(hnyzon_notifications_total[1h]))",
                "{{channel}} {{status}}",
            )
        ],
        0,
        20,
    ),
    series(
        "Scheduled jobs (per hour)",
        [("sum by (job, status) (increase(hnyzon_job_runs_total[1h]))", "{{job}} {{status}}")],
        12,
        20,
    ),
    series(
        "API errors and latency",
        [
            ('sum(rate(hnyzon_http_requests_total{status=~"5.."}[5m]))', "5xx / s"),
            (
                "histogram_quantile(0.95, sum(rate(hnyzon_http_request_seconds_bucket[5m])) by (le))",
                "p95 latency (s)",
            ),
        ],
        0,
        28,
    ),
    series(
        "Trigger intake",
        [("sum by (outcome) (increase(hnyzon_trigger_ingest_total[1h]))", "{{outcome}}")],
        12,
        28,
    ),
]


def build() -> dict[str, Any]:
    for i, panel in enumerate(PANELS, start=1):
        panel["id"] = i
    return {
        "uid": "hnyzon-safety", "title": "Hnyzon - safety and operations", "tags": ["hnyzon", "safety"], "timezone": "utc", "schemaVersion": 39, "version": 1, "refresh": "30s",
        "time": {"from": "now-24h", "to": "now"}, "panels": PANELS,
        "annotations": {"list": []}, "templating": {"list": []},
        "description": "PRD section 9 safety KPIs. Generated by scripts/gen_dashboard.py - edit the generator, not this file.",
    }  # fmt: skip


def render() -> str:
    return json.dumps(build(), indent=2) + "\n"


if __name__ == "__main__":
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUT}")
