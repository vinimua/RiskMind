"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";

import { request, RequestError, errorText } from "./api";
import { ConversationInvestigations } from "./investigations";
import { entryRequest, readPending, recoveryKey, type ChatInput, type Entry, type Confirmation } from "./chat-request";

type Account = { username: string; role: "admin" | "user" };
type Conversation = { conversation_id: string; created_at: string };
type Investigation = { investigation_id: string; model_id: string; metric: string | null; created_at: string; created_by: string };
type Detail = Investigation & {
  tasks: { plan_id: string; task_id: string; agent_name: string; status: string; stop_reason: string | null }[];
  reports: string[];
  conversation_id: string | null;
};
type Page<T> = { items: T[]; next: string | null };
type Turn = { turn_id: string; turn_number: number; user: string; assistant: string };
type History = { turns: Turn[]; through_turn_number: number; has_more: boolean };

export function SignIn() {
  const router = useRouter();
  const [register, setRegister] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const credentials = { username: data.get("username"), password: data.get("password") };
    setBusy(true);
    setError("");
    try {
      if (register) await request("auth/register", credentials);
      await request("auth/login", credentials);
      router.replace("/chat");
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(false);
    }
  }

  return <main className="sign-in">
    <form className="surface auth-form" onSubmit={submit}>
      <strong className="product-name">RiskMind</strong>
      <h1>{register ? "注册账号" : "登录工作台"}</h1>
      <label>用户名<input name="username" autoComplete="username" minLength={3} maxLength={64} required /></label>
      <label>密码<input name="password" type="password" autoComplete={register ? "new-password" : "current-password"} minLength={12} maxLength={128} required /></label>
      {error && <p role="alert">{error}</p>}
      <button className="primary" disabled={busy}>{register ? "注册并登录" : "登录"}</button>
      <button type="button" className="secondary" disabled={busy} onClick={() => { setRegister(!register); setError(""); }}>{register ? "返回登录" : "注册普通用户"}</button>
    </form>
  </main>;
}

function Workspace({ area, children }: {
  area: "chat" | "investigations";
  children: (handleError: (error: unknown) => void, account: Account) => ReactNode;
}) {
  const router = useRouter();
  const [account, setAccount] = useState<Account | null>(null);
  const [error, setError] = useState("");
  const handleError = useCallback((failure: unknown) => {
    if (failure instanceof RequestError && failure.status === 401) {
      setAccount(null);
      router.replace("/login");
    } else if (failure instanceof RequestError && failure.status === 403 && area === "investigations") {
      setAccount(null);
      router.replace("/chat");
    } else setError(errorText(failure));
  }, [area, router]);

  useEffect(() => {
    let current = true;
    request<Account>("auth/me").then(value => {
      if (!current) return;
      if (area === "investigations" && value.role !== "admin") router.replace("/chat");
      else setAccount(value);
    }).catch(failure => { if (current) handleError(failure); });
    return () => { current = false; };
  }, [area, router, handleError]);

  if (!account) return <main className="content" role="status">{error || "正在验证登录状态…"}</main>;
  return <div className="shell">
    <aside className="rail">
      <Link href="/chat" className="brand">RiskMind</Link>
      <nav aria-label="工作台">
        <Link href="/chat" aria-current={area === "chat" ? "page" : undefined}>用户对话</Link>
        {account.role === "admin" && <Link href="/investigations" aria-current={area === "investigations" ? "page" : undefined}>异常触发</Link>}
      </nav>
    </aside>
    <main className="desk">
      <header className="topbar"><span>{account.username} · {account.role === "admin" ? "管理员" : "普通用户"}</span>
        <button className="secondary" type="button" onClick={async () => {
          try { await request("auth/logout", {}); setAccount(null); router.replace("/login"); }
          catch (failure) { handleError(failure); }
        }}>退出登录</button>
      </header>
      <div className="content">
        {error && <p className="request-error" role="alert">{error}</p>}
        {children(handleError, account)}
      </div>
    </main>
  </div>;
}

