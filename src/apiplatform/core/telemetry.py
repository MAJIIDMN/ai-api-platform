"""JSON logs and Prometheus metrics, labelled with service and tenant."""

from __future__ import annotations

import json
import logging
import time

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
_STANDARD = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    """One JSON object per line; anything passed as `extra=` becomes a field."""

    def format(self, record: logging.LogRecord) -> str:
        line = {
            "ts": round(record.created, 3),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
            **{k: v for k, v in record.__dict__.items() if k not in _STANDARD},
        }
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        return json.dumps(line, default=str)


def configure_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("apiplatform")
    logger.handlers = [handler]
    logger.setLevel(level)
    logger.propagate = False


class Telemetry:
    """The metrics of one process. All-in-one mode shares one instance between the services."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.access_log = logging.getLogger("apiplatform.access")
        r = self.registry
        self.requests = Counter(
            "apiplatform_requests_total",
            "HTTP requests.",
            ["service", "route", "method", "status", "tenant"],
            registry=r,
        )
        self.latency = Histogram(
            "apiplatform_request_duration_seconds",
            "HTTP request duration.",
            ["service", "route"],
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
            registry=r,
        )
        self.tokens = Counter(
            "apiplatform_tokens_total", "Model tokens.", ["tenant", "kind"], registry=r
        )
        self.limited = Counter(
            "apiplatform_limited_total",
            "Requests refused with 429.",
            ["tenant", "reason"],
            registry=r,
        )
        self.job_items = Counter(
            "apiplatform_job_items_total",
            "Attempts at job documents.",
            ["tenant", "outcome"],
            registry=r,
        )
        self.webhooks = Counter(
            "apiplatform_webhook_attempts_total",
            "Webhook delivery attempts.",
            ["tenant", "outcome"],
            registry=r,
        )
        self.outbox = Gauge(
            "apiplatform_outbox_pending", "Usage events not yet metered.", registry=r
        )

    def request_done(
        self,
        *,
        service: str,
        route: str,
        method: str,
        status: int,
        tenant: str,
        request_id: str,
        started: float,
    ) -> None:
        seconds = time.perf_counter() - started
        # Callers can make up methods, and each new label value stays in memory.
        known = method if method in _METHODS else "other"
        self.requests.labels(service, route, known, str(status), tenant).inc()
        self.latency.labels(service, route).observe(seconds)
        self.access_log.info(
            "request",
            extra={
                "service": service,
                "route": route,
                "method": method,
                "status": status,
                "tenant": tenant or None,
                "request_id": request_id,
                "duration_ms": round(seconds * 1000, 2),
            },
        )

    def render(self) -> bytes:
        return generate_latest(self.registry)
