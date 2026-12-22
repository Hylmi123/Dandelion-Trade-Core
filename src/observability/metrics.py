import threading
from collections.abc import Mapping

from src.execution.live_executor import ExecutionTelemetry


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_labels(labels: Mapping[str, str]) -> str:
    if not labels:
        return ""
    parts = [f'{k}="{_escape_label_value(v)}"' for k, v in sorted(labels.items())]
    return "{" + ",".join(parts) + "}"


class MetricsRegistry:
    """Thread-safe Prometheus text-format metrics registry with zero external dependencies."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._help: dict[str, str] = {}
        self._types: dict[str, str] = {}
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}

    def _register(self, name: str, metric_type: str, help_text: str) -> None:
        self._help.setdefault(name, help_text)
        self._types.setdefault(name, metric_type)

    def inc_counter(
        self,
        name: str,
        value: float = 1.0,
        *,
        labels: Mapping[str, str] | None = None,
        help_text: str = "",
    ) -> None:
        if value < 0.0:
            raise ValueError(f"Counter increment must be >= 0, got {value}.")
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            self._register(name, "counter", help_text or f"Counter metric {name}")
            self._counters[key] = self._counters.get(key, 0.0) + value

    def set_gauge(
        self,
        name: str,
        value: float,
        *,
        labels: Mapping[str, str] | None = None,
        help_text: str = "",
    ) -> None:
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            self._register(name, "gauge", help_text or f"Gauge metric {name}")
            self._gauges[key] = value

    def record_http_request(
        self,
        *,
        method: str,
        path: str,
        status_code: int,
        duration_ms: float,
    ) -> None:
        self.inc_counter(
            "dtc_http_requests_total",
            1.0,
            labels={"method": method, "path": path, "status": str(status_code)},
            help_text="Total HTTP requests processed by the control plane API.",
        )
        self.inc_counter(
            "dtc_http_request_duration_ms_sum",
            max(0.0, duration_ms),
            labels={"method": method, "path": path},
            help_text="Cumulative HTTP request handling latency in milliseconds.",
        )
        self.inc_counter(
            "dtc_http_request_duration_ms_count",
            1.0,
            labels={"method": method, "path": path},
            help_text="Total HTTP request timing samples.",
        )

    def record_execution_telemetry(self, telemetry: ExecutionTelemetry) -> None:
        self.inc_counter(
            "dtc_executions_total",
            1.0,
            labels={
                "outcome": telemetry.outcome.value,
                "side": telemetry.side.value,
                "sleeve": telemetry.sleeve.value,
            },
            help_text="Total live batch execution outcomes emitted.",
        )
        self.inc_counter(
            "dtc_execution_latency_ms_sum",
            float(telemetry.submit_to_terminal_ms),
            labels={"outcome": telemetry.outcome.value},
            help_text="Cumulative submit-to-terminal execution latency in milliseconds.",
        )
        self.inc_counter(
            "dtc_execution_filled_ratio_sum",
            float(telemetry.fill_ratio),
            labels={"sleeve": telemetry.sleeve.value},
            help_text="Cumulative order fill ratio across executed batches.",
        )

    def render_prometheus_text(self) -> str:
        """Render all registered counters and gauges in Prometheus text exposition format."""
        with self._lock:
            metric_names = sorted(set(self._help.keys()))
            lines: list[str] = []
            for name in metric_names:
                lines.append(f"# HELP {name} {self._help[name]}")
                lines.append(f"# TYPE {name} {self._types[name]}")
                m_type = self._types[name]
                source = self._counters if m_type == "counter" else self._gauges
                matching = sorted(
                    ((lbls, val) for (m_name, lbls), val in source.items() if m_name == name),
                    key=lambda item: item[0],
                )
                for label_tuple, val in matching:
                    label_str = _format_labels(dict(label_tuple))
                    lines.append(f"{name}{label_str} {val:g}")
            return "\n".join(lines) + ("\n" if lines else "")