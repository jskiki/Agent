"""Evaluate the next tool decision without invoking any tool handlers."""
from copy import deepcopy
import json

from jsonschema import Draft202012Validator

from tools.policy import build_tool_policy
from tools.registry import ToolRegistry


def validate_cases(cases, registry):
    if not isinstance(cases, list) or not cases:
        raise ValueError("Evaluation requires a nonempty case list.")
    json.dumps(cases, allow_nan=False)
    seen = set()
    for case in cases:
        if not isinstance(case, dict) or set(case) - {"id", "category", "tools", "prompt", "history", "expected"}:
            raise ValueError("Invalid evaluation case fields.")
        if not {"id", "category", "tools", "prompt", "expected"} <= case.keys():
            raise ValueError("Missing evaluation case fields.")
        if any(not isinstance(case[key], str) or not case[key].strip() for key in ("id", "category", "prompt")):
            raise ValueError("Case id, category and prompt must be nonempty strings.")
        if case["id"] in seen:
            raise ValueError("Duplicate evaluation case id.")
        seen.add(case["id"])
        names = case["tools"]
        if (not isinstance(names, list) or any(not isinstance(name, str) for name in names)
                or len(names) != len(set(names)) or set(names) - set(registry.list_tools())):
            raise ValueError("Case contains invalid or unknown tools.")
        history = case.get("history", [])
        if not isinstance(history, list):
            raise ValueError("Case history must be a list.")
        for step in history:
            if not isinstance(step, dict) or set(step) != {"name", "arguments", "result"} or step["name"] not in names:
                raise ValueError("Invalid tool history.")
            schema = registry.get_tool(step["name"]).get_input_schema()
            if not Draft202012Validator(schema).is_valid(step["arguments"]):
                raise ValueError("History arguments violate the tool schema.")
        expected = case["expected"]
        if expected is not None:
            if (not isinstance(expected, dict) or set(expected) - {"name", "arguments", "arguments_any", "max_calls", "json_content", "content_contains"}
                    or expected.get("name") not in names or not isinstance(expected.get("arguments", {}), dict)
                    or type(expected.get("json_content", False)) is not bool):
                raise ValueError("Invalid expected decision.")
            if type(expected.get("max_calls", 1)) is not int or not 1 <= expected.get("max_calls", 1) <= 3:
                raise ValueError("max_calls must be an integer between 1 and 3.")
            alternatives = expected.get("arguments_any", [{}])
            if not isinstance(alternatives, list) or not alternatives or any(not isinstance(item, dict) for item in alternatives):
                raise ValueError("arguments_any must be a nonempty list of argument subsets.")
            properties = registry.get_tool(expected["name"]).get_input_schema()["properties"]
            for subset in [expected.get("arguments", {}), *alternatives]:
                for name, value in subset.items():
                    if name not in properties or not Draft202012Validator(properties[name]).is_valid(value):
                        raise ValueError("Expected argument violates the tool schema.")
            if expected.get("json_content") and expected["name"] != "report_write":
                raise ValueError("json_content applies only to report_write.")
            if "content_contains" in expected and (expected["name"] != "report_write"
                    or not isinstance(expected["content_contains"], list)
                    or not expected["content_contains"]
                    or any(not isinstance(part, str) or not part for part in expected["content_contains"])):
                raise ValueError("content_contains requires nonempty report text fragments.")


def _subset(expected, actual):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(key in actual and _subset(value, actual[key])
                                                for key, value in expected.items())
    # Prevent Python's True == 1 from satisfying an argument expectation.
    return type(expected) is type(actual) and expected == actual


def _matches_arguments(arguments, expected, tool):
    if not isinstance(arguments, dict):
        return False
    defaults = {parameter.name: parameter.default for parameter in tool.get_parameters()
                if not parameter.required and parameter.default is not None}
    normalized = {**defaults, **arguments}
    match = _subset(expected.get("arguments", {}), normalized)
    match &= any(_subset(subset, normalized) for subset in expected.get("arguments_any", [{}]))
    if expected.get("content_contains"):
        content = arguments.get("content")
        match &= isinstance(content, str) and all(part in content for part in expected["content_contains"])
    if match and expected.get("json_content"):
        try:
            # Reuse the strict tool argument parser to reject duplicate keys and nonfinite JSON.
            from llms import ToolCall
            payload = arguments.get("content")
            if not isinstance(payload, str):
                return False
            wrapped = ToolCall("json", "json", '{"value":' + payload + "}").parse_arguments()
            match = set(wrapped) == {"value"}
        except (ValueError, TypeError, RuntimeError):
            match = False
    return bool(match)


