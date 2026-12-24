# Offline live risk

`LiveRisk` uses the accepted Angel One account observation and the fills
already applied by the execution resolver. The broker position book supplies
the remaining quantity. The confirmed BUY fills supply its weighted cost
basis. An open long uses a fresh bid for the selected contract with enough
displayed quantity to cover the remainder. A missing, stale, or insufficient
bid leaves valuation unavailable. The prior warning stays visible. The live
risk gate applies to BUY admission and leaves protective and reduce-only SELLs
on their existing paths.

## Capital, loss and sizing

- Start with fresh broker available cash and a reconciled, clear account
  before order activity. Persist the initial balance and its configured
  daily loss limit in the intent journal. On restart recover that same
  trading day's baseline and policy, then reconcile the broker books and
  reapply confirmed fills before using the budget.
- The assessed P&L is confirmed gross realized P&L plus the negative portion
  of open P&L, less estimated charges. Open gains supply no risk headroom.
  The calculation rounds the assessed result down to the nearest paise.
  Use the [frozen fee schedule](../PERCENTAGE_UNITS.md) on cumulative premium
  per executed order from the shared broker view. Repeated observations and
  partial fills of one order incur one brokerage fee. A separate executed
  SELL incurs another fee. Only confirmed executions enter assessed costs.
  Broker statement settlement remains a separate accounting step.
- Hitting the authorized limit pauses BUYs. The original warning stays
  latched for the trading day. The allowance requires a dated operator
  request with an amount and a stable request ID. A repeated ID with the
  same amount is idempotent. Acknowledging position recovery is a separate
  action. The allowance can reopen the risk budget after valuation and
  other entry checks pass.
- For a new BUY, use the smaller of remaining daily headroom and the
  configured per-trade percentage of current broker available cash. Reserve
  a BUY and SELL charge estimate, then limit the quantity by modeled loss
  at the supplied adverse exit price, funding, whole lots, the broker
  freeze cap and applicable configured lot caps. A stop can fill worse
  than its modeled exit price. The existing one-use journal permission also
  applies.

For example, ₹100,000 of opening cash sets a ₹5,000 original limit. Buy 130
at ₹200, sell 65 for total premium of ₹8,640, then mark the remaining 65
at ₹188. Realized loss is ₹4,360 and open loss is ₹780. Charges are
₹75.50383376, giving an assessed loss of ₹5,215.51. A ₹1,000 allowance
leaves ₹784.49 with the warning still active. If the same SELL fills the
rest at ₹188, its premium rises, with no second brokerage fee. Assessed
loss reaches ₹5,238.98 and ₹761.02 remains. Another 65 units at ₹200
with an adverse exit at ₹188 would require ₹856.52334548, so no lot fits.

## Integration status

The offline entry path calls `LiveRisk.submit_entry`. It checks the budget
inside the journal's reservation immediately before recording and dispatching
the BUY. The direct journal method remains the placement primitive used by
earlier offline lifecycle tests. The explicit live risk composition accepts
an `OptionContract` matching the verified stream snapshot and requires an
account-scoped live journal and the SnapQuote subscription. The production
executor remains locked. GUI allowance and protective order repricing use
separate integration gates.

### SnapQuote valuation

The live default uses one Angel One SnapQuote (mode 3) subscription for
the selected NFO option. Existing LTP and volume still travel through the
ordinary tick path. The engine reads buy side flag 1, checks identity,
sequence, exchange timestamp, price tick and displayed size, and passes the
highest bid to `LiveRisk`. Current capital and account data come from the
existing broker update events. A depth packet adds no REST requests.

The provisional `feed_health.live_bid_max_age_sec` is two seconds from
exchange time to engine time. A malformed depth update or truncated frame is
ignored for valuation and reported by the health monitor. The last accepted
bid remains usable within its age limit. An empty buy book, a disconnected
or replaced market-data socket, or a new selected contract clears its bid.
One best-bid level must cover the broker-confirmed remaining size.

