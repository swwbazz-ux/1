const assert=require("node:assert/strict"),path=require("node:path");
const {readFileSync}=require("node:fs");
const {createHash}=require("node:crypto");
const {chromium}=require(process.env.COPPER_PLAYWRIGHT_MODULE||"playwright");
const assets=path.join(__dirname,"../profiles/mining_master_tablet/assets/tablet");
const home="https://mining-master.driverform.ru/mining-master/tablet/";
const phone="9000000022",pin="123456";
const a={id:8,access_id:18,role:"mining_master",key:"phone:"+createHash("sha256").update("7"+phone).digest("hex"),
    generation:"qa-shift-entry",verified:true,grant_until:new Date(Date.now()+86400000).toISOString()};
const shell='<html data-cr-field-local><body></body></html>';
const occupied='<div class="dispatcher-messages">Предыдущий горный мастер ещё не закрыл смену.</div>';
const snapshot=(id,version=1)=>({actor:a,server_version:version,can_archive_duplicate_shift:true,inventory:{trucks:[],excavators:[]},live:{excavators:[]},
    shift:{is_open:!!id,server_id:id,opened_at:id?"2026-11-21T00:00:00Z":null}});
const json=(route,status,data)=>route.fulfill({status,contentType:"application/json",body:JSON.stringify(data)});
const html=(route,body)=>route.fulfill({contentType:"text/html",body});
async function add(page,...names){
    for(const name of names)await page.addScriptTag({path:path.join(assets,name+".js")});
}

async function pendingEntry(browser,width){
    const height=width===390?700:420;
    const ctx=await browser.newContext({serviceWorkers:"block",bypassCSP:true,hasTouch:true,viewport:{width,height}});
    const page=await ctx.newPage(), login=home+"login/";
    const archive=readFileSync(path.join(assets,"field-archive.js"),"utf8");
    const formHtml=archive.match(/const localEntry=\{scope:"@login",html:\x60([\s\S]*?)\x60\};/)[1]
        .replace("${login}",new URL(login).pathname);
    const errors=[];
    page.on("pageerror",error=>errors.push(error.message));
    let postReady, releasePost, posts=0;
    try{
        await ctx.route("**/*",async route=>{
            const req=route.request();
            if(req.url()===login+"?intent=start_shift")return html(route,formHtml);
            if(req.url()===login+"?intent=login")return html(route,'<input name="csrfmiddlewaretoken" value="csrf">');
            if(req.url()===home)return html(route,shell);
            if(req.url()===login && req.method()==="POST"){
                posts++;
                const accepted=await new Promise(resolve=>{releasePost=resolve;postReady();});
                if(accepted)return html(route,shell);
                return route.fulfill({status:403,contentType:"text/html",
                    body:'<p class="tablet-auth-error">Телефон или личный PIN не подошли.</p>'});
            }
            return route.abort();
        });
        await page.goto(login+"?intent=start_shift");
        for(const name of ["tablet-dialog-scale","tablet-entry-fields"])
            await page.addStyleTag({path:path.join(assets,name+".css")});
        await add(page,"field-ledger");
        await page.evaluate(({snap,login,home})=>{
            const fetchOriginal=window.fetch.bind(window);
            window.fetch=async(input,options)=>{
                const response=await fetchOriginal(input,options);
                if(response.ok && options?.method==="POST" && response.url===login)
                    Object.defineProperty(response,"url",{value:home});
                return response;
            };
            window.rendered=[];
            window.FieldTransport={wake(){},identify:async()=>({actor:snap.actor,snapshot:snap})};
            window.FieldArchive={prime:async()=>{},has:async()=>true,
                render:async route=>{window.rendered.push(route);return true;}};
        },{snap:snapshot(43),login,home});
        await add(page,"field-identity","tablet-entry-fields");
        await page.locator("#tablet-phone").fill(phone);
        for(const accept of [false,true]){
            const attempt=posts+1;
            const arrived=new Promise(resolve=>{postReady=resolve;});
            await page.locator("#tablet-pin").fill(pin);
            const immediate=await page.locator("form").evaluate(form=>{
                const button=form.querySelector("button[type=submit]");
                const original=button.getBoundingClientRect();
                button.click();
                const busy=button.getBoundingClientRect();
                return {label:button.textContent,disabled:button.disabled,pending:form.dataset.crEntryPending,
                    original:[original.width,original.height],busy:[busy.width,busy.height],
                    fits:button.scrollWidth<=button.clientWidth,
                    icon:getComputedStyle(button,"::before").animationName};
            });
            const {original,busy,...state}=immediate;
            assert.deepEqual(state,{label:"Открываем…",disabled:true,pending:"login",fits:true,icon:"cr-entry-spin"});
            assert.deepEqual(busy,original);
            await arrived;
            await page.locator("form").evaluate(form=>{
                const submit=form.querySelector("button[type=submit]");
                submit.click();
                form.requestSubmit(submit);
                form.submit();
                form.reset();
            });
            assert.equal(posts,attempt);
            assert.equal(await page.locator("[data-field-notice]").count(),0);
            assert.equal(await page.locator("#tablet-pin").inputValue(),pin,"ignored repeats preserve the in-flight form");
            releasePost(accept);
            if(!accept){
                await page.getByText("Телефон или личный PIN не подошли.",{exact:true}).waitFor();
                assert.equal(await page.locator("#tablet-pin").inputValue(),"");
                assert.equal(await page.getByRole("button",{name:"Начать смену"}).isDisabled(),true);
                assert.equal(await page.locator("#tablet-phone").inputValue(),phone);
            }
        }
        await page.waitForFunction(()=>rendered.length || document.querySelector("[data-field-notice]"),null,{timeout:5000});
        assert.deepEqual(await page.locator("[data-field-notice]").allTextContents(),[]);
        assert.deepEqual(await page.evaluate(()=>window.rendered),["/mining-master/tablet/"]);
        assert.equal(await page.getByRole("button",{name:"Открываем…"}).isDisabled(),true);
        assert.equal(await page.evaluate(()=>FieldLedger.read().then(s=>s.shift.server_id)),43);
        assert.equal(await page.evaluate(()=>FieldLedger.read().then(s=>s.pending_count)),0);
        assert.equal(posts,2);
        assert.deepEqual(errors,[]);
    }finally{
        releasePost?.(false);
        await ctx.close();
    }
}

