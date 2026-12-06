# Step 7 — Offline broker-held base stop loss

The production SmartAPI executor stays locked. The offline entry point is
`advance_bsl` in `bsl_protection.py`. It runs after an accepted broker
snapshot has been applied to the fill resolver. The caller supplies the
effective BSL distance and whether the entry decision selected an adaptive
BSL, the planned TP1 quantity, a trusted current premium, and tick-aligned
limit prices. These inputs belong to the entry, strategy, and quote wiring.
No broker-account credentials are needed for the test.

## Arming policy

- `risk.bsl_arming_mode` defaults to `IMMEDIATE`. The optional `DELAYED`
  mode uses `risk.bsl_arming_distance_points`, which defaults to 6.
- Delayed arming applies only to the initial fixed BSL. For a ₹200 average,
  6 points arms at ₹194 and a 12-point BSL triggers at ₹188. A selected
  adaptive BSL arms immediately at its own trigger. If the two rounded
  levels coincide or the arming level would be below the trigger, arm
  immediately. Before confirmation, exposure has no verified broker stop.
- The automatic Flatten path abandons a working partial BUY. It records
  Flatten before requesting cancellation, then exits the final long.
  The standalone BSL primitive still expects a settled BUY before it can
  reserve protection for the broker-confirmed quantity.
- TP1 completes after broker-confirmed fills for its entire planned
  allocation. Only the existing TP1 ratchet applies afterward. Its default
  100% adjustment moves a lower stop to entry. A tighter stop is preserved.
  The ratchet's nominal entry-price trigger carries fill and charges risk.

## Order and recovery

- The adapter sends `STOPLOSS` / `STOPLOSS_LIMIT` / `SELL` /
  `INTRADAY` / `DAY`. It validates positive prices, lot and tick
  alignment, the trigger/limit direction, and the published NFO options
  gap. Angel One documents ₹10 up to a ₹50 trigger and 20% above ₹50.
  The exchange also applies prevailing Limit Price Protection on release.
- The journal reserves the full current broker-confirmed long before
  dispatch. The SDK acknowledgement leaves protection pending. An exact
  trigger-pending row with the expected contract, prices, and quantity
  establishes armed protection. A timeout keeps the reservation and queues
  the existing rate-limited account refresh. Exact broker tag and order
  details are required to recover the parent.
- A triggered child can have its own order ID and no tag. The resolver
  persists the child only when the broker supplies the exact parent link,
  matching order facts, and a parent with zero fills. A completed parent
  with zero fills can mean the child has yet to appear. That observation
  keeps the reservation. The child and its trade records determine
  settlement. A fill on the original order ID is also supported.
- A gap past the BSL before arming persists a flatten objective. A
  supplied executable LIMIT can then reduce the verified remainder.
  A triggered stop that remains unfilled keeps the exit objective and the
  reservation. The incomplete exit is visible as exposure in the broker
  state and engine warnings. Flatten requires the broker to report flat
  with the relevant orders and fills settled.

## Pending validation and integration

- Verify the exact live Angel One NFO response for trigger-pending stops,
  returned tags, order IDs, parent references, and activation states.
  The offline fixtures establish the conservative behavior for those shapes.
- Wire the authorized entry decision inputs, trusted quote selection, and
  operator status surface when composing the live executor. Retain the
  distinction between a strategy stop, an armed broker order, and a fill.
- The offline TP2 and armed-BSL TP1 handoffs, triggered-stop
  repricing, and the protective replacement fallback are described
  below. Production quote selection and live cash settlement remain
  separate.

## Step 8 — Offline stop-to-TP2 handoff

`advance_tp2` starts with the exact broker-confirmed stop created by the
completed TP1 ratchet. The caller supplies a current account view through
the engine, an authorized TP2 decision, a trusted option premium, valid
LIMIT prices, and a positive target working window. Tests control the clock.
The production executor remains locked.

1. Persist the handoff on the stop intent, then use `cancelOrder` with
   the broker-confirmed `STOPLOSS` variety while the stop is trigger-pending.
   Repeated calls and restart reuse the persisted cancellation. If restart
   occurred before that request was recorded, require a fresh eligible
   target before giving up the working stop.
2. Wait for the stop's terminal state and every reported fill. A trigger
   or linked child takes priority over TP2. If price crosses the stop
   threshold during a handoff, preserve the protective exit objective
   even if the premium rebounds. A cancel acknowledgement leaves the
   reservation in place until settlement.
3. Recheck the target and broker-confirmed quantity. Send one `NORMAL`
   LIMIT for the full long remainder if TP2 still qualifies. Start the
   working window with the durable target submission reservation. A
   throttled write leaves the window available, and a restart retains
   the reserved deadline.
