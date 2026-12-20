import assert from 'node:assert/strict';
import test, { afterEach } from 'node:test';
import { JSDOM } from 'jsdom';
import React from 'react';
import { AppRouterContext } from 'next/dist/shared/lib/app-router-context.shared-runtime.js';
import { recoveryKey } from './features/chat-request';

const dom = new JSDOM('<!doctype html><html><body></body></html>', {url:'http://localhost:3000/chat'});
Object.assign(globalThis, {window:dom.window, self:dom.window, document:dom.window.document, sessionStorage:dom.window.sessionStorage, HTMLElement:dom.window.HTMLElement});
Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
const { render, fireEvent, waitFor, cleanup } = require('@testing-library/react') as typeof import('@testing-library/react');
const { Chat } = require('./features/workspace') as typeof import('./features/workspace');
const originalFetch = globalThis.fetch;
afterEach(() => { cleanup(); sessionStorage.clear(); window.history.replaceState(null,'','/chat'); globalThis.fetch=originalFetch; });
const router = {bfcacheId:"test",push(){},replace(){},refresh(){},back(){},forward(){},prefetch(){}};
const pending = {request_id:'original-id',message:'remember this question'};
function mount() { return render(<AppRouterContext.Provider value={router}><Chat /></AppRouterContext.Provider>); }
function base(path:string) {
 if(path==='/api/auth/me') return {username:'alice',role:'user'};
 if(path==='/api/chat/conversations') return {items:[],next:null};
 if(path.includes('/delegations')) return [];
 if(path.includes('/history')) return {turns:[],through_turn_number:0,has_more:false};
 throw Error('unexpected fetch '+path);
}

test('refresh while pending queries the original request; completion loads persisted history without POST',async()=>{
 sessionStorage.setItem(recoveryKey('alice'),JSON.stringify(pending));
 const calls:string[]=[];
 let done=false;
 globalThis.fetch=async(url,options)=>{
  const path=String(url); calls.push((options?.method??'GET')+' '+path);
  if(path==='/api/chat/requests/original-id') { done=true; return Response.json({turn_id:'T',conversation_id:'C',status:'ANSWERED',result:{status:'SUCCEEDED',answer:'persisted answer'}}); }
  if(path.includes('/history') && done) return Response.json({turns:[{turn_id:'T',turn_number:1,user:pending.message,assistant:'persisted answer'}],through_turn_number:1,has_more:false});
  return Response.json(base(path));
 };
 const view=mount();
 await waitFor(()=>assert.ok(view.getByText('persisted answer')));
 assert.equal(calls.filter(c=>c.startsWith('POST')).length,0);
 assert.equal(sessionStorage.getItem(recoveryKey('alice')),null);
 assert.equal(new URL(window.location.href).searchParams.get('conversation'),'C');
 view.unmount();
 const reloaded=mount();
 await waitFor(()=>assert.ok(reloaded.getByText('persisted answer')));
});

test('persisted failure remains visible on reload; only explicit retry creates a new id',async()=>{
 sessionStorage.setItem(recoveryKey('alice'),JSON.stringify(pending));
 const posts:any[]=[];
 globalThis.fetch=async(url,options)=>{
  const path=String(url);
  if(path==='/api/chat/requests/original-id') return Response.json({turn_id:'F',conversation_id:'C',status:'FAILED',result:{status:'FAILED',answer:'模型请求失败'}},{status:503});
  if(path.startsWith('/api/chat/requests/')) return Response.json({detail:'missing'},{status:404});
  if(path==='/api/chat/messages') { posts.push(JSON.parse(options!.body as string)); return Response.json({turn_id:'R',conversation_id:'C',status:'FAILED',result:{status:'FAILED',answer:'重试也失败'}},{status:503}); }
  return Response.json(base(path));
 };
 let view=mount();
 await waitFor(()=>assert.ok(view.getByRole('button',{name:'重新尝试'})));
 assert.ok(view.getByText(pending.message));
 assert.equal(posts.length,0);
 view.unmount(); view=mount();
 await waitFor(()=>assert.ok(view.getByRole('button',{name:'重新尝试'})));
 fireEvent.click(view.getByRole('button',{name:'重新尝试'}));
 await waitFor(()=>assert.equal(posts.length,1));
 assert.notEqual(posts[0].request_id,pending.request_id);
 assert.equal(posts[0].conversation_id,'C');
 assert.equal(posts[0].message,pending.message);
 await waitFor(()=>assert.ok(view.getByRole('button',{name:'重新尝试'})));
});

