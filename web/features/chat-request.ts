export type ChatInput = { request_id: string; conversation_id?: string; message: string; model_id?: string; investigation_id?: string };
export type Confirmation = { invocation_id: string; decision_digest: string; confirmed: boolean };
export type Entry = {
  turn_id: string; conversation_id: string; status: string;
  invocation_id?: string | null; decision_digest?: string | null; investigation_id?: string | null;
  decision?: { name?: string; arguments?: { model_id?: string } } | null;
  result?: { answer: string; status: string; error_code?: string } | null;
};

// This is a recovery hint for this tab, never an identity or execution authority.
export function recoveryKey(username: string) { return "riskmind:chat:" + username; }

export function readPending(value: string | null): ChatInput | null {
  if (!value) return null;
  const item = JSON.parse(value);
  if (typeof item.request_id !== "string" || !/^[\w-]{1,128}$/.test(item.request_id)
      || typeof item.message !== "string" || !item.message.trim() || item.message.length > 8000
      || (item.conversation_id !== undefined && typeof item.conversation_id !== "string")) {
    throw new Error("本地请求恢复信息损坏，请新建对话。");
  }
  if ((item.model_id !== undefined && typeof item.model_id !== "string")
      || (item.investigation_id !== undefined && typeof item.investigation_id !== "string")
      || (item.model_id !== undefined && item.investigation_id !== undefined)) {
    throw new Error("本地调查目标恢复信息损坏，请新建对话。");
  }
  return item;
}

export async function entryRequest(path: string, input?: ChatInput | Confirmation): Promise<Entry | null> {
  const response = await fetch("/api/chat/" + path, {
    method: input ? "POST" : "GET", cache: "no-store",
    headers: input ? { "Content-Type": "application/json" } : undefined,
    body: input ? JSON.stringify(input) : undefined,
  });
  const value = await response.json();
  // A persisted failure has an Entry body even when its HTTP status is 4xx/5xx.
  if (typeof value.turn_id === "string" && typeof value.conversation_id === "string"
      && typeof value.status === "string") return value;
  if (response.status === 404 && !input) return null;
  throw new Error(typeof value.detail === "string" ? value.detail : "暂时无法查询请求，请稍后继续查询。");
}