function Catalogue<T>({ path, title, describe, select, handleError }: {
  path: string; title: string; describe: (item: T) => { id: string; title: string; note: string };
  select: (id: string) => void; handleError: (error: unknown) => void;
}) {
  const [page, setPage] = useState<Page<T>>({ items: [], next: null });
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    let current = true;
    setLoading(true);
    request<Page<T>>(path).then(value => { if (current) setPage(value); })
      .catch(failure => { if (current) handleError(failure); })
      .finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, [path, handleError]);
  async function more() {
    setLoading(true);
    try {
      const next = await request<Page<T>>(path + "?after=" + encodeURIComponent(page.next!));
      setPage({ items: [...page.items, ...next.items], next: next.next });
    } catch (failure) { handleError(failure); }
    finally { setLoading(false); }
  }
  return <section className="surface queue">
    <div className="panel-head"><h2>{title}</h2></div>
    {page.items.map(item => {
      const info = describe(item);
      return <button className="alert-row" type="button" key={info.id} onClick={() => select(info.id)}>
        <span><strong>{info.title}</strong><small>{info.note}</small></span>
      </button>;
    })}
    {loading && <p className="detail-body" role="status">加载中…</p>}
    {!loading && !page.items.length && <p className="detail-body">暂无记录</p>}
    {page.next && <div className="detail-body"><button className="secondary" type="button" disabled={loading} onClick={more}>加载更多</button></div>}
  </section>;
}

