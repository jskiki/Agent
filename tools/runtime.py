"""Native Function Calling dispatch, independent of model transport and Agent state."""
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
import inspect
import json
from time import monotonic

from jsonschema import Draft202012Validator

from tools.registry import ToolRegistry
from tools.schema import restore_optional_arguments, validate_parameters
from tools.types import ToolExecution

#把JSON字符串解析成参数字典
def _parse_arguments(raw):
    #拒绝特殊数值
    def reject_constant(value):
        raise ValueError("Non-finite JSON number.")

    #拒绝重复的键
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key.")
            result[key] = value
        return result

    value = json.loads(raw, parse_constant=reject_constant, object_pairs_hook=unique_object)
    json.dumps(value, allow_nan=False)
    if not isinstance(value, dict):
        raise ValueError("Function arguments must be a JSON object.")
    return value

#保存一个工具的执行配置
@dataclass(frozen=True)
class _Binding:
    #实际执行方法，绑定tool.run
    handler: Callable
    #提供给模型的完整工具定义
    schema: dict
    #按模型参数Schema检查输入
    validator: Draft202012Validator
    #工具原始的业务参数 Schema
    original: dict
    #按原始业务规则检查输入
    original_validator: Draft202012Validator

#保存本轮的工具快照，并提供执行入口。
class ToolRuntime:
    """One registration snapshot per run; tools themselves may hold business state."""

    def __init__(self, registry: ToolRegistry | None):
        self._bindings = {}
        if registry is None:
            return
        if not isinstance(registry, ToolRegistry):
            raise TypeError("tool_registry must be a ToolRegistry.")
        #获取工具对象→绑定 tool.run→检查它能同步调用→ 深拷贝工具定义→ 检查定义中的名称和类型→ 创建模型参数校验器→ 创建业务参数校验器→ 保存到 _bindings
        for name in registry.list_tools():
            tool = registry.get_tool(name)
            handler = tool.run
            if not callable(handler) or inspect.iscoroutinefunction(handler):
                raise TypeError("Synchronous tools require synchronous handlers.")
            schema = deepcopy(registry.to_openai_schema(name))
            if schema.get("type") != "function" or schema.get("function", {}).get("name") != name:
                raise ValueError("Invalid tool definition.")
            parameters = validate_parameters(schema["function"]["parameters"])
            schema["function"]["parameters"] = parameters
            original = validate_parameters(tool.get_input_schema())
            self._bindings[name] = _Binding(handler, schema, Draft202012Validator(parameters),
                                             original, Draft202012Validator(original))

    #提供本轮工具定义
    @property
    def schemas(self):
        return [deepcopy(binding.schema) for binding in self._bindings.values()]

    #判断是否存在工具
    def __bool__(self):
        return bool(self._bindings)

    #校验并执行一次调用
    def invoke(self, name, tool_input, *, output_limit, call_id=None, blocked_reason=None):
        if type(output_limit) is not int or output_limit < 1:
            raise ValueError("output_limit must be a positive integer.")
        started = monotonic()
        if blocked_reason is not None:
            raw = json.dumps({"ok": False, "error": "budget_finalization", "executed": False,
                              "reason": blocked_reason,
                              "message": "执行器已进入收尾，此调用未执行。请根据已有证据回答并说明缺口。"}, ensure_ascii=False)
            return (ToolExecution(name, tool_input, raw[:output_limit], "failure", "BudgetPolicyBlocked",
                                  call_id, 0.0, len(raw) > output_limit), raw)
        raw_output, error_type, outcome = "", None, "failure"
        binding = self._bindings.get(name)
        try:
            if binding is None:
                error_type = "UnknownTool"
            else:
                try:
                    arguments = _parse_arguments(tool_input)
                    if not binding.validator.is_valid(arguments):
                        raise ValueError("Invalid tool arguments.")
                    if binding.schema["function"].get("strict"):
                        arguments = restore_optional_arguments(arguments, binding.original)
                    if not binding.original_validator.is_valid(arguments):
                        raise ValueError("Invalid business arguments.")
                except (ValueError, TypeError, RuntimeError, RecursionError):
                    error_type = "InvalidToolArguments"
                if error_type is None:
                    value = binding.handler(arguments)
                    if inspect.isawaitable(value):
                        if inspect.iscoroutine(value):
                            value.close()
                        raise TypeError("Awaitable tool output is not supported.")
                    raw_output = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, allow_nan=False)
                    outcome = self.outcome(value)
        except Exception as exc:
            error_type = type(exc).__name__
        if error_type is not None:
            raw_output = json.dumps({"ok": False, "error": "tool_execution_failed", "error_type": error_type})
        truncated = len(raw_output) > output_limit
        output = raw_output
        if truncated:
            suffix = "\n[tool output truncated]"
            if output_limit < len(suffix):
                suffix = "…"
            output = raw_output[:output_limit - len(suffix)] + suffix
        receipt = ToolExecution(name, tool_input, output, outcome, error_type, call_id,
                                monotonic() - started, truncated)
        return receipt, raw_output

    #判断工具返回的结果有没有明确声明成功或失败
    @staticmethod
    def outcome(value):
        if not isinstance(value, dict):
            try:
                value = json.loads(value)
            except (ValueError, TypeError):
                return "unknown"
        if isinstance(value, dict) and type(value.get("ok")) is bool:
            return "success" if value["ok"] else "failure"
        return "unknown"
