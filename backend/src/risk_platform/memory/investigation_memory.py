"""仅在规划输入超出基础预算时，从同轮正式材料提取临时摘要。"""


def compact_round(observation, tasks, source_id):
    """按观察和任务分别保留原句、顺序及重复项。"""
    round_id = tasks[0]["round_id"]
    if not source_id or any(t["round_id"] != round_id or
            t["observation_id"] != observation["observation_id"] for t in tasks):
        raise ValueError("压缩轮次与来源不一致或缺失")
    if len({t["task_id"] for t in tasks}) != len(tasks):
        raise ValueError("轮次记忆任务重复")

    def statements(row, execution_ids):
        for finding in row["findings"]:
            if any(source["execution_id"] not in execution_ids for source in finding["sources"]):
                raise ValueError("记忆引用不属于来源执行")
        return [finding["statement"] for finding in row["findings"]]

    executions = observation["execution_summaries"]
    refs = []
    for task in tasks:
        refs.append(dict(task_id=task["task_id"], status=task["status"],
                         execution_ids=list(task["execution_refs"]),
                         statements=statements(task, set(task["execution_refs"])),
                         unresolved_questions=list(task["unresolved_questions"])))
    summary = dict(statements=statements(observation, {e["execution_id"] for e in executions}),
                   status=observation["status"], action=observation["action"],
                   knowledge_scope=observation["knowledge_scope"], executions=executions)
    for field in ("error", "stop_reason"):
        if observation.get(field) is not None:
            summary[field] = observation[field]
    return dict(round_id=round_id, observation_id=observation["observation_id"], source_id=source_id,
                summary=summary, task_refs=refs, unresolved_questions=list(observation["unresolved_questions"]))
