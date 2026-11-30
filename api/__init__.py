"""FastAPI + SSE 服务层，为现代 Web 工作台和外部客户端提供标准 HTTP 接口。"""
from api.run_broker import ActiveRun, RunBroker
from api.server import create_app

__all__ = ["ActiveRun", "RunBroker", "create_app"]
