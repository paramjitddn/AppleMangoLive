"""The deliberately narrow Angel One NIFTY long-option runtime scope."""
from collections.abc import Mapping
import re


def is_nifty_symbol(symbol):
    return isinstance(symbol, str) and re.match(r'^NIFTY(?:$|[0-9])', symbol) is not None


def trading_scope_errors(config):
    errors = []
    policy = config.get('broker_policy')
    if not isinstance(policy, Mapping):
        return ['broker_policy is required for the Angel One NIFTY bot']
    for field, expected in [('broker', 'ANGEL_ONE'), ('underlying', 'NIFTY'),
                            ('product_type', 'INTRADAY'), ('validity', 'DAY')]:
        if policy.get(field) != expected:
            errors.append(f'broker_policy.{field} must be {expected}')
    limits = policy.get('write_limits', {})
    for field, ceiling in [('per_second', 9), ('per_minute', 500), ('per_hour', 1000)]:
        value = limits.get(field) if isinstance(limits, Mapping) else None
        if type(value) is not int or not 0 < value <= ceiling:
            errors.append(f'broker_policy.write_limits.{field} must be an integer from 1 to {ceiling}')
    instrument = config.get('instrument', {})
    if isinstance(instrument, Mapping):
        # File and serial replays can use a local label such as DataFile.
        if config.get('run_profile') != 'FILE_PAPER':
            symbol = instrument.get('symbol')
            if not is_nifty_symbol(symbol) or (symbol != 'NIFTY' and not symbol.endswith(('CE', 'PE'))):
                errors.append('instrument.symbol must identify NIFTY options')
        if instrument.get('exchange') != 'NFO':
            errors.append('instrument.exchange must be NFO')
        if instrument.get('product_type') != 'INTRADAY':
            errors.append('instrument.product_type must be INTRADAY')
        if instrument.get('instrument_type', 'NIFTY') != 'NIFTY':
            errors.append('instrument.instrument_type must be NIFTY')
        snapshot = instrument.get('contract_snapshot')
        if isinstance(snapshot, Mapping) and snapshot.get('instrument_type') != 'OPTIDX':
            errors.append('contract_snapshot.instrument_type must be OPTIDX')
        if config.get('run_profile') == 'STREAM_LIVE':
            if not str(instrument.get('symbol', '')).endswith(('CE', 'PE')):
                errors.append('STREAM_LIVE requires a selected NIFTY CE or PE option contract')
            if not isinstance(snapshot, Mapping) or not snapshot.get('expiry'):
                errors.append('STREAM_LIVE requires the selected option expiry')
    session = config.get('session', {})
    if isinstance(session, Mapping) and session.get('is_intraday') is not True:
        errors.append('session.is_intraday must be True')
    source = config.get('data_source', {})
    if isinstance(source, Mapping) and source.get('kind') == 'BROKER_STREAM':
        if source.get('exchange_type') != 'NFO':
            errors.append('data_source.exchange_type must be NFO')
    for section in ('broker_market_data', 'broker_execution'):
        settings = config.get(section, {})
        if isinstance(settings, Mapping):
            if settings.get('broker', 'ANGEL_ONE') != 'ANGEL_ONE':
                errors.append(f'{section}.broker must be ANGEL_ONE')
            if section == 'broker_execution' and section in config and settings.get('product_type') != 'INTRADAY':
                errors.append('broker_execution.product_type must be INTRADAY')
    return errors
