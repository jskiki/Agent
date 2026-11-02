"""工具基类与工具参数定义。"""

from abc import ABC, abstractmethod
from copy import deepcopy
from typing import Any, Dict, List

from pydantic import BaseModel
from tools.schema import strict_parameters, validate_parameters


class ToolParameter(BaseModel):
    """声明工具参数；复杂对象、数组和约束可用 json_schema 描述。"""

    #参数名称
    name: str
    #参数类型
    type: str
    #参数说明，帮模型理解如何填写
    description: str
    #是否必填
    required: bool = True
    #默认值的说明
    default: Any = None
    #允许取值列表
    enum: list[Any] | None = None
    #数组中每个元素的格式
    items: dict[str, Any] | None = None
    #自定义参数结构，用于表达复杂对象或者约束
    json_schema: dict[str, Any] | None = None

    #把参数转换为json_scheam字典
    def to_schema(self) -> dict[str, Any]:
        result: dict[str, Any] = deepcopy(self.json_schema) if self.json_schema is not None else {"type": self.type}
        result.setdefault("description", self.description)
        if self.default is not None:
            result["description"] += f" (默认: {self.default})"
        if self.enum is not None:
            result["enum"] = deepcopy(self.enum)
        if self.type == "array":
            result.setdefault("items", deepcopy(self.items) if self.items is not None else {"type": "string"})
        return result


class Tool(ABC):
    """工具统一接口，由具体工具实现执行逻辑和参数定义。"""

    def __init__(self, name: str, description: str, *, strict: bool = False):
        self.name = name #工具名
        self.description = description #描述
        self.strict = strict #导出工具定义时，默认是否启用严格模式

    @abstractmethod
    def run(self, parameters: Dict[str, Any]) -> Any:
        """执行工具。"""
        pass

    @abstractmethod
    def get_parameters(self) -> List[ToolParameter]:
        """获取工具参数定义。"""
        pass

    #把参数列表组装成完整结构
    def get_input_schema(self) -> Dict[str, Any]:
        """业务参数契约；不依赖模型服务商的严格模式。"""
        properties = {}
        required = []
        for param in self.get_parameters():
            if param.name in properties:
                raise ValueError("Duplicate tool parameter names.")
            properties[param.name] = param.to_schema()
            if param.required:
                required.append(param.name)
        return validate_parameters({"type": "object", "properties": properties, "required": required})

    #导出完整工具定义
    def to_openai_schema(self, *, strict: bool | None = None) -> Dict[str, Any]:
        """导出 Chat Completions function 定义；严格模式按工具显式启用。"""
        enabled = self.strict if strict is None else strict
        if type(enabled) is not bool:
            raise TypeError("strict must be a boolean.")
        parameters = self.get_input_schema()
        definition = {"name": self.name, "description": self.description,
                      "parameters": strict_parameters(parameters) if enabled else parameters}
        if enabled:
            definition["strict"] = True
        return {"type": "function", "function": definition}
