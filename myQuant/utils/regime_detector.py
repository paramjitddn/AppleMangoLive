"""
Regime Detector Module

Converts Volatility Ratio (VR) to market regime classification.
Following myQuant principles: Fail-first, clear logic.
"""

import logging
from types import MappingProxyType
from typing import Optional

logger = logging.getLogger(__name__)


def detect_regime(vr: Optional[float], config: MappingProxyType) -> str:
    """
    Detect market regime from Volatility Ratio value.
    
    Args:
        vr: Volatility Ratio value (None if insufficient data)
        config: Frozen configuration with regime_detection section
    
    Returns:
        str: 'TRENDING', 'CHOPPY', or 'TRANSITION'
    
    Raises:
        KeyError: If regime_detection section or thresholds missing from config
    """
    # Fail-first: validate config has regime_detection section
    if 'regime_detection' not in config:
        raise KeyError("'regime_detection' section missing from config - check defaults.py")
    
    regime_config = config['regime_detection']
    
    # Fail-first: validate thresholds exist
    if 'vr_trending_threshold' not in regime_config:
        raise KeyError("Missing 'vr_trending_threshold' in regime_detection - check defaults.py")
    
    if 'vr_choppy_threshold' not in regime_config:
        raise KeyError("Missing 'vr_choppy_threshold' in regime_detection - check defaults.py")
    
    trending_threshold = regime_config['vr_trending_threshold']
    choppy_threshold = regime_config['vr_choppy_threshold']
    
    # Validate thresholds are numeric
    if not isinstance(trending_threshold, (int, float)) or not isinstance(choppy_threshold, (int, float)):
        raise ValueError(
            f"Invalid threshold values: trending={trending_threshold}, choppy={choppy_threshold}. "
            "Must be numeric - check defaults.py"
        )
    
    # If VR is None (insufficient data), return TRANSITION as safe default
    if vr is None:
        logger.info("VR is None (insufficient data) - defaulting to TRANSITION regime")
        return 'TRANSITION'
    
    # Validate VR is numeric
    if not isinstance(vr, (int, float)):
        raise ValueError(f"VR must be numeric, got {type(vr)}: {vr}")
    
    # Detect regime based on thresholds
    # TRENDING: VR > trending_threshold (exclusive)
    # CHOPPY: VR < choppy_threshold (exclusive)
    # TRANSITION: choppy_threshold <= VR <= trending_threshold (inclusive)
    if vr > trending_threshold:
        regime = 'TRENDING'
        logger.info(f"Detected TRENDING regime: VR={vr:.2f} > {trending_threshold}")
    elif vr < choppy_threshold:
        regime = 'CHOPPY'
        logger.info(f"Detected CHOPPY regime: VR={vr:.2f} < {choppy_threshold}")
    else:
        regime = 'TRANSITION'
        logger.info(f"Detected TRANSITION regime: VR={vr:.2f} (between {choppy_threshold} and {trending_threshold}, inclusive)")
    
    return regime

