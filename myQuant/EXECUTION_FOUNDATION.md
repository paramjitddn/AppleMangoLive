**Angel One NIFTY execution foundation — steps 1–6**

This batch prepares the shared paper/live architecture. It does not enable real orders or migrate strategy entries and exits to asynchronous execution. The existing paper position manager remains the strategy ledger until steps 7 onward. The new paper provider is constructed by the paper profiles and is exercised directly by its contract tests.

The first structural lifecycle gate is documented in [EXECUTION_LIFECYCLE.md](EXECUTION_LIFECYCLE.md). It adds a central tick-action handoff, explicit evaluated-position identity and thread guards, and engine-level precedence tests. Provider order submission, confirmed-fill accounting, and broker live execution remain subsequent gates. This lifecycle gate does not change strategy rules or the immediate paper fill model.

The second lifecycle gate adds confirmed full/partial execution application in
the isolated provider. `apply_execution()` deduplicates stable order/fill IDs,
posts provider cash/quantity/gross P&L once, and latches entry admission on
contradictory history. This is not yet connected to PositionManager or strategy
orders; their immediate paper behavior remains unchanged.

**Scope and preserved decisions**

- Angel One only, NFO NIFTY index options, bought CE or PE, intraday only.
- One position at a time. Pending/uncertain entry occupies the slot in the final engine; the provider already rejects a second working entry or holding.
- SELL reduces a confirmed long holding; it never creates a short.
- Keep existing entry permission, feed health, capital/lot caps, and daily-risk checks. Do not implement a second risk engine inside the provider.
- Keep configurable 5% daily loss allowance from fixed starting capital, retained original warning, explicit monetary extensions, and separate recovery acknowledgement.
- Daily-risk halt continues to block entries. This batch does not add automatic liquidation.
- Preserve BSL/TP distances and existing exit priorities. Defaults are BSL 12 premium points, TP1 +2, TP2 +5. Authorized BSL overrides remain in effect.
- Preserve whole-lot TP allocation. One lot closes at TP1. TP2 closes the remainder. TP1's existing stop-to-entry adjustment follows successful TP1 completion.
- Keep paper positions simulated. Live exposure will be broker-confirmed after the later adapter integration.

**Acceptance and implementation map**

| Step | Concrete result | Test gate |
|---|---|---|
| 1 | This scoped contract, source references, preserved decisions, and explicit open items. | Review against the thread's agreed requirements and existing code. |
| 2 | Existing-test baseline plus deterministic premium-tick replay. | Existing focused suite passes; one-lot TP1, TP1/TP2, gap through both targets, BSL, and TP1 followed by stop have fixed outcomes. |
| 3 | `utils/trading_scope.py`, called from normal configuration validation. | Wrong broker, underlying, exchange, product, overnight mode, or validity is rejected; existing NIFTY paper defaults still validate. |
| 4 | `live/angel_policy.py` and conservative write-budget ceilings in `defaults.py`. | Order types, lots, tick increments, freeze ceilings, stop relationships, expiry, session boundaries, and dated normal-session changes are tested. |
| 5 | `live/execution_contract.py`, re-exported through runtime composition. | Immutable request, order, execution, funds, position, and account records reject invalid or inconsistent values. |
| 6 | One shared `live/paper_executor.py` selected by both paper profiles. | Pending acknowledgements, explicit full fills, rejection, cancellation, cash/quantity reservations, stop gaps, deterministic IDs, and network isolation are tested. |

**Existing checks reused**

`PositionManager.open_position()` continues to enforce one local position, daily risk, funds, whole lots, and caps. `check_exit_conditions()` retains stop/trailing priority, same-tick queued TP quantities, and TP2 remainder sizing. `_commit_take_profit_state()` retains TP1 stop adjustment after simulated execution. `FeedHealthMonitor` and trader commitment checks remain the source of trusted-price and connection-generation permission. Contract selection continues to use the immutable `ContractSnapshot`.

`OptionContract.from_snapshot()` reuses that normalized snapshot's symbol, token, exchange, lot size, tick size, instrument type, and expiry. It requires an explicit freeze quantity. Test fixtures use illustrative contract metadata; those values are not assertions about the current exchange master. A real order must eventually obtain verified freeze data rather than infer it from the configured lot cap.

FILE_PAPER can retain the legacy `NIFTY` family label for recorded data. STREAM_PAPER retains compatibility with existing snapshot fixtures. An actual execution request always requires a selected CE/PE contract with expiry. STREAM_LIVE configuration additionally requires that selection and remains stopped by `BrokerExecutorNotEnabled.preflight()`.

