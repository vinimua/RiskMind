"""从本任务的已提交进度组装本次模型输入。"""
import json


def project_memory(messages, assignment, key):
    view = list(messages)
    analyses, questions = {}, {}
    for i in range(assignment + 1, len(view)):
        msg = view[i]
        role = msg.get("role") if isinstance(msg, dict) else msg.type
        if role not in ("ai", "assistant"):
            continue
        calls = msg.get("tool_calls") if isinstance(msg, dict) else msg.tool_calls
        content = msg.get("content") if isinstance(msg, dict) else msg.content
        if not calls or not isinstance(content, str) or key not in content:
            continue
        try:
            data = json.loads(content)
        except ValueError:
            continue
        if not isinstance(data, dict) or not isinstance(data.get(key), dict):
            continue
        progress = data.pop(key)
        for f in progress.get("analyses", []):
            identity = (f["statement"], tuple(sorted((s["execution_id"], s["reference_id"]) for s in f["sources"])))
            if identity not in analyses:
                analyses[identity] = dict(id=f"A{len(analyses)+1}", **f)
        for q in progress.get("unresolved_questions", []):
            questions.setdefault(q, [f"Q{len(questions)+1}", True])[1] = True
        closed = set(progress.get("resolved_question_ids", []))
        for info in questions.values():
            if info[0] in closed:
                info[1] = False
        content = json.dumps(data, ensure_ascii=False) if data else ""
        view[i] = dict(msg, content=content) if isinstance(msg, dict) else msg.model_copy(update={"content":content})
    active_questions = [dict(id=identity, question=q)
                        for q, (identity, active) in questions.items() if active]
    if analyses or active_questions:
        msg = view[assignment]
        payload = json.loads(msg["content"] if isinstance(msg, dict) else msg.content)
        payload["working_memory"] = dict(analyses=list(analyses.values()),
                                         unresolved_questions=active_questions)
        content = json.dumps(payload, ensure_ascii=False)
        view[assignment] = dict(msg, content=content) if isinstance(msg, dict) else msg.model_copy(update={"content":content})
    return view
