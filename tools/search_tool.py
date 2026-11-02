from serpapi import SerpApiClient
import os
from pathlib import Path
from dotenv import load_dotenv
from typing import Any, Dict, List

from tools.base import Tool, ToolParameter

# 加载项目根目录中的 .env；在项目目录可使用 python -m tools.search_tool。
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

class SearchTool(Tool):
    """基于 SerpApi 的网页搜索工具，优先返回直接答案和知识图谱。"""

    def __init__(self):
        super().__init__(
            name="search",
            description="搜索网页获取最新信息，输入具体的搜索关键词。",
        )

    def get_parameters(self) -> List[ToolParameter]:
        return [
            ToolParameter(
                name="query",
                type="string",
                description="非空的搜索关键词字符串",
                required=True,
            )
        ]

    def run(self, parameters: Dict[str, Any]) -> str:
        """接收 query 参数字典，返回搜索内容或错误说明。"""
        if not isinstance(parameters, dict):
            return "错误:parameters 必须是包含 query 的字典。"
        query = parameters.get("query")
        if not isinstance(query, str) or not query.strip():
            return "错误:query 必须是非空字符串。"
        query = query.strip()
        print(f"🔍 正在执行 [SerpApi] 网页搜索: {query}")
        try:
            api_key = os.getenv("SERPAPI_API_KEY")
            if not api_key:
                return "错误:SERPAPI_API_KEY 未在 .env 文件中配置。"

            params = {
                "engine": "google",
                "q": query,
                "api_key": api_key,
                "gl": "cn",  # 国家代码
                "hl": "zh-cn", # 语言代码
            }
        
            client = SerpApiClient(params)
            results = client.get_dict()
        
            # 智能解析:优先寻找最直接的答案
            #answer_box_list, answer_box, knowledge_graph, organic_results这些都是SerpApi返回的结果字段，包含了不同类型的搜索结果
            if "answer_box_list" in results:
                return "\n".join(results["answer_box_list"])
            if "answer_box" in results and "answer" in results["answer_box"]:
                return results["answer_box"]["answer"]
            if "knowledge_graph" in results and "description" in results["knowledge_graph"]:
                return results["knowledge_graph"]["description"]
            if "organic_results" in results and results["organic_results"]:
                # 如果没有直接答案，则返回前三个有机结果的摘要
                snippets = [
                    f"[{i+1}] {res.get('title', '')}\n{res.get('snippet', '')}"
                    for i, res in enumerate(results["organic_results"][:3])
                ]
                return "\n\n".join(snippets)
        
            return f"对不起，没有找到关于 '{query}' 的信息。"

        except Exception as e:
            return f"搜索时发生错误: {e}"


def search_web(query: str) -> str:
    """兼容原来的字符串接口，供 ToolRegistry 和现有 Agent 调用。"""
    return SearchTool().run({"query": query})


# if __name__ == "__main__":
#     # 测试搜索功能
#     test_query = "Python 编程语言的最新发展"
#     result = search_web(test_query)
#     print(f"搜索结果:\n{result}")
