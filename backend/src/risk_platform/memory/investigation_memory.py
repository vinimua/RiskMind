"""规划与综合观察共用正式轮次和任务定位；正文按消费者和预算选择。"""


def round_index(observation, tasks, source_id):
    if not tasks:
        raise ValueError("历史观察缺少正式任务")
    round_id = tasks[0]["round_id"]
    if not source_id or any(t["round_id"] != round_id or
            t["observation_id"] != observation["observation_id"] for t in tasks):
        raise ValueError("压缩轮次与来源不一致或缺失")
    if len({t["task_id"] for t in tasks}) != len(tasks):
        raise ValueError("轮次记忆任务重复")

    return dict(round_id=round_id, observation_id=observation["observation_id"], source_id=source_id,
                task_refs=[dict(task_id=t["task_id"], status=t["status"],
                                execution_ids=list(t["execution_refs"])) for t in tasks])


def compact_round(observation, tasks, source_id, *, earlier_ids=()):
    """按观察和任务分别保留原句、顺序及重复项。"""
    index = round_index(observation, tasks, source_id)

    def statements(row, execution_ids):
        for finding in row["findings"]:
            if any(source["execution_id"] not in execution_ids for source in finding["sources"]):
                raise ValueError("记忆引用不属于来源执行")
        return [finding["statement"] for finding in row["findings"]]

    executions = observation["execution_summaries"]
    for ref, task in zip(index["task_refs"], tasks, strict=True):
        ref.update(statements=statements(task, set(task["execution_refs"])),
                   unresolved_questions=list(task["unresolved_questions"]))
    summary = dict(statements=statements(observation, {e["execution_id"] for e in executions} | set(earlier_ids)),
                   status=observation["status"], action=observation["action"],
                   knowledge_scope=observation["knowledge_scope"], executions=executions)
    for field in ("error", "stop_reason"):
        if observation.get(field) is not None:
            summary[field] = observation[field]
    return index | dict(summary=summary, unresolved_questions=list(observation["unresolved_questions"]))
