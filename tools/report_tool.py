"""把模型写好的报告交给存储层保存"""
from dataclasses import asdict
import json

from infrastructure.storage.report_store import ReportInputError, ReportStorageError, ReportStore
from tools.base import Tool, ToolParameter


REPORT_POLICY = (
    "报告只有工具返回 ok=true、status=saved 才能声称保存成功。"
    "若本轮或上文工具结果已包含用户要求写入报告的关键依据与来源信息，直接整理正文并调用 report_write 导出，无需重复检索。"
    "报告正文由你根据实际信息整理，format 为 markdown、txt 或 json，filename 只能是文件名，不能含目录。"
    "JSON 报告的 content 传合法 JSON 文本。依据文档生成报告时，将实际文件来源、版本和行号写入报告，"
    "不能只留下脱离本轮对话后无法理解的引用编号。不要声称工具替你核验了报告中的事实。"
    "保存后告知返回的实际文件路径；工具失败时如实说明，不能编造路径或保存状态。"
)



class ReportWriteTool(Tool):
    def __init__(self, store: ReportStore, *, strict=False, prepare_content=None):
        #设置工具名称，描述和严格模式
        super().__init__("report_write", "将正式报告实际导出为 UTF-8 Markdown、TXT 或 JSON 文件。"
                         "适合用户要求保存分析结果；不用于修改源码、覆盖指定文件或保存长期偏好。"
                         "用户和会话、保存目录由应用绑定。filename 仅含文件名，可省略扩展名；"
                         "format=markdown/txt/json；content 为完整文本，JSON 格式需传合法 JSON 文本。"
                         "同名报告会生成带唯一 ID 的新文件，不覆盖。成功后返回真实路径、字节数和 SHA-256。",
                         strict=strict)
        #存储服务
        self.store = store
        self.prepare_content = prepare_content

    #定义模型所需要提供的参数
    def get_parameters(self):
        return [ToolParameter(name="filename", type="string", description="报告文件名，可带匹配的 .md/.txt/.json 扩展名",
                              json_schema={"type": "string", "minLength": 1, "maxLength": 100}),
                ToolParameter(name="format", type="string", description="报告文件格式", enum=["markdown", "txt", "json"]),
                ToolParameter(name="content", type="string", description="完整报告内容；JSON 文件传 JSON 文本字符串",
                              json_schema={"type": "string", "minLength": 1,
                                           "maxLength": self.store.max_file_bytes})]
    #执行：检查参数->调用存储层->根据结果反馈
    def run(self, parameters):
        if not isinstance(parameters, dict) or set(parameters) != {"filename", "format", "content"}:
            return {"ok": False, "error": "invalid_parameters", "message": "filename, format and content are required"}
        try:
            prepared = dict(parameters)
            if self.prepare_content is not None:
                prepared["content"] = self.prepare_content(**prepared)
            saved = self.store.save(**prepared)
        except ReportInputError as exc:
            return {"ok": False, "error": "invalid_parameters", "message": str(exc)}
        except ReportStorageError:
            return {"ok": False, "error": "report_storage_error", "message": "报告未能保存，请检查输出目录和存储状态。"}
        return {"ok": True, "result": asdict(saved)}


#从执行记录中筛选出成功保存的报告，提取成功保存报告的收据信息
def saved_reports(observations):
    """Only intact successful tool feedback can announce a saved report in the application."""
    reports = []
    for observation in observations:
        if observation.tool_name != "report_write" or observation.truncated:
            continue
        try:
            data = json.loads(observation.output)
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict) or data.get("ok") is not True:
            continue
        result = data.get("result")
        if isinstance(result, dict) and result.get("status") == "saved":
            reports.append(dict(result))
    return reports
