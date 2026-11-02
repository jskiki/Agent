"""Tool execution receipts, independent of models and Agent orchestration."""
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class ToolExecution:
    #工具名
    tool_name: str
    #工具输入为JSON
    tool_input: str
    #保留在收据中的输出字符串，工具执行后返回的内容
    output: str
    #工具结果的判定
    outcome: Literal["success", "failure", "unknown"]
    #执行框架识别到的错误类型，默认 None
    error_type: str | None = None
    #本次调用的标识，用于关联模型提出的调用
    call_id: str | None = None
    #本次工具执行耗时，单位为秒
    elapsed_seconds: float = 0.0
    #收据中的输出是否被截断
    truncated: bool = False