4. The submitted target works at its limit through the original deadline.
   Expiry, a protective breach, or a Flatten request starts cancellation.
   Lost placement acknowledgement requires exact broker identity before cancellation.
   A working target occupies the SELL slot and provides no broker stop.
   A late TP2 fill can still reduce the quantity while cancellation is
   unresolved.
5. After settlement, restore the previous ratcheted trigger and limit
   for the confirmed remainder. If protection has already triggered,
   continue the reduce-only exit at the supplied valid limit. A restored
   stop must be confirmed by the broker before the handoff reports it
   working. Any later TP2 attempt after a restored stop uses a fresh
   authorization and a new handoff identity.

The interval from stop cancellation to a confirmed new stop or full
TP2 fill is exposed to price gaps, broker delays, and outages. Missing
quote or order evidence keeps the handoff pending and leaves the actual
exposure visible. Real NFO cancellation, triggered child linkage, and
the production working-window setting still need broker and operator
acceptance before activation.

Search engine logs for `[TP2 HANDOFF]`. The events identify the handoff,
broker order and intent IDs, dispatch and cancel results, the deadline
and decision reason, supplied prices and quantities, and the broker's
terminal status and filled quantity. Repeated checks of the same state
within a process produce one status log per transition. The journal
records durable actions independently of those diagnostic logs.

## Step 8 — Offline TP1 with an armed initial BSL

`advance_tp1` shares the TP2 stop cancellation, order settlement,
deadline, and protective-exit rules. Start it from the exact armed
initial BSL. The offline caller supplies an eligible target decision,
the initial planned TP1 quantity, trusted premium, and tick-aligned
target, ratchet, and protective-exit limits as applicable. An unarmed
initial BSL leaves the direct target path available to the caller.

- The journal records the original TP1 quantity on the entry before
  cancelling the first stop. On later attempts the persisted allocation
  governs sizing. A changed allocation cannot authorize a new handoff.
  A separate TP1 order established outside this plan requires
  reconciliation before starting a journaled handoff allocation.
- Only broker-confirmed fills on target intents tied to that plan count
  toward TP1. A filled stop or protective exit changes the net position
  and leaves target progress unchanged. The controller checks the trade
  book against the fill resolver before using the count to send another
  order.
- Example at ₹200 with 260 units long, a ₹188 stop, and 130 units
  allocated to TP1. After a 65-unit target fill and reconciled
  cancellation, restore the ₹188 stop for 195 units. The next eligible
  attempt can sell only the missing 65 units. Once confirmed TP1 fills
  total 130, the default ratchet uses a ₹200 trigger for the remaining
  130 units. If the premium has already crossed that trigger, keep a
  protective exit active for the remaining quantity.
- An expired target or a target interrupted by protection or Flatten is
  settled before placing the next SELL. The handoff controller advances
  that transition in the offline reference.

Search logs for `[TP1 HANDOFF]` to see the original allocation, cumulative
confirmed TP1 fills, quantity still owed, deadline, cancellations, and
prices and quantities for restored or ratcheted stops.

## Step 9 — Offline repricing of a released protective LIMIT

`advance_stop_reprice` operates after the broker-confirmed stop has
released a working regular LIMIT and a flatten objective is active.
It uses the exact working order ID. A separately identified child
must already be linked to the saved parent by broker evidence. It
also supports an original order ID whose broker row represents the
released regular LIMIT.

- The offline caller supplies a fresh, timestamped bid for the exact
  NFO option, positive displayed bid quantity, and a verified minimum
  permitted sell limit for that quote. A missing, stale, mismatched,
  or out-of-range bid leaves the existing order working. Price
  protection is supplied explicitly. The lower circuit value alone
  does not establish the LPP floor.
- Journal the lower limit before sending one `modifyOrder`. Preserve
  the broker-reported total order quantity and any returned order tag.
  For 130 total units with 65 filled, the modification carries that
  same total while the outstanding quantity remains 65. Production
  must confirm the exact NFO modification quantity and response shape.
- The acknowledgement leaves the amendment pending. A newer exact
  broker snapshot showing the requested price and a matching update
  time establishes the amended limit. A timeout with the old price
  visible leaves the amendment unresolved. A definitive request
  rejection still needs a fresh broker view of the unchanged order.
  Fills continue to post in either case, and confirmed order settlement
  closes any still-pending amendment.
- The journal paces the same order to at least 1.05 seconds between
  amendment attempts and counts its durable place, cancel, and modify
  attempts toward a shared rolling write budget. The budget uses the
  published nine-per-second combined ceiling and the published
  per-endpoint minute and hour limits. Other clients or processes
  sending on the account are outside this journal's accounting.
