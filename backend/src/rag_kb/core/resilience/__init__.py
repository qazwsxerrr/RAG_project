"""src/rag_kb/core/resilience —— 全局弹性容错、熔断状态机与多模型容灾预警包"""

from rag_kb.core.resilience.retry import retry_on_transient, is_transient_error
from rag_kb.core.resilience.classifier import (
    ErrorClassification,
    classify_error,
    classify_exception,
    is_fatal_quota_exhausted,
)
from rag_kb.core.resilience.circuit_breaker import ModelHealthTracker, CallMetric
from rag_kb.core.resilience.alert import trigger_webhook_alert, build_alert_payload

__all__ = [
    "retry_on_transient",
    "is_transient_error",
    "ErrorClassification",
    "classify_exception",
    "classify_error",
    "is_fatal_quota_exhausted",
    "ModelHealthTracker",
    "CallMetric",
    "trigger_webhook_alert",
    "build_alert_payload",
]