function ChatContent({ handleError, username, admin }: { handleError: (error: unknown) => void; username: string; admin: boolean }) {
  const [selected, setSelected] = useState<string | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [catalogueVersion, setCatalogueVersion] = useState(0);
  const [draft, setDraft] = useState("");
  const [modelId, setModelId] = useState("");
  const [followupCase, setFollowupCase] = useState<string | null>(null);
  const questionInput = useRef<HTMLTextAreaElement>(null);
  const chatLog = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (followupCase) questionInput.current?.focus();
  }, [followupCase]);
  const [pending, setPending] = useState<ChatInput | null>(null);
  const [entry, setEntry] = useState<Entry | null>(null);
  const [ready, setReady] = useState(false);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [cursor, setCursor] = useState(0);
  const [more, setMore] = useState(false);
  const sending = useRef(false);
  const lastTurnId = turns[turns.length - 1]?.turn_id;

  useEffect(() => {
    const log = chatLog.current;
    if (!log || (!pending && !lastTurnId)) return;
    log.scrollTop = log.scrollHeight;
    if (followupCase) log.scrollIntoView?.({ block: "nearest" });
  }, [pending, lastTurnId, followupCase]);
  const key = recoveryKey(username);
  const load = useCallback(async (id: string, after = 0) => {
    return request<History>(`chat/conversations/${encodeURIComponent(id)}/history?after_turn=${after}`);
  }, []);

  function choose(id: string | null) {
    const url = new URL(window.location.href);
    if (id) url.searchParams.set("conversation", id);
    else url.searchParams.delete("conversation");
    window.history.replaceState(null, "", url);
    setSelected(id);
    setTurns([]);
    setMore(false);
  }

  useEffect(() => {
    try {
      const saved = readPending(sessionStorage.getItem(key));
      setPending(saved);
      setSelected(saved?.conversation_id ?? new URL(window.location.href).searchParams.get("conversation"));
    } catch (failure) { setStatus(errorText(failure)); }
    setReady(true);
  }, [key]);

  useEffect(() => {
    if (!ready || !selected) return;
    let current = true;
    setHistoryLoading(true);
    load(selected).then(page => {
      if (current) {
        setTurns(page.turns); setCursor(page.through_turn_number); setMore(page.has_more);
      }
    }).catch(failure => { if (current) handleError(failure); })
      .finally(() => { if (current) setHistoryLoading(false); });
    return () => { current = false; };
  }, [ready, selected, load, handleError, catalogueVersion]);

  useEffect(() => {
    if (!ready || !pending) return;
    let current = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let wake: (() => void) | undefined;
    const input = pending;
    async function recover() {
      setBusy(true); setStatus("");
      try {
        // GET never executes. Only an absent request is submitted with its original id and payload.
        let view = await entryRequest("requests/" + encodeURIComponent(input.request_id));
        if (!current) return;
        if (!view) view = await entryRequest("messages", input);
        const confirmation = JSON.parse(sessionStorage.getItem(key + ":confirmation") ?? "null");
        if (view && ["PENDING_CONFIRMATION", "READY"].includes(view.status) && confirmation?.request_id === input.request_id
            && confirmation.invocation_id === view.invocation_id && confirmation.decision_digest === view.decision_digest
            && typeof confirmation.confirmed === "boolean") {
          const { request_id: _, ...choice } = confirmation;
          view = await entryRequest("turns/" + encodeURIComponent(view.turn_id) + "/confirmation", choice);
        }
        for (let attempt = 0; current && view; attempt++) {
          setEntry(view);
          const url = new URL(window.location.href);
          url.searchParams.set("conversation", view.conversation_id);
          window.history.replaceState(null, "", url);
          setSelected(view.conversation_id);
          if (view.result || view.status === "PENDING_CONFIRMATION" || view.status === "UNCERTAIN") {
            if (view.result?.status === "SUCCEEDED") {
              sessionStorage.removeItem(key);
              sessionStorage.removeItem(key + ":confirmation");
              setPending(null); setEntry(null); setDraft("");
              setCatalogueVersion(value => value + 1);
              if (view.status !== "ANSWERED") setStatus(view.result.answer);
            } else if (view.status === "PENDING_CONFIRMATION") {
              setStatus("请核对调查模型和原问题，再确认启动；确认前不会执行调查。");
            } else if (view.status === "UNCERTAIN") {
              setStatus("执行结果未确定，不能自动重试。请继续查询原请求。");
            } else setStatus(view.result?.answer ?? "请求未完成。");
            return;
          }
          if (attempt >= 59) {
            setStatus("暂未取得最终结果。原请求已保留，可继续查询；不会重新调用模型。");
            return;
          }
          await new Promise<void>(resolve => { wake = resolve; timer = setTimeout(resolve, 2000); });
          if (!current) return;
          view = await entryRequest("requests/" + encodeURIComponent(input.request_id));
          if (!view) throw new Error("原请求暂时不可查询，请继续查询，勿重复发送。");
        }
      } catch (failure) { if (current) setStatus(errorText(failure)); }
      finally { if (current) { setBusy(false); sending.current = false; } }
    }
    void recover();
    return () => { current = false; clearTimeout(timer); wake?.(); };
  }, [ready, pending, refresh, key]);

  function submit(message: string, conversationId?: string, investigationId?: string) {
    if (sending.current) return;
    const input: ChatInput = { request_id: crypto.randomUUID(), conversation_id: conversationId, message,
      ...(investigationId ? { investigation_id: investigationId }
        : admin && modelId.trim() ? { model_id: modelId.trim() } : {}) };
    // Persist before any network request; if storage fails, do not send an unrecoverable request.
    try {
      sessionStorage.removeItem(key + ":confirmation");
      sessionStorage.setItem(key, JSON.stringify(input));
      sending.current = true; setEntry(null); setPending(input); setStatus("");
    } catch { setStatus("无法保存请求恢复信息，请允许本站会话存储后重试。"); }
  }

  function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!ready || sending.current || pending || busy || historyLoading || more || !draft.trim()) return;
    submit(draft.trim(), selected ?? undefined, followupCase ?? undefined);
  }

  async function confirm(confirmed: boolean) {
    if (!entry || !pending || busy || sending.current || !entry.invocation_id || !entry.decision_digest) return;
    const choice: Confirmation = { invocation_id: entry.invocation_id, decision_digest: entry.decision_digest, confirmed };
    try {
      sessionStorage.setItem(key + ":confirmation", JSON.stringify({ request_id: pending.request_id, ...choice }));
      sending.current = true; setBusy(true); setStatus("");
      const result = await entryRequest("turns/" + encodeURIComponent(entry.turn_id) + "/confirmation", choice);
      if (result) setEntry(result);
      setRefresh(value => value + 1);
    } catch (failure) { setStatus(errorText(failure)); }
    finally { sending.current = false; setBusy(false); }
  }

  function reset(id: string | null) {
    if (busy) return;
    // An unresolved request must remain recoverable until it reaches a known outcome.
    if (pending && !entry?.result && entry?.status !== "PENDING_CONFIRMATION") return;
    sessionStorage.removeItem(key);
    sessionStorage.removeItem(key + ":confirmation");
    setPending(null); setEntry(null); setDraft(""); setStatus(""); setFollowupCase(null); choose(id);
  }

  return <>
    <div className="title"><h1>用户对话</h1><button className="secondary" type="button" disabled={!ready || busy || Boolean(pending && !entry?.result && entry?.status !== "PENDING_CONFIRMATION")} onClick={() => reset(null)}>新建对话</button></div>
    <div className="alert-grid">
      <Catalogue<Conversation> key={catalogueVersion} path="chat/conversations" title="我的会话" handleError={handleError}
        describe={item => ({ id: item.conversation_id, title: item.conversation_id, note: new Date(item.created_at).toLocaleString() })}
        select={id => { if (id !== selected) reset(id); }} />
      <section className="surface chat" aria-label="风控助手会话">
        <div className="panel-head"><h2>风控助手</h2></div>
        {selected && <ConversationInvestigations key={selected} conversationId={selected} refresh={catalogueVersion} handleError={handleError}
          onFollowup={caseId => {
            setFollowupCase(caseId);
            if (caseId === followupCase) questionInput.current?.focus();
          }}
          followupCase={followupCase} followupDisabled={!ready || busy || Boolean(pending)} />}
        <div ref={chatLog} className="chat-log" role="log">
          {historyLoading && <p>正在读取会话…</p>}
          {!historyLoading && !turns.length && !pending && <div className="welcome"><h2>你想分析哪个风险指标？</h2></div>}
          {turns.map(turn => <div className="exchange" key={turn.turn_id}><div className="question">{turn.user}</div><div className="answer">{turn.assistant}</div></div>)}
          {pending && !turns.some(turn => turn.turn_id === entry?.turn_id) && <div className="exchange"><div className="question">{pending.message}</div><div className="answer">{entry?.result?.answer ?? (busy ? "正在等待原请求结果…" : "尚未取得最终结果")}</div></div>}
          {more && <button className="secondary" type="button" disabled={busy || historyLoading} onClick={async () => {
            if (!selected) return;
            setHistoryLoading(true);
            try {
              const page = await load(selected, cursor);
              setTurns(previous => [...previous, ...page.turns]);
              setCursor(page.through_turn_number); setMore(page.has_more);
            } catch (failure) { handleError(failure); }
            finally { setHistoryLoading(false); }
          }}>加载更多消息</button>}
        </div>
        {entry?.status === "PENDING_CONFIRMATION" && <section className="detail-body" aria-label="调查确认">
          <h3>确认启动调查</h3>
          <p>目标模型：{entry.decision?.arguments?.model_id}</p>
          <p>调查问题：{pending?.message}</p>
          <p>确认后创建正式案件并提交后台执行；不会自动批准训练、发布或其他写操作。</p>
          <button className="primary" type="button" disabled={busy} onClick={() => confirm(true)}>确认启动调查</button>
          <button className="secondary" type="button" disabled={busy} onClick={() => confirm(false)}>拒绝本次调查</button>
        </section>}
        <form className="composer" onSubmit={send}>
          {followupCase && <p>追问案件 {followupCase} <button type="button" className="secondary" onClick={() => setFollowupCase(null)}>取消关联</button></p>}
          {admin && !followupCase && <label>调查模型 ID（普通聊天留空）<input aria-label="调查模型 ID" value={modelId} disabled={busy || Boolean(pending)} onChange={event => setModelId(event.target.value)} maxLength={128} /></label>}
          <label htmlFor="question">输入问题</label>
          <div><textarea ref={questionInput} id="question" value={draft} disabled={!ready || busy || Boolean(pending)} onChange={event => setDraft(event.target.value)} maxLength={8000} rows={2} />
            <button className="primary" disabled={!ready || busy || Boolean(pending) || historyLoading || more || !draft.trim()}>{busy ? "处理中" : "发送"}</button></div>
          {status && <p role="status">{status}</p>}
          {pending && !busy && <button className="secondary" type="button" onClick={() => setRefresh(value => value + 1)}>继续查询原请求</button>}
          {pending && !busy && entry?.status === "FAILED" && !entry.invocation_id && entry.result?.status === "FAILED" && <button className="primary" type="button" onClick={() => submit(pending.message, entry.conversation_id, pending.investigation_id)}>重新尝试</button>}
        </form>
      </section>
    </div>
  </>;
}

