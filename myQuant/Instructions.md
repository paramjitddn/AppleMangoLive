
### File Content: `.antigravity/rules.md`

````markdown
# Project Context: myQuant Trading System

**System Type:** Production-grade algorithmic trading system.
**Tech Stack:** Python 3.11.9 (Tick-by-tick processing, Long-only intraday, Currency-agnostic).
**Architecture:** Incremental indicators, Immutable config, Fail-first -

## 1. Critical Core Principles

### Single Source of Truth (SSOT)
The file `config/defaults.py` is the **ONLY** source of configuration.
* **NEVER** hardcode defaults in business logic.
* **NEVER** use `.get(key, default)`.
* **NEVER** provide fallbacks in strategy files.

```python
# ✅ CORRECT PATTERN
# If 'fast_ema' is missing, the system MUST crash immediately.
value = config['strategy']['fast_ema']

# ❌ WRONG PATTERN
# This hides bugs and violates SSOT.
value = config.get('strategy', {}).get('fast_ema', 18)
````
``
### Fail-First Methodology

Silent failures cost money. The system must crash loudly and immediately upon error.

  * **Missing Config:** STOP immediately.
  * **Invalid Data:** STOP immediately (exception: handle live stream connection gaps gracefully).
  * **Error Messages:** Must explain **WHAT** failed and **HOW** to fix it.

<!-- end list -->

```python
if 'required_param' not in config:
    raise ValueError("Missing required_param - check defaults.py")
```

### Data Processing & Latency

  * **Tick-by-Tick:** Process EVERY tick individually.
  * **No Bar Aggregation:** Do not buffer bars. Do not write `on_bar()` logic.
  * **Incremental Calculation:** All indicators must update incrementally (O(1)).
  * **Latency Target:** \<50ms per tick.
  *** Accept transitional imperfections, but never make a trade decision on ambiguous data. That means data ingestion should be tolerant, data health should be explicit, and decision gates should block only the decisions that truly depend on unhealthy inputs.

-----

## 2\. Code Standards & Patterns

### Configuration Access

Use the `ConfigAccessor` pattern or direct dictionary access.

```python
# ✅ CORRECT
fast_ema = self.config_accessor.get_strategy_param('fast_ema')

# Inside Accessor:
def get_strategy_param(self, param):
    if param not in self.config['strategy']:
        raise KeyError(f"Missing required parameter: strategy.{param}") # Explain how to fix
    return self.config['strategy'][param]
```

### ⚠️ Optimization Protocol (Strict Enforcement)

**Rule:** Premature optimization is forbidden. You must strictly follow this decision matrix before refactoring for performance.

| Condition | Action Required |
| :--- | :--- |
| **No Baseline Data** | 🛑 **STOP.** Do not optimize. Write a measurement script instead. |
| **Evidence Exists (Logs/Stats)** | ✅ **PROCEED.** Reference the specific metric justifying the change. |
| **Suspected Bottleneck** | ⚠️ **MEASURE.** Instrument the code to prove the bottleneck first. |

**Agent Thought Process Example:**

> "I suspect `calculate_ema` is slow. Do I have data? No.
> Action: I will insert a timer to measure `calculate_ema` execution time rather than rewriting it."

### Implementation Requirements

  * **Type Hints:** Mandatory on ALL function signatures (`def on_tick(self, tick: Dict) -> None`).
  * **Structured Logging:** Use `logger.info`, never `print()`.
  * **Dependency Injection:** Pass frozen config objects; do not import config globally.
  * **No "Magic Numbers":** All parameters must live in `defaults.py`.

-----

## 3\. Workflow Priorities

### Live \> Backtest

1.  **WebSocket is Sacred:** The live streaming path is mission-critical. Never compromise it for backtesting convenience.
2.  **Backtest Mirrors Live:** `researchStrategy.py` must mirror `liveStrategy.py`.
      * If logic changes, update **Live** first, then sync **Research**.
      * Backtests try to keep up with live, not vice versa.
      * **NEVER** sleep or wait in live code to accommodate backtesting tools.

### Feature Implementation Checklist

1.  Add parameter to `config/defaults.py` **FIRST**.
2.  Update GUI (`gui/noCamel1.py`) if user-facing.
3.  Implement logic using fail-first access.
4.  **Indicators:** Must be incremental (update on tick), O(1) space.

-----

## 4\. Agent Constraints & Meta-Instructions

### ⛔ Forbidden Actions

  * ❌ **No Auto-Generation:** Do not generate Unit Tests, READMEs, Docstrings, or Helper files unless explicitly asked.
  * ❌ **No Unrequested Files:** Only modify files explicitly mentioned in the user prompt. Ask before creating new files.
  * ❌ **No Mutable Configs:** Never modify a config object after it has been frozen.
  * ❌ **No Emojis:** Do not use emojis in code comments or variable names.
  * ❌ **No Bar Aggregation:** `on_bar(OHLCV)` logic is strictly forbidden.

### ✅ Output Requirements for Code Changes

When presenting code changes/diffs:

1.  **Number all diffs.**
2.  **Name the target file** for each diff clearly.
3.  **Explain the Logic:** List new variables and the specific reason for the change.
4.  **Minimal Scope:** Apply minimal changes targeted ONLY at the specific issue.
5.  **Documentation Output:** If asked to save documentation, use path:
    `"C:\Users\user\Desktop\BotResults\Documentation"`

-----

## 5\. File Structure Reference

```text
myQuant/
├── config/defaults.py          # (SSOT) Configuration
├── core/
│   ├── liveStrategy.py         # Live trading logic (PRIORITY)
│   ├── researchStrategy.py     # Backtest logic (Mirrors Live)
│   ├── indicators.py           # Incremental O(1) indicators
│   └── position_manager.py     # Risk management
├── live/
│   ├── broker_adapter.py       # Data source interface
│   ├── trader.py               # Orchestration
│   └── forward_test_results.py # Results export
├── gui/noCamel1.py             # User Interface
└── utils/config_helper.py      # Validation & Freezing logic
```

```
```