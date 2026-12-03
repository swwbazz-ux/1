// Check the native journal against the original pult DOM mutation library in real Chromium.
// The browser intercepts all traffic, including the real site's host, before it leaves the fixture.
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
const {chromium}=require(process.env.COPPER_PLAYWRIGHT_MODULE||"playwright");
const root=path.resolve(__dirname,"../../.."),assets=path.join(__dirname,"../profiles/mining_master_tablet/assets/tablet");
const home="https://mining-master.driverform.ru/mining-master/tablet/", reports=home+"reports/templates/";
const out=path.resolve(process.argv[2]||path.join(root,"qa_artifacts/field-live-actions"));fs.mkdirSync(out,{recursive:true});
const read=(base,name)=>fs.readFileSync(path.join(base,name),"utf8");
const actor={verified:true,key:"qa:local-board",generation:"qa-live",id:7,access_id:11,role:"mining_master",grant_until:new Date(Date.now()+3600000).toISOString()};
const inventory={excavators:[{id:1,number:"1"},{id:2,number:"2"}],trucks:[{id:10,number:"10"}]};
const live={excavators:[{excavator_id:1,truck_ids:[10]},{excavator_id:2,truck_ids:[]}]};
const snapshot={actor,inventory,live,server_version:1,shift:{is_open:true,server_id:3}};
const cardPath=home+"dispatcher/control/card/equipment/10/?state_version=1";
const tile='<article data-dispatcher-drag="truck" data-equipment-id="10" class="dispatcher-truck-tile complex-truck-tile status-gray"><strong>10</strong><span>На разгрузку</span></article>';
function card(id,trucks=""){
    return '<section class="dispatcher-complex-card" data-dispatcher-drag="complex" data-equipment-id="'+id+'" data-zone-id="z'+id+'" data-dispatcher-drop="complex">'+
        '<span class="complex-state-chip">Назначена</span><div class="dispatcher-plan-strip"><strong>0%</strong><span>0 / 7 000 м³</span></div>'+
        '<span class="complex-kpi is-zero" data-kpi="trucks"><b>0<small>/0</small></b></span>'+
        '<span class="complex-kpi" data-kpi="plan"><b>0%</b></span><span class="complex-kpi" data-kpi="volume"><strong>0<small>м³</small></strong></span>'+
        '<span class="complex-kpi" data-kpi="dispatched"><b>0</b></span>'+
        '<div class="complex-assigned-trucks">'+trucks+'</div></section>';
}
function plan(fact,percent,loop=percent,loops=0){
    return {plan_status:"assigned",plan_status_label:"План назначен",plan_group_name:"Экскаваторы",
        plan_calculation_mode:"volume",plan_value:"7 000",completed_value:fact,progress_percent:percent,
        progress_loop_percent:loop,progress_completed_loops:loops,progress_phase:loops?"amber":"green",
        unit:"м³",fact_plan_label:fact+" / 7 000 м³"};
}
function snapshotCards(fact,percent,output={volume_m3:fact,dispatched_count:10}){
    return {
        "complex:1":{card:{id:"complex-equipment-1",status_key:"green",status_label:"В работе",plan:plan(fact,percent),shift_output:output}},
        "equipment:10":{card:{id:"10",status_key:"blue",status_label:"На погрузку",plan:plan("8 400",120,20,1),shift:{id:30}}}
    };
}
const board='<main class="dispatcher-shell"><div class="dispatcher-board" data-operational-state-version="1">'+
    '<span class="dispatcher-active-badge"><span class="dispatcher-active-avatar">МТ</span>'+
    '<span class="dispatcher-active-text"><strong>Мастер Т.</strong><small>горный мастер</small></span></span>'+
    '<div class="dispatcher-shift-slot"></div>'+card(1,tile)+card(2)+'<div class="dispatcher-trucks"></div></div></main><div id="dialog" hidden><div role="dialog" aria-modal="true">Подтвердите действие</div></div>';
