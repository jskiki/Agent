"""Register tool objects and typed functions for validated JSON-object dispatch."""
import inspect
import json
import logging
import re

from tools.base import Tool
from tools.function import FunctionTool

#获取当前模块的日志记录器
logger = logging.getLogger(__name__)


class ToolRegistry:
    """One namespace for tool objects and typed functions."""

    def __init__(self):
        #工具名称：工具对象
        self._entries: dict[str, Tool] = {}

    #检查并保存工具
    def _register(self, tool: Tool):
        if not isinstance(tool.name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", tool.name):
            raise ValueError("Invalid tool name.")
        if not isinstance(tool.description, str):
            raise TypeError("Tool description must be text.")
        #拒绝run不能被调用和run是异步函数
        if not callable(tool.run) or inspect.iscoroutinefunction(tool.run):
            raise TypeError("Synchronous tools require synchronous handlers.")
        tool.to_openai_schema()
        if tool.name in self._entries:
            logger.warning("Replacing registered tool: %s", tool.name)
        self._entries[tool.name] = tool

    def register_tool(self, tool: Tool):
        if not isinstance(tool, Tool):
            raise TypeError("tool must be a Tool instance.")
        self._register(tool)

    #把普通函数包装成工具并注册
    def register_callable(self, function, *, name=None, description=None, strict=False, parameters=None):
        """Infer a schema from annotations, or accept an explicit object schema."""
        tool = FunctionTool(function, name=name, description=description,
                            strict=strict, parameters=parameters)
        self._register(tool)
        return tool

    #导出一个工具的定义
    def to_openai_schema(self, name: str):
        return self._entries[name].to_openai_schema()

    #导出全部工具的定义
    def get_openai_tools(self):
        return [self.to_openai_schema(name) for name in self._entries]

    #创建执行快照（把当前注册的工具定义和执行方法固定下来，供这一轮任务使用）
    def snapshot(self):
        """Freeze definitions and handlers for one Agent run."""
        from tools.runtime import ToolRuntime #工具执行器
        return ToolRuntime(self)

    #通过校验执行工具，接受工具名和参数，交给执行器处理
    def invoke(self, name, arguments, *, call_id=None, output_limit=12_000):
        """Validated native dispatch; return (execution receipt, complete output)."""
        if isinstance(arguments, dict):
            arguments = json.dumps(arguments, ensure_ascii=False, allow_nan=False)
        return self.snapshot().invoke(name, arguments, call_id=call_id, output_limit=output_limit)

    def get_tool(self, name):
        return self._entries.get(name)

    def list_tools(self):
        return list(self._entries)

    def unregister(self, name):
        return self._entries.pop(name, None) is not None

    def describe_tools(self):
        return "\n".join(f"- {name}: {tool.description}" for name, tool in self._entries.items())
