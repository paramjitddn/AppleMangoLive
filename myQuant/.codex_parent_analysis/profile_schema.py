from pathlib import Path
import json
import pandas as pd

ROOT = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase")
RAW = ROOT / "forward_test_raw_20260719_221746.xlsx"

columns = pd.read_excel(RAW, sheet_name="AllPositions", nrows=0).columns.tolist()
print(json.dumps({"all_positions_columns": columns}, indent=2))

quality = pd.read_excel(RAW, sheet_name="MetricDataQuality")
print("\nMETRIC_QUALITY")
print(quality.to_string(index=False))

parse_audit = pd.read_excel(RAW, sheet_name="ParseAudit")
print("\nPARSE_AUDIT")
print(parse_audit.to_string(index=False))

for book in [
    ROOT / "forward_test_rule_analysis_llm_20260719_221746.xlsx",
    ROOT / "forward_test_human_summary_20260719_221746.xlsx",
    ROOT / "98" / "forward_test_raw_20260719_133559.xlsx",
]:
    xls = pd.ExcelFile(book)
    print(f"\nSHEETS {book.name}: {json.dumps(xls.sheet_names)}")
