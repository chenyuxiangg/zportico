---
name: ade-ui
description: ADE 界面规范与设计 token。改 ADE 自己的 Web 界面（对话/轨迹/用量/文件/设置）前必须读；引用 baseline-ui 与 better-* 的细规则。
license: MIT（正文含 MIT 技能摘录，见 references/ATTRIBUTION.md）
---

# ADE UI 规范（v2）

改 `web/` 下任何界面之前先读这一页。目标：像一个人写出来的产品界面，不像 AI 拼的。

## 一个视图只有一个强调色

- 强调色只有 `#4176e6`（dark 下 `#7aaaFF`），语义变量 `--ade-accent`。链接、选中态、分支徽章用它。
- 每视图只有一个填色主操作：黑底 `#16181d` 白字（`--ade-accent` 不用于主按钮）。其余按钮用描边或文字样式。
- 状态色只出现在状态文字上：成功 `--ade-ok` / 警告 `--ade-warn` / 失败 `--ade-bad`；不做彩色底块。
- 一条中性 ramp：文字 `--ade-ink` / `--ade-ink-2` / `--ade-ink-3`；面 `--ade-surface` / `--ade-surface-2` / `--ade-bg`；分隔 `--ade-line`。

## 字号只有四档

13 辅助 / 14 正文 / 15 小标题 / 17 标题（工具类 `text-13` … `text-17`）。行高 1.5–1.6；正文 ≤70ch；数值一律 `tnum`（tabular-nums）；不手改 letter-spacing。

## 圆角与层次

- 卡片 12（`--radius-card`），控件 8（`--radius-control`），胶囊 999。
- 阴影只管层次（`shadow-card`）；边框只管结构。内容区用留白分组（组内 8、组间 ≥16），不要卡片套卡片。
- 嵌套表面：外圆角 = 内圆角 + 内边距。

## 交互与可达性

- hover 只挂在 `@media (hover: hover)` 的设备上；触控目标 ≥44×44。
- 焦点环必须有（`focus-visible` 用强调色 2px）；不许 `outline: none` 没有替代。
- 动效 ≤200ms，只动 `transform` / `opacity`，`ease-out`；尊重 `prefers-reduced-motion`。
- 图标统一 lucide，`currentColor`，1.5px 描边；一个表面一个图标库。
- 截断必须有还原路径（`title` 或可展开）；320px 宽与 200% 缩放不许横向裁切。
- 手机上输入控件字号 ≥16px；安全区用 `env(safe-area-inset-*)`。

## 常用命令

```bash
cd web
npx tsc --noEmit          # 类型门
npx vitest run            # 单测
npm run build             # 产物（web.static 同源托管）
```

## 参考（按需读，不要一次全读）

- `references/baseline-ui.md`：反 AI-slop 基线（间距/层级/排版/小布局）。
- `references/improve-ui.md`：对现有界面做证据化审计并产出整改计划。
- `references/better-ui.md`：表面打磨的精确值（阴影/边框/hover）。
- `references/better-layout.md`：留白分组、对齐、一视图一主操作。
- `references/better-typography.md`：字号阶梯、截断与还原路径。
- `references/better-colors.md`：色 ramp、语义命名、对比度实测。
- `references/better-interface.md`：跨域复审（无障碍→布局→文案→排版→颜色→动效）。

改完界面后：先 `npx tsc --noEmit` 与 `npx vitest run`，再用真实视口（桌面 1440×900、iPhone 15 393×852）各看一遍，横向溢出与裁切都算 HIGH。
