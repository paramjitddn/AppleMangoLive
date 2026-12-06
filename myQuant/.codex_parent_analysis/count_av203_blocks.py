import json
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook


FOLDER = Path(r'C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\AV203')
OUT = Path('.codex_parent_analysis/av203_actual/session_analysis')
RULE_ID = 'AVOID_P1_SESSION_11_13_ATR024_040'
rows = []
seen = set()

for file in sorted(FOLDER.glob('*.xlsx')):
    wb = load_workbook(file, read_only=True, data_only=True)
    if 'Logs' not in wb.sheetnames:
        wb.close()
        continue
    for cell_row in wb['Logs'].iter_rows(values_only=True):
        value = cell_row[0] if cell_row else None
        if not value or '[AVOID_RULE_BLOCK]' not in str(value) or RULE_ID not in str(value):
            continue
        text = str(value)
        payload = text[text.find('{'):]
        try:
            record = json.loads(payload)
        except json.JSONDecodeError:
            continue
        decision_id = record.get('entry_decision_id')
        key = (file.name, decision_id)
        if key in seen:
            continue
        seen.add(key)
        features = record.get('canonical_features') or {}
        rows.append({
            'source_file': file.name,
            'timestamp': record.get('timestamp'),
            'entry_decision_id': decision_id,
            'avoid_rule_id': record.get('avoid_rule_id'),
            **features,
        })
    wb.close()

df = pd.DataFrame(rows)
df.to_csv(OUT / 'targeted_avoid_blocks.csv', index=False)
print('unique_targeted_blocks', len(df))
if len(df):
    print(df[['source_file', 'timestamp', 'entry_atr', 'adverse_points_session_high']].to_string(index=False))
