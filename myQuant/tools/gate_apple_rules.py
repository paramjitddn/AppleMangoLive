"""Frozen APPLE v1 entry vetoes. Imported only by the FILE_PAPER study.

Both candidates observe the same accepted, chronological quotes the strategy
has already processed. Only the permission features and 1D recovery may use
the decision tick. No rejection state is carried to the next opportunity.
"""
from myQuant.core.apple_observations import measure as observe
from myQuant.config.defaults import GATE_APPLE
from myQuant.tools import gate_b32 as batch
from myQuant.tools.gate_c13 import GATE_C13

APPLE = GATE_APPLE["parameters"]["apple_target"]
CASES = tuple(GATE_APPLE["cases"])


def build_case(path, side, case):
    one, two = GATE_APPLE["cases"][case]
    study = dict(GATE_APPLE["parameters"], side=side, policy=case,
                 apple_1d=one, apple_2c=two)
    cfg = batch.build_case(path, 10, 0, settings=GATE_C13, sizing_study=study)
    risk = cfg["risk"]
    if (cfg["capital"]["dummy_capital"] != 300_000 or risk["daily_loss_limit_percent"] != 5
            or risk["base_sl_points"] != 12 or not risk["base_sl_enabled"]
            or not risk["asl_ratchet_enabled"] or risk["first_trade_lots"] != 2
            or "gate_c21" in cfg or study["reserve_points"] != 1):
        raise ValueError("Changed APPLE risk reference")
    return cfg


def measure(window, tick_count, features, spec):
    info = observe(window, tick_count, features, spec)
    info["veto"] = ""
    if spec["apple_1d"] and info["match_1d"]:
        info["veto"] = "APPLE_1D"
    if spec["apple_2c"] and info["match_2c"]:
        info["veto"] = "APPLE_2C"
    return info
