from pathlib import Path
import json
from openpyxl import load_workbook

folder = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\Parent1")
targets = [
    folder / "ft-0409C-DataFile-20250904_151000-data.xlsx",
    folder / "ft-1010C -DataFile-20251010_151000-data.xlsx",
    folder / "ft-1411P-DataFile-20251114_145650-data.xlsx",
]

needles = (
    "ENTRY_ANALYSIS",
    "EPE",
    "entry_ema_gap_signed",
    "adverse_points_recent_high",
    "ENTRY DECISION",
    "ENTRY_DECISION",
    "ENTRY OPEN",
    "POSITION OPEN",
    "ENTRY_RULE",
    "BASELINE_UNCLASSIFIED",
)

for path in targets:
    print(f"\n===== {path.name} =====")
    wb = load_workbook(path, read_only=True, data_only=False)
    ws = wb["Logs"]
    counts = {needle: 0 for needle in needles}
    samples = {needle: [] for needle in needles}
    for (value,) in ws.iter_rows(min_row=1, max_col=1, values_only=True):
        if not isinstance(value, str):
            continue
        for needle in needles:
            if needle in value:
                counts[needle] += 1
                if len(samples[needle]) < 3:
                    samples[needle].append(value)
    for needle in needles:
        if counts[needle]:
            print(f"{needle}: {counts[needle]}")
            for sample in samples[needle]:
                print("  ", sample[:900])
    wb.close()

print("\n===== ENTRY_ANALYSIS JSON SHAPE =====")
wb = load_workbook(targets[1], read_only=True, data_only=False)
for (value,) in wb["Logs"].iter_rows(min_row=1, max_col=1, values_only=True):
    if isinstance(value, str) and "[ENTRY_ANALYSIS] " in value:
        payload = json.loads(value.split("[ENTRY_ANALYSIS] ", 1)[1])
        print("keys:", sorted(payload))
        for key, item in payload.items():
            if isinstance(item, dict):
                print(key, "keys:", sorted(item))
            else:
                print(key, repr(item))
        print(json.dumps(payload, indent=2)[:10000])
        break
wb.close()
