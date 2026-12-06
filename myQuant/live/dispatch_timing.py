"""Monotonic timing at the SmartAPI adapter boundary."""
from dataclasses import dataclass, replace
import time


@dataclass(frozen=True)
class SdkTiming:
    entered_ns: int
    returned_ns: int
    raised: bool
    local_rehearsal: bool


def timed_sdk_call(call, classify, unknown_result, *args, local_rehearsal=False):
    entered = time.perf_counter_ns()
    try:
        response = call(*args)
    except Exception:
        timing = SdkTiming(entered, time.perf_counter_ns(), True, local_rehearsal)
        result = unknown_result
    else:
        timing = SdkTiming(entered, time.perf_counter_ns(), False, local_rehearsal)
        result = classify(response)
    return replace(result, sdk_timing=timing)


def log_dispatch(logger, operation, intent_id, order_id, started_ns, result, *, kind=None, timing=None):
    sdk = timing or result.sdk_timing
    logger.info(
        "[ORDER DISPATCH] operation=%s kind=%s intent=%s order=%s outcome=%s "
        "attempt_monotonic_ns=%d sdk_enter_monotonic_ns=%s sdk_return_monotonic_ns=%s "
        "attempt_to_sdk_ms=%s sdk_call_ms=%s sdk_raised=%s local_rehearsal=%s",
        operation, kind, intent_id, order_id, result.outcome.value, started_ns,
        sdk.entered_ns if sdk else None, sdk.returned_ns if sdk else None,
        f"{(sdk.entered_ns - started_ns) / 1e6:.3f}" if sdk else None,
        f"{(sdk.returned_ns - sdk.entered_ns) / 1e6:.3f}" if sdk else None,
        sdk.raised if sdk else None, sdk.local_rehearsal if sdk else None,
    )