test('lost response resubmits the exact stored payload only when lookup says absent',async()=>{
 sessionStorage.setItem(recoveryKey('alice'),JSON.stringify(pending));
 const posts:any[]=[];
 globalThis.fetch=async(url,options)=>{
  const path=String(url);
  if(path==='/api/chat/requests/original-id') return Response.json({detail:'missing'},{status:404});
  if(path==='/api/chat/messages') { posts.push(JSON.parse(options!.body as string)); throw new TypeError('network disconnected'); }
  return Response.json(base(path));
 };
 const view=mount();
 await waitFor(()=>assert.ok(view.getByRole('button',{name:'继续查询原请求'})));
 assert.deepEqual(posts,[pending]);
 assert.deepEqual(JSON.parse(sessionStorage.getItem(recoveryKey('alice'))!),pending);
});

test('another account does not recover the previous accounts local request',async()=>{
 sessionStorage.setItem(recoveryKey('bob'),JSON.stringify(pending));
 const paths:string[]=[];
 globalThis.fetch=async(url)=>{paths.push(String(url));return Response.json(base(String(url)));};
 const view=mount();
 await waitFor(()=>assert.ok(view.getByText('alice · 普通用户')));
 assert.equal(paths.some(path=>path.includes('/requests/')),false);
 assert.equal(view.queryByText(pending.message),null);
});


test('reload of a DECIDING request resumes lookup and never starts another model request',async()=>{
 sessionStorage.setItem(recoveryKey('alice'),JSON.stringify(pending));
 let done=false;
 let posts=0;
 globalThis.fetch=async(url,options)=>{
  const path=String(url);
  if(options?.method==='POST') posts++;
  if(path==='/api/chat/requests/original-id') return Response.json(done
   ? {turn_id:'T',conversation_id:'C',status:'ANSWERED',result:{status:'SUCCEEDED',answer:'finished'}}
   : {turn_id:'T',conversation_id:'C',status:'DECIDING'}, {status:done?200:202});
  if(path.includes('/history') && done) return Response.json({turns:[{turn_id:'T',turn_number:1,user:pending.message,assistant:'finished'}],through_turn_number:1,has_more:false});
  return Response.json(base(path));
 };
 const first=mount();
 await waitFor(()=>assert.ok(first.getByText('正在等待原请求结果…')));
 first.unmount();
 done=true;
 const second=mount();
 await waitFor(()=>assert.ok(second.getByText('finished')));
 assert.equal(posts,0);
});

test('sending persists identity before fetch and repeated submit cannot create a second request',async()=>{
 const posts:any[]=[];
 globalThis.fetch=async(url,options)=>{
  const path=String(url);
  if(path.startsWith('/api/chat/requests/')) return Response.json({detail:'missing'},{status:404});
  if(path==='/api/chat/messages') {
   const input=JSON.parse(options!.body as string);
   assert.deepEqual(JSON.parse(sessionStorage.getItem(recoveryKey('alice'))!),input);
   posts.push(input);
   return Response.json({turn_id:'T',conversation_id:'C',status:'FAILED',result:{status:'FAILED',answer:'failure'}},{status:503});
  }
  return Response.json(base(path));
 };
 const view=mount();
 await waitFor(()=>assert.ok(view.getByLabelText('输入问题')));
 fireEvent.change(view.getByLabelText('输入问题'),{target:{value:'new question'}});
 const form=view.getByRole('button',{name:'发送'}).closest('form')!;
 fireEvent.submit(form); fireEvent.submit(form);
 await waitFor(()=>assert.equal(posts.length,1));
 await waitFor(()=>assert.ok(view.getByRole('button',{name:'重新尝试'})));
});


