from pathlib import Path
import json
import pandas as pd

ROOT = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase")
FILES = [
    ROOT / "forward_test_raw_20260719_221746.xlsx",
    ROOT / "forward_test_rule_analysis_llm_20260719_221746.xlsx",
    ROOT / "forward_test_human_summary_20260719_221746.xlsx",
    ROOT / "98" / "forward_test_raw_20260719_133559.xlsx",
]

for path in FILES:
    print(f"\n===== {path} =====")
    xls = pd.ExcelFile(path)
    print("sheets:", xls.sheet_names)
    for sheet in xls.sheet_names:
        frame = pd.read_excel(path, sheet_name=sheet, nrows=8)
        print(json.dumps({
            "sheet": sheet,
            "columns": [str(c) for c in frame.columns],
            "sample": frame.where(frame.notna(), None).to_dict(orient="records")[:4],
        }, default=str))
