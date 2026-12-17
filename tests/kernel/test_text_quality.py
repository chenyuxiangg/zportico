from portico.kernel.text_quality import degenerate_output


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