The live market-data transport requires a trusted certificate chain and a
matching Angel One hostname on every connection and reconnect. It uses the
same requests CA bundle as the order-update socket. AppleMango owns the
socket and bounded reconnect policy. The pinned SmartAPI SDK still handles
subscription encoding and binary SnapQuote decoding. A failed certificate
check ends the current feed attempt and immediately invalidates cached bids.
WebSocket upgrade redirects are refused.

Offline socketpair tests exercise a trusted certificate, a hostname
mismatch, an untrusted issuer, and a rejected redirect with the installed
WebSocket client. The test certificates are limited to test fixtures. A
separately approved market-hours comparison against Angel One FULL market
data is still needed to verify the selected contract's real stream depth
and the provisional age limit.

### Entry permission diagnostics

The engine owns EntryRules, AvoidRules, working BUY permission, and order
actions. It hands the diagnostic writer the decision and frozen inputs after
advancing order actions. The existing bounded telemetry worker builds the
analysis records and writes a separate buffered section of the workbook
SessionLog. Those records carry original event times and decision IDs.
The executed-entry record is joined to the same entry decision. Completed
workbook exports report whether the diagnostic drain succeeded.

A saturated queue drops diagnostic records and counts the omissions. A
write failure is recorded without changing trading decisions. The bounded
diagnostic drain follows execution settlement and disconnect. The latency
summary uses monotonic timings and records a tick ID for the peak of each
stage. Permission evaluation, engine workflow and handoff, and writer wait
and formatting/write have separate measurements.

### One-hour Live Paper verification

The GUI's **Stop Live Paper after 1 hour** setting is frozen at launch.
The engine requests its normal orderly stop at one hour from startup or
at the configured market cutoff, whichever comes first. Startup includes
recovery and connection setup. Changing this run limit preserves paper
checkpoint compatibility. Flattening still uses the existing completion
checks, so an unresolved position can extend shutdown beyond the deadline.

The existing exit-evidence JSONL records the frozen risk and feed settings,
daily risk snapshots at start, policy transitions and finish, and feed
health changes observed by the engine clock. The final records contain
the stop reason, completion blockers and local transport latency. Percentiles
and stage maxima use up to the latest 20,000 timed ticks. The longest observed
callback gap uses all timed ticks. Per-tick exchange and engine timestamps
remain available for measuring quote age. These observations use the existing
market stream and simulated orders. Angel One order acknowledgements, fills
and protective repricing require separate broker verification.

### Read-only quote diagnostic

`python -m myQuant.tools.verify_market_quotes --help` shows the options.
For an approved market-hours run, supply `--capture`, the exact
`--symbol` and `--token` from the local Scrip Master, and the Windows
connection's `--local-ip`, `--public-ip`, and `--mac-address` for the
SmartAPI REST headers. Set `--exit-quantity` to the number of units to check
against the best bid. The default is one lot. Use a configured SmartAPI identity
with a valid cached session.

The diagnostic opens one verified market-data stream at a time, captures
for 90 seconds, and makes at most 15 HTTPS FULL reads spaced at least six
seconds apart. The JSON report includes the actual book evidence around the
FULL exchange second, receive-age statistics, skipped samples and the
outcome of one controlled reconnect. A comparable sample needs a stable
two-sided stream book across the full exchange second. A run needs five
exact comparable samples and a successful reconnect to mark its depth
comparison comparable. The report records the selected contract, bid age,
number of fresh bids covering the nominated exit quantity, and elapsed time
from starting the controlled reconnect to the first fresh bid. These figures
describe the local capture. `STREAM_HTTP_429_CONNECTION_LIMIT` means the
market-data connection was refused and the capture stopped. The report
excludes credential headers, session tokens and client IP/MAC details.

Depth transitions are logged as `[LIVE BID]`, risk transitions as
`[LIVE RISK]`, approved amounts as `[LIVE DAILY ALLOWANCE]`, and rejected
quantities as `[LIVE BUY BLOCKED]`.
