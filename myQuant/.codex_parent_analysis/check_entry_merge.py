from pathlib import Path
import pandas as pd

RAW = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx")
pos = pd.read_excel(RAW, sheet_name="AllPositions", usecols=["entry_decision_id", "entry_analysis_position_id", "position_id"])
ent = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=[
    "entry_decision_id", "entry_analysis_position_id", "momentum_delta_last3", "momentum_slope_last3",
    "ema_gap_delta_last3", "ema_gap_delta_last5", "green_ticks", "green_required",
])
print("positions", len(pos), "entry", len(ent))
print("position decision missing/dup", pos.entry_decision_id.isna().sum(), pos.entry_decision_id.duplicated().sum())
print("entry decision missing/dup", ent.entry_decision_id.isna().sum(), ent.entry_decision_id.duplicated().sum())
merged = pos.merge(ent, on="entry_decision_id", how="left", validate="one_to_one", suffixes=("_pos", "_entry"))
print("merged", len(merged))
print(merged.notna().sum().to_string())
