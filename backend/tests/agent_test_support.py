"""测试共用的当前执行者定义，不提供生产兼容入口。"""

def knowledge_definition():
    from risk_platform.agents.subagents import AgentDefinition
    return AgentDefinition(name="knowledge", description="查询知识", tools=("knowledge_search",), model="inherit",
        max_model_calls=5, max_tool_calls=4, max_tokens=20000, timeout_seconds=30, system_prompt="调查指定任务")


class SingleToolModel:
    """当前 Agent 工具循环的固定响应替身，真实持久化由集成测试负责。"""
    def __init__(self, name, arguments, events):
        self.name, self.arguments, self.events = name, arguments, events
    def bind(self, **options):
        return self
    def bind_tools(self, tools, **options):
        return self
    async def ainvoke(self, messages, **options):
        import json
        from langchain_core.messages import AIMessage
        if any(m.type == "tool" for m in messages):
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=dict(status="COMPLETED", findings=[], unresolved_questions=[], stop_reason="完成"))], response_metadata={"finish_reason":"tool_calls"})
        self.events.append("query")
        arguments = self.arguments.model_dump(mode="json") if hasattr(self.arguments, "model_dump") else self.arguments
        return AIMessage(content="", tool_calls=[dict(id="read",name=self.name,args=arguments)], response_metadata={"finish_reason":"tool_calls"})