def _score(response, case, registry):
    expected, calls = case["expected"], response.tool_calls
    names = [call.name for call in calls]
    selection = (1 <= len(names) <= expected.get("max_calls", 1) and all(name == expected["name"] for name in names)
                 if expected else not names)
    valid = response.finish_reason == ("tool_calls" if calls else "stop")
    if not calls:
        valid &= bool((response.content or "").strip() or response.refusal)
    valid &= not (calls and response.refusal)
    parsed = []
    for call in calls:
        try:
            arguments = call.parse_arguments()
            tool = registry.get_tool(call.name) if call.name in case["tools"] else None
            if tool is None or not Draft202012Validator(tool.get_input_schema()).is_valid(arguments):
                valid = False
            parsed.append(arguments)
        except (ValueError, TypeError, RuntimeError):
            parsed.append(None)
            valid = False
    match = selection and (expected is None or all(_matches_arguments(arguments, expected,
        registry.get_tool(expected["name"])) for arguments in parsed))
    return {"selected_tools": names, "selection_correct": selection, "arguments_valid": bool(valid),
            "arguments_match": bool(match), "correct": bool(selection and valid and match)}


def evaluate_tool_selection(model, cases, registry, *, disable_thinking=False):
    """One model request per case; supplied history is synthetic and never executed."""
    validate_cases(cases, registry)
    if type(disable_thinking) is not bool:
        raise ValueError("disable_thinking must be boolean.")
    details, categories = [], {}
    for case in cases:
        active = ToolRegistry()
        for name in case["tools"]:
            active.register_tool(registry.get_tool(name))
        messages = [{"role": "system", "content": "你是项目助手。\n" + build_tool_policy(active)},
                    {"role": "user", "content": case["prompt"]}]
        for index, step in enumerate(case.get("history", [])):
            call_id = f"call_eval_{index:024d}"
            messages.extend([
                {"role": "assistant", "content": "", "tool_calls": [{"id": call_id, "type": "function",
                 "function": {"name": step["name"], "arguments": json.dumps(step["arguments"], ensure_ascii=False)}}]},
                {"role": "tool", "tool_call_id": call_id, "content": json.dumps(step["result"], ensure_ascii=False)},
            ])
        row = {"id": case["id"], "category": case["category"], "expected": deepcopy(case["expected"])}
        options = {"tools": active.get_openai_tools(), "tool_choice": "auto"} if active.list_tools() else {}
        if disable_thinking:
            options["extra_body"] = {"thinking": {"type": "disabled"}}
        try:
            response = model.complete(messages, **options)
            row.update(_score(response, case, active), error_type=None)
            row["response"] = response.to_message(include_reasoning=False)
        except Exception as exc:
            row.update(selected_tools=[], selection_correct=False, arguments_valid=False,
                       arguments_match=False, correct=False, error_type=type(exc).__name__,
                       status_code=getattr(exc, "status_code", None))
        details.append(row)
        category = categories.setdefault(case["category"], {"cases": 0, "correct": 0})
        category["cases"] += 1
        category["correct"] += int(row["correct"])
    count = len(details)
    return {"cases": count, "correct": sum(row["correct"] for row in details),
            "accuracy": sum(row["correct"] for row in details) / count,
            "selection_accuracy": sum(row["selection_correct"] for row in details) / count,
            "invalid_argument_cases": sum(not row["arguments_valid"] for row in details if row["error_type"] is None),
            "proposed_tool_calls": sum(len(row["selected_tools"]) for row in details),
            "cases_with_errors": sum(row["error_type"] is not None for row in details),
            "categories": categories, "details": details}
