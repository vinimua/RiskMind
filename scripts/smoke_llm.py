"""两次真实模型探测；失败不重试，只输出允许的诊断及 token 用量。"""
import asyncio
import json
import re
import sys
from email.utils import parsedate_to_datetime
from risk_platform.core.llm import create_llm_agents
from risk_platform.core.observability import capture_model_usage, summarize_model_usage
from risk_platform.conversations.contracts import ChatDraft, ToolInvocation


def failure_diagnostic(error, stage):
    response = getattr(error, "response", None)
    headers = response.headers if response is not None else {}
    retry = headers.get("retry-after", "")
    seconds, utc = None, None
    if retry.isdecimal():
        seconds = int(retry)
    else:
        try:
            utc = parsedate_to_datetime(retry).isoformat()
        except (ValueError, TypeError):
            pass
    body = getattr(error, "body", None)
    code = (body.get("error", body).get("code") if isinstance(body, dict) and isinstance(body.get("error", body), dict) else None)
    code = str(code) if type(code) is int else code
    safe = isinstance(code, str) and bool(re.fullmatch(r"(?:[0-9]+|insufficient_quota|rate_limit_exceeded|invalid_api_key|context_length_exceeded)", code))
    return dict(stage=stage, http_status=getattr(response, "status_code", None), provider_error_code=code if safe else None,
        retry_after_seconds=seconds, retry_after_utc=utc)


def report_failure(error, stage):
    print(json.dumps(failure_diagnostic(error, stage)), file=sys.stderr)


async def run_probe(chat, stage):
    if stage == "structured_answer":
        response = await chat.decide("简短解释 PSI。", history=[], memory_index=[], read_memory=None, tool_names=())
        if not isinstance(response, ChatDraft):
            raise ValueError("Expected structured answer")
    elif stage == "native_tool_call":
        response = await chat.decide("请读取 smoke-case-001 的调查进度。", history=[], memory_index=[], read_memory=None,
            investigation_id="smoke-case-001", tool_names=("get_investigation_progress",))
        if not isinstance(response, ToolInvocation) or response.name != "get_investigation_progress":
            raise ValueError("Expected native progress call")
    else:
        raise ValueError("Unknown probe stage")
    print(stage+": PASS")


def main():
    chat = agent = None
    stage = "configuration"
    async def run():
        nonlocal chat, agent, stage
        chat, agent = create_llm_agents()
        try:
            for stage in ("structured_answer", "native_tool_call"):
                await run_probe(chat, stage)
        finally:
            agent.client.close()
            await agent.tool_model.root_async_client.close()
    with capture_model_usage() as records:
        try:
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                runner.run(run())
            return 0
        except Exception as error:
            report_failure(error, stage)
            return 1
        finally:
            print(json.dumps(summarize_model_usage(records), ensure_ascii=False))


if __name__ == "__main__":
    raise SystemExit(main())