- Example at ₹200 with a ₹188 trigger and a ₹187 released limit.
  With eligible bids at ₹185, then ₹182, the bot can work down the
  same order after each broker-confirmed amendment. The remaining
  quantity is still exposed whenever the next bid drops below the
  working limit. Broker-confirmed fills and flatness complete the exit.

Search engine logs for `[BSL REPRICE]` to review the bid and its age,
price floor, previous and requested limits, broker-confirmed
remaining quantity, amendment outcome, and fill and settlement
events. Production quote wiring and actual Angel One NFO eligibility
for the modify request require separate validation. The production
executor remains locked.

## Step 9 — Offline protective cancel-confirm-replace fallback

Use `advance_stop_replacement` only after a definitive modify rejection
has been reconciled and the order is still working. The caller provides
separate evidence that in-place modification is unavailable for this
order. An ambiguous modify outcome, or a general rejection alone, leaves
the reservation in place. Price-protection rejection requires a newly
valid bid.

1. Confirm an exact released protective LIMIT, active flatten objective,
   and current eligible bid below the existing limit. Persist the old
   order and the one replacement intent before requesting its `NORMAL`
   cancellation. Cancellation shares the account write budget.
2. Retain the old reservation until the broker confirms terminal order
   state and the fill resolver has applied all reported trades. Cancel
   acknowledgements and timeouts do not release it. Restart resumes the
   same cancellation. A full fill leaves nothing to replace.
3. For remaining long exposure, require a valid bid timestamped at or
   after the broker settlement confirmation. A bid observed while
   cancellation was pending cannot set the replacement price. Use the
   broker position as the replacement quantity and submit the single
   journaled reduce-only LIMIT.
4. Keep the flatten objective active through gaps, stale quotes, and
   replacement uncertainty. The existing exact-tag recovery handles a
   lost replacement acknowledgement. A terminal replacement with a
   remaining long requires review. This offline gate performs one
   replacement submission and leaves further attempts to later policy.

Search logs for `[BSL REPLACE]` to relate the old and new order IDs,
cancel outcome, fills during cancellation, broker-confirmed remainder,
and replacement price. The actual evidence for order-specific
modification refusal and the live quote inputs need verification before
the production executor is unlocked.

## Offline engine path from BUY to initial BSL

With the production executor still locked, the engine can compose the existing
live risk, journal and Angel One adapters against a mock SDK. The normal tick
queue accepts the strategy's approved decision. Before reserving a BUY, the
immediate-protection path also requires a current, validated SnapQuote bid for the
selected contract and market connection. It uses the existing live bid cache
without a REST quote lookup. A missing or expired bid rejects the decision and
logs the depth health reason. An isolated malformed depth update leaves a
previously validated bid usable only within its existing age limit.
Every eligible BUY still goes through the existing risk check.
The decision's stop distance and the supplied
trigger-to-limit gap are written in the same journal record as the BUY, before
the SDK call. The reference tests use both risk caps at 5%, immediate BSL, and a
₹1 trigger-to-limit gap.

The broker event queue applies confirmed fills. Under automatic Flatten,
a confirmed working partial BUY records a Flatten objective before
cancelling the unfilled quantity. The engine then exits every fill,
including fills racing cancellation. A normal settled entry that remains
eligible for initial protection uses the confirmed weighted BUY price. A validated bid at or after the latest BUY fill supplies
the current premium. Until a usable bid arrives, confirmed exposure remains
visible as unverified for protection. A breach before arming records the
existing flatten objective.

`[LIVE ENTRY]` records the BUY outcome and modeled stop limit.
`[LIVE INITIAL BSL]` records the transition, confirmed size and stop identity.
It reports first fill to stop dispatch, dispatch to broker-confirmed arming,
and first fill to arming in milliseconds. Fill times use the broker's available
timestamp precision. The offline cases use a fixture clock.

## Offline delayed arming for completed entries

The offline engine can opt into `DELAYED` fixed BSL when automatic
Flatten is attached. A plan using the configured base stop with adaptive
stop and regression disabled can use the configured delay. A decision
that supplies its own distance has no fixed-stop provenance at this
boundary and uses immediate arming. The journal stores the selected
arming distance with the original stop distance and limit gap. Older
plans have no arming distance and recover as immediate. `[LIVE ENTRY]`
logs the planned arming mode and distance.

