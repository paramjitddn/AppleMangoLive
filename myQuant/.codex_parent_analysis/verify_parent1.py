from pathlib import Path
from openpyxl import load_workbook

folder = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\Parent1")
dashboard_total = 0.0
detail_total = 0.0
mismatches = []

for path in sorted(folder.glob("*.xlsx")):
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb["Forward Test Results"]
    dashboard = float(str(ws["D6"].value).replace(",", ""))
    header_row = next(
        i for i, row in enumerate(ws.iter_rows(values_only=True), start=1)
        if "Trade ID" in row and "Net PnL" in row
    )
    header = list(next(ws.iter_rows(min_row=header_row, max_row=header_row, values_only=True)))
    net_idx = header.index("Net PnL")
    pos_idx = header.index("Position ID")
    detail = 0.0
    for row in ws.iter_rows(min_row=header_row + 1, values_only=True):
        if row[pos_idx]:
            detail += float(row[net_idx] or 0)
    dashboard_total += dashboard
    detail_total += detail
    if abs(dashboard - detail) > .02:
        mismatches.append((path.name, dashboard, detail))
    wb.close()

print({
    "files": len(list(folder.glob('*.xlsx'))),
    "dashboard_net_total": round(dashboard_total, 2),
    "detail_net_total": round(detail_total, 2),
    "difference": round(dashboard_total - detail_total, 2),
    "mismatches": mismatches,
})
