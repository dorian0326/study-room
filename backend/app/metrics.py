"""可观测性（v1.1 演化）：请求编号、耗时直方图与 P95 指标。

多进程部署时各进程独立计数；P95 由直方图桶估算，支持性能目标验收采样。
"""

import time
from collections import Counter
from contextvars import ContextVar
from uuid import uuid4

from starlette.middleware.base import BaseHTTPMiddleware

STARTED_AT = time.time()
REQUEST_ID: ContextVar[str] = ContextVar("request_id", default="-")
BUCKETS_MS = (10, 25, 50, 100, 250, 500, 1000, 2000, 5000)


class Metrics:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.requests = 0
        self.by_status: Counter[str] = Counter()
        self.total_ms = 0.0
        self.max_ms = 0.0
        self.buckets: Counter[int] = Counter()

    def observe(self, status: int, ms: float) -> None:
        self.requests += 1
        self.by_status[f"{status // 100}xx"] += 1
        self.total_ms += ms
        self.max_ms = max(self.max_ms, ms)
        for bucket in BUCKETS_MS:
            if ms <= bucket:
                self.buckets[bucket] += 1
                break
        else:
            self.buckets[-1] += 1  # 超过最大桶

    def p95_ms(self) -> float:
        if not self.requests:
            return 0.0
        target = self.requests * 0.95
        cumulative = 0
        for bucket in BUCKETS_MS:
            cumulative += self.buckets[bucket]
            if cumulative >= target:
                return float(bucket)
        return round(self.max_ms, 2)

    def snapshot(self) -> dict:
        return {
            "requests": self.requests,
            "by_status": dict(self.by_status),
            "avg_ms": round(self.total_ms / self.requests, 2) if self.requests else 0,
            "max_ms": round(self.max_ms, 2),
            "p95_ms": self.p95_ms(),
            "histogram_ms": {str(k): v for k, v in sorted(self.buckets.items())},
            "uptime_seconds": round(time.time() - STARTED_AT, 1),
        }


METRICS = Metrics()


class MetricsMiddleware(BaseHTTPMiddleware):
    """记录耗时与状态码，并为每个请求分配请求编号便于日志追溯。"""

    async def dispatch(self, request, call_next):  # noqa: ANN001, ANN201
        request_id = request.headers.get("X-Request-Id") or uuid4().hex[:16]
        token = REQUEST_ID.set(request_id)
        start = time.perf_counter()
        status = 500
        try:
            resp = await call_next(request)
            status = resp.status_code
            resp.headers["X-Request-Id"] = request_id
            if request.url.path.startswith("/api/") and not request.url.path.startswith("/api/v1/"):
                # /api 为过渡期别名，标记弃用并指向 /api/v1（ADR-15）。
                resp.headers["Deprecation"] = "true"
                resp.headers["Link"] = '</api/v1>; rel="successor-version"'
            return resp
        finally:
            METRICS.observe(status, (time.perf_counter() - start) * 1000)
            REQUEST_ID.reset(token)
