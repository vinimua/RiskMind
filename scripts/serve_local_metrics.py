"""Loopback HTTPS metrics service backed by immutable synthetic data."""
import argparse
import asyncio
from datetime import date, datetime, timezone
from hmac import compare_digest
import os

import uvicorn

from risk_platform.execution.metrics import build_metrics_server

WINDOW = (date(2026, 11, 1), date(2026, 12, 1))
VALUES = {"KS": 0.32, "PSI": 0.08}


class LocalMetrics:
    @staticmethod
    def check(actor, request):
        if actor != request.model_id:
            raise PermissionError("Model is outside the credential scope")
        if request.cursor is not None:
            raise ValueError("Synthetic data has no additional pages")

    async def definitions(self, actor, request):
        self.check(actor, request)
        return dict(model_id=request.model_id, data_kind="TEST", items=[
            dict(model_id=request.model_id, metric=name, version="1",
                 description=f"Synthetic {name} for local testing", groups=["all"], windows=[WINDOW])
            for name in VALUES if request.metric in (None, name)
        ])

    async def query(self, actor, request):
        self.check(actor, request)
        if (request.metric not in VALUES or request.definition_version != "1"
                or request.group_by != "all" or (request.start_date, request.end_date) != WINDOW):
            raise ValueError("Metric, definition, grouping or window is outside the test fixture")
        return dict(request=request, data_kind="TEST", status="AVAILABLE",
                    result_set_version="local-synthetic-v1", items=[
            dict(reference_id=f"{actor}-{request.metric}", model_version="synthetic-v1",
                 group="all", value=VALUES[request.metric], sample_count=1000,
                 computed_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
        ])


def make_app(primary_token, secondary_token):
    tokens = (primary_token, secondary_token)
    if any(len(token) < 24 or not token.isascii() for token in tokens) or tokens[0] == tokens[1]:
        raise ValueError("Configure two distinct ASCII test credentials of at least 24 characters")

    async def authenticate(ctx):
        request = ctx.request_context.request
        authorization = request.headers.get("Authorization", "") if request is not None else ""
        for token, model in zip(tokens, ("local-smoke-model", "local-metrics-other"), strict=True):
            if compare_digest(authorization.encode(), f"Bearer {token}".encode()):
                return model
        raise PermissionError("Invalid test credential")

    return build_metrics_server(authenticate=authenticate, source=LocalMetrics()).streamable_http_app()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--port", type=int, default=8443)
    options = parser.parse_args()
    app = make_app(os.environ["RISK_METRICS_MCP_TOKEN"], os.environ["RISK_LOCAL_METRICS_SECONDARY_TOKEN"])
    config = uvicorn.Config(app, host="127.0.0.1", port=options.port,
                            ssl_certfile=options.cert, ssl_keyfile=options.key)
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(uvicorn.Server(config).serve())


if __name__ == "__main__":
    main()
