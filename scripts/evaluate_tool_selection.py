"""Validate selection cases offline; --live measures a model without executing tools."""
import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path

from infrastructure.shell_executor import ShellExecutor
from infrastructure.storage.report_store import ReportStore
from infrastructure.storage.sqlite_store import SQLiteStore
from llms import LLMClient
from memory.manager import MemoryManager
from memory.repository import MemoryRepository
from memory.types.episodic import EpisodicMemory
from memory.types.semantic import SemanticMemory
from memory.types.working import WorkingMemory
from rag import RAGRepository
from tools.document_tool import register_document_tools
from tools.evaluation import evaluate_tool_selection, validate_cases
from tools.memory_tool import MemoryTool
from tools.policy import build_tool_policy
from tools.registry import ToolRegistry
from tools.report_tool import ReportWriteTool
from tools.shell_tool import ShellTool


@contextmanager
def evaluation_registry():
    """Real tool definitions, isolated in-memory repositories, no handlers invoked."""
    with SQLiteStore(":memory:") as store:
        manager = MemoryManager("tool-eval", "tool-eval", WorkingMemory(),
            EpisodicMemory(MemoryRepository(store, memory_type="episodic")),
            SemanticMemory(MemoryRepository(store, memory_type="semantic")))
        registry = ToolRegistry()
        registry.register_tool(MemoryTool(manager))
        registry.register_tool(ReportWriteTool(ReportStore(user_id="tool-eval", session_id="tool-eval")))
        registry.register_tool(ShellTool(ShellExecutor()))
        register_document_tools(registry, RAGRepository(store), user_id="tool-eval")
        yield registry


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True, help="工具选择评估案例 JSON 文件路径")
    parser.add_argument("--live", action="store_true", help="调用配置的真实模型；不会执行模型选择的工具")
    parser.add_argument("--disable-thinking", action="store_true",
                        help="显式关闭 DeepSeek 思考模式，以评测不含真实推理字段的模拟工具历史")
    parser.add_argument("--limit", type=int, default=None, help="仅评估前 N 个案例，限制真实模型请求次数")
    parser.add_argument("--output", type=Path, help="保存完整 JSON 评测报告")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit 必须为正整数")
    if args.disable_thinking and not args.live:
        parser.error("--disable-thinking 需要 --live")
    try:
        cases = json.loads(args.dataset.read_text(encoding="utf-8"))
        with evaluation_registry() as registry:
            validate_cases(cases, registry)
            cases = cases[:args.limit] if args.limit is not None else cases
            definitions = {"policy": build_tool_policy(registry), "tools": registry.get_openai_tools()}
            result = {"mode": "live" if args.live else "validation", "cases": len(cases),
                      "dataset_sha256": hashlib.sha256(json.dumps(cases, ensure_ascii=False,
                          sort_keys=True).encode()).hexdigest(),
                      "definitions_sha256": hashlib.sha256(json.dumps(definitions, ensure_ascii=False,
                          sort_keys=True).encode()).hexdigest(), "tools_executed": False}
            if args.live:
                with LLMClient.from_env(timeout=30, max_retries=0, max_tokens=1024) as model:
                    if args.disable_thinking and model.config.provider != "deepseek":
                        raise ValueError("--disable-thinking is supported only for DeepSeek.")
                    result["model"] = model.config.model
                    result["thinking"] = "disabled" if args.disable_thinking else "provider_default"
                    result.update(evaluate_tool_selection(model, cases, registry, disable_thinking=args.disable_thinking))
                result["status"] = "completed" if not result["cases_with_errors"] else "has_errors"
            else:
                result.update(status="validated", message="仅验证案例与参数契约；未测量模型工具选择准确率。")
    except (OSError, ValueError, RuntimeError) as exc:
        # Configuration and provider exceptions can contain private request details.
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__}))
        return 1
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key != "details"}, ensure_ascii=False))
    return int(result.get("cases_with_errors", 0) > 0 or (args.live and result["accuracy"] < 1))


if __name__ == "__main__":
    raise SystemExit(main())
