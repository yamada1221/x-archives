const {test}=require('node:test');
const assert=require('node:assert/strict');
const {Today,searchCandidates,labelTime}=require('../extensions/mute-screen-capture/auto-today.js');
function fixture(tabs=[],pages={}) {
  const session={},calls={read:[],moves:[],created:0,removed:[],reloads:0};
  // Pages for a tab can be keyed by tab id or by the URL the tab currently shows.
  const pageFor=id=>{const t=tabs.find(t=>t.id===id);const p=pages[t?.url]??pages[id];return typeof p==='function'?p():p;};
  const chrome={storage:{session:{get:async key=>({[key]:session[key]}),set:async values=>Object.assign(session,values),remove:async key=>{delete session[key];}}},
    tabs:{query:async()=>structuredClone(tabs.filter(t=>!t.owned)),get:async id=>{const t=tabs.find(t=>t.id===id);if(!t)throw Error('closed');return structuredClone(t);},
      create:async props=>{calls.created++;const t={id:100+calls.created,url:props.url,status:'complete',owned:true};tabs.push(t);return structuredClone(t);},
      update:async(id,props)=>{calls.moves.push({id,props});const t=tabs.find(t=>t.id===id);if(t&&props.url)Object.assign(t,{url:props.url,status:'complete'});return{id,...props};},
      reload:async()=>{calls.reloads++;},remove:async id=>calls.removed.push(id)},
    scripting:{executeScript:async args=>{calls.read.push(args.target.tabId);return[{frameId:0,result:pageFor(args.target.tabId)||{kind:'untrusted'}}];}}};
  const job={job_id:'one',provider:'archive.today',state:'submission_unknown',target_url:'https://x.com/Example',submission_started_at:'2026-10-29T08:29:01.607Z'};
  return {today:new Today(chrome),chrome,session,calls,job};
}
const fresh=()=>({kind:'archive',receipt:'https://archive.li/Ab123',original_url:'https://x.com/Example',captured_at:'2026-10-29T08:30:00Z'});
test('reload recovery binds only the exact submitted GET target and reads its CAPTCHA without submitting',async()=>{
  const a=fixture([{id:1,url:'https://archive.li/submit/?url=https%3A%2F%2Fx.com%2FOther',status:'complete'},
    {id:2,url:'https://archive.li/submit/?url=https%3A%2F%2Fx.com%2FExample',status:'complete'}],{2:{kind:'blocked',block_type:'human'}});
  const result=await a.today.reconcile(a.job);
  assert.equal(result.kind,'blocked');assert.equal(a.session['autoArchiveTab:one'],2);
  assert.deepEqual(a.calls.read,[2]);assert.deepEqual(a.calls.moves,[]);assert.equal(a.calls.created,0);
});
test('reload recovery finds a fresh open capture by wrapper target and capture time',async()=>{
  const a=fixture([{id:3,url:'https://archive.li/Ab123',status:'complete'}],{3:fresh()});
  const result=await a.today.reconcile(a.job);
  assert.equal(result.receipt,'https://archive.li/Ab123');assert.equal(a.session['autoArchiveTab:one'],3);
  assert.equal(a.calls.created,0);assert.deepEqual(a.calls.moves,[]);
});
test('reload recovery rejects old, different-account, invalid-time, foreign and ambiguous captures',async()=>{
  // Rejected tabs are never bound; recovery falls through to the read-only capture list.
  for(const page of [{...fresh(),captured_at:'2026-10-28T08:30:00Z'},{...fresh(),original_url:'https://x.com/Other'},
    {...fresh(),captured_at:'invalid'},{...fresh(),captured_at:'2099-01-01T00:00:00Z'},{kind:'blocked',receipt:'https://archive.li/Ab123'}]){
    const a=fixture([{id:3,url:'https://archive.li/Ab123',status:'complete'}],{3:page});
    assert.equal((await a.today.reconcile(a.job)).kind,'searching');assert.notEqual(a.session['autoArchiveTab:one'],3);
    assert.deepEqual(a.calls.moves.map(m=>m.props.url),['https://archive.li/https://x.com/Example']);
  }
  const a=fixture([{id:1,url:'https://evil.example/Ab123',status:'complete'},{id:2,url:'https://archive.li/Ab123',status:'complete'},
    {id:3,url:'https://archive.md/Cd456',status:'complete'}],{2:fresh(),3:{...fresh(),receipt:'https://archive.md/Cd456'}});
  assert.equal((await a.today.reconcile(a.job)).kind,'searching');
  assert.deepEqual(a.calls.read,[2,3]);assert.deepEqual(a.calls.moves.map(m=>m.props.url),['https://archive.li/https://x.com/Example']);
});
test('a recorded receipt can be reopened after reload even while the job waits for human confirmation',async()=>{
  const a=fixture();a.job.receipt='https://archive.li/Ab123';let opened;
  a.today.open=async(job,url)=>{opened=url;return{id:9,url,status:'loading'};};
  assert.equal((await a.today.reconcile(a.job)).kind,'loading');assert.equal(opened,a.job.receipt);
});
// The capture list is looked up with the URL exactly as it was submitted.
const LIST='https://archive.li/https://x.com/Example';
const listPage=links=>({kind:'list',links});
test('an unbound unknown submission searches the read-only capture list and adopts the capture taken after sending',async()=>{
  const a=fixture([{id:3,url:'https://archive.li/',status:'complete'}],{
    [LIST]:listPage([{url:'https://archive.li/Old01',label:'28 Oct 2026 10:00 UTC'},{url:'https://archive.li/Oth01',label:'29 Oct 2026 08:31:00'},
      {url:'https://archive.li/Ab123',label:'29 Oct 2026 08:30:00'}]),
    'https://archive.li/Ab123':fresh(),'https://archive.li/Oth01':{...fresh(),receipt:'https://archive.li/Oth01',original_url:'https://x.com/Other'}});
  assert.equal((await a.today.reconcile(a.job)).kind,'searching');assert.equal(a.calls.created,1);
  assert.equal((await a.today.reconcile(a.job)).kind,'searching');
  assert.deepEqual(a.session['autoArchiveSearch:one'].candidates,['https://archive.li/Ab123','https://archive.li/Oth01']);
  const result=await a.today.reconcile(a.job);
  assert.equal(result.kind,'archive');assert.equal(result.receipt,'https://archive.li/Ab123');
  assert.equal(a.session['autoArchiveSearch:one'],undefined);
  // Only the list and capture pages were opened: never the save form or a run URL.
  for(const m of a.calls.moves)assert.doesNotMatch(m.props.url,/run=1|submit/);
});
test('capture-list recovery skips other accounts and old captures, then leaves the job for the owner',async()=>{
  const a=fixture([],{[LIST]:listPage([{url:'https://archive.li/Oth01',label:''},{url:'https://archive.li/Old01',label:''}]),
    'https://archive.li/Oth01':{...fresh(),receipt:'https://archive.li/Oth01',original_url:'https://x.com/Other'},
    'https://archive.li/Old01':{...fresh(),receipt:'https://archive.li/Old01',captured_at:'2026-10-20T00:00:00Z'}});
  const kinds=[];for(let i=0;i<5;i++)kinds.push((await a.today.reconcile(a.job)).kind);
  assert.deepEqual(kinds.slice(0,3),['searching','searching','searching']);assert.equal(kinds[3],'unresolved');
  assert.equal(a.session['autoArchiveSearch:one'],undefined);
});
test('a CAPTCHA on the list or a candidate waits for a human and never adopts the candidate',async()=>{
  const a=fixture([],{[LIST]:{kind:'blocked',block_type:'human'}});
  await a.today.reconcile(a.job);
  assert.deepEqual(await a.today.reconcile(a.job),{kind:'blocked',block_type:'human'});
  const b=fixture([],{[LIST]:listPage([{url:'https://archive.li/Ab123',label:''}]),'https://archive.li/Ab123':{kind:'blocked',block_type:'human',receipt:'https://archive.li/Ab123'}});
  await b.today.reconcile(b.job);await b.today.reconcile(b.job);
  const result=await b.today.reconcile(b.job);assert.equal(result.kind,'blocked');assert.equal(result.receipt,undefined);
});
test('a capture that is not listed yet is retried a few times, then handed to the owner',async()=>{
  const a=fixture([],{[LIST]:listPage([])});
  const kinds=[];for(let i=0;i<9;i++)kinds.push((await a.today.reconcile(a.job)).kind);
  assert.equal(a.calls.reloads,6);assert.equal(kinds[7],'unresolved');assert.equal(kinds[8],'unresolved');assert.equal(a.calls.created,1);
});
test('list dates order candidates and drop captures clearly older than the submission',()=>{
  assert.equal(labelTime('9 Dec 2026 02:13:36 UTC'),Date.UTC(2026,11,9,2,13,36));
  assert.equal(labelTime('2026-12-08'),Date.UTC(2026,11,8,23,59,59));assert.ok(Number.isNaN(labelTime('no date')));
  const since=Date.UTC(2026,11,8,17,8);
  assert.deepEqual(searchCandidates([{url:'u0',label:'1 Dec 2026'},{url:'u1',label:'8 Dec 2026 18:00'},{url:'u2',label:'8 Dec 2026 17:20'},
    {url:'u3',label:'?'},{url:'u4',label:'8 Dec 2026'}],since),['u2','u1','u4','u3']);
});
test('a recovered user-opened result tab stays open after verification; newly created tabs retain normal cleanup',async()=>{
  const a=fixture([{id:3,url:'https://archive.li/Ab123',status:'complete'}],{3:fresh()});
  await a.today.reconcile(a.job);await a.today.close(a.job);
  assert.deepEqual(a.calls.removed,[]);assert.deepEqual(a.session,{});
  a.session['autoArchiveTab:one']=3;a.session['autoArchiveBorrowedTab:one']=false;
  await a.today.close(a.job);assert.deepEqual(a.calls.removed,[3]);assert.deepEqual(a.session,{});
});