export function Chat() {
  return <Workspace area="chat">{(handleError, account) => <ChatContent key={account.username} username={account.username} admin={account.role === "admin"} handleError={handleError} />}</Workspace>;
}

function CaseContent({ caseId, handleError }: { caseId?: string; handleError: (error: unknown) => void }) {
  const router = useRouter();
  const selected = caseId ?? "";
  const [detail, setDetail] = useState<Detail | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(Boolean(selected));
  useEffect(() => {
    if (!selected) return;
    let current = true;
    setLoading(true);
    request<Detail>("investigations/" + encodeURIComponent(selected))
      .then(value => { if (current) setDetail(value); })
      .catch(failure => { if (current) handleError(failure); })
      .finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, [selected, refresh, handleError]);
  async function download(id: string) {
    try {
      const response = await fetch("/api/actions/" + encodeURIComponent(id) + "/report", { cache: "no-store" });
      if (!response.ok) throw new RequestError(response.status, "报告暂时不可下载");
      const url = URL.createObjectURL(await response.blob());
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = "investigation-report.md";
      anchor.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (failure) { handleError(failure); }
  }
  return <>
    <div className="title"><div><h1>异常触发中心</h1><p>查看已有调查案件、任务及报告。</p></div></div>
    <div className="alert-grid">
      <Catalogue<Investigation> path="investigations" title="调查案件" handleError={handleError}
        describe={item => ({ id: item.investigation_id, title: item.metric || item.model_id, note: item.investigation_id })}
        select={id => router.push("/investigations/" + encodeURIComponent(id))} />
      <section className="surface detail">
        <div className="panel-head"><h2>案件详情</h2>{selected && <button className="secondary" type="button" onClick={() => { setDetail(null); setRefresh(value => value + 1); }}>刷新</button>}</div>
        <div className="detail-body">
          {!selected && <p>从左侧选择一个案件。</p>}
          {selected && !detail && <p role="status">{loading ? "正在读取案件详情…" : "暂未载入案件详情。"}</p>}
          {detail && <>
            <h3>{detail.metric || detail.model_id}</h3>
            <p>{detail.model_id} · {detail.investigation_id}</p>
            <h4>调查任务</h4>
            {detail.tasks.length ? <ul>{detail.tasks.map(task => <li key={task.plan_id + ":" + task.task_id}>
              {task.agent_name} · {task.status}{task.stop_reason && ` · ${task.stop_reason}`}</li>)}</ul> : <p>暂无任务</p>}
            {detail.conversation_id && <p><Link href={"/chat?conversation=" + encodeURIComponent(detail.conversation_id)}>查看原会话调查回报</Link></p>}
            <h4>导出报告文件</h4>
            {detail.reports.length ? <ul>{detail.reports.map(id => <li key={id}><button className="secondary" type="button" onClick={() => download(id)}>下载报告 {id}</button></li>)}</ul> : <p>暂无导出文件；调查回报在原会话中查看。</p>}
          </>}
        </div>
      </section>
    </div>
  </>;
}

export function Investigations({ caseId }: { caseId?: string }) {
  return <Workspace area="investigations">{handleError => <CaseContent key={caseId} caseId={caseId} handleError={handleError} />}</Workspace>;
}
