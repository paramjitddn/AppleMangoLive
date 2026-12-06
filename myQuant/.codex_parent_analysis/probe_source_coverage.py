from pathlib import Path
from openpyxl import load_workbook

files = [
    Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\ft-0409C-DataFile-20260713_104800-data.xlsx"),
    Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\Parent1\ft-0409C-DataFile-20250904_151000-data.xlsx"),
    Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\ft-2409P-DataFile-20260713_095647-data.xlsx"),
    Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\Parent1\ft-2409P-DataFile-20250924_151000-data.xlsx"),
]

needles = (
    "loaded", "loading", "rows", "filepath", "file_path", "data source", "FILE_PAPER",
    "first timed", "event_time", "price column", "connect", "warmup", "session start",
)

for path in files:
    print(f"\n===== {path.name} =====")
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb["Logs"]
    shown = 0
    for idx, (value,) in enumerate(ws.iter_rows(min_col=1, max_col=1, values_only=True), start=1):
        if not isinstance(value, str):
            continue
        low = value.lower()
        if idx <= 80 or any(needle.lower() in low for needle in needles):
            print(idx, value[:1200].encode("ascii", "backslashreplace").decode("ascii"))
            shown += 1
            if shown >= 160:
                break
    wb.close()