The engine computes levels from the broker-confirmed average and uses
a current quote at or after the latest BUY fill. For ₹200 average with
a 6-point arming distance, 12-point stop, and ₹1 gap, ₹194.05 leaves the
stop unarmed and ₹194.00 requests a ₹188 trigger with a ₹187 sell limit.
If rounding makes the arming level at or below the effective trigger,
the existing policy arms immediately. A bid through the trigger before
arming uses the existing Flatten path.

The GUI rehearsal uses immediate BSL. The locked-executor offline reference
also supports direct TP1 for a settled BUY with delayed fixed BSL.

## Offline direct TP1 and the single trade slot

One trade begins when the first BUY submission is reserved. An unresolved
BUY occupies the slot, even with zero known fills. Partial fills, cancellation,
protective orders, profit targets, and their retries belong to that same trade.
A fresh BUY requires the broker to confirm zero net exposure, terminal status for
all its orders, and reconciliation of their fills and cancellations. The current
reference still requires a new entry authorization for another BUY.

The live journal records `completed_at` once on the original BUY, including
a settled zero-fill withdrawal. It is the first engine observation of a
current flat account, terminal orders, reconciled fills and cancellations,
and completed broker writes. Recovery needs current evidence for the known
orders before recording a missing timestamp. Repeated snapshots and restarts
preserve the recorded timestamp and daily risk history.

The offline reference can explicitly opt into two BUY submissions on the
same selected contract in one session. The second requires the first
completion record, current flat-and-settled broker evidence, and a newer
entry decision that passes the existing session and risk checks. It occupies
the slot as soon as the journal reserves its submission. Every SELL stays
linked to its owning BUY, so repeated broker fills and restart replay preserve
both trades and the same daily risk budget. The GUI rehearsal uses the
one-use authorization.

Within that trade, one SELL owns the exit slot from submission reservation
through terminal status and fill settlement. A stop waiting to trigger, a target
with a lost acknowledgement, and an outstanding cancellation each keep the slot
occupied. A target retry uses the original allocation minus that trade's
confirmed target fills. The journal records identities, deadlines, and intent.
The shared Angel One account view supplies order status, holdings, and fills.

With a settled 260-unit long at ₹200 and delayed fixed BSL unarmed, a fresh
₹202 bid can authorize TP1 for 130 units. If 65 fill and the bid slips to
₹201.95, the remaining 65 work at ₹202 through the original target deadline.
After expiry, the engine requests cancellation once. A new qualifying bid
after broker settlement can retry only the confirmed quantity still owed.

A valid ₹194 arming touch during a working target is journaled, including
while the account view is unavailable. It interrupts the target's wait.
After settlement, an incomplete TP1 arms the original stop on the broker-confirmed
remainder. A valid bid at or below ₹188 records Flatten, which acts as soon
as the target settles and an executable bid is available. Full TP1 completion
otherwise earns the ratchet for the remaining long. TP2 requires a fresh bid
after the broker confirms that ratchet armed.

Search for `[TP1 DIRECT]` to follow authorization, the fixed deadline, a
protective arming touch, the confirmed fill summary, and ratchet confirmation.
Existing dispatch and cancellation logs record the broker operation and outcome.

## Offline working BUY permission

The locked-executor reference can opt in to rechecking a working BUY with
the same strategy permission as file paper. It reuses the original lots
and prior-entry reference. A price outside the original limit leaves the BUY
working when permission allows. A partial fill leaves the original deadline
in force and the remaining BUY at its original limit. The partial long has
no working broker BSL during this window. A usable bid at or below its effective
stop trigger initiates withdrawal and Flatten.

An explicit permission block, the original submission deadline, or a
daily-risk halt latches withdrawal through the existing journaled Flatten
objective. An isolated unusable metric sample leaves the deadline in force.
The shared broker account view identifies the BUY and supplies the terminal
status and every fill before any SELL can proceed. A recovered working BUY
with no original permission context is withdrawn. Search for
`[LIVE BUY WITHDRAWAL] event=requested` for the reason and original deadline,
and `[LIVE FLATTEN]` for settlement and remaining exposure. GUI rehearsal
uses the existing resting BUY withdrawal below.

## Resting BUY withdrawal

The GUI rehearsal sets a six-second working window for a BUY with zero
confirmed fills. The engine checks it against the journaled submission
time on its existing clock, tick, and account-update paths. With a
missing, stale, or conflicting broker view, it waits for the shared
account worker. It uses the existing cancel adapter once the broker
identifies the exact working order. Partial fills and shutdowns keep
their existing cancellation and protection paths.

`[LIVE BUY WITHDRAWAL]` logs the deadline and actual cancellation dispatch.
The journal keeps the deadline alongside the cancellation, so its broker
settlement log can report terminal status, confirmed quantity, and
settlement time after recovery. Acknowledgement leaves the BUY unresolved.
An eventual fill uses the existing post-fill protection path. The one-use
BUY authorization remains claimed.

