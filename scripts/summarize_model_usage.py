"""汇总 RISK_MODEL_USAGE_PATH 记录；缺失用量明确保留，不估算费用。"""
import argparse
import json
from pathlib import Path
from risk_platform.core.observability import summarize_model_usage


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--agent-id")
    parser.add_argument("--plan-id")
    parser.add_argument("--task-id")
    args = parser.parse_args()
    records = [json.loads(line) for line in args.input.read_text(encoding="utf-8").splitlines() if line.strip()]
    filters = {key: getattr(args, key) for key in ("agent_id", "plan_id", "task_id") if getattr(args, key)}
    records = [record for record in records if all(record.get(key) == value for key, value in filters.items())]
    result = json.dumps(summarize_model_usage(records), ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(result+"\n", encoding="utf-8")
    else:
        print(result)


if __name__ == "__main__":
    main()
