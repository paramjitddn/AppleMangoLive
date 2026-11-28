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
  The configurable estimate in `defaults.py` defaults to ₹30 per order
  with a confirmed execution. Multiple fills of one order incur one
  estimate. Broker statement settlement remains a separate accounting step.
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

For example, ₹100,000 of opening cash sets a ₹5,000 original limit. A BUY
and partially filled SELL can give ₹4,360 in realized losses, ₹780 in open
losses and ₹60 in estimated costs. That totals ₹5,200. A ₹1,000 allowance
raises the authorized limit to ₹6,000 and leaves ₹800 available with the
warning still active. Filling the remainder of the same SELL at the marked
price shifts ₹780 to realized loss with the same estimate. A 65-unit lot
with a 12-point modeled adverse move needs ₹840 including round-trip
charges, so the risk budget permits zero lots.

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

### Read-only quote diagnostic

`python -m myQuant.tools.verify_market_quotes --help` shows the options.
For an approved market-hours run, supply `--capture`, the exact
`--symbol` and `--token` from the local Scrip Master, and the Windows
connection's `--local-ip`, `--public-ip`, and `--mac-address` for the
SmartAPI REST headers. The diagnostic uses the configured SmartAPI identity
and its cached session. It does not issue or renew a session.

The diagnostic opens one verified market-data stream at a time, captures
for 90 seconds, and makes at most 15 HTTPS FULL reads spaced at least six
seconds apart. The JSON report includes the actual book evidence around the
FULL exchange second, receive-age statistics, skipped samples and the
outcome of one controlled reconnect. A comparable sample needs a stable
two-sided stream book across the full exchange second. A run needs five
exact comparable samples and a successful reconnect to mark its depth
comparison comparable. Age statistics describe the local capture sample.
The report excludes credential headers, session tokens and client IP/MAC
details.

Depth transitions are logged as `[LIVE BID]`, risk transitions as
`[LIVE RISK]`, approved amounts as `[LIVE DAILY ALLOWANCE]`, and rejected
quantities as `[LIVE BUY BLOCKED]`.
