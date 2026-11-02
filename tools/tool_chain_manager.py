from typing import List, Dict, Any
from tools.registry import ToolRegistry
import asyncio
import concurrent.futures#高层并发执行接口，用统一的方式把任务丢进“线程池”或“进程池”里跑

class ToolChain:
    """工具链 - 支持多个工具的顺序执行"""

    def __init__(self, name: str, description: str):
        self.name = name
        self.description = description
        self.steps: List[Dict[str, Any]] = []#调用步骤

    def add_step(self, tool_name: str, parameters: Dict[str, Any], output_key: str = None):
        """
        添加工具执行步骤

        Args:
            tool_name: 工具名称
            parameters: 参数字典，字符串值支持变量替换
            output_key: 输出结果的键名，用于后续步骤引用
        """
        self.steps.append({
            "tool_name": tool_name,
            "parameters": parameters,#一段预先写好的输入，留出其中占位符，执行时再用实际上数据填充进去
            "output_key": output_key or f"step_{len(self.steps)}_result"
        })

    def execute(self, registry: ToolRegistry, initial_input: str, context: Dict[str, Any] = None) -> str:
        """执行工具链"""
        context = context or {}
        context["input"] = initial_input

        print(f"🔗 开始执行工具链: {self.name}")

        for i, step in enumerate(self.steps, 1):
            tool_name = step["tool_name"]
            parameters = step["parameters"]
            output_key = step["output_key"]

            # 替换模板中的变量
            try:
                tool_input = {name: value.format(**context) if isinstance(value, str) else value
                              for name, value in parameters.items()}#**contex的作用是把字典展开成关键字参数
            except KeyError as e:
                return f"❌ 工具链执行失败:模板变量 {e} 未找到"

            print(f"  步骤 {i}: 使用 {tool_name} 处理 '{str(tool_input)[:50]}...'")

            # 执行工具
            receipt, result = registry.invoke(tool_name, tool_input)
            if receipt.outcome == "failure":
                return result
            context[output_key] = result

            print(f"  ✅ 步骤 {i} 完成，结果长度: {len(result)} 字符")

        # 返回最后一步的结果
        final_result = context[self.steps[-1]["output_key"]]
        print(f"🎉 工具链 '{self.name}' 执行完成")
        return final_result

class ToolChainManager:
    """工具链管理器"""

    def __init__(self, registry: ToolRegistry):
        self.registry = registry
        self.chains: Dict[str, ToolChain] = {}

    def register_chain(self, chain: ToolChain):
        """注册工具链"""
        self.chains[chain.name] = chain
        print(f"✅ 工具链 '{chain.name}' 已注册")

    def execute_chain(self, chain_name: str, input_data: str, context: Dict[str, Any] = None) -> str:
        """执行指定的工具链"""
        if chain_name not in self.chains:
            return f"❌ 工具链 '{chain_name}' 不存在"

        chain = self.chains[chain_name]
        return chain.execute(self.registry, input_data, context)

    def list_chains(self) -> List[str]:
        """列出所有工具链"""
        return list(self.chains.keys())#获取字典中所有的键（key），key：value

# 使用示例
def create_research_chain() -> ToolChain:
    """创建搜索、计算示例；调用 execute 时须在 context 中提供 expression。"""
    chain = ToolChain(
        name="research_and_calculate",
        description="搜索信息并进行相关计算"
    )

    # 步骤1:搜索信息
    chain.add_step(
        tool_name="search",
        parameters={"query": "{input}"},
        output_key="search_result"
    )

    # 步骤2:计算调用方在 context 中明确提供的数学表达式
    chain.add_step(
        tool_name="calculator",
        parameters={"expression": "{expression}"},
        output_key="calculation_result"
    )

    return chain


class AsyncToolExecutor:
    """异步工具执行器"""

    def __init__(self, registry: ToolRegistry, max_workers: int = 4):
        self.registry = registry
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)

    async def execute_tool_async(self, tool_name: str, arguments: Dict[str, Any]) -> str:
        """异步执行单个工具"""
        loop = asyncio.get_event_loop()#获取事件循环，在一个任务等待时安排其他任务运行,这并不是线程，这是用于安排线程工作的

        def _execute():#把同步调用工具包装起来
            return self.registry.invoke(tool_name, arguments)[1]

        result = await loop.run_in_executor(self.executor, _execute)#把 _execute 提交给线程池，工作线程运行同步工具，当前协程通过 await 等待结果，事件循环可以继续处理其他任务，工具完成后，当前协程恢复并返回结果
        return result

    async def execute_tools_parallel(self, tasks: List[Dict[str, Any]]) -> List[str]:
        """并行执行多个工具"""
        print(f"🚀 开始并行执行 {len(tasks)} 个工具任务")

        # 创建异步任务
        async_tasks = []
        for task in tasks:
            tool_name = task["tool_name"]
            arguments = task["arguments"]
            async_task = self.execute_tool_async(tool_name, arguments)#async_task在携程未执行完时是一个携程对象
            async_tasks.append(async_task)

        # 等待所有任务完成
        results = await asyncio.gather(*async_tasks)#asyncio.gather(...)：调度这些协程，让它们并发运行，执行完之后，result就是所有携程返回值执行的列表

        print(f"✅ 所有工具任务执行完成")
        return results

    def __del__(self):
        """清理资源"""
        if hasattr(self, 'executor'):#检查对象是否已有executor属性
            self.executor.shutdown(wait=True)#shutdown(wait=True)：关闭线程池，并等待已经提交的任务完成



