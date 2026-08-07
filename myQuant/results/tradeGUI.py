from __future__ import annotations

class LiveTrader:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise RuntimeError(
            "Legacy results.tradeGUI workflow is disabled; "
            "use myQuant.live.trader.LiveTrader"
        )