async function entry(browser,mode){
    const ctx=await browser.newContext({serviceWorkers:"block"}),page=await ctx.newPage(),intents=[];
    let serverId=mode==="resume"?42:null,serverVersion=1,nextServerId=43,transportBefore=mode!=="blocked",lost=false;
    try{
        await ctx.route("**/*",route=>{
            const req=route.request(),u=new URL(req.url());
            if(req.url()===home)return html(route,shell+(transportBefore?"":occupied));
            if(u.pathname.endsWith("/login/") && req.method()==="GET")
                return html(route,'<input name="csrfmiddlewaretoken" value="csrf">');
            if(u.pathname.endsWith("/login/") && req.method()==="POST"){
                const intent=new URLSearchParams(req.postData()).get("intent");
                intents.push(intent);
                if(intent==="start_shift" && transportBefore)serverId ||= nextServerId;
                if(mode==="ambiguous" && lost)return route.abort();
                return html(route,shell+(transportBefore?"":occupied));
            }
            return route.abort();
        });
        await page.goto(home);
        await add(page,"field-ledger");
        await page.evaluate(()=>{
            const fetchOriginal=window.fetch.bind(window);
            window.fetch=async (input,options)=>{
                const response=await fetchOriginal(input,options);
                if(String(input).endsWith("/login/") && options?.method==="POST" && response.ok)
                    Object.defineProperty(response,"url",{value:location.origin+"/mining-master/tablet/"});
                return response;
            };
            window.FieldTransport={wake(){},reconcileQueue:async()=>{}};
            window.rendered=[];
            window.FieldArchive={prime:async()=>{},capture:async()=>{},has:async()=>true,
                render:async route=>{window.rendered.push(route);return true;}};
        });
        // Read whatever shift the server decided at completion of the login request.
        const oldQueue=mode==="return-with-old-queue" || mode==="return-with-legacy-queue";
        const serverSnapshot=()=>({...snapshot(serverId,serverVersion),
            ...(oldQueue && serverId===44?{shift:{is_open:true,server_id:44,opened_at:new Date().toISOString(),
                local_shift_id:"00000000-0000-4000-8000-000000000044"}}:{})});
        await page.exposeFunction("readQaSnapshot",serverSnapshot);
        await page.evaluate(()=>window.FieldTransport.identify=async()=>{
            if(window.qaLegacyAfterLogin)return {legacy:true};
            const snapshot=await window.readQaSnapshot();return {actor:snapshot.actor,snapshot};
        });
        await add(page,"field-identity");
        const signIn=()=>page.evaluate(({phone,pin})=>FieldIdentity.signIn(phone,pin).then(()=>"",e=>e.message),{phone,pin});
        const read=()=>page.evaluate(()=>FieldLedger.read());

        if(mode==="blocked"){
            assert.match(await signIn(),/ещё не закрыл смену/);
            assert.deepEqual(intents,["start_shift"]);
            assert.equal((await read()).pending_count,0);
            return;
        }
        assert.equal(await signIn(),"");
        assert.equal((await read()).shift.server_id,mode==="resume"?42:43);
        assert.equal((await read()).pending_count,0);
        assert.deepEqual(intents,["start_shift"]);

        assert.deepEqual(await page.evaluate(()=>window.rendered),["/mining-master/tablet/"]);
        if(oldQueue){
            if(mode==="return-with-legacy-queue"){
                await page.evaluate(async snap=>{
                    await FieldLedger.ingest(snap);
                    await FieldLedger.openShift(snap.actor);
                    await FieldLedger.flush(async e=>({id:e.id,actor_id:e.actor_id,actor_key:e.actor_key,
                        actor_access_id:e.actor_access_id,status:"applied"}));
                },snapshot(null,2));
            }
            await page.evaluate(async()=>{
                await FieldLedger.command("live.assign",{truck_id:12});
                await FieldLedger.flush(async e=>({id:e.id,actor_id:e.actor_id,actor_key:e.actor_key,
                    actor_access_id:e.actor_access_id,status:"conflict",code:"assignment_changed"}));
                await FieldIdentity.finish();
            });
            const closed=await read();
            assert(closed.locked);
            assert.deepEqual(closed.outbox.map(e=>e.type),["live.assign","shift.close"]);
            serverId=44;serverVersion=3;
            await page.evaluate(snap=>FieldLedger.ingest(snap),serverSnapshot());
            assert((await read()).locked);
            assert.equal(await signIn(),"");
            const reopened=await read();
            assert.equal(reopened.shift.server_id,44);
            assert(reopened.shift.is_open && reopened.historical_queue_only);
            assert.deepEqual(reopened.outbox,closed.outbox);
            if(mode==="return-with-legacy-queue"){
                assert.equal(closed.outbox[0].server_shift_id,null);
                assert.equal(reopened.prior_queue_head,closed.outbox[0].id);
                await page.evaluate(()=>FieldLedger.flush(()=>{throw Error("unexpected send");}));
                assert.deepEqual((await read()).outbox,closed.outbox);
            }
            assert.deepEqual(intents,["start_shift","login"]);
            assert.equal(await page.evaluate(()=>window.rendered.at(-1)),"/mining-master/tablet/");
            await page.evaluate(()=>FieldLedger.command("live.move",{excavator_id:99}));
            const saved=await read();
            assert.equal(saved.outbox[2].server_shift_id,44);
            assert.deepEqual(saved.outbox.slice(0,2),closed.outbox);
            if(mode==="return-with-legacy-queue"){
                await page.evaluate(async snap=>{
                    const s=await FieldLedger.read(), events=FieldLedger.historicalPrefix(s);
                    if(events.length!==2)throw Error("original prefix missing");
                    const originals=await FieldIdentity.queueOriginals({...s,outbox:events});
                    const receipts=originals.map(({event,fingerprint})=>({id:event.id,sequence:event.sequence,
                        fingerprint,local_shift_id:event.local_shift_id,status:"conflict",resolved:true,
                        type:"master.field."+event.type,occurred_at:event.occurred_at,shift_id:null}));
                    try{
                        await FieldLedger.acceptClosedQueueArchive(originals,[receipts[0],receipts[0]],snap,null,true);
                        throw Error("duplicate receipt accepted");
                    }catch(e){if(e.code!=="archive_receipt_mismatch")throw e;}
                    const after=await FieldLedger.acceptClosedQueueArchive(originals,receipts,snap,null,true);
                    if(after.outbox.length!==1 || after.outbox[0].id!==s.outbox[2].id ||
                        !after.shift.is_open || after.shift.server_id!==44)throw Error("lost active shift or suffix");
                    for(const record of originals){
                        if((await FieldLedger.journal(record.id)).signature!==record.signature ||
                           (await FieldLedger.confirmation(record.id)).fingerprint!==record.fingerprint)throw Error("missing original/receipt");
                    }
                },serverSnapshot());
            }
            return;
        }
        if(mode==="finish"){
            await page.evaluate(()=>FieldIdentity.finish());
            const after=await read();
            assert(after.locked);
            assert(!after.shift.is_open);
            assert.deepEqual(after.outbox.map(e=>e.type),["shift.close"]);
            assert.deepEqual(await page.evaluate(()=>window.rendered),[
                "/mining-master/tablet/","/mining-master/tablet/login/"
            ]);
            return;
        }
        if(mode==="historic" || mode==="historic-unavailable"){
            serverId=null;serverVersion=3;nextServerId=44;
            await page.evaluate(async snap=>{
                await FieldLedger.command("live.assign",{truck_id:12});
                await FieldLedger.command("draft.save",{excavators:[]});
                await FieldLedger.flush(async e=>({id:e.id,actor_id:e.actor_id,actor_key:e.actor_key,
                    actor_access_id:e.actor_access_id,status:"conflict",code:"shift_closed",snapshot:snap}));
                window.archiveSteps=[];
                FieldTransport.queueReceipts=async()=>{
                    window.archiveSteps.push("check");
                    if(window.noArchive)throw Error("Сверка на сервере недоступна");
                    return {bound_shift:{id:43,closed_at:"2026-11-21T15:00:00Z"},receipts:[]};
                };
                FieldTransport.archiveClosedQueue=async(state,originals,closed)=>{
                    window.archiveSteps.push("archive");
                    const receipts=originals.map(({event,fingerprint})=>({id:event.id,sequence:event.sequence,
                        fingerprint,local_shift_id:event.local_shift_id,status:"conflict",resolved:true}));
                    return FieldLedger.acceptClosedQueueArchive(originals,receipts,snap,closed);
                };
            },snapshot(null,2));
            const before=await read();
            assert(before.server_shift_closed);
            if(mode==="historic-unavailable")await page.evaluate(()=>{window.noArchive=true;});
            assert.match(await page.evaluate(({phone})=>
                FieldIdentity.signIn(phone,"000000").then(()=>"",e=>e.message),{phone}),/не подошли/);
            assert.deepEqual(await page.evaluate(()=>window.archiveSteps),[]);
            if(mode==="historic-unavailable"){
                assert.match(await signIn(),/Сверка на сервере недоступна/);
                assert.deepEqual(await page.evaluate(()=>window.archiveSteps),["check"]);
                assert.deepEqual((await read()).outbox,before.outbox);
                assert.deepEqual(intents,["start_shift"]);
                assert.deepEqual(await page.evaluate(()=>window.rendered),["/mining-master/tablet/"]);
            }else{
                assert.equal(await signIn(),"");
                assert.deepEqual(await page.evaluate(()=>window.archiveSteps),["check","archive"]);
                assert.deepEqual(intents,["start_shift","start_shift"]);
                assert.equal((await read()).shift.server_id,44);
                assert.equal((await read()).pending_count,0);
                const stillThere=await page.evaluate(ids=>Promise.all(ids.map(id=>FieldLedger.journal(id))),before.outbox.map(e=>e.id));
                assert(stillThere.every((e,i)=>e?.signed_bytes===before.outbox[i].signed_bytes));
            }
            return;
        }

        if(["offline","ambiguous"].includes(mode)){
            await page.evaluate(async snap=>FieldLedger.ingest(snap),snapshot(null));
            serverId=null;
            if(mode==="offline"){
                await ctx.setOffline(true);
                assert.equal(await signIn(),"");
                assert.equal((await read()).shift.server_id,null);
                assert.deepEqual((await read()).outbox.map(e=>e.type),["shift.open"]);
                await page.evaluate(snap=>FieldLedger.ingest(snap),snapshot(null,2));
                assert.equal((await read()).server_shift_closed,false);
            }else{
                lost=true;
                assert.match(await signIn(),/Ответ на начало смены потерян/);
                assert.equal((await read()).pending_count,0);
                assert.equal(serverId,43);
                lost=false;
                assert.equal(await signIn(),"");
                assert.equal((await read()).shift.server_id,43);
                assert.equal((await read()).pending_count,0);
            }
        }
        if(mode==="verify-lost"){
            await page.evaluate(async snap=>{await FieldLedger.ingest(snap);window.qaLegacyAfterLogin=true;},snapshot(null));
            serverId=null;
            assert.match(await signIn(),/Нет связи с системой/);
            assert.equal(serverId,43);
            assert.equal((await read()).pending_count,0);
        }
        if(mode==="pending-close" || mode==="pending-close-ack"){
            await page.evaluate(async()=>{await FieldLedger.closeShift();});
            serverId=null;
            if(mode==="pending-close"){
                assert.match(await signIn(),/Дождитесь сверки/);
                assert.deepEqual(intents,["start_shift","login"]);
                assert.deepEqual((await read()).outbox.map(e=>e.type),["shift.close"]);
            }else{
                await page.evaluate(()=>FieldTransport.reconcileQueue=()=>FieldLedger.flush(async e=>({
                    id:e.id,actor_key:e.actor_key,actor_id:e.actor_id,actor_access_id:e.actor_access_id,status:"applied"
                })));
                assert.equal(await signIn(),"");
                assert.deepEqual(intents,["start_shift","login","start_shift"]);
                assert.equal((await read()).pending_count,0);
            }
        }
        if(mode==="archive-duplicate"){
            const sent=[];
            await page.exposeFunction("recordArchiveDelivery",type=>sent.push(type));
            await page.evaluate(async({a,closed})=>{
                await FieldLedger.ingest(closed);
                await FieldLedger.putTicket(a.key,a.generation,"old-ticket");
                await FieldLedger.openShift(a);
                await FieldLedger.flush(async e=>({id:e.id,actor_key:e.actor_key,actor_id:e.actor_id,
                    actor_access_id:e.actor_access_id,status:"conflict",code:"shift_occupied",snapshot:closed}));
                const rejected=await FieldLedger.read();
                if(!rejected.server_shift_closed || !rejected.can_finish_local_shift || rejected.shift.server_id)
                    throw Error("Rejected opening must remain available for local completion only");
                const denied=await FieldLedger.command("live.assign",{}).then(()=>false,e=>e.code==="own_shift_required");
                if(!denied)throw Error("A rejected opening must not authorize work");
                const board=document.createElement("section"), slot=document.createElement("div");
                board.className="dispatcher-board";
                slot.className="dispatcher-shift-slot";
                board.append(slot);document.body.append(board);
                await FieldIdentity.paint();
                if(!board.classList.contains("is-readonly") || !slot.querySelector('button[value="end_shift"]'))
                    throw Error("The usual shift finish action must stay visible on the readonly board");
                await FieldIdentity.finish();
                board.remove();
                window.FieldTransport.reconcileQueue=()=>FieldLedger.flush(async e=>{
                    await window.recordArchiveDelivery(e.type);
                    const ack={id:e.id,actor_key:e.actor_key,actor_id:e.actor_id,actor_access_id:e.actor_access_id,status:"applied"};
                    if(e.type==="conflict.resolve"){
                        if(e.payload.decision!=="archive_duplicate_shift")throw Error("unexpected resolution");
                        ack.resolved_event_id=e.payload.event_id;
                    }
                    return ack;
                });
            },{a,closed:snapshot(null,2)});
            serverVersion=3;
            const original=(await read()).outbox.map(e=>e.id);
            assert.equal(await signIn(),"");
            assert.deepEqual(intents,["start_shift","login"]);
            assert.deepEqual(sent,["conflict.resolve","shift.close"]);
            assert.equal((await read()).pending_count,0);
            assert.equal((await read()).shift.server_id,43);
            assert(await page.evaluate(async ids=>(await Promise.all(ids.map(id=>FieldLedger.journal(id)))).every(Boolean),original));
        }
    } finally { await ctx.close(); }
}

