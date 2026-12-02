const allowed: Record<string, RegExp[]> = {
  GET: [
    /^auth\/me$/,
    /^chat\/conversations(?:\/[\w-]+\/(?:history|delegations))?$/,
    /^chat\/turns\/[\w-]+$/,
    /^chat\/requests\/[\w-]+$/,
    /^investigations(?:\/[\w-]+)?$/,
    /^investigations\/[\w-]+\/tasks$/,
    /^actions\/[\w-]+\/report$/,
  ],
  POST: [/^auth\/(register|login|logout)$/, /^chat\/messages$/,
    /^chat\/turns\/[\w-]+\/confirmation$/,
    /^chat\/delegations\/[\w-]+\/(?:cancel|retry-report)$/,
    /^investigations\/[\w-]+\/resume$/],
};

async function forward(request: Request, context: { params: Promise<{ path: string[] }> }) {
  const path = (await context.params).path.join("/");
  if (!allowed[request.method]?.some(pattern => pattern.test(path))) {
    return new Response(null, { status: 404 });
  }
  const base = process.env.RISK_API_URL;
  if (!base) return Response.json({ detail: "后端地址尚未配置" }, { status: 503 });
  const headers = new Headers();
  for (const name of ["cookie", "origin", "content-type"]) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  try {
    const upstream = await fetch(new URL("/" + path + new URL(request.url).search, base), {
      method: request.method,
      headers,
      body: request.method === "POST" ? await request.text() : undefined,
      cache: "no-store",
      redirect: "error",
      signal: request.signal,
    });
    const outgoing = new Headers({ "cache-control": "no-store" });
    for (const name of ["content-type", "content-disposition"]) {
      const value = upstream.headers.get(name);
      if (value) outgoing.set(name, value);
    }
    for (const cookie of upstream.headers.getSetCookie()) outgoing.append("set-cookie", cookie);
    return new Response(upstream.body, { status: upstream.status, headers: outgoing });
  } catch {
    return Response.json({ detail: "暂时无法连接风控后端" }, { status: 503 });
  }
}

export { forward as GET, forward as POST };