## Stalled stop dispatch rehearsal

The offline dispatch test holds the mock SDK for two seconds after it has
queued a breached bid, an operator Flatten request, and a shared broker
snapshot. The mock then times out. The fixture uses the actual engine event
handler, the journal, and the broker read and fill reconciliation paths.
It logs monotonic SDK duration, queue wait, and broker publication to
application in `[STALLED STOP REHEARSAL]`. The timestamps measure local
engine behavior under an injected stall.

The journal keeps the original stop intent. The snapshot recovers its
working SELL child, which owns the SELL slot until broker evidence settles
it. Once the child's 65-unit execution is confirmed and a later bid is
available, the queued Flatten can sell the remaining 65 units.

## Single-flight protective writes

The GUI rehearsal uses one worker for the initial stop, the reduce-only
Flatten LIMIT, and Flatten cancellations of either a trigger-pending
stop or a partially filled BUY. The engine journals the exact order or
cancellation before handoff. Immediately before SDK entry the worker checks
that the shared broker view is still current. The Flatten LIMIT also
checks the age and connection generation of its authorizing bid.
Flatten can supersede an unstarted initial stop. A repeated Flatten
preserves its own authorized LIMIT.

The worker returns its SDK result through the engine queue. Only the
engine changes the journal. A proven non-send removes just that
reservation from the current journal state and retains the Flatten
objective for reassessment. A timeout keeps the durable UNKNOWN intent
and requests the next permitted broker refresh. Shared reconciliation
settles orders, fills and exposure. Rehearsal Stop waits for an
outstanding result. Abnormal cleanup joins the worker before releasing
the journal lock.

The stalled-write tests measure whether bids, operator actions and
broker events are applied while the SDK is blocked. The Flatten scenario
also verifies that a previously settled stop leaves exactly the
broker-confirmed remainder for the LIMIT.

Flatten cancels only the exact trigger-pending stop after the engine
journals the request. While the cancel SDK is outstanding, shared broker
events can settle the stop or its child and apply fills. The worker
remains occupied through its result. A late cancellation acknowledgement
or timeout preserves any settlement already recorded. The next write
uses the broker-confirmed remainder and an eligible bid. A proven
pre-send rollback removes only the tentative cancellation.

A partial-BUY cancellation commits the entry to Flatten. The exact
original BUY continues to own the position slot until the broker confirms
its final fills. A 130-unit BUY with 65 filled results in a 65-unit exit if
the remainder cancels, or a 130-unit exit if the other 65 fill. The exit
uses the existing reduce-only LIMIT and fresh-bid checks. A cancellation
previously started by the zero-fill timer keeps its own policy.

BUY placement, zero-fill withdrawal, target handoffs, amendments, and
other SELLs use their existing dispatch paths. Production live execution
remains locked.

## Offline engine TP1

The offline attachment can supply a TP1 working window explicitly. The reference
tests use six seconds from target dispatch. The engine uses the existing TP1
points and whole-lot allocation. A fresh executable bid for the selected
contract must support the target after the final BUY fill and the broker must
confirm that the initial stop covers the position.

- The journal records the TP1 allocation and handoff before requesting stop
  cancellation. The handoff owns the SELL sequence across a restart. A
  cancellation acknowledgement leaves the target blocked. If the stop
  triggers during cancellation, its execution has priority.
- With the original stop confirmed cancelled and the bid still at target, the
  engine submits a TP1 LIMIT for the allocated lots. Full confirmation of
  those fills earns the ratchet on the broker-confirmed remainder. Flatness
  completes the handoff directly.
- Recheck target eligibility after stop settlement before sending the target.
  Once dispatched, the target works at its original limit through the
  original deadline. At expiry, the engine cancels and waits for any late
  fills. A still-incomplete TP1 restores the original stop for the confirmed
  long remainder. A later eligible bid can retry only the TP1 quantity owed
  after the broker confirms the restored stop.
- A stop breach during the sequence records the existing Flatten objective.
  A usable bid can latch a breach on an unresolved target while the account
  view is unavailable. The shared broker view still determines when the SELL
  slot clears and how much to flatten.

Search for `[TP1 HANDOFF] event=protection_interval` to measure the elapsed
time from observing the old stop cancelled with zero fills to observing the
replacement armed or the position flat. Both timestamps are journaled. Cancel
and placement acknowledgements do not end the exposure interval. The measured
interval reflects when the engine received confirmation.

## Offline engine TP2

