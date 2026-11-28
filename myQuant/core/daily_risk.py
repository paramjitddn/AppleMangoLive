from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
import math
from typing import Any, Optional


class DailyRisk:
    def __init__(self, percent: float) -> None:
        self.percent = self.positive(percent, "daily_loss_limit_percent")
        if self.percent > 100:
            raise ValueError("daily_loss_limit_percent must be no more than 100")
        self.state: Optional[dict[str, Any]] = None

    @staticmethod
    def positive(value: Any, name: str) -> float:
        if isinstance(value, bool):
            raise ValueError(f"{name} must be a finite positive number")
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{name} must be a finite positive number") from exc
        if not math.isfinite(number) or number <= 0:
            raise ValueError(f"{name} must be a finite positive number")
        return number

    def start(self, day: date, capital: float) -> bool:
        if self.state is not None and self.state["trading_date"] == day.isoformat():
            return False
        capital = self.positive(capital, "starting available capital")
        self.state = {
            "trading_date": day.isoformat(), "starting_capital": capital,
            "percent": self.percent,
            "original_limit": float(Decimal(str(capital)) * Decimal(str(self.percent)) / 100),
            "extensions": [], "warning": False, "paused": False,
            "reason": None, "assessed_pnl": 0.0, "valuation_trusted": False,
        }
        return True

    def assess(self, realized: float, open_pnl: float, trusted: bool) -> bool:
        if self.state is None:
            raise ValueError("Daily risk has not been initialized")
        before = (self.state["warning"], self.state["paused"], self.state["reason"])
        if not all(math.isfinite(float(x)) for x in (realized, open_pnl)):
            raise ValueError("Daily P&L must be finite")
        self.state["assessed_pnl"] = float(realized) + min(float(open_pnl), 0.0)
        self.state["valuation_trusted"] = bool(trusted)
        if self.remaining <= 0:
            self.pause("Daily loss threshold reached")
        return before != (self.state["warning"], self.state["paused"], self.state["reason"])

    @property
    def remaining(self) -> float:
        if self.state is None:
            return 0.0
        remaining = Decimal(str(self.limit)) + Decimal(str(self.state["assessed_pnl"]))
        return float(max(Decimal(0), remaining))

    @property
    def limit(self) -> float:
        if self.state is None:
            return 0.0
        return float(Decimal(str(self.state["original_limit"])) + sum(
            Decimal(str(item["amount"])) for item in self.state["extensions"]
        ))

    def pause(self, reason: str) -> None:
        if self.state is None:
            raise ValueError("Daily risk has not been initialized")
        self.state.update(warning=True, paused=True, reason=reason)

    def extend(self, amount: float, request_id: str, day: str, at: datetime) -> bool:
        amount = self.positive(amount, "additional allowance")
        if not request_id or len(request_id) > 128:
            raise ValueError("A request_id of 1 to 128 characters is required")
        if self.state is None or day != self.state["trading_date"]:
            raise ValueError("Allowance belongs to a different trading date")
        for previous in self.state["extensions"]:
            if previous["request_id"] == request_id:
                if previous["amount"] != amount:
                    raise ValueError("request_id was already used with a different amount")
                return False
        if not self.state["warning"]:
            raise ValueError("Additional allowance requires a daily risk warning")
        if not math.isfinite(self.limit + amount):
            raise ValueError("Additional allowance is too large")
        self.state["extensions"].append({
            "request_id": request_id, "amount": amount, "at": at.isoformat(),
        })
        self.state["paused"] = self.remaining <= 0
        self.state["reason"] = "Daily loss threshold reached" if self.state["paused"] else None
        return True

    def snapshot(self) -> dict[str, Any]:
        if self.state is None:
            return {"initialized": False}
        return {**deepcopy(self.state), "initialized": True,
                "authorized_limit": self.limit, "remaining": self.remaining}

    def restore(self, payload: Any, day: date) -> None:
        if not isinstance(payload, dict) or payload["trading_date"] != day.isoformat():
            raise ValueError("Checkpoint daily risk is missing or has a different date")
        self.positive(payload["starting_capital"], "checkpoint starting capital")
        if payload["percent"] != self.percent or not math.isclose(
            payload["original_limit"], payload["starting_capital"] * self.percent / 100
        ):
            raise ValueError("Checkpoint daily risk limit does not match its capital")
        if not all(isinstance(payload[k], bool) for k in ("warning", "paused", "valuation_trusted")):
            raise ValueError("Invalid checkpoint daily risk flags")
        if payload["paused"] and not payload["warning"]:
            raise ValueError("Paused checkpoint must retain its warning")
        if not math.isfinite(float(payload["assessed_pnl"])):
            raise ValueError("Invalid checkpoint P&L")
        ids = set()
        for item in payload["extensions"]:
            self.positive(item["amount"], "checkpoint allowance")
            if not isinstance(item["request_id"], str) or not item["request_id"] or item["request_id"] in ids:
                raise ValueError("Invalid or duplicate checkpoint allowance ID")
            ids.add(item["request_id"])
            timestamp = datetime.fromisoformat(item["at"])
            if timestamp.tzinfo is None:
                raise ValueError("Allowance timestamp must be timezone-aware")
        if not math.isfinite(payload["original_limit"] + sum(x["amount"] for x in payload["extensions"])):
            raise ValueError("Invalid checkpoint allowance total")
        self.state = deepcopy(payload)