async function firstPinWithPreviousShift(browser,mode){
    const ctx=await browser.newContext({serviceWorkers:"block"}),page=await ctx.newPage();
    page.setDefaultTimeout(6000);
    const login=home+"login/",activate=home+"activate/",entryUrl=login+"?intent=start_shift";
    const syncPath=new URL(home+"field-sync/").pathname;
    const initialCode="374829",newPin="864286";
    const oldActor={...a,key:"phone:"+"f".repeat(64),id:5,access_id:15,generation:"previous-master"};
    const oldSnapshot={...snapshot(41),actor:oldActor};
    const entryHtml='<!doctype html><meta charset="utf-8"><form method="post" action="'+login+'" data-tablet-shift-entry>'+
        '<input name="phone"><input name="access_code" type="password"><button>Начать смену</button></form>';
    const activateHtml='<!doctype html><meta charset="utf-8"><form method="post" action="'+activate+'" data-tablet-shift-entry>'+
        '<input name="csrfmiddlewaretoken" type="hidden" value="activation-token">'+
        '<input name="new_access_code" type="password"><input name="confirm_access_code" type="password">'+
        '<button>Сохранить PIN</button></form>';
    let active=false,serverShift=null,previousOpen=mode==="handover",confirmWithoutLogin=false;
    const requests=[],sent=[],errors=[];
    page.on("pageerror",error=>errors.push(error.message));
    try{
        await ctx.route("**/*",route=>{
            const req=route.request(),url=req.url();
            if(new URL(url).pathname===syncPath){
                if(req.method()==="GET"){
                    if(new URL(url).searchParams.has("challenge"))
                        return json(route,200,{protocol:"master-field/2",challenge:"qa-pin-handoff",
                            csrf_token:"active-token",server_time:new Date().toISOString()});
                    if(!active)return json(route,403,{status:"auth"});
                    return json(route,200,{protocol:"master-field/2",ticket:"current-grant",snapshot:{
                        ...snapshot(serverShift,2),blocking_shift:mode==="occupied"?{server_id:42}:previousOpen?{server_id:41}:null,
                    }});
                }
                const {event,ticket}=req.postDataJSON();
                if(event.type==="shift.close" && !active && !confirmWithoutLogin)
                    return json(route,403,{id:event.id,actor_id:event.actor_id,actor_key:event.actor_key,
                        actor_access_id:event.actor_access_id,status:"auth",code:"access_revoked"});
                if(event.type==="shift.close")previousOpen=false;
                sent.push({type:event.type,ticket,shift:event.server_shift_id});
                return json(route,200,{id:event.id,actor_id:event.actor_id,actor_key:event.actor_key,
                    actor_access_id:event.actor_access_id,server_shift_id:event.server_shift_id,status:"applied",
                    ...(event.type==="shift.close"?{reconciliation:mode==="handover"?"replayed_historical_close":"already_closed"}:{})});
            }
            if(req.method()==="GET"){
                if(url===entryUrl)return html(route,entryHtml);
                if(url===login+"?intent=login")return html(route,'<input name="csrfmiddlewaretoken" value="login-token">');
                if(url===activate)return html(route,activateHtml);
                if(url===home)return html(route,shell+'<input name="csrfmiddlewaretoken" value="active-token">'+(mode==="occupied"?occupied:""));
                return route.abort();
            }
            const data=new URLSearchParams(req.postData());
            if(url===login){
                assert.equal(data.get("access_code"),initialCode);
                assert.equal(data.get("intent"),"login");
                requests.push("prepare");
                return html(route,activateHtml);
            }
            if(url===activate){
                assert.equal(data.get("new_access_code"),newPin);
                assert.equal(data.get("confirm_access_code"),newPin);
                requests.push("activate");
                if(mode==="forbidden")return route.fulfill({status:403,body:"Forbidden"});
                if(mode==="expired")return html(route,entryHtml);
                active=true;
                return html(route,shell+'<input name="csrfmiddlewaretoken" value="active-token">'+(mode==="occupied"?occupied:""));
            }
            if(url===home){
                assert.equal(data.get("action"),"start_shift");
                assert.equal(data.get("csrfmiddlewaretoken"),"active-token");
                assert.equal(data.has("reauth_access_code"),false);
                assert.equal(active,true);
                assert(["free","handover"].includes(mode));
                assert.equal(previousOpen,false);
                requests.push("start");
                serverShift=43;
                return html(route,shell);
            }
            return route.abort();
        });
        await ctx.addInitScript({content:
            readFileSync(path.join(assets,"field-ledger.js"),"utf8")+
            `
            window.rendered=[];
            window.nativeEvents=[];
            window.CopperFieldPage={postMessage:message=>window.nativeEvents.push(JSON.parse(message))};
            const fetchOriginal=window.fetch.bind(window);
            window.fetch=async(input,options)=>{
                const response=await fetchOriginal(input,options);
                if(response.ok && options?.method==="POST"){
                    // Playwright routing cannot intercept each redirected request.
                    const destinations=${JSON.stringify({[login]:activate,[activate]:mode==="expired"?login:home})};
                    const destination=destinations[response.url];
                    if(destination)Object.defineProperty(response,"url",{value:destination});
                }
                return response;
            };
            window.FieldArchive={prime:async()=>{},has:async()=>true,
                render:async route=>{window.rendered.push(route);return true;}};
            `+
            readFileSync(path.join(assets,"field-transport.js"),"utf8")+
            readFileSync(path.join(assets,"field-identity.js"),"utf8")
        });
        await page.goto(entryUrl);
        const previous=await page.evaluate(async({snapshot,grant})=>{
            await FieldLedger.selectActor(snapshot.actor);
            await FieldLedger.ingest(snapshot);
            await FieldLedger.closeShift();
            await FieldLedger.flush(async event=>({id:event.id,actor_id:event.actor_id,actor_key:event.actor_key,
                actor_access_id:event.actor_access_id,status:"auth"}));
            if(grant)await FieldLedger.putTicket(snapshot.actor.key,snapshot.actor.generation,"original-grant");
            const state=await FieldLedger.read();
            return {outbox:state.outbox,shift:state.shift};
        },{snapshot:oldSnapshot,grant:["free","handover","background"].includes(mode)});
        assert.equal(previous.outbox.length,1);
        assert.equal(previous.outbox[0].status,"auth");
        assert.equal(previous.shift.is_open,false);

        if(mode==="background"){
            confirmWithoutLogin=true;
            await page.reload();
            await page.evaluate(()=>FieldTransport.reconcileQueue());
            const state=await page.evaluate(()=>FieldLedger.read());
            assert.deepEqual(state.outbox,[]);
            assert.equal(state.locked,true);
            assert.deepEqual(requests,[]);
            assert.deepEqual(sent,[{type:"shift.close",ticket:"original-grant",shift:41}]);
            assert.equal((await page.evaluate(id=>FieldLedger.confirmation(id),previous.outbox[0].id)).status,"applied");
            assert.deepEqual(await page.evaluate(()=>window.nativeEvents.filter(event=>event.op==="shift_close_ack")),
                [{op:"shift_close_ack",sequence:previous.outbox[0].sequence,shift:41,reconciliation:"already_closed",pending:0}]);
            return;
        }

        await page.locator('[name=phone]').fill(phone);
        await page.locator('[name=access_code]').fill(initialCode);
        await page.getByRole("button",{name:"Начать смену"}).click();
        await page.waitForURL(activate);
        await page.locator('[name=new_access_code]').fill(newPin);
        await page.locator('[name=confirm_access_code]').fill(newPin);
        await page.getByRole("button",{name:"Сохранить PIN"}).click();
        if(mode==="free" || mode==="handover"){
            await page.waitForFunction(()=>window.rendered.length===1,null,{timeout:5000});
            const state=await page.evaluate(()=>FieldLedger.read());
            assert.equal(state.actor.key,a.key);
            assert.equal(state.shift.server_id,43);
            assert.equal(state.shift.is_open,true);
            assert.deepEqual(state.outbox,[]);
            assert.deepEqual(requests,["prepare","activate","start"]);
            const receipt=await page.evaluate(id=>FieldLedger.confirmation(id),previous.outbox[0].id);
            assert.equal(receipt.status,"applied");
            const original=await page.evaluate(id=>FieldLedger.journal(id),previous.outbox[0].id);
            assert.equal(original.signature,previous.outbox[0].signature);
            assert.equal(original.signed_bytes,previous.outbox[0].signed_bytes);
            const placementReceipt=await page.evaluate(async()=>{
                const state=await FieldLedger.command("live.assign",{truck_id:11,excavator_id:21});
                await FieldTransport.reconcileQueue();
                return FieldLedger.confirmation(state.last_event_id);
            });
            assert.equal(placementReceipt?.status,"applied");
            assert.equal(placementReceipt.server_shift_id,43);
            assert.deepEqual(sent,[{type:"shift.close",ticket:"original-grant",shift:41},
                {type:"live.assign",ticket:"current-grant",shift:43}]);
        }else{
            await page.waitForURL(entryUrl,{timeout:5000});
            const notice=await page.locator("[data-field-notice]").textContent();
            const expected={occupied:/Личный PIN сохранён.*не закрыл смену/su,
                blocked:/Личный PIN сохранён.*сверки/su,forbidden:/Не удалось подтвердить сохранение PIN/u,expired:/Не удалось подтвердить сохранение PIN/u};
            assert.match(notice,expected[mode]);
            assert.deepEqual(await page.evaluate(()=>FieldLedger.read().then(state=>state.outbox)),previous.outbox);
            assert.deepEqual(requests,["prepare","activate"]);
            assert.deepEqual(sent,[]);
            assert.equal(active,mode==="occupied" || mode==="blocked");
        }
        assert.deepEqual(errors,[]);
    }finally{await ctx.close();}
}

