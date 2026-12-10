---
name: office
description: 处理 Office 文档（docx/xlsx/pptx）的总则：先探测环境、优先可验证的库、改完重新打开校验。
license: 项目自有（格式与思路参考 DSH 的 office 技能）
---

# Office 文档处理

Portico 的 agent 通过 `bash` 与文件工具工作；没有内置的 office 专用工具，
所以先确认环境里有什么，再选路径。

## 第一步：探测

```bash
python3 -c "import docx, openpyxl, pptx; print('ok')"
```

- 都装好：按下面的技能分别处理。
- 缺失：能不用库就不用（如 CSV / Markdown 交付），或告诉用户需要安装依赖；不要在没有网络的情况下反复试装。

## 通用规则

- 永远保留原始文件：先 `cp` 一份 `.bak`，再改。
- 改完必须重新打开校验（读回段落/单元格/形状），不能只看“写入没报错”。
- 大文件分段处理，避免一次性把整份 XML 读进上下文。
- 生成物写到工作区里，别写到工作区外。

## 分项

- Word：`office-docx`
- Excel：`office-xlsx`
- PowerPoint：`office-pptx`
