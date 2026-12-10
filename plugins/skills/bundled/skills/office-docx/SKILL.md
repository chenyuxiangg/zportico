---
name: office-docx
description: 用 python-docx 读写 Word 文档：段落/样式/表格/页眉页脚/图片，改完读回校验。
license: 项目自有
---

# Word（.docx）

```bash
python3 - <<'PY'
from docx import Document
doc = Document('in.docx')
for i, p in enumerate(doc.paragraphs[:20]):
    print(i, p.style.name, p.text[:80])
print('tables:', len(doc.tables))
PY
```

- 写：`Document()` → `add_heading` / `add_paragraph` / `add_table` → `save(路径)`。
- 改：按段落文本定位后改 `p.text`；样式用 `p.style = doc.styles['Heading 1']`。
- 表格：`table.rows[i].cells[j].text`；合并单元格用 `cell.merge`。
- 图片：`doc.add_picture(path, width=Cm(12))`。

校验：保存后重新 `Document(路径)`，打印段落数与表格数，确认改动落到文件里。
别手写 OOXML；python-docx 表达不了的结构（复杂域、批注）先告诉用户限制。