test('investigation proposal survives reload, requires explicit confirmation and sends its saved digest',async()=>{
 sessionStorage.setItem(recoveryKey('alice'),JSON.stringify({...pending,model_id:'M'}));
 let accepted=false;
 const decisions:any[]=[];
 globalThis.fetch=async(url,options)=>{
  const path=String(url);
  if(path==='/api/chat/requests/original-id') return Response.json(accepted
   ? {turn_id:'T',conversation_id:'C',status:'SUCCEEDED',result:{status:'SUCCEEDED',answer:'已提交后台'}}
   : {turn_id:'T',conversation_id:'C',status:'PENDING_CONFIRMATION',invocation_id:'I',decision_digest:'digest',decision:{name:'start_investigation',arguments:{model_id:'M'}}}, {status:accepted?200:202});
  if(path==='/api/chat/turns/T/confirmation') {
   decisions.push(JSON.parse(options!.body as string)); accepted=true;
   return Response.json({turn_id:'T',conversation_id:'C',status:'SUCCEEDED',result:{status:'SUCCEEDED',answer:'已提交后台'}});
  }
  return Response.json(base(path));
 };
 let view=mount();
 await waitFor(()=>assert.ok(view.getByRole('button',{name:'确认启动调查'})));
 assert.equal(decisions.length,0);
 view.unmount(); view=mount();
 await waitFor(()=>assert.ok(view.getByRole('button',{name:'确认启动调查'})));
 fireEvent.click(view.getByRole('button',{name:'确认启动调查'}));
 await waitFor(()=>assert.deepEqual(decisions,[{invocation_id:'I',decision_digest:'digest',confirmed:true}]));
 await waitFor(()=>assert.ok(view.getByText('已提交后台')));
 assert.equal(sessionStorage.getItem(recoveryKey('alice')),null);
});

test('confirmation response loss is recovered with the same persisted choice',async()=>{
 sessionStorage.setItem(recoveryKey('alice'),JSON.stringify(pending));
 sessionStorage.setItem(recoveryKey('alice')+':confirmation',JSON.stringify({request_id:pending.request_id,invocation_id:'I',decision_digest:'digest',confirmed:false}));
 const decisions:any[]=[];
 globalThis.fetch=async(url,options)=>{
  const path=String(url);
  if(path==='/api/chat/requests/original-id') return Response.json({turn_id:'T',conversation_id:'C',status:'PENDING_CONFIRMATION',invocation_id:'I',decision_digest:'digest'},{status:202});
  if(path==='/api/chat/turns/T/confirmation') {
   decisions.push(JSON.parse(options!.body as string));
   return Response.json({turn_id:'T',conversation_id:'C',status:'CANCELLED',result:{status:'SUCCEEDED',answer:'已取消调查'}});
  }
  return Response.json(base(path));
 };
 const view=mount();
 await waitFor(()=>assert.ok(view.getByText('已取消调查')));
 assert.deepEqual(decisions,[{invocation_id:'I',decision_digest:'digest',confirmed:false}]);
 assert.equal(sessionStorage.getItem(recoveryKey('alice')+':confirmation'),null);
});

test('saved report shows failed task and sources without claiming investigation success',async()=>{
 window.history.replaceState(null,'','/chat?conversation=C');
 const posts: unknown[] = [];
 globalThis.fetch=async(url,options)=>{
  const path=String(url);
  if(path.startsWith('/api/chat/requests/')) return Response.json({}, {status:404});
  if(path==='/api/chat/messages') {
   posts.push(JSON.parse(options!.body as string));
   return Response.json({turn_id:'T2',conversation_id:'C',status:'ANSWERED',result:{status:'SUCCEEDED',answer:'带来源的回答'}});
  }
  if(path.includes('/delegations')) return Response.json([{delegation_id:'D',investigation_id:'CASE',status:'DONE',cancel_requested:false,error:null,message:{report_id:'R',answer:'证据不足，无法判定',sources:['result-1']}}]);
  if(path==='/api/investigations/CASE/tasks') return Response.json([{plan_id:'P',task_id:'T',agent_name:'knowledge',status:'FAILED',stop_reason:'TOOL_FAILED'}]);
  return Response.json(base(path));
 };
 const view=mount();
 await waitFor(()=>assert.ok(view.getByText('证据不足，无法判定')));
 assert.ok(view.getByText('knowledge · FAILED · TOOL_FAILED'));
 assert.ok(view.getByText('result-1'));
 assert.ok(view.getByText('回报已保存，请结合任务状态与证据阅读'));
 fireEvent.click(view.getByRole('button',{name:'追问此回报'}));
 assert.equal(view.getByRole('button',{name:'已选中此回报'}).getAttribute('aria-pressed'),'true');
 assert.ok(view.getByText('追问案件 CASE'));
 assert.equal(document.activeElement,view.getByLabelText('输入问题'));
 fireEvent.change(view.getByLabelText('输入问题'),{target:{value:'请解释回报'}});
 fireEvent.click(view.getByRole('button',{name:'发送'}));
 await waitFor(()=>assert.equal(posts.length,1));
 assert.deepEqual(posts[0],{request_id:(posts[0] as {request_id:string}).request_id,
  conversation_id:'C',investigation_id:'CASE',message:'请解释回报'});
});
