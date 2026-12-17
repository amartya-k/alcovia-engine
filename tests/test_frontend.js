/* Dependency-free rendering/escaping tests using the actual frontend functions in a VM.
   These are not a substitute for the optional browser interaction suite. */
const {test}=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const path=require("node:path");
const source=fs.readFileSync(path.join(__dirname,"../static/app.js"),"utf8");
const bootstrap=source.lastIndexOf("(async()=>{if(publicMode)");
assert.ok(bootstrap>0,"main bootstrap found");
const build=(pathname="/")=>{
  const root={innerHTML:""};
  const ctx=vm.createContext({console,structuredClone,document:{getElementById:()=>root,querySelector:()=>null,addEventListener:()=>{}},window:{addEventListener:()=>{}},sessionStorage:{getItem:()=>null,setItem:()=>{}},location:{pathname},setTimeout:()=>0,clearTimeout:()=>{},crypto:require("node:crypto").webcrypto});
  vm.runInContext(source.slice(0,bootstrap),ctx);
  return {root,ctx,run:(code)=>vm.runInContext(code,ctx)};
};
const fixture={
  now:"2026-12-15T22:00+05:30",demo:true,
  students:[{id:"a1",ref:"S001",name:"<script>alert(1)</script>",source:"payment",stage:"parent_form",paused:0,age_hours:4,since:"2026-12-15T18:00+05:30",next:"2026-12-16T08:00+05:30",raw_due:"2026-12-15T22:00+05:30",next_kind:"reminder",parent_email:"p@example.com",parent_phone:"+919812345678",cro_email:"cro@example.com",created:"2026-12-15T18:00+05:30",answers:{}}],
  messages:[],attempts:[],attention:[],audit:[],
  config:{interval_hours:4,max_reminders:3,quiet_start:8,quiet_end:20,retry_limit:3,study_hour:17,parent_delay_hours:2,inactivity_days:3,templates:{parent_form:"Welcome {name} {form_link}"}},
  tree_version:1,tree:[{id:"exam",text:"Are you preparing for an exam?",options:["Yes","No"],when:{}}]
};
function init(pathname){const x=build(pathname);x.ctx.fixture=fixture;x.run("state=fixture");return x;}
test("escape removes all unsafe HTML boundaries",()=>{const x=init();assert.equal(x.run(`esc('<img onerror="x" src=x> & \\'')`),"&lt;img onerror=&quot;x&quot; src=x&gt; &amp; &#39;");});
test("pipeline renders quiet-hours raw due and safe student name",()=>{const x=init();const html=x.run("pipeline()");assert.match(html,/2026-12-16 08:00/);assert.match(html,/Deferred from 2026-12-15 22:00/);assert.match(html,/&lt;script&gt;/);assert.doesNotMatch(html,/<script>/);});
test("pipeline filters by stage and search",()=>{const x=init();assert.match(x.run("filter='active';pipelineRows()"),/No matching students/);assert.match(x.run("filter='';search='unmatched';pipelineRows()"),/No matching students/);assert.match(x.run("search='S001';pipelineRows()"),/S001/);});
test("message cards escape body and only link local capability links",()=>{const x=init();x.ctx.msg={id:1,template:"parent_form",recipient:"parent",channel:"sms",address:"<b>contact</b>",status:"delivered",body:"<img src=x onerror=x> /parent/"+"a".repeat(43),created:fixture.now,due:fixture.now,raw_due:fixture.now,sent_at:fixture.now,attempts:1};const html=x.run("messageCard(msg,[])");assert.doesNotMatch(html,/<img/);assert.match(html,/href="\/parent\/[a]{43}"/);assert.match(html,/&lt;b&gt;contact/);});
test("attention page distinguishes empty and actionable cases",()=>{const x=init();assert.match(x.run("attention()"),/All clear/);x.run("state={...fixture,attention:[{id:1,student_id:'a1',kind:'failed_send',detail:'<bad>',created:fixture.now}]}");const html=x.run("attention()");assert.match(html,/Acknowledge/);assert.match(html,/&lt;bad&gt;/);});
test("configuration fields and placeholders render",()=>{const x=init();const html=x.run("settings()");for(const field of ["interval_hours","max_reminders","quiet_start","quiet_end","retry_limit","study_hour","parent_delay_hours","inactivity_days"])assert.match(html,new RegExp("c-"+field));assert.match(html,/\{form_link\}/);});
test("editable tree uses published version and conditions",()=>{const x=init();const html=x.run("tree()");assert.match(html,/Current published version: v1/);assert.match(html,/data-field="when"/);assert.match(html,/Publish new version/);});
test("detail page presents stage, actions and scoped links",()=>{const x=init();x.run("selected='a1';detail={messages:[],attempts:[],parent_link:'/parent/token',app_link:'/app/token',form_expires:fixture.now}");const html=x.run("detailPage()");assert.match(html,/Pause automation/);assert.match(html,/Resend step/);assert.match(html,/href="\/parent\/token"/);assert.match(html,/deferred to the configured delivery window/);});
test("public parent renders pending and completed forms",()=>{const x=init("/parent/test");x.run("publicState={name:'Demo',completed:false,expires:fixture.now};renderPublic()");assert.match(x.root.innerHTML,/Complete onboarding form/);x.run("publicState.completed=true;renderPublic()");assert.match(x.root.innerHTML,/Thank you!/);assert.doesNotMatch(x.root.innerHTML,/id="parent-form"/);});
test("public app renders first open, login, question, active states",()=>{const x=init("/app/test");x.run("publicState={name:'Demo',installed:false};renderPublic()");assert.match(x.root.innerHTML,/Simulate install/);x.run("publicState.installed=true;renderPublic()");assert.match(x.root.innerHTML,/Simulate first login/);x.run("publicState.logged_in=true;publicState.question={text:'A question',options:['Yes','No']};renderPublic()");assert.match(x.root.innerHTML,/data-value="No"/);x.run("publicState.question=null;publicState.log_day='2026-12-15';publicState.today='2026-12-15';renderPublic()");assert.match(x.root.innerHTML,/Today.s study log: submitted/);assert.match(x.root.innerHTML,/data-public="study_log" disabled/);});