The same engine tick, clock and broker events route TP2 through the existing
journaled handoff controller. The offline attachment takes an explicit TP2
working window. The reference cases use six seconds from target dispatch.
The first TP2 attempt requires a fresh qualifying bid after the exact TP1
ratchet is confirmed armed, plus the broker-confirmed long remainder.

- Persist the TP2 handoff and cancel the exact ratchet. The engine waits
  for cancellation and any reported fills before placing the TP2 LIMIT
  for the full remainder. A triggered ratchet or linked child takes
  priority over the target.
- A submitted TP2 limit works through its original deadline. At expiry,
  cancel it and reconcile all fills. A remaining long receives the previous
  trigger and limit for the exact remaining size. After a confirmed
  restoration, a later bid below TP2
  followed by a fresh qualifying bid can authorize a new attempt. A
  reopened journal resumes an in-flight attempt and requires new crossing
  evidence for a retry after restoration.
- During shutdown, the existing handoff can settle the order it owns.
  No new TP2 starts during flattening. A ratchet breach preserves the
  flatten objective, including when a target cancellation is unresolved.
  The flatten path below can use that slot once the target settles.

`[TP2 HANDOFF] event=protection_interval` uses the same durable timing
as TP1. It measures the observable interval between reconciled ratchet
cancellation and broker-confirmed rearm or flatness. The TP2 working
window limits target work before cancellation is pursued. Settlement
and broker delays may extend the protection interval.

## Offline engine protective flatten

The offline attachment can enable automatic flattening after a base or
ratchet stop breach, an operator Stop or Flatten, or the session cutoff.
The engine persists the objective before dispatch. An open BUY is cancelled
and its late fills settle first. TP1 and TP2 use their existing handoffs to
cancel and settle a working target. On an operator or session flatten, the
engine can cancel an exact trigger-pending stop. A released stop or linked
child still owns the SELL slot while working. A terminal partial protective
fill keeps the exit due even after a price rebound.

Once the broker and fill resolver confirm the predecessor orders are
settled, the engine submits one journaled reduce-only LIMIT for the current
broker long. The limit uses the fresh SnapQuote best bid for the selected
contract, timestamped at or after the latest confirmed fill. For example, a
₹200 entry with a ₹188 BSL and no broker stop in place can gap to a
₹180 bid. The engine sends the exit at ₹180. Bid depth can be consumed or
move, and the LIMIT may fill only partially or remain working.

The regular LIMIT acknowledgement queues the existing account refresh.
A missing acknowledgement holds the SELL reservation through journal reopen.
Flatness requires agreement across broker exposure, order settlement and
confirmed fills. A rejected exit or a terminal exit with exposure remaining
retains the flatten objective for operator review. Working-order repricing
and replacement require the separately validated price-protection and
broker evidence described above.

Search for `[LIVE FLATTEN]` to trace the objective, remaining quantity,
working-order holds, stop cancellation, placement outcome, bid price and
size, quote timestamp, and flat confirmation.

## Offline engine released-stop repricing

The offline flatten path can supply a price-floor provider for the selected
contract and exact SnapQuote observation. The fixture returns a verified floor
for that observation or `None` when the floor is unavailable. The production
SnapQuote feed has no wired LPP floor source.

If the only working SELL is the normal LIMIT released from a journaled stop,
the engine uses the existing repricing controller. A fresh bid below the
working limit and at or above the supplied floor can authorize a same-order
amendment. The order must cover exactly the broker-confirmed long remainder.
An unresolved cancellation on that order blocks modification. The adapter
preserves the broker-reported order quantity and any returned tag.

For example, a stop released at ₹187 for 130 units with 65 filled can be
amended to ₹182 at a ₹182 bid and a supplied ₹180 floor. The same order still
has 65 units left. A ₹184 floor or unavailable quote leaves it working at
₹187. An acknowledgement, timeout or reopening the journal leaves a pending
amendment reserved until the broker confirms the price or the order settles.
Cancel-confirm-replace is handled separately.

Search `[BSL REPRICE]` for the existing order ID, price change, original and
remaining quantities, bid and floor, hold reason, broker-confirmed price,
and settlement. The live NFO payload and authoritative LPP source are
required before enabling this path for production.

## Offline engine direct flatten LIMIT repricing

The same repricing controller also handles an acknowledged regular LIMIT
submitted by the flatten path. It identifies that order from the exact
`:flatten` intent for the settled BUY and the active flatten objective.
Its broker order ID, contract, working price, and total quantity must match
the journal. A returned order tag must match the journal. If both records
include a unique order ID, it must match. The unfilled quantity must match
the current broker long.