**Provider behavior and accounting**

`submit()` returns an immutable pending or rejected observation. It never fills at LTP. `fill()` is an explicit deterministic scenario driver that confirms all outstanding quantity at a supplied price within its limit, or a specified lot-aligned partial quantity. There is no exchange queue model or probabilistic fill assumption. `apply_execution()` applies immutable Fill records exactly once per provider instance; a partial fill leaves the order and its remaining reservation outstanding. Weighted average prices need not be tick-aligned even though individual simulated execution prices must be.

`trigger()` moves an eligible sell stop from trigger-pending to open. It does not execute it. A gap below the limit leaves exposure open. `cancel()` now requests cancellation and retains all remaining reservations. `confirm_cancel(..., filled_quantity=...)` supplies the definitive final execution count; reservations are released only when the corresponding Fill records are applied. `reject_cancel()` leaves the original order working. Repeated identical intent requests return the original order; a conflicting reuse is rejected. This local behavior is not a claim of broker-side idempotency.

Provider cash records premium flows and configured paper charges. Working buys
reserve cash and working sells reserve held quantity. Funds snapshots show
gross realised P&L and charges paid separately. The existing immediate paper
route posts its own fees. When strategy orders move to the provider, consume
its settlement once. Funds and position observations are immutable snapshots.
Unknown order IDs raise an error.

Cancelled orders retain confirmed executed quantity. Cancellation confirmation
can precede its Fill records: keep the unresolved order/reservation until those
records match its final executed quantity. The original cancellation timestamp
is retained separately from later observation times. Conflicting execution identities, incompatible entry
lifecycles, or delayed events requiring a cost-basis rewind raise
`ExecutionReconciliationRequired`; new BUY requests are then rejected, while
valid reductions of known exposure remain possible. No automatic reset or
network reconciliation is introduced. Deduplication is in memory and requires
stable fill identity; durable live recovery remains a later gate.

The third lifecycle gate adds one `SUBMISSION_UNKNOWN` status, a pending-cancel
flag and the cancellation-confirmed final fill count to existing observations.
`submit(..., outcome_unknown=True)` models a lost submission response and reserves
the slot without inventing exposure. `resolve_submission()` accepts only an
explicit known outcome in the simulator. Repeating the original intent does not
resubmit; another entry cannot bypass the unresolved slot. No retry queue,
timers, background worker, or persistence layer is added. See the short workflow
in `EXECUTION_LIFECYCLE.md`. Normal strategy orders are still not connected here.

The fourth lifecycle gate adds a shared flat-and-settled check and one persistent
Flatten objective. Manual Flatten leaves the engine running after completion;
Stop/session cutoff waits for the same objective, then stops. Unresolved provider
orders/exposure, stale/failed reads, and reconciliation prevent clean completion.
Local position finalization no longer stops the loop. Forced cleanup reports
STOPPED_UNRESOLVED when appropriate. Code comments in trader.py document the
migration boundary: the legacy paper position manager remains the owner, with
provider state acting as a veto, not a second quantity/accounting authority.

The fifth lifecycle gate adds an offline confirmed-fill bridge to the existing
PositionManager: bind immutable order/position/entry-decision identity, then
apply actual BUY/SELL executions exactly once. Partial quantities and exact
weighted averages/gross P&L are retained; an acknowledgement is not exposure
and a partial TP2 is not closure. Incompatible identities and cost-basis rewinds
raise reconciliation errors without partially applying the event.

The bridge marks accounting pending, withholds net reporting/risk entry
permission, and does not write financial Trade rows, callbacks, protection or
checkpoints. Legacy immediate-fill methods cannot manage provider-bound
positions. Normal paper strategy routing remains unchanged; live remains
locked. Do not activate this unarmed projection before finance and execution
management are connected. See `EXECUTION_LIFECYCLE.md` for exact boundaries.

The user's execution policy is metric-led entry authorization despite price
movement, with all structural gates retained, and prompt exit after a valid
exit decision despite adverse movement. The fill bridge accepts actual facts;
it does not add a second price gate. Cancel/replace authorization and urgent
broker-compliant exit pricing remain request-routing work, without invented
price tolerances or retry timings.

**Broker policy evidence and implementation limits**

Verified on 4 November 2026. Sources are policy evidence, not certification of this account's permissions.