async function reconnect(browser,mode){
    const ctx=await browser.newContext({serviceWorkers:"block"}),page=await ctx.newPage(),sent=[];
    const own=mode!=="foreign";
    try{
        await ctx.route("**/*",route=>{
            const req=route.request(),u=new URL(req.url());
            if(req.url()===home)return html(route,shell);
            if(!u.pathname.endsWith("/field-sync/"))return route.abort();
            if(req.method()==="GET"){
                if(u.searchParams.has("challenge"))return json(route,200,{protocol:"master-field/2",challenge:"qa",csrf_token:"csrf",server_time:new Date().toISOString()});
                return json(route,200,{protocol:"master-field/2",ticket:"ticket",grant_until:a.grant_until,snapshot:snapshot(own?42:null,2)});
            }
            const e=req.postDataJSON().event;
            sent.push(e.type);
            assert.equal(e.type,"conflict.resolve");
            const response={id:e.id,actor_id:e.actor_id,actor_access_id:e.actor_access_id,actor_key:e.actor_key,
                status:"applied",resolved_event_id:e.payload.event_id,snapshot:snapshot(42,2)};
            return json(route,200,response);
        });
        await page.goto(home);
        await add(page,"field-ledger");
        await page.evaluate(async({a,first,mode})=>{
            await FieldLedger.selectActor(a);await FieldLedger.ingest(first);await FieldLedger.openShift(a);
            if(mode==="dependent")await FieldLedger.command("live.assign",{});
            await FieldLedger.flush(async e=>({id:e.id,actor_id:e.actor_id,actor_access_id:e.actor_access_id,actor_key:e.actor_key,
                status:"conflict",code:"shift_occupied"}));
        },{a,first:snapshot(null),mode});
        await add(page,"field-transport");
        const state=await page.evaluate(async()=>{await FieldTransport.refresh();return FieldLedger.read();});
        if(mode==="own"){
            assert.deepEqual(sent,["conflict.resolve"]);
            assert.equal(state.shift.server_id,42);
            assert.equal(state.shift.opened_at,"2026-11-21T00:00:00Z");
            assert.equal(state.pending_count,0);
            const resolved=Object.values(state.receipts).find(r=>r.resolved_by);
            assert(resolved);
        }else{
            assert.deepEqual(sent,[]);
            assert.equal(state.outbox[0].status,"conflict");
            assert.equal(state.pending_count,mode==="dependent"?2:1);
        }
    } finally { await ctx.close(); }
}

