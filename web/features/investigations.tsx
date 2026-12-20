"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { errorText, request } from "./api";

type Delegation = {
  delegation_id: string; investigation_id: string; status: string;
  cancel_requested: boolean; error: string | null;
  message?: { report_id: string; answer: string; sources: string[] };
};
type Task = { plan_id: string; task_id: string; agent_name: string; status: string; stop_reason: string | null };
const labels: Record<string, string> = {
  RUN: "已提交后台，等待领取或正在调查", REPORT: "调查执行已返回，正在生成回报",
  DONE: "回报已保存，请结合任务状态与证据阅读", FAILED: "调查执行失败",
  REPORT_FAILED: "调查回报生成失败", WAITING_APPROVAL: "等待操作审批",
  WAITING_VERIFICATION: "等待核实操作结果", CANCELLED: "后续工作已取消",
};

export function ConversationInvestigations({ conversationId, refresh, handleError, onFollowup, followupDisabled, followupCase }: {
  conversationId: string; refresh: number; handleError: (error: unknown) => void;
  onFollowup: (caseId: string) => void; followupDisabled: boolean;
  followupCase: string | null;
}) {
  const [works, setWorks] = useState<Delegation[]>([]);
  const [tasks, setTasks] = useState<Record<string, Task[]>>({});
  const [error, setError] = useState("");
  const [version, setVersion] = useState(0);
  const [acting, setActing] = useState(false);

  useEffect(() => {
    let current = true;
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const rows: Delegation[] = [];
        let after = "";
        do {
          const page = await request<Delegation[]>(`chat/conversations/${encodeURIComponent(conversationId)}/delegations?limit=100&after_id=${encodeURIComponent(after)}`);
          if (!current) return;
          rows.push(...page);
          if (page.length < 100) break;
          after = page[page.length - 1].delegation_id;
        } while (current);
        const states = await Promise.all([...new Set(rows.map(row => row.investigation_id))].map(async id =>
          [id, await request<Task[]>(`investigations/${encodeURIComponent(id)}/tasks`)] as const));
        if (!current) return;
        setWorks(rows); setTasks(Object.fromEntries(states)); setError("");
        if (rows.some(row => ["RUN", "REPORT", "WAITING_APPROVAL", "WAITING_VERIFICATION"].includes(row.status))) {
          timer = setTimeout(load, 3000);
        }
      } catch (failure) {
        if (current) { setWorks([]); setTasks({}); setError(errorText(failure)); handleError(failure); }
      }
    }
    void load();
    return () => { current = false; clearTimeout(timer); };
  }, [conversationId, refresh, version, handleError]);

  async function act(path: string) {
    if (acting) return;
    setActing(true); setError("");
    try { await request(path, {}); setVersion(value => value + 1); }
    catch (failure) { setError(errorText(failure)); handleError(failure); }
    finally { setActing(false); }
  }

  return <section className="detail-body" aria-label="会话调查与回报">
    {Boolean(works.length || error) && <h3>会话调查与回报</h3>}
    {error && <p role="alert">{error}</p>}
    {Boolean(works.length || error) && <button className="secondary" type="button" onClick={() => setVersion(value => value + 1)}>刷新调查状态</button>}
    {works.map(work => <article className="exchange" key={work.delegation_id}>
      <h4><Link href={"/investigations/" + encodeURIComponent(work.investigation_id)}>查看案件 {work.investigation_id}</Link></h4>
      <p role="status">{labels[work.status] ?? work.status}{work.cancel_requested && " · 已请求取消后续工作"}</p>
      {work.error && <p>执行错误：{work.error}</p>}
      {(tasks[work.investigation_id] ?? []).map(task => <p key={task.plan_id + ":" + task.task_id}>
        {task.agent_name} · {task.status}{task.stop_reason && " · " + task.stop_reason}
      </p>)}
      {work.message && <div className="answer">
        <button className="secondary" type="button" disabled={followupDisabled}
          aria-pressed={followupCase === work.investigation_id} onClick={() => onFollowup(work.investigation_id)}>
          {followupCase === work.investigation_id ? "已选中此回报" : "追问此回报"}
        </button>
        <p>{work.message.answer}</p>
        <details><summary>正式来源（{work.message.sources.length}）</summary><ul>{work.message.sources.map(id => <li key={id}>{id}</li>)}</ul></details>
      </div>}
      {["RUN", "WAITING_APPROVAL", "WAITING_VERIFICATION"].includes(work.status) && <button className="secondary" type="button" disabled={acting || work.cancel_requested} onClick={() => act(`chat/delegations/${encodeURIComponent(work.delegation_id)}/cancel`)}>请求取消后续工作</button>}
      {work.status === "REPORT_FAILED" && <button className="secondary" type="button" disabled={acting} onClick={() => act(`chat/delegations/${encodeURIComponent(work.delegation_id)}/retry-report`)}>仅重试生成回报</button>}
      {work.status === "FAILED" && <button className="secondary" type="button" disabled={acting} onClick={() => act(`investigations/${encodeURIComponent(work.investigation_id)}/resume`)}>恢复已有调查</button>}
    </article>)}
  </section>;
}