For example, a ₹180 exit for 130 units fills 65. With a fresh ₹174 bid and
a supplied ₹172 floor, the engine can amend the price on the same order.
The fixture keeps the broker total at 130, with 65 filled and 65 remaining.
A missing or stale quote, unavailable floor, or floor of ₹176 leaves the
original LIMIT working. The same pacing and shared account write checks
apply to both sources of protective SELL.

The journal records the amendment before dispatch and keeps it pending
through acknowledgement, timeout and restart. An exact newer order-book
observation can confirm the price, and terminal settlement still requires
the reported fills. A confirmed rejection leaves the original SELL working.
Follow `[BSL REPRICE]` with the `:flatten` intent or broker order ID.
The offline fixture supplies the floor. Live NFO verification remains
required before production use.

## Offline engine released-stop cancel-confirm-replace

The flatten engine can use the existing replacement controller for a
released protective stop. Before committing a plan it needs a confirmed
rejected amendment, an unchanged exact working order in the broker book,
and a fresh bid below the working price and at or above the supplied floor.
The offline fixture supplies separate amendment-unavailability
evidence for the exact order and rejected attempt.

The engine writes the replacement identity before cancelling the old
`NORMAL` LIMIT. A durable plan owns the SELL slot across restart, even
while the broker book shows no working SELL. Other SELL intents are blocked
in the journal. A lost cancel acknowledgement preserves the plan and a
rejected cancellation leaves the old order reserved for broker settlement.

When cancellation and any late fills are reconciled, a new bid at or after
the settlement timestamp can price one reduce-only replacement for the
broker-confirmed remainder. For example, if 65 of 130 units sell during
cancellation and a new ₹181 bid meets the ₹180 floor, the replacement
covers 65 units at ₹181. If the old order fills all 130 units, the engine
can finish flat after reconciliation. An unresolved replacement is
recovered by its saved intent and broker tag. A terminal replacement with
remaining exposure holds the flatten objective for review.

Follow `[BSL REPLACE]` for old and new identities, late fills, broker
settlement time, replacement dispatch time, and holds. Live evidence of
order-specific amendment refusal and a verified live price-floor source
remain prerequisites.

## Offline engine direct flatten LIMIT cancel-confirm-replace

The exact `:flatten` LIMIT for the settled BUY and active flatten objective
uses the same replacement plan as a released stop. The existing broker
view supplies the current order identity and net long. Missing or
conflicting broker evidence holds the plan. An order-specific refusal
and a usable bid are required before the old SELL can be cancelled.

After the old order settles, the same plan blocks other SELLs while it
waits for a new, eligible bid. The replacement covers the broker-confirmed
remainder and keeps the original flatten reason. For a session-end exit
with 65 of 130 units filled during cancellation, a fresh ₹173 bid above
a supplied ₹172 floor prices one 65-unit replacement with reason
`Session End`. A full fill settles the flatten without a new order.

Use the existing `[BSL REPLACE]` events to audit both order IDs, late
fills, the settlement timestamp, and replacement dispatch. The fixture
supplies the refusal and price-floor evidence, and the same account
refresh and journal ownership paths handle both protective orders.

## Offline trailing stop and Cascading CTS exits

The locked reference can enable `trailing_and_cts` with automatic Flatten.
The live GUI rehearsal and production entry points do not enable it. The
strategy trailing trigger uses trusted option trade prices after the BUY
settles. At a confirmed entry of ₹200 with the 3-point activation and 8-point
distance, a trusted ₹203 trade arms the trigger at ₹195. A higher ₹204 trade
tightens it to ₹196. The journal saves only new or tighter triggers on the
owning BUY, so recovery preserves the level. The broker stop is handled by
the existing exit sequence.

CTS1 runs from the first verified BUY fill. Full TP1 by the CTS1 deadline
starts CTS2 from the execution that completed the original TP1 allocation.
A partial TP1 or a late completion leaves CTS1 due. The engine evaluates the
deadlines on its clock even without new ticks. If broker evidence is
unavailable it waits for the shared account view. A usable bid at detection
can add the existing CTS severity suffix. When the bid is missing, the
journal keeps the plain CTS reason and the Flatten objective.

Flatten retains an armed stop until a fresh bid is available. A pre-send bid
expiry on the protective worker leaves the original stop in place. A working
target or triggered stop keeps the SELL slot until its orders and fills
settle. Late executions change the quantity the engine can sell. Logs
`[LIVE TRAILING]` and `[LIVE STRATEGY EXIT]` connect the trigger, trade,
quantity and CTS deadline to the existing Flatten and dispatch logs.
Recovery uses the same exit configuration and reconstructs fill anchors
from the broker books.

## Strategy-driven exits use the shared Flatten workflow