async function coldStart(browser,mode){
    const context=await browser.newContext({serviceWorkers:"block",viewport:{width:1280,height:768}});
    try{
        const page=await context.newPage();
        const bootstrap=readFileSync(path.join(assets,"tablet-planning-offline.html"),"utf8");
        const bootstrapMode=["bootstrap","late-snapshot"].includes(mode);
        const routeToOpen=bootstrapMode?home:home+"login/"+(mode==="explicit"?"?intent=start_shift":"");
        const welcomed='<main class="tablet-auth-welcome"><h1>Горный мастер</h1></main>';
        const read=name=>readFileSync(path.join(assets,name+".js"),"utf8");
        const traffic=[];
        await context.route("**/*",route=>{
            const url=route.request().url();
            if(url.endsWith("/field-sync/")){
                traffic.push(url);
                return json(route,200,{protocol:"master-field/2"});
            }
            if(url===routeToOpen)return html(route,bootstrapMode?bootstrap:welcomed);
            if(url===home+"qa-seed")return html(route,"<!doctype html><html><body></body></html>");
            return route.abort();
        });
        await context.addInitScript({content:read("field-ledger")});
        await page.goto(home+"qa-seed");
        await page.evaluate(async({actor,snap,lock})=>{
            await FieldLedger.selectActor(actor);
            await FieldLedger.ingest(snap);
            if(lock)await FieldLedger.lock();
        },{actor:a,snap:snapshot(mode==="locked"?null:42),lock:mode==="locked"});
        await context.addInitScript({content:`
            window.restoredPages=[];
            window.FieldArchive={render:async(route,{actor})=>{
                restoredPages.push({route,actor:actor?.key??null});
                return true;
            }};
            window.CopperFieldPage={postMessage(){}};
            `+read("field-identity")});
        assert.equal((await page.goto(routeToOpen)).status(),200);
        if(mode==="bootstrap"){
            assert.equal(await page.evaluate(()=>FieldIdentity.recover()),true);
            assert.equal(await page.evaluate(()=>fetch("/mining-master/tablet/field-sync/").then(r=>r.status)),200);
            assert.equal(await page.evaluate(()=>fetch("https://unrelated.example/field-sync/").then(()=>false,()=>true)),true);
            assert.deepEqual(traffic,[home+"field-sync/"]);
        }
        if(["welcome","locked"].includes(mode))await page.waitForFunction(()=>window.restoredPages.length===1);
        if(mode==="late-snapshot"){
            await page.evaluate(()=>{
                const detail={link:"ok",last_snapshot_at:new Date().toISOString()};
                window.dispatchEvent(new CustomEvent("fieldtransportchange",{detail}));
                window.dispatchEvent(new CustomEvent("fieldtransportchange",{detail}));
            });
            await page.waitForFunction(()=>window.restoredPages.length===1);
        }
        const actual=await page.evaluate(async()=>({requests:window.restoredPages,state:await FieldLedger.read()}));
        assert.deepEqual(actual.requests,["bootstrap","welcome","late-snapshot"].includes(mode)?
            [{route:"/mining-master/tablet/",actor:a.key}]:mode==="locked"?
            [{route:"/mining-master/tablet/login/",actor:null}]:[]);
        assert.equal(actual.state.shift.server_id,mode==="locked"?null:42);
        assert.equal(actual.state.pending_count,0);
    }finally{await context.close();}
}