const template='<form method="post"><input name="name"><input type="checkbox" name="columns" value="truck" checked><button>Сохранить</button></form><table><tbody></tbody></table>';
const checks={},ok=(k,value)=>{assert(value,k);checks[k]=true;};
(async()=>{
    const browser=await chromium.launch({headless:true,channel:process.env.COPPER_CHROMIUM_CHANNEL}),ctx=await browser.newContext({
        viewport:{width:1280,height:768}
    }),p=await ctx.newPage(),direct=[];
    let cardOnline=false,cardReads=0;
    const err=[];p.on("pageerror",e=>err.push(e.message));
    await ctx.route("**/*",route=>{
        const req=route.request();
        if(req.method()!=="GET"){direct.push(req.url());return route.abort("blockedbyclient");}
        if(req.url()===cardPath && cardOnline){cardReads++;return route.fulfill({contentType:"application/json",body:JSON.stringify({
            contract:"dispatcher-equipment-detail-v1",card_key:"10",operational_state_version:1,card:{name:"Проверенная машина №10"}})});}
        if(![home,reports].includes(req.url()))return route.abort("internetdisconnected");
        const css=read(assets,"mining-master-tablet.css");
        const badgeRule=css.match(/html\.cr-mm-tablet \.dispatcher-board\[data-dispatcher-own-shift-open="false"\] \.dispatcher-active-badge \{[^}]+\}/)?.[0];
        assert(badgeRule);
        return route.fulfill({contentType:"text/html",body:'<!doctype html><html class="cr-mm-tablet" data-cr-field-local><head><style>'+
            badgeRule+'</style></head><body>'+(req.url()===reports?template:board)+'</body></html>'});
    });
    const tag=read(path.join(root,"СИСТЕМА_MVP/backend/static/js"),"dispatcher-board-mutations-v1.js");
    const fieldInit=[tag,read(assets,"field-ledger.js"),
        'window.FieldTransport={setBusy:fn=>FieldLedger.setBusy(fn),idle:()=>FieldLedger.reconcile(),status:{connected:false}};',
        'window.createDispatcherTransport=()=>({getQueueState:()=>({}),readQueue:()=>[]});',
        read(assets,"field-live-actions.js"),
        'window.addEventListener("DOMContentLoaded",()=>createDispatcherBoardMutations());'].join("\n");
    await ctx.addInitScript({content:fieldInit});
    const truckAt=id=>p.locator('.dispatcher-complex-card[data-equipment-id="'+id+'"] [data-dispatcher-drag="truck"]');
    try{
        await p.goto(home);await p.evaluate(s=>FieldLedger.ingest(s),snapshot);
        const one=p.locator('.dispatcher-complex-card[data-equipment-id="1"]');
        const fact=one.locator('.dispatcher-plan-strip span');
        const oldTruck=await truckAt(1).elementHandle();
        // The signed snapshot works with the cached board and no browser session or event stream.
        await p.evaluate(c=>FieldLedger.ingest(c),{...snapshot,cards:snapshotCards("5 900",84)});
        await p.waitForFunction(()=>document.querySelector(".dispatcher-plan-strip span")?.textContent==="5 900 / 7 000 м³");
        ok("snapshot_updates_complex_plan_at_same_version",
            await one.getAttribute("data-plan-loop-percent")==="84"&&await one.evaluate(el=>el.style.getPropertyValue("--complex-progress"))==="84%");
        ok("snapshot_updates_independent_complex_output",
            await one.locator('[data-kpi="volume"] strong').textContent()==="5 900м³"&&
            await one.locator('[data-kpi="dispatched"] b').textContent()==="10");
        ok("snapshot_updates_truck_without_replacing_draggable_node",await oldTruck.evaluate(el=>el.isConnected&&
            el.classList.contains("status-blue")&&!el.classList.contains("status-gray")&&el.querySelector("span").textContent==="На погрузку"&&
            el.querySelector(".dispatcher-plan-loop-badge")?.textContent==="×1"&&el.style.getPropertyValue("--tile-progress")==="20%"));
        ok("unchanged_snapshot_leaves_tile_geometry_attributes_untouched",await p.evaluate(async c=>{
            const changes=[];
            const observer=new MutationObserver(records=>changes.push(...records));
            observer.observe(document.querySelector(".dispatcher-board"),{
                subtree:true,childList:true,attributes:true,
                attributeFilter:["style","data-plan-loop-percent","aria-label"]
            });
            await FieldLedger.ingest(c);
            await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
            observer.disconnect();
            return changes.length===0;
        },{...snapshot,cards:snapshotCards("5 900",84)}));
        await p.locator("#dialog").evaluate(el=>el.hidden=false);
        await p.evaluate(c=>FieldLedger.ingest(c),{...snapshot,cards:snapshotCards("6 300",90)});
        ok("snapshot_keeps_open_dialog_and_card_values",await fact.textContent()==="5 900 / 7 000 м³");
        await p.locator("#dialog").evaluate(el=>el.hidden=true);
        await p.waitForFunction(()=>document.querySelector(".dispatcher-plan-strip span")?.textContent==="6 300 / 7 000 м³");
        ok("snapshot_refreshes_complex_after_dialog_closes",await one.locator('[data-kpi="plan"] b').textContent()==="90%");

        const tonsPlan=snapshotCards("6 300",90,{volume_m3:"2 400",dispatched_count:31});
        Object.assign(tonsPlan["complex:1"].card.plan,{
            unit:"т",plan_calculation_mode:"tonnage",fact_plan_label:"6 300 / 7 000 т"
        });
        const withoutPlan=p.locator('.dispatcher-complex-card[data-equipment-id="2"]');
        await withoutPlan.locator('[data-kpi="volume"]').evaluate(node=>{
            node.innerHTML='<b>0<small>т</small></b>';
        });
        tonsPlan["complex:2"]={card:{id:"complex-equipment-2",shift_output:{volume_m3:"0",dispatched_count:1}}};
        await p.evaluate(c=>FieldLedger.ingest(c),{...snapshot,cards:tonsPlan});
        await p.waitForFunction(()=>document.querySelector(".dispatcher-plan-strip span")?.textContent==="6 300 / 7 000 т");
        ok("snapshot_keeps_volume_in_cubic_metres_with_tonnage_plan",
            await one.locator('[data-kpi="volume"] strong').textContent()==="2 400м³"&&
            await one.locator('[data-kpi="dispatched"] b').textContent()==="31");
        ok("snapshot_corrects_old_zero_volume_and_updates_dispatches_without_a_plan",
            await withoutPlan.locator('[data-kpi="volume"] b').textContent()==="0м³"&&
            await withoutPlan.locator('[data-kpi="dispatched"] b').textContent()==="1");

        await p.evaluate(async c=>{
            document.documentElement.removeAttribute("data-cr-field-local");
            FieldTransport.status.snapshot_source="device_ticket";
            await FieldLedger.ingest(c);
        },{...snapshot,cards:snapshotCards("6 580",94)});
        await p.waitForFunction(()=>document.querySelector(".dispatcher-plan-strip span")?.textContent==="6 580 / 7 000 м³");
        ok("signed_refresh_updates_existing_online_page_after_cookie_loss",true);
        await p.evaluate(async c=>{
            FieldTransport.status.snapshot_source="cookie";
            window.applyOperationalStateRefresh=()=>Promise.reject(new Error("fragment unavailable"));
            await FieldLedger.ingest(c);
        },{...snapshot,cards:snapshotCards("1 083",15)});
        await p.waitForFunction(()=>document.querySelector(".dispatcher-plan-strip span")?.textContent==="1 083 / 7 000 м³",null,{timeout:2500});
        ok("authenticated_cookie_snapshot_paints_without_fragment_or_reload",true);
        await p.evaluate(()=>document.documentElement.setAttribute("data-cr-field-local",""));

        await p.evaluate(s=>FieldLedger.ingest({...s,cards:{}}),snapshot);
        const res=await p.evaluate(async()=>{
            const pending=document.createElement("div");
            pending.dataset.crMmPlacementPending="";
            document.body.appendChild(pending);
            const source=document.querySelector('[data-dispatcher-drag="truck"]');
            const target=document.querySelector('.dispatcher-complex-card[data-equipment-id="2"]');
            const transport=createDispatcherTransport();
            let command;
            const receipt=await FieldLiveActions.commitPlacement(()=>{
                command=transport.post("/mining-master/tablet/dispatcher/control/truck/assign/",
                    {action:"assign",truck_id:10,excavator_id:2,expected_assignment_state_id:0});
                return true;
            },{source,kind:"truck"},target);
            const stillAtOrigin=source.closest(".dispatcher-complex-card").dataset.equipmentId==="1";
            const state=await FieldLedger.read();
            receipt();
            const paintedWhileAnotherTransferIsPending=target.contains(source)&&FieldLiveActions.unsafe();
            pending.remove();
            return {data:await command,state,stillAtOrigin,paintedWhileAnotherTransferIsPending};
        });
        ok("local_receipt_after_signed_commit",res.data.queued&&!res.data.server_confirmed&&
            res.state.outbox[0].signature&&res.state.outbox[0].id===res.data.local_event_id);
        ok("completed_move_paints_while_another_local_write_is_pending",
            res.stillAtOrigin&&res.paintedWhileAnotherTransferIsPending);
        await truckAt(2).waitFor();ok("original_pult_projects_durable_move",true);
        await p.reload();await truckAt(2).waitFor();ok("pending_survives_original_screen_reload",true);
        cardOnline=true;
        await p.evaluate(()=>window.FieldIdentity={confirmScope:async a=>a.key==="qa:local-board"});
        const seeded=await p.evaluate(url=>fetch(url).then(r=>r.json()),cardPath);
        cardOnline=false;
        const cached=await p.evaluate(url=>fetch(url).then(r=>r.json()),cardPath);
        ok("first_legacy_detail_with_pending_topology_is_durable",cardReads>0&&seeded.card.name===cached.card.name&&cached.source==="device"&&cached.card.zone.includes("2"));
        await p.locator("#dialog").evaluate(el=>el.hidden=false);
        const whileOpen=await p.evaluate(async snap=>{
            await FieldLedger.flush(e=>Promise.resolve({id:e.id,actor_id:e.actor_id,actor_access_id:e.actor_access_id,actor_key:e.actor_key,status:"applied",
                snapshot:{...snap,server_version:3,live_tokens:{trucks:{"10":{id:88,target:1}},zones:{"1":"active","2":"active"}}}}));
            return await FieldLedger.read();
        },snapshot);
        ok("receipt_holds_newer_snapshot_while_modal_open",!whileOpen.outbox.length&&whileOpen.sync.needs_reconcile&&whileOpen.live.excavators[1].truck_ids[0]===10);
        ok("open_dialog_and_selection_preserved",await truckAt(2).count()===1&&await p.locator("#dialog").isVisible());
        await p.locator("#dialog").evaluate(el=>el.hidden=true);await truckAt(1).waitFor();
        ok("last_ack_applies_authoritative_topology_on_idle",(await p.evaluate(()=>FieldLedger.read())).server_version===3);
        ok("next_drag_sees_server_cas_token",await truckAt(1).getAttribute("data-haul-assignment-state-id")==="88");
        const unknown=await p.evaluate(()=>fetch("/mining-master/tablet/not-a-command/",{method:"POST"}).then(x=>x.status));
        ok("unknown_workspace_mutations_fail_closed",unknown===405);
        await p.reload(); // Clear the mock sender from the previous receipt scenario.
        const conflict=await p.evaluate(async snap=>{
            await createDispatcherTransport().post("/mining-master/tablet/dispatcher/control/truck/assign/",
                {action:"assign",truck_id:10,excavator_id:2,expected_assignment_state_id:88});
            await FieldLedger.command("draft.save",{excavators:[]});
            await FieldLedger.flush(async e=>({id:e.id,actor_id:e.actor_id,actor_access_id:e.actor_access_id,
                actor_key:e.actor_key,status:"conflict",code:"shift_closed",
                snapshot:{...snap,server_version:4,shift:{is_open:false}}}));
            return FieldLedger.read();
        },snapshot);
        ok("server_closed_shift_is_marked_without_removing_its_original_actions",
            conflict.server_shift_closed&&conflict.shift.is_open&&conflict.outbox.length===2&&
            conflict.outbox[0].status==="conflict"&&conflict.server_version===3);
        const rejected=await p.evaluate(async()=>Promise.all([
            fetch("/mining-master/tablet/dispatcher/control/truck/assign/",{
                method:"POST",body:new URLSearchParams({truck_id:10,action:"release"})
            }).then(response=>response.status),
            fetch("/mining-master/tablet/dispatcher/control/card/complex/1/?state_version=3").then(response=>response.status)
        ]));
        ok("closed_shift_cannot_read_workplace_details_or_sign_a_new_move",rejected[0]===409&&rejected[1]===403);
        await p.reload();
        ok("closed_shift_remains_known_after_reload_without_rewriting_its_journal",await p.evaluate(async before=>{
            const now=await FieldLedger.read();
            return now.server_shift_closed&&JSON.stringify(now.outbox)===JSON.stringify(before.outbox)&&
                JSON.stringify(now.shift)===JSON.stringify(before.shift)&&now.server_version===before.server_version;
        },conflict));
        const archive=await p.evaluate(async snap=>{
            const before=await FieldLedger.read();
            const originals=await Promise.all(before.outbox.map(async pending=>{
                const source=await FieldLedger.journal(pending.id);
                const bytes=Uint8Array.from(atob(source.signed_bytes.replace(/-/g,"+").replace(/_/g,"/")),c=>c.charCodeAt(0));
                const digest=await crypto.subtle.digest("SHA-256",bytes);
                const fingerprint=[...new Uint8Array(digest)].map(x=>x.toString(16).padStart(2,"0")).join("");
                return {...source,fingerprint};
            }));
            const receipts=originals.map(row=>({id:row.id,sequence:row.sequence,fingerprint:row.fingerprint,
                local_shift_id:row.local_shift_id,status:"conflict",resolved:true}));
            const next={...snap,server_version:6,shift:{is_open:true,server_id:23,local_shift_id:crypto.randomUUID()}};
            let mismatchRejected=false;
            try{
                await FieldLedger.acceptClosedQueueArchive(originals,[{...receipts[0],fingerprint:"bad"},receipts[1]],next,3);
            }catch(error){mismatchRejected=error.code==="archive_receipt_mismatch";}
            const untouched=JSON.stringify((await FieldLedger.read()).outbox)===JSON.stringify(before.outbox);
            const settled=await FieldLedger.acceptClosedQueueArchive(originals,receipts,next,3);
            const kept=await Promise.all(originals.map(async row=>(await FieldLedger.journal(row.id)).signature===row.signature));
            return {mismatchRejected,untouched,kept,archived:settled.outbox.length===0&&settled.shift.server_id===23&&settled.server_version===6};
        },snapshot);
        ok("archive_requires_matching_receipts_and_keeps_signed_originals",
            archive.mismatchRejected&&archive.untouched&&archive.kept.every(Boolean)&&archive.archived);
        await p.goto(reports);await p.locator('[name="name"]').fill("Полевой шаблон");await p.locator("button").click();
        await p.locator("tbody [data-field-template-event]").waitFor();await p.reload();
        ok("normal_report_form_reload",await p.locator("tbody [data-field-template-event]").innerText().then(s=>s.includes("Полевой шаблон")));
        await p.locator("button").click();await p.getByText("Шаблон с этим названием уже сохранён на планшете.").waitFor();
        const state=await p.evaluate(()=>FieldLedger.read());
        ok("duplicate_create_is_not_signed_twice",state.outbox.length===1&&state.outbox[0].actor_key===actor.key);
        const otherContext=await browser.newContext({viewport:{width:1333,height:800},hasTouch:true});
        await otherContext.route("**/*",route=>route.request().url()===home
            ?route.fulfill({contentType:"text/html",body:'<html data-cr-field-local><body data-app-role-code="mining_master">'+board+'</body></html>'})
            :route.abort("internetdisconnected"));
        await otherContext.addInitScript({content:[read(assets,"field-ledger.js"),
            'window.FieldTransport={setBusy:fn=>FieldLedger.setBusy(fn),idle:()=>FieldLedger.reconcile(),status:{connected:true,protocol:"test"},protocol:"test"};',
            read(assets,"field-live-actions.js")].join("\n")});
        const tablet=await otherContext.newPage();
        await tablet.goto(home);
        await tablet.evaluate(async({snapshot,html})=>{
            window.FieldIdentity={confirmScope:()=>{throw Error("cookie missing");}};
            FieldTransport.readBoardFragment=async s=>new Response(JSON.stringify({html,version:s.server_version}));
            window.applyOperationalStateRefresh=async({version})=>{
                const response=await fetch("/mining-master/tablet/?_operational_fragment=dispatcher&_operational_version="+version);
                if(!response.ok)throw Error("fragment not available");
                const {html}=await response.json();
                document.querySelector(".dispatcher-board").outerHTML=html;
            };
            await FieldLedger.ingest({...snapshot,server_version:2});
        },{snapshot,html:'<div class="dispatcher-board" data-operational-state-version="2">'+
            card(1,'<button class="is-free-bucket-away">В К-2</button>')+
            card(2,'<button class="is-free-bucket-temporary">Свободный ковш · 2</button>')+'</div>'});
        await tablet.getByText("Свободный ковш · 2").waitFor({timeout:3500});
        ok("signed_canonical_board_shows_the_temporary_truck_after_cookie_loss",
            await tablet.locator('.is-free-bucket-away').textContent()==="В К-2");
        await otherContext.close();
        const undoContext=await browser.newContext();
        await undoContext.route("**/*",route=>route.request().url()===home && route.request().method()==="GET"
            ? route.fulfill({contentType:"text/html",body:board}) : route.abort("blockedbyclient"));
        await undoContext.addInitScript({content:fieldInit});
        const undoPage=await undoContext.newPage();
        undoPage.on("pageerror", e => err.push(e.message));
        await undoPage.goto(home);
        await undoPage.evaluate(s=>FieldLedger.ingest(s),snapshot);
        await undoPage.evaluate(()=>FieldLiveActions.apply({type:"live.assign"},{
            action:"assign",truck_id:10,excavator_id:2,expected_assignment_state_id:0
        }));
        await undoPage.reload();
        await undoPage.waitForFunction(()=>FieldLiveActions.placementUndoLabel()==="Вернуть №10 в К-1");
        const offlineUndo=await undoPage.evaluate(async()=>{
            await FieldLiveActions.undoPlacement();
            const s=await FieldLedger.read(), [forward,back]=s.outbox;
            return {s,forward,back,label:FieldLiveActions.placementUndoLabel()};
        });
        ok("offline_undo_is_a_second_signed_move_and_consumes_the_button",
            offlineUndo.s.outbox.length===2 && offlineUndo.forward.signature && offlineUndo.back.signature &&
            offlineUndo.back.sequence===offlineUndo.forward.sequence+1 && offlineUndo.back.depends_on.includes(offlineUndo.forward.id) &&
            offlineUndo.back.occurred_at>=offlineUndo.forward.occurred_at &&
            offlineUndo.back.payload.expected_assignment_state_id===-1 &&
            offlineUndo.s.live.excavators[0].truck_ids.includes(10) && !offlineUndo.label);
        await undoPage.evaluate(async snap=>{
            const projected=[
                {excavator_id:1,truck_ids:[]},{excavator_id:2,truck_ids:[10]}
            ];
            await FieldLedger.flush(e=>{
                const forward=e.payload.excavator_id===2;
                return Promise.resolve({id:e.id,status:"applied",actor_id:e.actor_id,actor_access_id:e.actor_access_id,actor_key:e.actor_key,
                    snapshot:{...snap,live:forward?{excavators:projected}:snap.live,server_version:e.sequence+1,
                        live_tokens:{trucks:{"10":{target:e.payload.excavator_id,id:e.sequence+80}}}}
                });
            });
            await FieldLedger.reconcile();
            await FieldLiveActions.apply({type:"live.assign"},{action:"assign",truck_id:10,excavator_id:2,expected_assignment_state_id:82});
            await FieldLedger.flush(e=>Promise.resolve({id:e.id,status:"applied",actor_id:e.actor_id,actor_access_id:e.actor_access_id,actor_key:e.actor_key,
                snapshot:{...snap,live:{excavators:projected},server_version:4,live_tokens:{trucks:{"10":{id:91,target:2}}}}
            }));
            await FieldLedger.reconcile();
        },snapshot);
        await undoPage.waitForFunction(()=>FieldLiveActions.placementUndoLabel()==="Вернуть №10 в К-1");
        const acknowledged=await undoPage.evaluate(async()=>FieldLedger.confirmation((await FieldLedger.read()).placement_undo.id));
        ok("receipt_keeps_the_assignment_id_from_acceptance",acknowledged.placement_state.id===91);
        await undoPage.evaluate(async snap=>{
            const s=await FieldLedger.read();
            // A later assignment to the same destination must not be undone by the old button.
            await FieldLedger.ingest({...snap,live:s.live,server_version:5,live_tokens:{trucks:{"10":{id:99,target:2}}}});
        },snapshot);
        await undoPage.waitForFunction(()=>FieldLiveActions.placementUndoLabel()==="");
        await undoPage.evaluate(()=>FieldLiveActions.undoPlacement());
        ok("newer_assignment_to_same_complex_cannot_be_reverted",(await undoPage.evaluate(()=>FieldLedger.read())).outbox.length===0);

        const draftUndo=await undoPage.evaluate(async()=>{
            await FieldLedger.flush(async()=>{throw new Error("Network unavailable");});
            const before=await FieldLedger.read();
            const next=await FieldLedger.saveDraft({excavators:[
                {excavator_id:1,truck_ids:[]},{excavator_id:2,truck_ids:[10]}
            ]},before.draft.revision,"Вернуть №10 в К-1");
            const after=await FieldLedger.undoDraft(next.draft.revision);
            const stale=await FieldLedger.undoDraft(next.draft.revision).then(()=>false,error=>error.code==="draft_changed");
            return {before,next,after,stale};
        });
        ok("draft_undo_is_signed_separately_and_refuses_an_old_revision",
            draftUndo.next.draft_undo.label==="Вернуть №10 в К-1" && draftUndo.stale &&
            JSON.stringify(draftUndo.before.live)===JSON.stringify(draftUndo.after.live) &&
            JSON.stringify(draftUndo.before.draft.payload)===JSON.stringify(draftUndo.after.draft.payload) &&
            draftUndo.after.outbox.length===2 && draftUndo.after.outbox.every(e=>e.type==="draft.save"&&e.signature));
        await undoContext.close();

        const pendingContext=await browser.newContext();
        const secondTile=tile.replace('equipment-id="10"','equipment-id="11"').replace('<strong>10','<strong>11');
        const pendingBoard=board.replace(card(2),card(2,secondTile));
        await pendingContext.route("**/*",route=>route.request().url()===home && route.request().method()==="GET"
            ?route.fulfill({contentType:"text/html",body:pendingBoard}):route.abort("blockedbyclient"));
        await pendingContext.addInitScript({content:fieldInit});
        const pendingPage=await pendingContext.newPage();
        pendingPage.on("pageerror",e=>err.push(e.message));
        await pendingPage.goto(home);
        const initial={...snapshot,inventory:{...inventory,trucks:[...inventory.trucks,{id:11,number:"11"}]},
            live:{excavators:[{excavator_id:1,truck_ids:[10]},{excavator_id:2,truck_ids:[11]}]},
            cards:snapshotCards("2 800",40)};
        const conflicted=await pendingPage.evaluate(async snap=>{
            await FieldLedger.ingest(snap);
            await FieldLiveActions.apply({type:"live.assign"},{
                action:"assign",truck_id:10,excavator_id:2,expected_assignment_state_id:0});
            await FieldLiveActions.apply({type:"live.assign"},{
                action:"release",truck_id:10,expected_assignment_state_id:-1});
            await FieldLedger.flush(e=>Promise.resolve({id:e.id,actor_key:e.actor_key,actor_id:e.actor_id,
                actor_access_id:e.actor_access_id,status:"conflict",code:"assignment_changed"}));
            const s=await FieldLedger.read();
            return {outbox:s.outbox,shift:s.shift,originals:await Promise.all(s.outbox.map(e=>FieldLedger.journal(e.id)))};
        },initial);
        ok("replicated_two_pending_assignments_with_first_in_conflict",
            conflicted.outbox.length===2 && conflicted.outbox[0].status==="conflict");
        const latest={...initial,server_version:4,
            live:{excavators:[{excavator_id:1,truck_ids:[10,11]},{excavator_id:2,truck_ids:[]}]},
            live_tokens:{trucks:{"10":{id:75,target:1},"11":{id:144,target:1}}},
            cards:{...snapshotCards("5 900",84),
                "equipment:11":{card:{id:"11",status_key:"green",status_label:"В работе",plan:plan("1 400",20)}}}};
        await pendingPage.locator("#dialog").evaluate(el=>el.hidden=false);
        const deferred=await pendingPage.evaluate(s=>FieldLedger.ingest(s),latest);
        ok("snapshot_does_not_move_other_equipment_while_dialog_is_open",
            deferred.live.excavators[1].truck_ids.includes(11));
        await pendingPage.locator("#dialog").evaluate(el=>el.hidden=true);
        const confirmedTruck=pendingPage.locator('.dispatcher-complex-card[data-equipment-id="1"] [data-equipment-id="11"]');
        await confirmedTruck.waitFor();
        const pendingTruck=pendingPage.locator('.dispatcher-trucks [data-equipment-id="10"]');
        await pendingTruck.waitFor();
        const complex=pendingPage.locator('.dispatcher-complex-card[data-equipment-id="1"]');
        await pendingPage.waitForFunction(()=>document.querySelector(".dispatcher-plan-strip span")?.textContent==="5 900 / 7 000 м³");
        const cardDetail=await pendingPage.evaluate(()=>fetch("/mining-master/tablet/dispatcher/control/card/complex/1/?state_version=1").then(r=>r.json()));
        ok("blocked_queue_keeps_other_assignments_and_plans_fresh",
            await confirmedTruck.getAttribute("data-haul-assignment-state-id")==="144" &&
            await confirmedTruck.locator("span").textContent()==="В работе" &&
            await pendingTruck.getAttribute("data-haul-assignment-state-id")!=="75" &&
            await pendingTruck.getAttribute("data-plan-percent")==="120" &&
            await complex.getAttribute("data-plan-percent")==="84" &&
            cardDetail.source_server_version===4 && cardDetail.card.plan.progress_percent===84 &&
            cardDetail.card.shift_report.current_trucks.join(",")==="11");
        ok("blocked_board_refresh_keeps_exact_pending_events_and_open_shift",await pendingPage.evaluate(async before=>{
            const s=await FieldLedger.read();
            const originals=await Promise.all(s.outbox.map(e=>FieldLedger.journal(e.id)));
            return s.server_version===1 && s.sync.projected_version===4 &&
                JSON.stringify(s.shift)===JSON.stringify(before.shift) &&
                JSON.stringify(s.outbox)===JSON.stringify(before.outbox) &&
                JSON.stringify(originals)===JSON.stringify(before.originals);
        },conflicted));
        await pendingPage.evaluate(s=>FieldLedger.ingest(s),{...initial,server_version:3});
        ok("out_of_order_snapshot_does_not_undo_projected_assignment",await confirmedTruck.count()===1 &&
            await pendingTruck.count()===1 && await complex.getAttribute("data-plan-percent")==="84");
        await pendingPage.evaluate(()=>FieldLiveActions.apply({type:"live.assign"},{
            action:"assign",truck_id:10,excavator_id:2,expected_assignment_state_id:0
        }));
        await pendingPage.evaluate(s=>FieldLedger.ingest(s),{...latest,server_version:5,
            live:{excavators:[{excavator_id:1,truck_ids:[10,11]}]}});
        await pendingPage.waitForFunction(()=>FieldLiveActions.placementUndoLabel()==="Вернуть №10 в гараж");
        ok("absent_remote_complex_retains_unacknowledged_local_target",
            await pendingPage.evaluate(async()=>{
                const s=await FieldLedger.read();
                return s.sync.projected_version===5 && s.outbox.length===3 &&
                    s.live.excavators.some(r=>r.excavator_id===2 && r.truck_ids.includes(10));
            }));
        await pendingContext.close();

        ok("no_unjournaled_posts_or_browser_errors",!direct.length&&!err.length);
        fs.writeFileSync(path.join(out,"canonical-actions.json"),JSON.stringify(checks,null,2));console.log(checks);
    }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
