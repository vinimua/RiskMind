import assert from "node:assert/strict";
import test from "node:test";
import { GET, POST } from "./app/api/[...path]/route.ts";

test("web proxy forwards user credentials and preserves cookie and cache boundaries", async context => {
  const previous = process.env.RISK_API_URL;
  process.env.RISK_API_URL = "http://127.0.0.1:8000";
  context.after(() => {
    if (previous === undefined) delete process.env.RISK_API_URL;
    else process.env.RISK_API_URL = previous;
  });
  const upstream = context.mock.method(globalThis, "fetch", async (url, options) => {
    if (options.method === "GET") {
      assert.equal(url.pathname + url.search, "/investigations?after=case-1");
      assert.equal(options.headers.get("cookie"), "riskmind_session=opaque");
      return Response.json({ items: [], next: null });
    }
    assert.equal(url.pathname, "/auth/login");
    assert.equal(options.method, "POST");
    assert.equal(options.headers.get("origin"), "https://risk.test");
    assert.equal(options.headers.get("authorization"), null);
    assert.equal(options.headers.get("x-actor"), null);
    return new Response(null, { status: 204, headers: { "set-cookie": "riskmind_session=opaque; HttpOnly; Secure" } });
  });
  const input = new Request("https://risk.test/api/auth/login", {
    method: "POST",
    headers: { origin: "https://risk.test", authorization: "Bearer example", "x-actor": "admin" },
    body: "{}",
  });
  const login = await POST(input, { params: Promise.resolve({ path: ["auth", "login"] }) });
  assert.equal(login.status, 204);
  assert.match(login.headers.get("set-cookie"), /HttpOnly/);
  assert.equal(login.headers.get("cache-control"), "no-store");

  const list = await GET(new Request("https://risk.test/api/investigations?after=case-1", {
    headers: { cookie: "riskmind_session=opaque" },
  }), { params: Promise.resolve({ path: ["investigations"] }) });
  assert.deepEqual(await list.json(), { items: [], next: null });
  const denied = await GET(new Request("https://risk.test/api/docs"), { params: Promise.resolve({ path: ["docs"] }) });
  assert.equal(denied.status, 404);
  assert.equal(upstream.mock.callCount(), 2);
});

test("request recovery lookup is forwarded through the same cookie boundary", async context => {
  const previous = process.env.RISK_API_URL;
  process.env.RISK_API_URL = "http://127.0.0.1:8000";
  context.after(() => {
    if (previous === undefined) delete process.env.RISK_API_URL;
    else process.env.RISK_API_URL = previous;
  });
  context.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url.pathname, "/chat/requests/original-id");
    assert.equal(options.headers.get("cookie"), "riskmind_session=opaque");
    return Response.json({ turn_id: "T", conversation_id: "C", status: "DECIDING" }, { status: 202 });
  });
  const result = await GET(new Request("https://risk.test/api/chat/requests/original-id", {
    headers: { cookie: "riskmind_session=opaque" },
  }), { params: Promise.resolve({ path: ["chat", "requests", "original-id"] }) });
  assert.equal(result.status, 202);
  assert.equal((await result.json()).status, "DECIDING");
});


test("investigation confirmation forwards only the saved choice and preserves cookie boundary", async context => {
 const previous=process.env.RISK_API_URL;
 process.env.RISK_API_URL="http://127.0.0.1:8000";
 context.after(()=>{if(previous===undefined) delete process.env.RISK_API_URL;else process.env.RISK_API_URL=previous;});
 const choice={invocation_id:"I",decision_digest:"digest",confirmed:true};
 context.mock.method(globalThis,"fetch",async(url,options)=>{
  assert.equal(url.pathname,"/chat/turns/T/confirmation");
  assert.equal(options.headers.get("cookie"),"riskmind_session=opaque");
  assert.equal(options.headers.get("origin"),"http://localhost:3000");
  assert.equal(options.headers.get("x-actor"),null);
  assert.deepEqual(JSON.parse(options.body),choice);
  return Response.json({turn_id:"T",conversation_id:"C",status:"SUCCEEDED"});
 });
 const result=await POST(new Request("http://localhost:3000/api/chat/turns/T/confirmation",{
  method:"POST",headers:{cookie:"riskmind_session=opaque",origin:"http://localhost:3000","x-actor":"admin"},body:JSON.stringify(choice)
 }),{params:Promise.resolve({path:["chat","turns","T","confirmation"]})});
 assert.equal(result.status,200);
});