async function offlineVersionedBoot(browser,closed=false){
    const context=await browser.newContext({serviceWorkers:"block",viewport:{width:1280,height:768}});
    try{
        const root="/mining-master/tablet/";
        const archived='<html><body data-app-role-code="mining_master">'+
            '<div class="dispatcher-board" data-dispatcher-own-shift-open="true"></div></body></html>';
        const boot=readFileSync(path.join(assets,"tablet-planning-offline.html"),"utf8");
        const code=name=>readFileSync(path.join(assets,name+".js"),"utf8");
        const page=await context.newPage();
        const bootstrap=home+"?qa-bootstrap=1";
        await context.route("**/*",route=>{
            if(route.request().url()===bootstrap)return html(route,boot);
            if(route.request().url()===home+"qa-seed")return html(route,"<!doctype html><html><body></body></html>");
            return route.abort();
        });
        await context.addInitScript({content:code("field-ledger")+"\n"+code("field-archive")});
        await page.goto(home+"qa-seed");
        const originals=await page.evaluate(async({actor,snap,raw,root,closed})=>{
            window.FieldIdentity={confirmScope:async()=>true};
            await FieldLedger.selectActor(actor);
            await FieldLedger.ingest(snap);
            await FieldArchive.capture(root,actor,{raw});
            if(closed){
                await FieldLedger.command("live.assign",{truck_id:12});
                await FieldLedger.command("draft.save",{excavators:[]});
                await FieldLedger.flush(async e=>({
                    id:e.id,actor_id:e.actor_id,actor_key:e.actor_key,actor_access_id:e.actor_access_id,
                    status:"conflict",code:"shift_closed",
                    snapshot:{...snap,server_version:2,shift:{is_open:false}}
                }));
            }
            return (await FieldLedger.read()).outbox;
        },{actor:a,snap:snapshot(42),raw:archived,root,closed});
        await context.addInitScript({content:'window.recoveryPosts=[];window.CopperFieldPage={postMessage:msg=>recoveryPosts.push(JSON.parse(msg))};\n'+code("field-identity")});
        await page.goto(bootstrap+"#cr-saved-board="+encodeURIComponent(root+"?app=74"));
        await context.setOffline(true);
        assert.equal(await page.evaluate(()=>navigator.onLine),false);
        assert.equal(await page.evaluate(()=>FieldIdentity.recover()),true);
        const recovered=await page.evaluate(()=>recoveryPosts.find(entry=>entry.route));
        assert.match(recovered.html,/data-cr-field-local="true"/);
        if(closed){
            assert.equal(recovered.route,root+"login/");
            const form=await page.evaluate(html=>{
                const doc=new DOMParser().parseFromString(html,"text/html");
                const entry=doc.querySelector("form[data-tablet-shift-entry]");
                return {
                    fields:[...entry.querySelectorAll("input:not([type=hidden])")].map(x=>[x.name,x.inputMode,x.type]),
                    submit:entry.querySelector("button[type=submit]").textContent,
                    intent:entry.elements.intent.value,
                    forms:doc.forms.length
                };
            },recovered.html);
            assert.deepEqual(form,{fields:[["phone","numeric","text"],["access_code","numeric","password"]],
                submit:"Начать смену",intent:"start_shift",forms:1});
            assert.doesNotMatch(recovered.html,/dispatcher-board|dispatcher-active-badge/);
            assert.deepEqual(await page.evaluate(()=>FieldLedger.read().then(state=>state.outbox)),originals);
        }else{
            assert.equal(recovered.route,root);
            assert.match(recovered.html,/data-dispatcher-own-shift-open="true"/);
        }
        assert.equal(await page.evaluate(()=>FieldLedger.read().then(state=>state.shift.server_id)),42);
        assert.equal(await page.evaluate(()=>FieldArchive.routeOf("/mining-master/tablet/login/?intent=start_shift")),
            root+"login/?intent=start_shift");
        assert.equal(await page.evaluate(()=>FieldArchive.routeOf("/mining-master/tablet/reports/volume/?date=2026-11-21")),
            root+"reports/volume/?date=2026-11-21");
    }finally{await context.close();}
}

