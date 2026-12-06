"""Local GUI rehearsal with one broker reader and no order transport."""
import csv
from dataclasses import dataclass, replace
import logging
from uuid import uuid4

logger = logging.getLogger(__name__)
NSE_FREEZE_URL = "https://nsearchives.nseindia.com/content/fo/qtyfreeze.csv"
REHEARSAL_ORDER_REFUSAL = "REHEARSAL_DISABLED"


@dataclass(frozen=True)
class RehearsalOrderClient:
    """Local order sink with no SmartAPI client or network transport."""

    account_id: str

    def preflight(self):
        logger.info("[LIVE REHEARSAL] Broker order writes disabled")

    def placeOrderFullResponse(self, payload):
        logger.info("[LIVE REHEARSAL] Local order refusal side=%s tag=%s",
                    payload["transactiontype"], payload.get("ordertag"))

    def cancelOrder(self, order_id, _variety):
        logger.info("[LIVE REHEARSAL] Local cancel refusal order=%s", order_id)


def _nifty_freeze_quantity():
    import requests

    try:
        response = requests.get(
            NSE_FREEZE_URL, headers={"User-Agent": "Mozilla/5.0", "Cache-Control": "no-cache"},
            timeout=(5, 12), allow_redirects=False)
    except requests.RequestException as exc:
        raise RuntimeError("Could not download the NSE quantity freeze file for the rehearsal") from exc
    if response.status_code != 200:
        raise RuntimeError("Could not verify the NSE quantity freeze file")
    matches = []
    rows = csv.DictReader(response.text.lstrip("﻿").splitlines(), skipinitialspace=True)
    for row in rows:
        fields = {key.strip(): value.strip() for key, value in row.items()
                  if key is not None and isinstance(value, str)}
        if fields.get("SYMBOL") == "NIFTY":
            matches.append(fields.get("VOL_FRZ_QTY", ""))
    if len(matches) != 1 or not matches[0].isascii() or not matches[0].isdigit() or int(matches[0]) <= 0:
        raise ValueError("NSE quantity freeze file has no unambiguous NIFTY quantity")
    return int(matches[0])


def build_live_rehearsal(config):
    from myQuant.config.defaults import RUNTIME_DATA_DIR, load_live_trading_credentials
    from myQuant.live.execution_contract import OptionContract
    from myQuant.live.execution_journal import IntentJournal
    from myQuant.live.runtime_composition import PRODUCTION_FACTORIES, build_runtime_components
    from myQuant.live.trader import LiveTrader
    from myQuant.utils.config_helper import RunProfile

    if config["run_profile"] != RunProfile.STREAM_LIVE.value:
        raise ValueError("The GUI rehearsal requires the live profile")
    if config["risk"].get("bsl_arming_mode", "IMMEDIATE") != "IMMEDIATE":
        raise ValueError("GUI rehearsal requires immediate BSL")
    account_id = load_live_trading_credentials()["client_code"]
    if not account_id:
        raise ValueError("Configure the Angel One account before starting the rehearsal")
    components = build_runtime_components(config, PRODUCTION_FACTORIES)
    components.source.read_only_rehearsal = True
    contract = OptionContract.from_snapshot(
        components.source.contract_snapshot_status, freeze_quantity=_nifty_freeze_quantity())
    client = RehearsalOrderClient(account_id)
    run_id = uuid4().hex
    journal = IntentJournal(RUNTIME_DATA_DIR / "LiveRehearsal" / run_id,
                            account_id=account_id, run_profile=config["run_profile"],
                            authorization_id=run_id)
    try:
        trader = LiveTrader(config, replace(components, executor=client),
                            intent_journal=journal, live_risk_contract=contract)
        trader.is_live_rehearsal = True
        # Use the offline reference timings. Repricing remains unavailable
        # without a verified dynamic price floor and amendment evidence.
        trader._attach_live_entry_protection(
            client, stop_limit_gap="1", buy_working_seconds=6,
            tp1_working_seconds=6, tp2_working_seconds=6, automatic_flatten=True,
            protective_sell_worker=True)
        trader.skip_excel_export = True
    except BaseException:
        journal.close()
        raise
    logger.info("[LIVE REHEARSAL] run=%s journal=%s", run_id, journal.path)
    return trader
