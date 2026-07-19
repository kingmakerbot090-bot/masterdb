import openpyxl
wb = openpyxl.load_workbook('playerlatest.xlsx', data_only=True)
for s in wb.sheetnames:
    ws = wb[s]
    print(f"\n===== {s}  ({ws.max_row}x{ws.max_column}) =====")
    shown = 0
    for i, r in enumerate(ws.iter_rows(min_row=1, max_row=ws.max_row), 1):
        vals = [(c.value if c.value is not None else '') for c in r[:9]]
        # skip fully-empty rows in the preview
        if all(v == '' or (isinstance(v, str) and v.strip() == '') for v in vals):
            continue
        print(i, vals)
        shown += 1
        if shown >= 12:
            break
