"""显式本地模式启动器；Windows 使用支持异步数据库的 Selector 循环。"""
import asyncio
import uvicorn


def main():
    config = uvicorn.Config("risk_platform.web_app:create_web_app", host="127.0.0.1", port=8000, factory=True)
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(uvicorn.Server(config).serve())


if __name__ == "__main__":
    main()
