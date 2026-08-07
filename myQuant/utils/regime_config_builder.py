"""
Regime Config Builder Module

Builds regime-specific config by merging regime template with user's GUI-modified config.
CRITICAL: Preserves all user GUI modifications (capital, instrument, risk params, etc.)
Following myQuant principles: Fail-first, preserve user data.
"""

import logging
from types import MappingProxyType
from copy import deepcopy

logger = logging.getLogger(__name__)


def build_regime_config(base_config: MappingProxyType, regime: str) -> MappingProxyType:
    """
    Build regime-specific config by merging regime template with user's config.
    
    CRITICAL: This preserves ALL user GUI modifications (capital, instrument, 
    risk params, etc.) and only overrides strategy section from regime template.
    
    Args:
        base_config: User's frozen config from GUI (has all user modifications)
        regime: Regime name ('TRENDING', 'CHOPPY', or 'TRANSITION')
    
    Returns:
        MappingProxyType: New frozen config with regime-specific strategy settings
    
    Raises:
        ValueError: If regime is invalid
        ImportError: If defaults module cannot be imported
    """
    # Fail-first: validate regime
    valid_regimes = ['TRENDING', 'CHOPPY', 'TRANSITION']
    if regime not in valid_regimes:
        raise ValueError(
            f"Invalid regime '{regime}'. Must be one of {valid_regimes}. "
            "Check regime detection logic."
        )
    
    # Import regime templates from defaults
    try:
        from ..config.defaults import TRENDING_CONFIG, CHOPPY_CONFIG, TRANSITION_CONFIG
    except ImportError as e:
        error_msg = f"Failed to import regime configs from defaults: {e}. Check config/defaults.py exists."
        logger.error(error_msg)
        raise ImportError(error_msg)
    
    # Get regime template
    if regime == 'TRENDING':
        regime_template = TRENDING_CONFIG
    elif regime == 'CHOPPY':
        regime_template = CHOPPY_CONFIG
    else:  # TRANSITION
        regime_template = TRANSITION_CONFIG
    
    # CRITICAL: Start with USER's config (preserves GUI modifications)
    # Unfreeze by converting to dict
    merged_config = dict(base_config)
    
    # Merge ONLY strategy section from regime template
    # All other sections (risk, capital, instrument, etc.) stay from user config
    if 'strategy' not in merged_config:
        raise KeyError("'strategy' section missing from base_config - invalid config structure")
    
    if 'strategy' not in regime_template:
        raise KeyError(f"'strategy' section missing from {regime} template - check defaults.py")
    
    # Update strategy section with regime-specific parameters
    # This preserves user's other strategy params and only overrides regime-specific ones
    merged_config['strategy'].update(regime_template['strategy'])
    
    # Freeze the merged config
    from ..utils.config_helper import freeze_config
    frozen_config = freeze_config(merged_config)
    
    logger.info(
        f"Built {regime} config: use_macd={frozen_config['strategy']['use_macd']}, "
        f"trade_blocks={len(frozen_config['strategy']['trade_blocks'])}, "
        f"dummy_capital={frozen_config['capital']['dummy_capital']} "
        "(preserved from user config)"
    )
    
    return frozen_config

