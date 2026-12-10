---
name: office-pptx
description: 用 python-pptx 读写演示文稿：版式/占位符/文本框/表格/图片，改完按页读回校验。
license: 项目自有
---

# PowerPoint（.pptx）

```bash
python3 - <<'PY'
from pptx import Presentation
prs = Presentation('in.pptx')
for i, slide in enumerate(prs.slides):
    print(i, slide.slide_layout.name, [s.shape_type for s in slide.shapes][:6])
PY
```

- 新建：`Presentation()` 选版式 `prs.slide_layouts[1]`，往占位符写文字。
- 已有：按 `slide.shapes` 找 `shape.has_text_frame` / `shape.has_table`，再改文本或单元格。
- 图片：`slide.shapes.add_picture(path, Inches(1), Inches(1), width=Inches(6))`。
- 长文本会溢出：写完按页数、每页形状数、文本框字数读回核对；必要时缩小字号或拆页。

校验：保存后重新 `Presentation(路径)`，逐页打印标题与形状数，确认页数与内容正确。
