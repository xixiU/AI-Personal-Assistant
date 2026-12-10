"""detect_insufficient_answer 规则预判专项测试（防回归 fd20928aa6f6）。"""
import pytest

from ai_assistant.core.ai_provider import detect_insufficient_answer


@pytest.mark.parametrize("answer", [
    "我无法确定这个文档由谁转换。",
    "我不清楚 cvts 是什么组件。",
    "无法判断具体原因，可能与配置有关。",
])
def test_head_uncertain_hit(answer):
    assert detect_insufficient_answer(answer) == "head_uncertain"


@pytest.mark.parametrize("answer", [
    "根据文档，转换可能由 cvts 完成，但这只是推测。如果你能提供相关代码片段，我可以进一步判断。",
    "根据文档描述，转换服务大概率是 LibreOffice，这只是猜测。请提供相关配置以便确认。",
    "文档提到转换服务调用外部组件，具体需要进一步确认。请贴出日志。",
])
def test_hedge_and_ask_code_hit(answer):
    assert detect_insufficient_answer(answer) == "hedge_and_ask_code"


@pytest.mark.parametrize("answer", [
    "",
    None,
    # 完整回答 + 客套话
    "根据《庭审系统部署手册》，PDF 由转换服务调用 LibreOffice 完成，配置项为 convert.office.path。\n如有疑问请联系实施负责人。",
    # 完整结论里仅有核实建议、没要代码
    "根据部署手册，端口 8080 由 ts-service 监听，部署路径 /opt/ts。上线后需要在环境中验证。",
    # 完整结论里仅请提供代码、没有推测
    "根据文档，doc 由笔录服务生成，PDF 由 LibreOffice 转换。如需定制，请提供相关配置给实施团队。",
])
def test_no_false_positive(answer):
    assert detect_insufficient_answer(answer) is None
