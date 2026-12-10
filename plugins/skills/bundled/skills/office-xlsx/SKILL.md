---
name: office-xlsx
description: 用 openpyxl 读写 Excel：工作表/单元格/公式/样式/列宽，公式用 LibreOffice 重算后校验。
license: 项目自有
---

# Excel（.xlsx）

```bash
python3 - <<'PY'
from openpyxl import load_workbook
wb = load_workbook('in.xlsx', data_only=False)
for ws in wb.worksheets:
    print(ws.title, ws.max_row, ws.max_column)
PY
```

- 写：`Workbook()` → `ws.append([...])` / `ws['A1'] = 'x'` → `wb.save(路径)`。
- 公式：写 `=SUM(A1:A9)` 这类字符串；`data_only=False` 读公式、`True` 读缓存值。
- 样式：`Font` / `PatternFill` / `Alignment` / `column_dimensions['A'].width`。
- 读大表：`read_only=True`，按行迭代，不要 `ws.iter_rows()` 全量物化。

校验：保存后重新 `load_workbook` 看行列数与关键单元格；公式结果需要重算时，
用 `soffice --headless --convert-to xlsx`（装了 LibreOffice 才有）再读值。
