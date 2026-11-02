"""Agent 对话历史的消息结构。"""
from typing import Optional, Dict, Any, Literal
from datetime import datetime
from pydantic import BaseModel, Field, StrictStr

# 定义消息角色的类型，限制其取值
MessageRole = Literal["user", "assistant", "system", "tool"]#类型标注工具，MessageRole的值只能是"user"、"assistant"、"system"或"tool"，用于区分消息的来源和用途

class Message(BaseModel):
    """消息类"""
    
    content: str
    role: MessageRole
    timestamp: datetime = None #时间戳
    metadata: Optional[Dict[str, Any]] = None #附加信息
    reasoning_content: Optional[StrictStr] = Field(default=None, exclude=True, repr=False)
    
    def __init__(self, content: str, role: MessageRole, **kwargs):
        super().__init__(
            content=content,
            role=role,
            timestamp=kwargs.get('timestamp', datetime.now()),
            metadata=kwargs.get('metadata', {}),
            reasoning_content=kwargs.get('reasoning_content'),
        )
    
    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式（OpenAI API格式）"""
        message = {
            "role": self.role,
            "content": self.content
        }
        if self.role == "assistant" and self.reasoning_content is not None:
            message["reasoning_content"] = self.reasoning_content
        return message
    
    def __str__(self) -> str:
        return f"[{self.role}] {self.content}"
