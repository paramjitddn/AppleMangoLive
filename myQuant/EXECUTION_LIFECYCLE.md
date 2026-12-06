# Execution lifecycle contract

The Gate 2 operating policy below is the reference for the Angel One migration.
Later sections record the implementation and test evidence from individual
changes.

## Fundamental architecture

**The frozen run configuration is the authority for trading policy.**
Build the selected profile from `config/defaults.py`, apply the explicit GUI
or headless launch inputs, then validate and freeze the effective config.
All runtime components use that snapshot for the session. A user edit applies
to a subsequent run. Each supported setting must reach its execution consumer
under one canonical key. The startup review must show the effective policy and
any feature the selected mode cannot exercise.

**Angel One is the authority for live orders, fills, and positions.**
Every live feature uses the same engine-published broker status. Use
`broker_account_status()` for status and `broker_account_view(at)` for
execution decisions. Route refresh requests through the shared account worker.
Broker notifications can invalidate an observation and prompt a refresh.
The engine reconciles broker-confirmed orders, fills and net exposure in that
shared view before drawing conclusions about a trade.

**The engine applies policy to broker facts and owns action coordination.**
Strategy rules express intent. The journal records requests, dispatch attempts,
reservations and unresolved actions. The position manager projects confirmed
fills. A stale, missing or contradictory broker view keeps exposure and
settlement unverified. A working or uncertain BUY keeps the single-position
slot occupied. A SELL derives its quantity from the verified long remainder
and existing reservations. Release the slot only when the broker confirms flat
exposure and all orders and fills that can affect it are settled.

### Explicit differences and guardrails

| Area | Design rule |
|---|---|
| Paper and live | Share the policy and decision rules where supported. Paper uses a simulated account and simulated executions even when market data comes from Angel One. Live advances quantities and settlement using confirmed broker facts. Paper validates strategy behavior. Broker-shaped offline tests and later broker evidence validate the live lifecycle. |
| Broker and exchange constraints | Contract eligibility, verified quote and account prerequisites, rate limits, and the live write interlock are execution guardrails. These can block an action that the frozen strategy policy permits. A configured feature must have an effective execution path or an explicit startup status explaining the restriction. |
| Runtime risk and recovery | Confirmed fills, remaining exposure, tighter stop levels and the daily-risk ledger evolve under the frozen policy. A dated operator-approved monetary allowance updates the ledger and preserves the original daily limit and warning. A recovery acknowledgement resolves a separate workflow. |
| Current development restrictions | The locked offline reference can exercise broker-aware Trailing SL, Cascading CTS and strategy CLOSE. The ordinary GUI rehearsal currently leaves those routes disabled and uses a local order refusal. The rehearsal's one-point stop-limit gap and six-second BUY, TP1 and TP2 working windows are supplied by its factory. These are development settings. Production composition must derive the applicable trading policy from the frozen config and keep live writes gated independently. |

### Conformance checks

For each execution feature, trace its settings from the approved frozen
snapshot to the component that consumes them, and trace each live action from
the shared broker view to the final confirmed outcome. Record a necessary
mode difference where the feature is composed and explain its purpose, affected
profile, and visible behavior. Fix unintended divergences. Current examples
include the two names for the post-BSL re-entry switch and the separate reads
of rule CSVs for execution and reporting. A run should use a single captured
revision of those rule files.

## Gate 2 operating policy

| Area | Required behavior | Current implementation and remaining work |
|---|---|---|
| Trading scope | Use Angel One for selected NFO NIFTY index options. Buy either a CE or PE and sell only to reduce confirmed long exposure. Use `INTRADAY` and `DAY`. Size requests in whole contract lots. | `utils/trading_scope.py` validates configuration. `live/angel_policy.py` checks execution requests against selected contract metadata. Live lot, tick, expiry and freeze data still need verification. |
| Single-position slot | Reserve the slot before submitting a BUY. Working or uncertain orders and any remaining exposure keep it occupied. Release it once the provider confirms flat exposure and all orders that could affect it are resolved. | The simulator, explicit file-paper path and flatten checks exercise this behavior. Ordinary file and streaming paper still need provider routing. Live uses broker account observations and needs fill reconciliation. |
| Risk sizing | Use `5.0` for both percentages in baseline trading scenarios. The daily allowance is 5% of available capital fixed at trading-day initialization. The per-trade budget is 5% of capital available for sizing at entry. Size using the tighter of the two budgets and apply the existing funds and lot checks. | `config/defaults.py`, `core/daily_risk.py` and `core/position_manager.py` implement these inputs. Tests exercise each cap as the binding constraint while both are set to 5%. Live sizing and reservations must use the authorized order price and confirmed fills. |
| Daily loss halt | Assess realized net P&L plus open losses using trusted marks. On a breach, pause new entries and retain the original warning for the trading day. An explicit monetary allowance adds only to the daily budget. Recovery acknowledgement is separate. Continue managing existing exposure under its exit rules. | Daily-risk tests cover the halt, retained warning, allowance and recovery. Live accounting and marks still need broker reconciliation. |
| Entry permission | Apply enabled EntryRules and AvoidRules to current metrics, subject to scope, session, feed, funds, slot and risk checks. A price move alone leaves a valid metric decision eligible. Any working-order amendment or replacement must pass the applicable checks and account for outstanding quantity. | The explicit file-paper path has working-entry and amendment tests. Broker-side amendment, cancellation and replacement still need integration. |
| BSL and targets | Use existing configured distances and authorized BSL overrides. The defaults are BSL 12 premium points below entry, TP1 2 above and TP2 5 above. TP1 uses the existing whole-lot allocation and closes a one-lot position in full. Full TP1 allocation completion advances the configured stop and CTS and ends pre-TP1 management. TP2 requests the full remainder and completes when confirmed exposure is zero and orders are resolved. | The position manager and explicit provider tests cover these decisions. Confirmed entry executions establish the entry price. The older immediate-paper TP2 callback assumes a full close, so normal paper migration must keep that assumption out of partial-fill processing. |
| Exit execution | Apply the existing exit precedence. An authorized risk exit or flatten keeps working as price moves adversely. Reserve sell quantities across ticks and resolve competing orders before replacing them. Record the actual execution price and keep managing confirmed unsold quantity. | The explicit file-paper path handles partial fills and cancellation races. The live quote and repricing policy, plus any broker-held SL-L protection and its interaction with targets, still need specification and testing. |
| End of session | Keep exchange hours, broker product cutoff, strategy entry cutoff, flatten time and machine shutdown distinct. Stop admitting new BUYs at cutoff. Resolve pending entry quantity, close remaining exposure and verify flatness before ordinary shutdown. | Cutoff and persistent flatten are tested. Date-specific session and broker checks, live recovery, and EC2 shutdown integration remain open. |

