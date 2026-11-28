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
- A partially filled BUY uses the existing BUY cancellation path when its
  cancellation adapter is supplied. The remaining BUY and late fills must
  settle before a protective SELL can reserve the final broker quantity.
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
   working window when the target dispatch is authorized, persist its
   deadline, and retain that deadline across restart.
4. When the target fades, the deadline expires, or the protective level
   is breached, cancel an exact working target once. Lost placement
   acknowledgement requires exact broker identity before cancellation.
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
- An expired, faded, or reversed target is settled before placing the
  next SELL. During this offline workflow, invoke the handoff
  controller to finish that transition. The production executor remains
  locked and its strategy and quote wiring are separate.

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

[Angel One SL-L price rules](https://www.angelone.in/knowledge-center/online-share-trading/error-in-sl-orders-if-limit-and-trigger-prices-beyond-allowed-range)

[SmartAPI guidance on triggered order identity](https://smartapi.angelone.in/smartapi/forum/topic/4807/issue-with-tracking-triggered-stoploss-order-due-to-missing-order-tag)

[NSE Limit Price Protection FAQ](https://nsearchives.nseindia.com/web/sites/default/files/inline-files/FAQs_on_Limit_Price_Protection.pdf)
