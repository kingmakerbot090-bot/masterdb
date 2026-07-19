import openpyxl
wb = openpyxl.load_workbook('playertoday.xlsx', data_only=True)
for s in ['Sheet5', 'Sheet4', 'Sheet3']:
    ws = wb[s]
    print(f"\n===== {s} ({ws.max_row}x{ws.max_column}) =====")
    shown = 0
    for i, r in enumerate(ws.iter_rows(), 1):
        vals = [(c.value if c.value is not None else '') for c in r[:9]]
        if all(v == '' or (isinstance(v, str) and v.strip() == '') for v in vals):
            continue
        print(i, vals)
        shown += 1
        if shown >= 14:
            break
# sample 9dec25 in the middle to see structure variety
ws = wb['9dec25']
print(f"\n===== 9dec25 rows 40-60 =====")
for i, r in enumerate(ws.iter_rows(min_row=40, max_row=60), 40):
    vals = [(c.value if c.value is not None else '') for c in r[:9]]
    if all(v == '' or (isinstance(v, str) and v.strip() == '') for v in vals):
        continue
    print(i, vals)
