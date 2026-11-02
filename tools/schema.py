"""Self-contained function schemas and optional provider-side strict mode."""
from copy import deepcopy

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

#展开本地引用Pydantic 生成复杂参数定义时，可能将公共结构放进 $defs，再通过 $ref 引用，这个函数会把引用内容直接放回使用位置
def inline_model_schema(schema: dict) -> dict:
    """Inline local Pydantic definitions; reject recursive and external references."""
    root = deepcopy(schema)

    def expand(node, trail=()):
        if isinstance(node, list):
            return [expand(item, trail) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            reference = node["$ref"]
            if not reference.startswith("#/$defs/") or reference in trail:
                raise ValueError("Function schemas require non-recursive local definitions.")
            target = root
            for part in reference[2:].split("/"):
                target = target[part.replace("~1", "/").replace("~0", "~")]
            resolved = expand(target, (*trail, reference))
            resolved.update(expand({k: v for k, v in node.items() if k != "$ref"}, trail))
            return resolved
        result = {}
        for key, value in node.items():
            if key in ("$defs", "title", "default"):
                continue
            if key in ("properties", "patternProperties", "dependentSchemas"):
                result[key] = {name: expand(child, trail) for name, child in value.items()}
            elif key in ("items", "additionalProperties", "contains", "not", "if", "then", "else",
                         "anyOf", "oneOf", "allOf", "prefixItems"):
                result[key] = expand(value, trail)
            else:
                result[key] = deepcopy(value)
        return result

    return expand(root)

#检查参数规则本身"这份工具参数定义是否合规" 1.要求最外层声明为对象,2.拒绝残留引用,3.禁止顶层多传字段，并检查 Schema 语法
def validate_parameters(schema: dict) -> dict:
    """Validate without fetching remote schemas, and close the root argument object."""
    def no_references(node):
        if isinstance(node, dict):
            if "$ref" in node or "$dynamicRef" in node:
                raise ValueError("Tool schemas must be self-contained; references are not supported.")
            for value in node.values():
                no_references(value)
        elif isinstance(node, list):
            for value in node:
                no_references(value)

    result = deepcopy(schema)
    if not isinstance(result, dict) or result.get("type") != "object":
        raise ValueError("Tool parameters must declare an object schema.")
    no_references(result)
    result["additionalProperties"] = False
    try:
        Draft202012Validator.check_schema(result)
    except SchemaError as exc:
        raise ValueError("Invalid tool parameter schema.") from exc
    return result

#将“可省略字段”转换成“字段必须出现，但允许用 null 表示省略”
def strict_parameters(schema: dict) -> dict:
    """Convert optional fields to required nullable fields, without closing free-form maps."""
    def convert(node):
        result = deepcopy(node)
        supported = {"type", "properties", "required", "additionalProperties", "items", "enum", "const",
                     "anyOf", "description", "title", "default", "minimum", "maximum", "exclusiveMinimum",
                     "exclusiveMaximum", "multipleOf", "minItems", "maxItems", "minLength", "maxLength",
                     "pattern", "format"}
        if result.keys() - supported:
            raise ValueError("This schema requires non-strict function calling.")
        if not ("type" in result or "anyOf" in result):
            raise ValueError("Strict mode requires an explicit type for every field.")
        if isinstance(result.get("type"), list) and "object" in result["type"]:
            raise ValueError("Use anyOf for nullable objects in strict mode.")
        if "const" in result:
            result["enum"] = [result.pop("const")]
        result.pop("default", None)
        if result.get("type") == "object":
            if result.get("additionalProperties", True) is not False:
                raise ValueError("Strict mode requires closed objects; free-form maps are unsupported.")
            required = set(result.get("required", []))
            properties = {}
            for name, child in result.get("properties", {}).items():
                value = convert(child)
                if name not in required and not Draft202012Validator(value).is_valid(None):
                    value = {"anyOf": [value, {"type": "null"}]}
                properties[name] = value
            result.update(properties=properties, required=list(properties), additionalProperties=False)
        if isinstance(result.get("items"), dict):
            result["items"] = convert(result["items"])
        if "anyOf" in result:
            result["anyOf"] = [convert(child) for child in result["anyOf"]]
        return result

    return convert(validate_parameters(schema))

#还原实际参数，处理严格模式带来的null占位
def restore_optional_arguments(value, schema):
    """Remove strict-mode null placeholders only where the original field disallowed null."""
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        result = {}
        for name, item in value.items():
            child = properties.get(name, {})
            if (item is None and name not in required
                    and not Draft202012Validator(child).is_valid(None)):
                continue
            result[name] = restore_optional_arguments(item, child)
        value = result
    elif isinstance(value, list) and isinstance(schema.get("items"), dict):
        value = [restore_optional_arguments(item, schema["items"]) for item in value]
    for child in schema.get("anyOf", []):
        candidate = restore_optional_arguments(value, child)
        if Draft202012Validator(child).is_valid(candidate):
            return candidate
    return value