(async()=>{
    const browser=await chromium.launch({headless:true,channel:process.env.COPPER_CHROMIUM_CHANNEL});
    try{
        for(const mode of ["free","handover","background","blocked","occupied","forbidden","expired"]){
            await firstPinWithPreviousShift(browser,mode);console.log("first PIN with previous shift "+mode+" OK");
        }
        if(process.argv.includes("--first-pin"))return;
        for(const width of [1280,390]){
            await pendingEntry(browser,width);
            console.log("entry "+width+" immediate feedback, duplicate guard and retry OK");
        }
        for(const mode of ["resume","new","finish","return-with-old-queue","return-with-legacy-queue","historic","historic-unavailable","blocked","offline","ambiguous","verify-lost","pending-close","pending-close-ack","archive-duplicate"]){
            await entry(browser,mode);console.log("entry "+mode+" OK");
        }
        for(const mode of ["own","foreign","dependent"]){
            await reconnect(browser,mode);console.log("reconnect "+mode+" OK");
        }
        for(const mode of ["bootstrap","welcome","locked","explicit","late-snapshot"]){
            await coldStart(browser,mode);console.log("cold start "+mode+" OK");
        }
        await offlineVersionedBoot(browser);console.log("versioned cold start uses the personal board offline OK");
        await offlineVersionedBoot(browser,true);console.log("known closed shift opens the credential form directly and preserves its queue OK");
    }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