TP1 is the only planned partial exit in the offline live reference. The
configured percentage sets TP1's whole-lot allocation once for the owning BUY.
Confirmed fills consume it across attempts. TP2 and full exits use the
broker-confirmed quantity still open after competing orders have settled.

With the explicit offline strategy CLOSE route enabled, a trusted tick can
record a full-exit request for the BUY evaluated by the strategy. A pre-TP1
request waits for any working TP1 to settle. Full confirmed TP1 retires that
conditional request and earns its ratchet. Incomplete TP1 leaves the full
exit due. Promotion records the existing Flatten objective before broker
writes. A fresh bid is required before cancelling an armed stop and again
when pricing a new SELL. An outstanding order owns the SELL slot until the
shared account view confirms it settled with its fills. Search for
`[LIVE STRATEGY CLOSE]` to see the request and its resolution.

Selective early-failure reduction remains in the STREAM_LIVE analysis as
a shadow decision. An older journal with an outstanding reduction still
reconciles that order and restores protection for the broker-confirmed
remainder, or gives way to an active Flatten. A legacy reduction that was
never submitted cannot start a new partial SELL.

## Initial stop rejection

When an attempted initial BSL is definitively rejected, automatic Flatten
records one objective with reason "Initial BSL rejected". A definitive
placement refusal is journaled without a broker order ID. Its fallback
waits for a shared account read started after the objective was recorded.
If the broker instead rejects an acknowledged stop, the same verified
order-book snapshot can settle that exact order and authorize Flatten.
Timeouts, missing orders, and pre-dispatch rollbacks follow their existing
reconciliation or retry paths. Delayed BSL can remain unarmed before its
configured arming level.

The fallback sells the entire verified long remainder after all competing
orders settle and a usable bid is available. The failed stop does not
supply a price or quantity for the SELL. Search for
`[LIVE INITIAL BSL] event=rejected` and `[LIVE FLATTEN]` to see rejection,
remaining exposure, and any blocker. A failed fallback remains in review.
Only a settled, confirmed exit enters strategy history as `BSL_REJECTED`
when the fallback SELL actually closes the trade.

## Confirmed strategy exit history

In the locked offline reference, the engine consumes the same verified
Angel One view after applying fills and checking completion. Completed TP1
allocations produce one partial history event across all their fills. A
full exit produces one final event after the journal records flat and
settled. When TP1 itself closes a one-lot trade it produces a single final
TP1 event. Gross P&L and weighted prices come from executions, and net P&L
remains pending until charges are available. The final event describes the
order that removed the last exposure. The fill ledger holds any other
partial executions and total trade P&L.

The Flatten reason is retained with its owning BUY when the workflow
settles. The final reason comes from the executed order, including a
broker stop that fills while Flatten is pending. A post-TP1 protective
ratchet stop has a separate outcome from the strategy's prior-TP2 rule.
History is rebuilt in BUY order from the same session's broker fills and
journal on restart. Repeated observations do not append the same outcome
again. A restart can repeat the history log lines. The position ID and
final flag identify the same event in those logs. The preceding completed
trade supplies the existing prior-TP2 rule.

## Shared broker account status

The live account worker publishes the order, position, and trade books to
the engine queue. The engine reconciles each accepted revision and publishes
one observation and its blocker. `broker_account_status` exposes both current
broker facts and the last verified view for inspection. `broker_account_view`
is available for execution only while the revision is current, the books and
journal agree, and any fills are applied. A missing worker, stale revision, or
untracked broker order or intraday execution holds automatic writes.

The status endpoint and the GUI reconciliation control read the same
observation and show its timestamp and verification status. A timestamped
last verified position can remain visible during an outage. Confirmed
flatness requires a usable view and settled orders and fills.

Place, cancel and modify operations recheck the same local broker view after
the journal reservation and immediately before dispatch. If it was superseded,
the still-unsent reservation is rolled back durably and logged as
`[BROKER WRITE] outcome=NOT_SENT`. This uses the existing worker refresh
queue. An interruption before the rollback or uncertainty after dispatch
leaves the durable reservation blocked for broker reconciliation.

[Angel One SL-L price rules](https://www.angelone.in/knowledge-center/online-share-trading/error-in-sl-orders-if-limit-and-trigger-prices-beyond-allowed-range)

[SmartAPI guidance on triggered order identity](https://smartapi.angelone.in/smartapi/forum/topic/4807/issue-with-tracking-triggered-stoploss-order-due-to-missing-order-tag)

[NSE Limit Price Protection FAQ](https://nsearchives.nseindia.com/web/sites/default/files/inline-files/FAQs_on_Limit_Price_Protection.pdf)