The 5% values, one-position policy, target distances, and halt and allowance
behavior are bot policy. Broker and exchange constraints are applied in addition.
The existing Angel validator allows explicit LIMIT and protective STOPLOSS_LIMIT
requests. It blocks STOPLOSS_MARKET for NSE options and keeps MARKET disabled
until the engine can handle Angel One's protection and pending-order behavior.
Order and position reads can establish current broker exposure. Trade-book
integration is still needed to account for individual live fills. [SmartAPI order
and rate documentation](https://smartapi.angelone.in/docs/ResponseStructure) ·
[NSE options stop-order circular](https://archives.nseindia.com/content/circulars/FAOP49708.pdf)

Recorded paper and streaming paper use simulated account facts. The explicit
file-paper provider tests already exercise the shared lifecycle. Ordinary paper
launches still need to enter that path, and the live executor preflight remains
locked. Outstanding broker work includes verifying account permissions and
static egress, aligning local session expiry, enforcing shared request budgets,
and confirming the product cutoff and special-session calendar. [Angel One
square-off timings](https://www.angelone.in/support/your-orders/square-off)

## Ownership

- Strategy/rules decide whether an entry, reduction, full exit, or protection
  adjustment is desirable. They do not manufacture fills or broker positions.
- The engine owns action resolution, risk permission, outstanding-order
  coordination, and applying confirmed execution facts exactly once.
- The execution provider supplies execution observations. Paper is isolated
  simulation; live order/fill/position/account observations must come from the
  broker. Local intent records describe requests, not authoritative exposure.
- Broker eligibility and risk gates remain effective for every strategy. Scope
  remains Angel One NIFTY long CE/PE intraday, one occupied position slot.
- Existing daily allowance, capital/lot caps, feed health, contract validation,
  and frozen configuration remain the implementation sources. Do not introduce
  another risk engine or duplicate accounting in a new lifecycle layer.

## Events are distinct facts

| Fact | Does not imply |
|---|---|
| Strategy condition satisfied | An order was authorized or submitted |
| Action authorized | The broker accepted a request |
| Submission attempted | A timeout means rejection or safe permission to retry |
| Order acknowledged/outstanding | A fill or position closure |
| Partial execution confirmed | The whole order/position is complete |
| Cancellation requested | The order can no longer fill |
| Cancellation confirmed | Previously executed quantity has disappeared |
| Required stop adjusted in strategy | A broker-held protection order was modified |
| All observed exposure sold | An outstanding entry can no longer recreate exposure |

The existing immutable request, order, fill, position, and funds records in
`live/execution_contract.py` are reused for later gates. Do not add a second set
of competing order-state definitions.

## Invariants and current acceptance evidence

| Invariant | Current evidence / remaining gate |
|---|---|
| Only the engine thread commits trading actions | Event dispatch and tick-action handoff enforce ownership; `test_resolution_rejects_a_non_engine_thread_before_any_fill` |
| An exit must concern its evaluated position | Tick evaluation captures position ID; `_resolve_tick_actions` rejects changed identity for full/partial strategy exits |
| Partial paper exits retain the same position's actual remainder | New engine sequencing tests plus existing exit/daily-risk tests |
| Full paper exits consume later strategy exits | BSL, one-lot TP1 and same-tick TP1/TP2 tests prevent a second close |
| Pending entry or confirmed exposure occupies the slot | The explicit file-paper path tests unknown submissions and cancellation races. Ordinary paper integration remains pending. |
| SELL cannot exceed unreserved confirmed long exposure | Existing provider reservations; broker-order coordination remains a later gate |
| Acknowledgement cannot create a position | The provider path creates exposure from confirmed fills. Ordinary paper still uses the immediate PositionManager path. |
| Each execution is applied once | Provider `apply_execution` deduplicates stable order/fill IDs; partial quantity/cash/gross P&L posting and supported delayed delivery are tested; live ingestion/recovery remain later gates |
| Risk halt blocks entries without implying liquidation | Existing daily-risk workflow tests; recovery acknowledgement does not grant additional loss allowance |
| Configured cutoff initiates flattening and blocks entry | Exact15:10 tick-path test and existing clock/shutdown tests; live closure must await broker confirmation |
| Paper cannot fall back to broker execution/account data | Existing composition/isolation tests; live preflight remains locked |

## Current tick-action precedence

The initial refactor preserves these observable outcomes rather than changing
strategy priorities while changing execution ownership:

1. Configured session cutoff/shutdown bypasses new strategy evaluation and starts
   flattening. Operator commands remain serialized by the same engine queue.
2. Before commitment, strategy evaluates against the tick and its then-active
   position. That position identity travels separately to the handoff.
3. Calendar processing arms due exits. An already armed calendar exit precedes
   ordinary price exits once a trusted price is available.
4. Otherwise update trailing state and evaluate BSL, trailing stop, TP legs in
   order, then CTS fallback only if no earlier price exit was planned.
5. Apply the previously evaluated strategy signal to the same position's actual
   remainder. A final manager exit consumes it. A changed position ID rejects it.
6. Refresh daily risk from the resulting ledger.

`LiveTrader._resolve_tick_actions` is the tick-action handoff. It retains the
feed and risk checks and routes actions through the path selected for the run.
The explicit file-paper provider path also handles outstanding orders and partial
fills during tick, clock, and operator processing.

An ordered plan may contain more than one exit leg. A jump through TP1 and TP2
still closes their allocated quantities without overselling. A TP1 partial close
followed by an applicable full strategy close still closes only the remainder.
The tests use explicit signals for precedence. The approved pre-TP1 metric
guard uses completion of the planned allocation, as described below.

## TP1, TP2, and protection

TP2 requests closure of the entire remainder. The explicit file-paper provider
path determines closure from confirmed remaining quantity. The immediate paper
callback assumes the full remainder closes at once.

The defaults distinguish TP1(+2), the TP1 completion ratchet(100% original risk
reduction to entry), and independent trailing activation(+3, distance8). Keep
these configurable. Successful TP1 execution changes the current paper ratchet;
the independent trailing stop can activate later without weakening the ratchet.

The fill-driven path distinguishes TP1 condition, planned allocation, confirmed
executions and the resulting strategy stop. The pre-TP1 phase ends when the
planned allocation fills. A future broker-held stop will need its own confirmed
state because a protection update can still be pending or fail.

## Confirmed execution application (second gate)

`live/execution_updates.py` contains pure order-state arithmetic using the
existing immutable OrderObservation and Fill records. PaperExecutor owns one
execution-ID registry and one cash/position book. Both full and partial scenario
fills use `apply_execution`; no second ledger or risk engine is introduced.

- Deduplicate by (order_id, fill_id). The identical immutable event is a no-op
  and returns the latest order; changed facts under the same identity require
  reconciliation. IDs from different orders do not collide.
- Keep execution time separate from observation/receipt time. New receipts
  advance simulated time; identical replay does not move the clock or mutate
  accounting. These are individual executions, not cumulative order snapshots.
- Apply cash, quantity, weighted average and gross P&L only for new executions.
  Validate and prepare all accounting/order changes before posting them.
- Pending entry and exit quantities retain reservations after partial fills.
  Cancelling releases only unfilled quantity. Confirmed exposure persists.
- A cancellation confirmation supplies final executed quantity. If some Fill
  records are still missing, retain the reservation until they arrive. Reconcile
  their execution times against the original cancellation time. Final state is
  CANCELLED with actual executed exposure, or FILLED when all quantity executed.
- Accept reordered same-side fills within one entry lifecycle when quantity and
  reservations remain consistent. If a delayed buy/sell would rewind cost basis
  across an already posted opposite-side execution, require reconciliation.
- An exit is bound to its original entry order, so a late old exit cannot reduce
  a new position in the same contract. Late observations conflicting with a new
  pending entry or replacement sell reservation also require reconciliation.
- `ExecutionReconciliationRequired` leaves orders/positions/cash/fill records
  unchanged and latches `reconciliation_required`. New BUYs are rejected; valid
  reductions of known exposure and valid execution facts can still be applied.
  No reset is exposed in this gate. A later live integration must reconcile
  broker order/fill/position/account state before any controlled resumption.

Provider `.fill(..., quantity=...)` is an explicit lot-aligned scenario driver.
Omitting quantity fills the outstanding remainder. An untriggered stop cannot
be scenario-filled, and a gap through its limit does not invent execution. An
actual Fill confirmation can arrive without an intermediate trigger update.

The per-instance deduplication registry is in memory. This is not a durable
exactly-once guarantee across process restart, and it assumes stable provider
execution identities. Unknown submissions and cancellation races are now modeled
by the third provider gate below. Broker normalization, live reconciliation,
strategy accounting integration, and protection transitions remain later gates. Current PositionManager strategy
orders still use immediate simulated execution and do not post into this book.

## Simple request/outcome workflow (third gate)

Use the same order records, one new status and two cancellation facts; no new
workflow framework or background worker:

1. Submit once. Normally the simulator acknowledges immediately. Explicit
   `submit(request, outcome_unknown=True)` models an unknown result and returns
   SUBMISSION_UNKNOWN. Its reservation and single-position slot remain held.
2. Establish the outcome. `resolve_submission(..., accepted=True)` confirms the
   existing order. An actual Fill also proves existence. Definitive rejection
   releases the unfilled request. Repeating the original intent returns its
   existing record; it does not send a replacement order.
3. To cancel, call `cancel(order_id, at)`. This is now a request, with
   `cancel_requested=True`; status, cash/quantity reservations and exposure stay.
4. Supply the confirmed outcome using
   `confirm_cancel(order_id, at, filled_quantity=FINAL_COUNT)` or
   `reject_cancel(order_id, at, reason=...)`.
5. If FINAL_COUNT exceeds posted fills, retain all remaining reservation until
   those Fill records arrive. Their application completes cancellation without
   manual acknowledgement. Confirmed exposure remains managed. A full fill can
   win the race; a late cancellation reply cannot turn FILLED into CANCELLED.

| Observation | Meaning / permission |
|---|---|
| SUBMISSION_UNKNOWN | Submission result unknown; no replacement entry |
| cancel_requested, no final count | Cancellation requested, result unknown; hold reservation |
| cancel_requested and final count | Cancellation confirmed, execution records missing; hold reservation |
| CANCELLED | Final executed count reconciled; release only unfilled quantity |
| FILLED | Entire order executed; holdings determine remaining position exposure |
| cancellation rejected | Original order remains working; reservation retained |

`cancel_confirmed_filled_quantity` is the final count from the cancellation
confirmation, not a locally guessed value. `working` means unresolved quantity
for reservation/slot purposes; while final execution records are missing it is
not a claim that the cancelled order remains executable at the exchange. The
original cancellation time is preserved across duplicate confirmations/receipts.

In a future live adapter, an HTTP cancellation acknowledgement alone must not
call confirm_cancel. Verify terminal broker order state, final executed quantity
and broker execution records. A single lookup that finds no order is not proof
of submission rejection. An unknown local PAPER tracking ID is not a broker ID;
the adapter must establish broker identity before transmitting cancellation.
Rejection responses must be associated with their initiating requests.

Simple timeout handling is to remain unresolved. This gate adds no automatic
retry, deadline, reset, or resumption. Contradictory facts use the existing
reconciliation error/entry halt. Persistence and real transport are still absent;
the normal strategy run and live preflight boundary are unchanged.

## Shared completion and persistent flatten intent (fourth gate)

Code reference: `LiveTrader._completion_blockers`, `_begin_flatten`, and
`_progress_flatten`. Notes at the stop/cleanup sites explain why a local close
does not prove settled execution.

The one completion check requires no local position/exposure, no unresolved
provider order or missing execution records, and no recovery/reconciliation
condition. It requires valid account/order records for the supplied engine
observation time. Failed, missing, mismatched or stale provider reads block
completion; they are never treated as an empty account.

PositionManager remains the owner of normal paper trades. Provider account/order
state is an additional veto. Do not substitute an empty provider book for an
open PositionManager position, sum both books, or post a fill twice. Provider
mutations and this check must be serialized by the engine before asynchronous
integration; a live adapter must validate broker state before supplying the view.

- Manual Flatten latches one reason, blocks entry commitment and clears the
  unexecuted strategy candidate. It remains active when quotes are unusable.
  Later ticks/clocks advance the same objective. A completed manual Flatten
  leaves the engine running; entry needs a subsequent fresh strategy decision.
- Stop/session cutoff uses the same objective with stop-after-flat enabled.
  Repeated Stop does not discard an earlier flatten objective or release orders.
  The configured15:10 cutoff still initiates shutdown and prevents entry.
- Request cancellation of unresolved BUY orders, without inventing confirmation.
  Record each attempt before the call; repeated ticks, rejection or a timeout
  cannot cause automatic retransmission. The same objective does not retry; an
  explicit retry/reconciliation policy remains outside this gate.
- Legacy paper close attempts retain existing trusted-price requirements. Local
  position finalization only clears its identity; it cannot stop the loop.
  Provider exposure and outstanding SELLs block completion. Provider-owned exit
  submission/pricing is not migrated here and is not inferred from local PM state.
- Normal shutdown keeps its event loop until settled. EOF/run_once/an exception
  can force cleanup before settlement; finalization then records
  `execution_unresolved` and reports STOPPED_UNRESOLVED. Resource cleanup success
  and `wait_until_stopped()` are not proof of flatness. Inspect
  `completion_blockers` and `finalization_errors`.

No retry worker, new rule policy, provider order-pricing policy, broker-held stop,
or live unlock is introduced. Full async entry/exit routing and live broker
observations remain later gates. Tests use real trader/PM/provider paths, with
controlled strategy signals/feed snapshots and explicit simulated outcomes.

## Confirmed fills in PositionManager (fifth gate, not activated)

`PositionManager.bind_execution_order()` binds the provider order to one
position lifecycle and its original entry decision. Binding is identity only,
not entry permission, a holding, or permission to reuse a stale decision.
`apply_confirmed_execution()` then projects confirmed Fill records into the
existing Position records. It does not create another execution provider.

- Request/acknowledgement alone creates no position. The first confirmed BUY
  creates the actual quantity; subsequent partial fills update quantity and
  weighted average. The average can fall between exchange price increments.
- SELL executions reduce only their bound long position. TP2 still requests
  the entire remainder; one partial execution does not declare it closed.
  Only zero actual remaining quantity closes the local position record.
- Stable order/fill IDs prevent duplicate application. Changed facts, wrong
  account/contract/position, unconfirmed quantities and delayed executions
  requiring a realized-cost-basis rewind raise reconciliation errors before
  mutation. A remaining entry fill after a temporary flat state retains its
  original lifecycle, never inventing a new strategy decision.
- Confirmed executions and exact Decimal gross P&L remain inspectable, including
  after closure. There are no cash, reservation, charge, net Trade, checkpoint,
  strategy callback, TP-completion or protection-arming updates in this gate.
  The sixth gate settles paper cash and charges inside the provider.
- These records explicitly report `accounting_pending`; net/portfolio/history
  reports cannot present unposted settlement as zero or as gross-equals-net.
  Daily-risk permission reports paused pending settlement without erasing its
  original loss warning/allowance state. Existing immediate-fill methods cannot
  create, close or arm management for a provider-bound position. Reset cannot
  discard its in-memory execution identities.

The gross-only bridge is tested offline with the real PaperExecutor and
PositionManager. Its positions stay unarmed and its net accounting stays
pending. The explicit full round trip below supplies settlement and
management for its confirmed positions. Keep legacy and provider cash
posting separate within each manager instance.

### Execution policy agreed for subsequent request routing

Entry permission follows the enabled EntryRules/AvoidRules and current metric
state, subject to structural risk, broker, session and feed gates. A moving
price alone does not invalidate that permission. For example, a quote changing
from 200 to 202 while the relevant metrics remain valid must not become an
arbitrary price-based entry veto. An outstanding order at an old limit still
needs explicit cancel/replace mechanics: a valid decision is not a fill, and an
unresolved original order cannot be ignored to send a replacement.

Once an applicable exit rule or structural flatten requirement demands exit,
an adverse price does not justify waiting for a recovery. For example, a
confirmed exit at 187 after entry at 199 is recorded as executed; it is not
rejected because the entry or former target was higher. Fast broker-compliant
submission/repricing is still a request-routing gate. This fill bridge cannot
make a resting limit order execute and does not introduce an arbitrary
slippage ceiling, retry interval, MPP setting or unconditional MARKET route.

## Paper cash settlement (sixth gate)

The paper executor owns cash, buy reservations and charges on the provider
path. It reuses the configured paper fee formula. A working buy holds its
remaining limit premium plus the unpaid charges at that limit. A confirmed
fill posts the actual premium and the increment in charges on that order's
cumulative turnover. The first partial fill pays the commission due so far
and later fills add only any increase. A confirmed cancellation releases unfilled
funds once its executed quantity has reconciled. Duplicate fills post once.

`FundsObservation` exposes cash, reserved funds, available funds, gross
realised P&L and cumulative simulated charges. A low value sell can still
close exposure when its charges exceed its proceeds. A cash deficit remains
visible and available buying power is zero. Net reporting uses provider
charges when supplied by the full round-trip route below.

For the first live pilot, use broker funds and confirm orders and positions
with Angel One. Limit the pilot to one entry submission across restarts, with
cancel and sell actions available until the account is flat and orders are
resolved. Collect broker funds and fills through closure, then reconcile
actual charges when they post. Use that evidence to choose the live accounting
fields. Unposted charges alone do not block risk reduction or completion.

## Provider paper fills and exits

An offline runner can pass an explicit replay `OptionContract` as
`paper_round_trip_contract` when constructing `LiveTrader` with
`FILE_PAPER` and `PaperExecutor`. The fixture supplies contract metadata
independently of a legacy file label. Ordinary file replay keeps its existing
route.

The resolver uses the approved decision, feed checks and position sizing.
It submits a limit order at the trusted replay price. The default replay
fills the order in full on that tick. An optional `paper_fill_quantity`
callback receives the working order, eligible price and tick time. It returns
zero or a lot-aligned quantity up to the outstanding amount. The same order
can fill across several ticks while its slot and remaining hold stay occupied.

The first confirmed buy activates strategy management. Later buys update
quantity and weighted entry price. Confirmed sells reduce actual exposure,
allocate entry charges across the units closed, and consume the charges
posted by the provider. TP1 advances the stop and CTS when its allocation
finishes. The provider path keeps pre-TP1 metric exits eligible until then.
TP2 requests all remaining units and confirms closure only at zero exposure.

An exit cancels any outstanding entry remainder before selling. A full exit
or risk reduction can follow a worse trusted price after a deterministic
paper cancellation confirms the final filled quantity. TP1 can keep its
resting limit while no higher-priority exit supersedes it. This confirmation
comes from the offline simulator. Durable recovery, unknown broker outcomes,
and revalidation or repricing of working entries remain separate work.

Clock-triggered cutoff and pending flattening use the same provider-aware exit
route as tick-triggered cutoff. A fresh stored quote supplies the paper price,
while the current engine event supplies the order/execution time. Clock events
can advance an unfinished paper exit even when no new quote has arrived;
feed health still determines whether that stored price may be used.

A terminal paper order may arrive after its cancellation request. The resolver
releases the working intent only once the position manager has posted every
reported execution for that order. Cancellation requested, confirmation with
missing fills, and terminal status without applied fills all retain the slot.
Portable regression cases are in `tests/test_cutoff_execution.py`.

## Durable execution intent

`IntentJournal` records request identity, the one-use pilot entry claim, broker
order identifiers, cancellation requests and outstanding flatten intent. It
also retains daily starting capital, the warning and user allowance policy.
It contains no position, fill or cash ledger. Live account observations remain
the source of exposure and order state.

The journal uses an account-scoped OS file lock, a temporary JSON file, flush,
fsync and atomic replacement. The account journal directory must be persistent
and shared by processes competing for that account. A lock is released by the
OS when its process exits. Different account/run/pilot identity never silently
resets an existing entry permission. Failed or corrupt storage blocks BUYs.
Provider-confirmed exits and cancellation can still proceed on a latched write
failure; failed persistence remains an explicit completion blocker.

Before sending a request the outcome is recorded as unknown. An acknowledgement
attaches its exact broker order ID. Subsequent broker observations resolve known
IDs. A missing acknowledgement is never resolved by an empty account or guessed
from matching symbol/quantity. A duplicate intent is never automatically resent.
An unknown exit also prevents another exit submission until it is resolved.

`LiveTrader(intent_journal=...)` restores flatten intent before strategy
evaluation and resumes it as a stop-after-flatten objective. Daily policy writes
occur on capital/warning/allowance changes; moving market P&L alone causes no
journal write. Paper journal integration requires the explicit FILE_PAPER
provider route. STREAM_LIVE still has a locked executor, and any future enabled
executor must also pass the account-journal requirement at start.
After a claimed paper entry, a fresh in-memory simulator cannot certify prior
execution. Journal-enabled paper restart requires the original provider state;
the journal never rebuilds a simulator ledger from request quantities.

Independent-process tests cover account locking, process death after send and
before acknowledgement, and working exits with a fresh broker partial position.
The real paper resolver tests cancellation races and clock-triggered partial
exits. Recovery reads do not recreate broker positions from the saved request.

## Live account read boundary

### Paper entry submission outcomes (approved 10 November 2026)

The explicit FILE_PAPER resolver retains the approved request, entry-decision
identity, protection context and first-fill callback before dispatching a BUY.
The existing working slot is occupied even when no order ID has been returned.
Journal submission calls a small `before_send` hook after durable permission is
saved: a pre-send journal refusal remains distinct from a possibly sent request.

Unknown, lost or malformed submission responses never cause an automatic resend
or a fabricated holding. A valid simulator order handle can be polled by exact
ID. Without a returned handle, only an explicitly linked observation through
`notify_paper_entry_observation(intent_id, order)` can attach one. An empty book,
an unrelated observation, or matching symbol/price/quantity is not linkage.
That method queues an immutable event for the engine; it is restricted to the
opt-in FILE_PAPER provider route, not a live broker identity-resolution API.

The engine reads the provider's current exact-order observation when consuming
an acknowledgement. An older OPEN acknowledgement cannot overwrite newer partial
or full execution. Confirmed provider Fill records activate strategy ownership
and entry telemetry once, retain the original approved decision, and update the
actual paper quantity. A terminal reported count without available execution
records retains the slot. Rejected/cancelled zero-fill entries release their
working context. A consumed one-use pilot permission remains consumed.

`PaperExecutor.charge_for_fill` returns the simulator charge already posted for
an exact execution. Delayed delivery projects that amount into PositionManager;
it neither recalculates the charge nor posts cash again. This is paper-only
record keeping and is not a source of live charges or reconstructed holdings.

Tick/clock events refresh known entry observations without requiring a trusted
quote to accept an execution fact. Acknowledgement alone creates no fill.
Queued observations advance engine time, and quote health is aged before they
progress a pending Stop. Stop/Flatten cannot complete while the original entry
is unresolved; once exact outcome and executions are known, the existing
cancellation and flatten route resumes. EOF with unresolved intent is reported
as unresolved, not as successful flat completion.

Logs retain `[PAPER ORDER ACCEPTED]` and `[PAPER FILL APPLIED]`; unknown outcomes
are visible as `[ENTRY SUBMISSION UNRESOLVED]`. Identity failures are explicitly
logged and leave the occupied slot intact. Strategy/accounting callback failures
retain their existing fail-loud behavior rather than becoming a false rejection.

Tests in `tests/test_entry_submissions.py` drive the actual engine through unknown
responses, timeouts before/after acceptance, malformed/unrelated responses,
delayed or missing execution records, fills before acknowledgement, duplicates,
rejection, journal ownership and Stop. The cutoff delayed-fill fixture withholds
the actual record until its scheduled delivery; it does not expose a record and
expect the engine to ignore it.

Entry metric reauthorization/repricing, normal GUI/serial provider migration and
live submission remain separate gates. Option C, fee formulas, risk thresholds
and live preflight remain unchanged.

### Paper exit submission outcomes (approved 12 November 2026)

The explicit FILE_PAPER provider route retains the SELL request, position identity
and full/partial exit context before dispatch. A timeout or unknown/malformed
response leaves that paper order unresolved: it does not imply a rejection,
execution, or permission to submit a replacement. Without an exact paper order
handle, only an explicitly linked `notify_paper_exit_observation(intent_id,
order)` event can attach it. No matching book search or fabricated identity is
used. The hook is restricted to the opt-in paper provider route.

The engine consumes the provider's current exact-order view rather than an older
acknowledgement and applies each available simulator execution and its already
posted paper charge once. An observed terminal fill count without its execution
records does not release the paper working order. Stop/Flatten and new entry
remain blocked while the outcome is unresolved; the existing persistent flatten
objective continues. These simulator records are not a live position ledger.

A confirmed cancellation may race a fill. The resolver first applies available
execution records and only after the original order is resolved sizes another
paper exit from the confirmed remaining paper holding. If a full non-target risk
exit terminates without its requested fills, its existing pending-exit mechanism
keeps the objective active. Partial targets are not turned into full exits.
Definitive rejection/cancellation is distinguished from a completed exit. A
journal write fault remains visible; it does not prevent a verified paper SELL.

`tests/test_exit_submissions.py` exercises normal and delayed responses, lost
responses with or without an ID, older acknowledgements, partial/full fills,
duplicate observations, temporarily unavailable records or provider reads,
cancellation races, Stop, rejection, journal failure and TP1/TP2 transitions.
These are deterministic offline tests, not broker-fill, latency, live-position or
broker-rule verification. Live exits, broker-held protection and normal GUI
provider migration remain separate gates.

### Broker observations

The live account view uses Angel One position and order responses from the
authenticated session. It preserves signed net quantities by contract
token, exchange and product. A valid view can report exposure or unresolved
orders. Both block flat completion. Live startup does not restore paper
position quantities, and the live completion check uses the broker view.

Account reads are separate from the RMS funds read. Broker available cash
is kept as reported, including zero. A failed account response, ambiguous
identity, missing data or stale observation cannot establish flatness. The
order and position reads are separate observations. The connection test
must verify their timing and the empty-account response for this account.
The 2026-11-07 authenticated read-only check observed a successful empty order
book as explicit `data: null`. The parser accepts null only with `status: true`,
`message: SUCCESS` and an empty error code. Missing keys, failed status and
ambiguous null envelopes retain the unknown-state blocker. Cached REST clients
strip an existing Bearer prefix before the SDK adds its header, and cached
profile validation checks the API result and configured account identity.
Durable action intent and its offline recovery checks are described above.

## Broker order updates and asynchronous account reads

STREAM_LIVE starts one `BrokerOrderUpdates` service after binding its existing
account session. STREAM_PAPER and FILE_PAPER never start this service. The live
executor preflight remains locked; this addition does not enable order writes.

The transport uses the official order-update endpoint, verified certificates and
hostnames, and ping/pong liveness checks. An open socket is insufficient: a valid
AB00 response for the configured account is required before account reads begin.
Malformed/account-mismatched messages, missing initial authentication, transport
errors and disconnects invalidate the account view. Reconnect uses the same
session after a 10-second delay; it never renews credentials or retries orders.

Order notifications carry no local execution authority. Duplicate and late
notifications only invalidate the previous view and coalesce a REST refresh.
Broker-reported net positions and working orders remain authoritative; the
service never adds notification filledshares, infers holdings, or synthesizes
fills. One worker reads orders, positions and funds outside tick processing.
It leaves at least 1.05 seconds between completed account-read cycles, respecting
Angel One's documented 1/sec order-book and position endpoint limits within this
service. Other consumers of the same account must share those account limits.
Normal refresh uses the shorter of the existing reconciliation and margin
refresh intervals. RMS remains separate:
a failed RMS response blocks capital readiness without hiding account exposure.

If an account read fails or the trade book is unavailable while broker
exposure or a trade intent needs settlement, the engine queues one expedited
read through the same account worker. This respects the worker's 1.05-second
minimum gap. A verified view rearms the retry. Repeated failures remain
blocked and use regular refresh, broker notifications, or a user-requested
refresh.

Each notification/disconnect advances a revision. Reads crossing that revision
are discarded. Engine acceptance also checks the service revision, so a result
already waiting in the queue cannot clear a newer disconnect. Freshness is aged
from the read's start, not from queue delivery. The same revision check protects
the entry/flat-completion gate even before the queued disconnect is processed.
Existing price-exit policy is independent of this entry pause. Flat and settled
completion still requires a current broker view and a resolved intent journal.

Stop closes this owned order socket and joins its reader before account-session
cleanup. A worker that has not stopped raises a cleanup failure; the source does
not log out a session still being read. No raw broker frames or transport error
text are logged by this service. The live SDK's general logging and future
submission path remain separate activation concerns.

Tests in `tests/test_broker_order_updates.py` exercise duplicate/out-of-order
notifications, broker quantity preservation, read/update and read/disconnect
races, delayed queue delivery, freshness, real worker coalescing/rate spacing,
reconnection, TLS settings, profile isolation and shared flatten completion.
They use controlled I/O and cannot establish real fill propagation latency.
Official protocol/rate references: https://smartapi.angelone.in/docs/ResponseStructure
and https://smartapi.angelone.in/docs/RateLimit.

## Dynamic rule configuration

### TP1 completion policy (Option C, approved 10 November 2026)

The planned TP1 quantity must fully execute before pre-TP1 CSV metric exits
and enabled early-failure checks become ineligible. Reaching the TP1 price,
submitting its order or executing only part of its allocation does not change
that phase. The existing `tp_executed[0]` completion flag is authoritative;
legacy price-touch audit markers are derived from it, never used as authority.

The existing confirmed-execution path applies the configured TP1 ASL ratchet
and advances the next CTS leg when its TP1 order completes and quantity remains.
The immediate paper path commits the same transition after its simulated fill.
Ordinary trailing remains independent, using its configured activation/distance;
this patch changes no stop, target, timer, rule threshold or feature enablement.
Pre-TP1-only exit signals are rechecked at resolver commit in both paper routes,
because TP1 may have completed after the strategy evaluated the signal. Other
exit families retain their existing applicability and precedence.

`tests/test_tp1_completion.py` drives the actual FILE_PAPER engine through an
unfilled request, partial TP1, full TP1, independent trailing activation, TP2 and
the one-lot final exit. Tests also cover disabled ratcheting and a stale metric
signal evaluated before same-tick TP1 completion. No forced broker fill, new
price-touch management phase or live protection implementation is introduced.

Live broker-held protection coordination remains a separate gate. Local stop
adjustment must not later be reported as a broker-confirmed stop modification.

### Rule-family configuration

Rule families and individual rows may be deliberately enabled/disabled. The
structural core validates and records the chosen policy; it does not hardcode
one permanent CSV selection or require every strategy feature to be active.

The current default AvoidRules includes enabled
`AVOID_BLOCK_BASELINE_UNCLASSIFIED`: a baseline candidate without a positive
EntryRules match is blocked. A matched candidate still needs to pass applicable
avoids and operational/risk checks. This policy is enforced by the loaded CSV,
not by changing CLASSIFY_ONLY into ALLOW_LIST. A test also verifies that an
explicitly disabled AvoidRules family is respected; it does not change defaults.

Required startup behavior for a later configuration gate:

- Explicitly disabled CSV metric exits may have no file.
- Enabled/required CSV metric exits require a present valid file.
- A valid file whose rows are all disabled reports zero active rules.
- Enabled rules and their source/configuration snapshots identify the run policy.

Current metric ExitRules loading still returns an empty list for a missing file;
explicit enabled/required policy configuration and validation are pending.

## Gate sequence

1. **Implemented here:** contract, existing outcome characterization, central
   tick-action handoff, position identity and thread guards.
2. **Implemented in the provider:** confirmed-execution application; partial
   quantities/accounting once per stable ID and supported delayed delivery.
3. **Implemented in the provider:** unknown submission outcomes, cancel
   request/confirmation/rejection, racing partial/full fills and reservations.
   No probabilistic fill-quality or real-transport claims.
4. **Implemented as a safety/intent gate:** shared completion check, persistent
   Flatten/Stop, unresolved-order entry/stop veto, and truthful forced cleanup.
   Provider entry/exit execution routing remains pending.
5. **Implemented, offline:** confirmed Fill-to-PositionManager quantity, average,
   identity and gross P&L projection.
6. **Implemented in the paper provider:** settle simulated premium, reservations
   and configured charges once per fill.
7. **Implemented for explicit FILE_PAPER tests:** provider entry and exit,
   including partial fills across ticks and partial exit settlement.
8. **Implemented in paper:** TP1 completion and configured ratchet/CTS transitions
   follow full confirmed TP1 allocation. Broker-held protection remains pending.
9. Validate broker adapter responses and failure cases against the same contract.
   Prove the single entry submission cap before enabling the live pilot.

Do not treat current paper positions as broker positions or enable live by
removing preflight alone. No rule/price/slippage change, automatic daily-risk
liquidation, or paper crash-recovery expansion is part of this gate.

## Verification

Acceptance cases: `tests/test_decision_lifecycle.py` and
`tests/test_execution_updates.py`, `tests/test_order_uncertainty.py`, and
`tests/test_flatten_completion.py`.
Retained suites: `test_execution_baseline`, `test_exit_lifecycle`,
`test_daily_risk_workflow`, `test_entry_rule_evidence`, `test_first_trade_lot_cap`,
`test_runtime_smoke`, `test_metric_failure_exit`, `test_early_failure_management`,
`test_paper_executor`, `test_execution_contract`, `test_trading_scope`.

Use Python3.11 and run from the checkout parent:

```powershell
py -3.11 -B -m unittest myQuant.tests.test_flatten_completion myQuant.tests.test_order_uncertainty myQuant.tests.test_execution_updates myQuant.tests.test_decision_lifecycle myQuant.tests.test_execution_baseline myQuant.tests.test_exit_lifecycle myQuant.tests.test_daily_risk_workflow myQuant.tests.test_entry_rule_evidence myQuant.tests.test_first_trade_lot_cap myQuant.tests.test_runtime_smoke myQuant.tests.test_metric_failure_exit myQuant.tests.test_early_failure_management myQuant.tests.test_paper_executor myQuant.tests.test_execution_contract myQuant.tests.test_trading_scope
```
