"""Adapt annotated Python callables to native Function Calling tools."""
import inspect
from typing import Any, get_type_hints

from pydantic import ConfigDict, create_model

from tools.base import Tool
from tools.schema import inline_model_schema, validate_parameters


#把普通的Python函数包装成符合Tool接口的工具
class FunctionTool(Tool):
    """Use annotations for schemas and Python defaults for omitted optional arguments."""

    def __init__(self, function, *, name=None, description=None, strict=False, parameters=None):
        if not callable(function) or inspect.iscoroutinefunction(function):
            raise TypeError("Function tools require a synchronous callable.")
        self._function = function
        self._model = None
        super().__init__(name if name is not None else getattr(function, "__name__", type(function).__name__),
                         description if description is not None
                         else inspect.getdoc(function) or "", strict=strict)
        #当没有手动提供参数Schema时，自动读取Python函数的参数，生成校验模型和Schema
        if parameters is None:
            signature = inspect.signature(function)
            hints = get_type_hints(function, include_extras=True)
            fields = {}
            for key, parameter in signature.parameters.items():
                if parameter.kind not in (parameter.POSITIONAL_OR_KEYWORD, parameter.KEYWORD_ONLY):
                    raise TypeError("Function tools require named parameters; *args/**kwargs are unsupported.")
                if key not in hints:
                    raise TypeError(f"Tool parameter {key!r} needs a type annotation.")
                default = ... if parameter.default is parameter.empty else parameter.default
                fields[key] = (hints[key], default)
            self._model = create_model("FunctionArguments", __config__=ConfigDict(extra="forbid"), **fields)
            parameters = inline_model_schema(self._model.model_json_schema())
        self._parameters = validate_parameters(parameters)
        if self._model is None:
            signature = inspect.signature(function)
            signature.bind(**{key: None for key in self._parameters.get("properties", {})})
            # Every schema-valid argument set must also be callable when optional keys are absent.
            signature.bind(**{key: None for key in self._parameters.get("required", [])})
        self.to_openai_schema()

    def get_parameters(self):
        return []

    def get_input_schema(self):
        return validate_parameters(self._parameters)

    def run(self, parameters: dict[str, Any]) -> Any:
        if self._model is not None:
            values = self._model.model_validate(parameters)
            parameters = {name: getattr(values, name) for name in type(values).model_fields}
        return self._function(**parameters)