- Angel One documents MPP conversion of market requests. The foundation initially enables explicit LIMIT and STOPLOSS_LIMIT requests. MARKET remains disabled until MPP behavior is modelled; it is not labelled universally broker-prohibited. [SmartAPI orders](https://smartapi.angelone.in/docs/Orders), [administrator clarification](https://smartapi.angelone.in/smartapi/forum/topic/5519/regarding-market-order-placement-as-per-new-guidelines)
- NSE options do not support SL-M. The order validator rejects STOPLOSS_MARKET. [NSE circular, Annexure 1](https://archives.nseindia.com/content/circulars/FAOP49708.pdf)
- Tick alignment and trigger relationships do not prove that a price is inside the current exchange LPP range. Dynamic LPP rejection and protection-order coordination require later scenario work. [Angel One LPP](https://www.angelone.in/knowledge-center/online-share-trading/order-gets-rejected-outside-allowed-limit-price-protection-range)
- Published write ceilings are 9 combined requests/second, with 500/minute and 1,000/hour listed for order endpoints. Defaults conservatively budget all three windows together. Configuration cannot raise those ceilings. This batch encodes policy; the shared request scheduler is step 21. [SmartAPI limits](https://smartapi.angelone.in/docs/RateLimit)
- Normal-session eligibility uses 09:15 opening, the published 15:20 new intraday-entry cutoff, and normal derivative closes. Existing strategy cutoff checks remain independent. A previously accepted buy can fill after the new-entry cutoff while still within its session. [Angel One square-off support](https://www.angelone.in/support/your-orders/square-off)
- Normal derivative close is 15:40 before 7 December 2026. From that date it is 15:45, with 15:30 for expiring index contracts on expiry day. Replay uses event dates, not today's date. Weekends are disabled. Holiday calendars and special sessions still require the later operational gate. [January SEBI circular](https://www.sebi.gov.in/sebi_data/attachdocs/jan-2026/1768576287344.pdf), [October SEBI circular](https://www.sebi.gov.in/sebi_data/attachdocs/oct-2026/1792079571420.pdf)

The provider does not import broker credentials, SDK sessions, HTTP clients, or network transports. A lifecycle test disables broker imports and network calls. There is no automatic fallback from a real broker to this provider.

**Next gates and unresolved decisions**

The paper provider settles reservations and configured charges. Migrate
strategy entries, full exits and partial exits through the tested provider and
position bridge. Extend reservation and ownership handling
across the actual engine and cover BSL/TP coordination, native broker SL-L
protection, and execution-price policy. In particular, the existing TP2
callback's assumption of zero remainder must change before asynchronous exits
are connected. TP1 partial-fill completion/ratchet semantics must be explicit.

Broker-held SL-L protection and its interaction with software TP orders remain a proposed live design, not an enabled feature. No OCO, reduce-only, automatic slicing, or guaranteed stop fill is assumed. No new slippage allowance, TP distance, BSL distance, or liquidation rule is introduced.

Later gates must verify actual account/app permissions, static egress, authentication expiry, selected-contract and freeze metadata, current RMS cutoffs, dynamic price restrictions, order updates, request scheduling, status, and shutdown. Broker-side idempotency is not assumed. The foundation's scope and type tests do not replace these gates.

**Baseline evidence**

Before changes, 50 focused existing tests passed on the staging copy. Five new deterministic tick-replay tests then passed against the unchanged implementation. The replay fixture is synthetic and repeatable; no user-supplied market recording was available for this batch, so it does not establish real-market fill quality or full-strategy performance.

The original full suite was also executed under supported Python 3.11.9: 178 tests, 171 passing, seven existing errors. They comprise two development-log fixture initialization errors, four empirical-analysis errors, and one expired cloud-contract fixture. The foundation full suite ran 215 tests, 208 passing, with exactly those same seven errors and no new failing tests. All 37 added tests passed. The final scope/provider/runtime gate also passed under Python 3.11.9. The test reports retain the original failure details for comparison.

Useful verification command from the AppleMango parent directory:

```powershell
py -3.11 -B -m unittest myQuant.tests.test_execution_baseline myQuant.tests.test_trading_scope myQuant.tests.test_execution_contract myQuant.tests.test_paper_executor myQuant.tests.test_runtime_smoke myQuant.tests.test_exit_lifecycle myQuant.tests.test_daily_risk_workflow myQuant.tests.test_metric_failure_exit myQuant.tests.test_early_failure_management
```
