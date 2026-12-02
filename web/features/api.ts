export class RequestError extends Error {
  constructor(readonly status: number, message: string) { super(message); }
}

export async function request<T>(path: string, body?: object): Promise<T> {
  const response = await fetch("/api/" + path, {
    method: body ? "POST" : "GET",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    cache: "no-store",
  });
  if (!response.ok) {
    const value = await response.json().catch(() => null);
    throw new RequestError(response.status, typeof value?.detail === "string" ? value.detail : "请求失败，请重试");
  }
  return response.status === 204 ? undefined as T : response.json();
}

export function errorText(error: unknown) {
  return error instanceof Error ? error.message : "请求失败，请重试";
}

