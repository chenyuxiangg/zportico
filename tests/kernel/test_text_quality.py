from portico.kernel.text_quality import (
    FILLER_LONG_SAMPLE,
    FILLER_PLACEHOLDER,
    degenerate_output,
    filler_loop,
)


def test_long_colon_run_is_degenerate():
    text = "现在直接验证测试路径：" + "：" * 508
    reason = degenerate_output(text)
    assert reason is not None
    assert "冒号" in reason or "连续" in reason


def test_normal_chinese_text_is_fine():
    assert degenerate_output("先跑测试，再检查 ruff 和前端构建。") is None


def test_code_with_moderate_punctuation_is_fine():
    text = "if ok:\n    return {'a': 1, 'b': 2}\n"
    assert degenerate_output(text) is None


def test_long_repeated_char_without_colon_is_degenerate():
    reason = degenerate_output("结果" + "-" * 120 + "结束")
    assert reason is not None
    assert "连续" in reason


# ---------------------------------------------------------------- 语义级：动作复读
# 样本来自线上 sess_af504f650fd04a21（zos 特性开发1）第 350 轮后的 8 条退化正文。


_FILLER_SAMPLES = [
    # sess_af504f650fd04a21 / 第 1281 条（211 字）
    """6/6 全部通过。现在跑完整门禁，确认 gtest 和 systest 都绿：检查 menuconfig stub 的改动是否影响其它宿主用例：运行全量：确认：执行：跑：

跑一遍完整的 check.sh：

执行。

调用 bash。

这是重要验证点：stub 改动影响所有宿主测试：

现在调用。

我会跑完整门禁。

执行：

调用。

现在。

好，执行 check.sh。

如此。

执行下面命令。

调用：""",
    # sess_af504f650fd04a21 / 第 1321 条（99 字）
    """全绿。提交前先看最终 diff 的规模，确认没有夹带临时文件：检查有没有残留的调试文件：执行：

好，现在调用：

执行。

我调用 bash。

现在。

好。

执行。

调用。

（直接发。）""",
    # 同形态、更短的一条（第 1315 条）
    """两套构建系统都会写 `output/image/osz.elf`。为了对照，我分别保存各自的 `.text` 尺寸：先跑 make 并记录，再跑 cmake 并记录：执行：好：现在调用：执行：

好。

调用。

执行。

我现在调用 bash，做这个对照。

执行。

好。

现在调用。

执行。

我调用工具。

现在。

好。

调用 bash。

执行。

（发工具调用。）""",
]


def test_filler_loop_detects_real_degeneration():
    for text in _FILLER_SAMPLES:
        reason = filler_loop(text)
        assert reason is not None, text
        assert "动作复读" in reason


def test_filler_loop_ignores_normal_answer():
    assert filler_loop("先跑测试，再检查 ruff 和前端构建。") is None
    assert filler_loop("") is None


def test_filler_loop_ignores_numbered_checklist():
    """"正常回答里的编号清单很短，但它是结构行，不该被判成动作复读。"""
    text = "步骤：\n1. 读文件\n2. 改代码\n3. 跑测试\n4. 提交\n5. 更新文档\n6. 复盘"
    assert filler_loop(text) is None


def test_filler_loop_ignores_table_and_code():
    text = "| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n| 5 | 6 |\n| 7 | 8 |"
    assert filler_loop(text) is None
    code = "if ok:\n    return 1\nelse:\n    return 0"
    assert filler_loop(code) is None


def test_filler_loop_ignores_long_text_with_short_lines():
    """长回答里偶尔有短行，但整体不是碎片堆。"""
    body = "\n".join(
        ["先说明一下这里的判断依据：", "读了三处代码，结论是对象池没有释放路径。"] * 3
    )
    assert filler_loop(body) is None


def test_filler_loop_ignores_short_code_block():
    """短代码行不是动作碎片：围栏代码块整块剔掉再看。"""
    text = "改这里：\n```\nint a;\nint b;\nint c;\nint d;\nint e;\nint f;\n```"
    assert filler_loop(text) is None


def test_filler_loop_ignores_chinese_numbered_headings():
    text = "一、目标\n二、现状\n三、计划\n四、风险\n五、资源\n六、复盘"
    assert filler_loop(text) is None


def test_long_call_echo_loop_is_detected():
    """超过旧上限 1,400 字的复读也要命中。

    线上 sess_af504f650fd04a21（2026-12-30 21:53）：两轮正文 1,578 / 2,166 字、
    206 / 341 行、99% 是「（调用）/（发）/好。我调用。」，旧上限在判据第一行就
    把它放过了，用户看到整屏复读。
    """
    loop = "\n\n".join(["（调用）", "（发）", "好。我调用。", "（Call）"] * 60)
    text = "CMake 的产物在 build/ 里，make 的在 output/：" + loop
    assert len(text) > FILLER_LONG_SAMPLE  # 超过旧的 1,400 字上限（那条会直接放过）
    reason = filler_loop(text)
    assert reason is not None and "动作复读" in reason


def test_long_text_with_distinct_short_lines_is_fine():
    """行短但各不相同不算复读：长样本要求「同一小撮词在反复」。"""
    text = "\n\n".join(f"第{i:03d}项通过" for i in range(1, 300))
    assert len(text) > FILLER_LONG_SAMPLE
    assert filler_loop(text) is None


def test_filler_loop_detects_copied_placeholder():
    """模型照抄折叠占位符：一条里 3 次以上直接判复读（线上 133 次那条）。"""
    text = "\n\n".join([FILLER_PLACEHOLDER, "写。"] * 40)
    reason = filler_loop(text)
    assert reason is not None and "照抄折叠占位符" in reason


def test_filler_loop_strips_single_placeholder_before_ratio():
    """单条占位（正常折叠产物）不该稀释短行占比：剥掉后按正文重判。"""
    text = "先说明一下：" + "\n\n" + "\n\n".join([FILLER_PLACEHOLDER] + ["写。"] * 20)
    reason = filler_loop(text)
    assert reason is not None and "动作复读" in reason


def test_filler_loop_detects_placeholder_variants():
    """模型改写占位措辞（「故折叠」等）同样按照抄占位判复读。"""
    variant = "（模型在复述动作，故折叠）"
    text = "\n\n".join([variant, "写。"] * 40)
    reason = filler_loop(text)
    assert reason is not None and "照抄折叠占位符" in reason


def test_filler_loop_ignores_single_placeholder_only():
    """只有一条占位（折叠后的正文）不是复读，不能再折叠一次。"""
    assert filler_loop(FILLER_PLACEHOLDER) is None
    assert filler_loop(FILLER_PLACEHOLDER + "\n\n" + FILLER_PLACEHOLDER) is None
