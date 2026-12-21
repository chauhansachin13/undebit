"""LangFuse tracing and structured logs.

Tracing is on when LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set (LANGFUSE_BASE_URL points at a
self-hosted server, see infra/langfuse). Every graph run is one trace; the session is the case reference,
so a case's first run and its resume after approval sit together. Personal data is masked before export.
Never call flush() on a request path: with an unreachable server it blocks for seconds.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any

import structlog

from undebit.guardrails.pii import mask_any

log = structlog.get_logger("undebit")


def setup_logging(level: str = "INFO", json_logs: bool | None = None) -> None:
    json_logs = json_logs if json_logs is not None else not sys.stderr.isatty()
    processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    processors.append(
        structlog.processors.JSONRenderer() if json_logs else structlog.dev.ConsoleRenderer(colors=False)
    )
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level)),
    )
    logging.basicConfig(level=level, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")


def _mask(*, data: Any, **_: Any) -> Any:
    return mask_any(data)


class Tracing:
    def __init__(self, *, release: str, environment: str) -> None:
        self.client = None
        if os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"):
            from langfuse import Langfuse

            self.client = Langfuse(release=release, environment=environment, mask=_mask, flush_interval=2.0)
            log.info(
                "tracing.enabled",
                base_url=os.environ.get("LANGFUSE_BASE_URL") or os.environ.get("LANGFUSE_HOST"),
            )

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def callbacks(self, case: Any) -> list[Any]:
        if self.client is None:
            return []
        from langfuse.langchain import CallbackHandler

        return [CallbackHandler()]

    def score(
        self,
        *,
        name: str,
        value: float | str,
        trace_id: str | None = None,
        session_id: str | None = None,
        data_type: str | None = None,
        comment: str | None = None,
    ) -> None:
        if self.client is None or not (trace_id or session_id):
            return
        try:
            kwargs: dict[str, Any] = {"name": name, "value": value, "comment": comment}
            if data_type:
                kwargs["data_type"] = data_type
            if trace_id:
                kwargs["trace_id"] = trace_id
            else:
                kwargs["session_id"] = session_id
            self.client.create_score(**kwargs)
        except Exception as exc:  # tracing must never break a case
            log.warning("tracing.score_failed", error=str(exc))

    def shutdown(self) -> None:
        if self.client is not None:
            try:
                self.client.shutdown()
            except Exception as exc:
                log.warning("tracing.shutdown_failed", error=str(exc))
