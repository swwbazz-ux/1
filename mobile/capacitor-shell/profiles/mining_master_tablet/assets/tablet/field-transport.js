/* The network never owns the local journal. Only a receipt identifying the event and
   the original employee may acknowledge it. Refresh can be started without a UI. */
(function(win,doc){
    "use strict";
    if(win.FieldTransport)return;
    const PROTOCOL="master-field/2",ENDPOINT="/mining-master/tablet/field-sync/",ROLE="mining_master";
    const ledger=()=>win.FieldLedger;
    const wireFetch=win.fetch.bind(win);
    const STREAM="/realtime/stream/", STREAM_SILENT_MS=25000, STREAM_AUDIT_MS=300000;
    const supersededSnapshot=Object.freeze({superseded:true});
    const status={connected:false,link:"unknown",protocol:null,message:"Ожидание обмена",last_ack_at:null,last_snapshot_at:null,sse:false};
    let pending=null,outgoing=null,timer=null,queuedStreamVersion=null,uiBusy=()=>false,reportedSource=null;
    let lastReceiptEpoch=0,retryOnReconnect=false,lastRetriedCloseId=null;
    let recentRead=null,networkGeneration=0,refreshAgain=false;
    let stream=null,streamRetryAt=0,snapshotVersion=null,streamAuditAt=0;
    const fail=(code,message,serverResponded=false)=>Object.assign(new Error(message),{code,serverResponded});
    function update(fields){
        if(fields.connected===false || fields.protocol===null){reportedSource=null;networkGeneration++;recentRead=null;}
        if(fields.message)recentRead=null;
        if(Object.entries(fields).every(([name,value])=>status[name]===value))return;
        Object.assign(status,fields);win.dispatchEvent(new CustomEvent("fieldtransportchange",{detail:{...status}}));
    }
    async function request(path,init={},timeoutMs=7500,readResponse){
        const ctl=new AbortController(), timeout=setTimeout(()=>ctl.abort(),timeoutMs);
        try{
            const res=await wireFetch(path,{credentials:"same-origin",cache:"no-store",...init,signal:ctl.signal});
            if(res.url && new URL(res.url,location.href).origin!==location.origin)throw fail("untrusted","Неверный адрес системы.");
            // Keep the deadline active until the caller has read the event receipt.
            return readResponse ? await readResponse(res) : res;
        }catch(e){
            if(e.code==="untrusted")throw e;
            throw fail("network","Нет связи с сервером. Действия остаются на планшете.");
        }finally{clearTimeout(timeout);}
    }
    function csrf(){
        const token=doc.cookie.split(";").map(x=>x.trim()).find(x=>x.startsWith("csrftoken="))?.slice(10);
        return token||doc.querySelector('[name="csrfmiddlewaretoken"]')?.value||"";
    }
    async function challenge(deviceId){
        const {response,result}=await request(
            ENDPOINT+"?"+new URLSearchParams({protocol:PROTOCOL,device_id:deviceId,challenge:"1"}),
            undefined,undefined,async response=>({response,result:response.ok&&jsonResponse(response)?await response.json():null})
        );
        if(response.status>=500||response.status===429)throw fail("network","Сервис обмена временно недоступен.",true);
        if(!result)throw fail("auth","Не удалось подтвердить запрос планшета.");
        if(result.protocol!==PROTOCOL || !result.csrf_token || !result.challenge || !Number.isFinite(Date.parse(result.server_time)))
            throw fail("auth","Сервер не поддерживает проверку подписанного запроса.");
        return result;
    }
    async function csrfForPost(){
        const cookie=doc.cookie.split(";").map(x=>x.trim()).find(x=>x.startsWith("csrftoken="))?.slice(10);
        if(cookie)return cookie;
        // A rotated/missing session cookie is common after cold WebView startup.
        // The independent challenge grants no rights or identity.
        try{return (await challenge((await ledger().read()).device_id)).csrf_token;}
        catch(e){if(e.code==="network")throw e;}
        if(csrf())return csrf();
        const page=await request("/mining-master/tablet/login/?intent=login");
        if(!page.ok)throw fail("network","Не удалось получить защитный код запроса.",true);
        return csrf() || new DOMParser().parseFromString(await page.text(),"text/html").querySelector('[name="csrfmiddlewaretoken"]')?.value || "";
    }
    async function post(body,csrfOverride,timeoutMs,readResponse){
        const tok=csrfOverride||await csrfForPost();
        if(!tok)throw fail("auth","Система не подтвердила защитный код запроса. Очередь сохранена.");
        return request(ENDPOINT,{method:"POST",headers:{"Content-Type":"application/json","X-CSRFToken":tok},body:JSON.stringify(body)},timeoutMs,readResponse);
    }
    function jsonResponse(res){return (res.headers.get("content-type")||"").includes("json");}
    function legacy(id){return {device_id:id,protocol:null,legacy:true,actor:null,snapshot:null,ticket:null};}
    async function identify(){
        const {device_id,public_key}=await ledger().deviceIdentity();
        let res=await request(ENDPOINT+"?"+new URLSearchParams({protocol:PROTOCOL,device_id}));
        if([404,405].includes(res.status))return legacy(device_id);
        if(res.status>=500)throw fail("network","Сервис обмена недоступен. Очередь сохранена.",true);
        if(!jsonResponse(res)){
            if(new URL(res.url,location.href).pathname.includes("/login"))throw fail("auth","Требуется личный вход для обмена.");
            return legacy(device_id);
        }
        let data=await res.json();
        if(res.status===409 && data.code==="enrollment_required"){
            res=await post({op:"enroll",protocol:PROTOCOL,device_id,public_key});
            if(!jsonResponse(res))throw fail("auth","Не удалось зарегистрировать ключ планшета.");
            data=await res.json();
        }
        if(!res.ok)throw fail(['key_mismatch','device_key_mismatch','device_key_conflict','key_conflict'].includes(data.code)?"key_conflict":"auth",data.message||"Требуется действующий личный вход горного мастера.");
        if(data.protocol!==PROTOCOL)return legacy(device_id);
        const actor=data.snapshot?.actor;
        if(typeof data.ticket!=="string" || !data.ticket || actor?.verified!==true || actor.role!==ROLE ||
           !actor.key || !actor.generation || !Number.isSafeInteger(actor.id) || !Number.isSafeInteger(actor.access_id))
            throw fail("auth","Сервер не подтвердил сотрудника и его допуск.");
        if(data.public_key && (data.public_key.x!==public_key.x||data.public_key.y!==public_key.y))
            throw fail("key_conflict","Ключ планшета отличается от зарегистрированного. Очередь сохранена.");
        if(data.grant_until)actor.grant_until=data.grant_until;
        await ledger().putTicket(actor.key,actor.generation,data.ticket);
        for(const alias of (data.actor_aliases||[])){
            if(/^session:[a-f0-9]{64}$/.test(alias))await ledger().putTicket(alias,actor.generation,data.ticket);
        }
        const previous=await ledger().read();
        if(previous.shift.is_open && previous.actor?.generation===actor.generation &&
            data.actor_aliases?.includes(previous.actor.key)){
            // Only a server-proven alias for this very session may finish its legacy shift.
            data.snapshot.actor={...actor,key:previous.actor.key};
        }
        return {device_id,protocol:PROTOCOL,via:"cookie",legacy:false,actor:data.snapshot.actor,snapshot:data.snapshot,ticket:data.ticket,actor_aliases:data.actor_aliases||[]};
    }
    async function send(event,proof){
        const ack=(state,message)=>({id:event.id,actor_key:event.actor_key,actor_id:event.actor_id,
            actor_access_id:event.actor_access_id,status:state,message});
        try{
            const ticket=await ledger().getTicket(event.actor_key,event.actor_generation);
            if(!ticket)return ack("auth","Для обмена нужен подтверждённый личный допуск автора этого действия.");
            const {response,data}=await post({protocol:PROTOCOL,ticket,event,...proof},undefined,undefined,async response=>({
                response,
                data:response.status<500 && jsonResponse(response) ? await response.json() : null
            }));
            if(!data)return ack("retry","Сервер не подтвердил событие. Оно сохранено.");
            // Never convert HTTP 200 or a malformed body into an applied receipt.
            if(data.status==="applied" && !response.ok)return ack("retry","Ответ сервера противоречив. Очередь сохранена.");
            if(!data.id && data.status==="auth" && !response.ok)return ack("auth",data.message||"Не подтверждён допуск или ключ планшета.");
            if(data.status==="applied" && data.id===event.id && data.actor_key===event.actor_key)update({last_ack_at:new Date().toISOString()});
            return data;
        }catch(e){return ack(e.code==="auth"?"auth":"retry",e.message);}
    }
    async function readAs(actor,ticket){
        const device_id=(await ledger().read()).device_id, nonce=await challenge(device_id);
        const proof=await ledger().signSnapshotRead(actor,nonce.challenge,nonce.server_time);
        const {response,data}=await post({protocol:PROTOCOL,op:"snapshot",ticket,...proof},
            nonce.csrf_token,undefined,async response=>({response,data:jsonResponse(response)?await response.json():null}));
        if(!response.ok || !data){
            if(["access_revoked","ticket_invalid","signed_device_required","grant_expired","read_grant_expired"].includes(data?.code))
                throw fail("personal_denied","Система отклонила личный допуск мастера. Нужен вход.");
            throw fail("read_unavailable","Не удалось подтвердить состояние смены. Будет повторная проверка.");
        }
        const actual=data.snapshot?.actor;
        const matches=actual?.key===actor.key || actor.key.startsWith("session:") && actual?.generation===actor.generation;
        if(data.protocol!==PROTOCOL||!actual?.verified||actual.role!==ROLE||!matches||
            actual.generation!==actor.generation || (actor.id!=null && actual.id!==actor.id) ||
            (actor.access_id!=null && actual.access_id!==actor.access_id))throw fail("auth","Система не подтвердила автора текущей смены.");
        const confirmed={...actual,key:actor.key};
        if(!Object.hasOwn(confirmed,"grant_until")){
            let expiry=actor.grant_until;
            if(!expiry && !actor.grant_cleared)expiry=await win.FieldIdentity?.enrolledGrantUntil(actor);
            if(expiry)confirmed.grant_until=expiry;
        }
        const current=await ledger().read(),owner=current.actor;
        if(current.locked || !owner?.verified || owner.key!==actor.key || owner.generation!==actor.generation ||
            owner.id!==actor.id || owner.access_id!==actor.access_id)throw fail("read_unavailable","Сотрудник на планшете изменился.");
        if(!Object.hasOwn(actual,"grant_until") && (owner.grant_cleared || owner.grant_until))confirmed.grant_until=owner.grant_until;
        data.snapshot.actor=confirmed;
        return {protocol:PROTOCOL,via:"device_ticket",legacy:false,device_id,actor:data.snapshot.actor,snapshot:data.snapshot};
    }
    function sameLocal(actor,confirmed){
        return !actor || (confirmed?.key===actor.key && confirmed?.generation===actor.generation);
    }
    function pollScope(s){
        const a=s.actor,sh=s.shift;
        if(!a?.verified || s.locked || !sh?.is_open || !sh.server_id || !sh.local_shift_id || s.outbox.length ||
            s.sync.needs_reconcile || !(Date.parse(a.grant_until)>Date.now()))return null;
        return JSON.stringify([s.device_id,a.key,a.id,a.access_id,a.generation,a.grant_until,
            sh.server_id,sh.local_shift_id,s.sequence,s.server_version]);
    }
    function realtimeSnapshot(actor,version){
        return new Response(JSON.stringify({authenticated:true,role_active:true,active_role_code:ROLE,session_role_code:ROLE,
            role_app_code:ROLE,session_revision:actor.generation,version,relevant:false,events:[]}),
            {headers:{"Content-Type":"application/json","Cache-Control":"no-store","X-Field-Source":"verified-snapshot"}});
    }
    async function readBoardFragment(state){
        const a=state.actor,sh=state.shift;
        const matches=s=>!s.locked && s.actor?.verified && sameLocal(a,s.actor) &&
            a.id===s.actor.id && a.access_id===s.actor.access_id && s.shift?.is_open &&
            s.shift.server_id===sh?.server_id && s.shift.local_shift_id===sh.local_shift_id &&
            (!s.outbox.length && !s.sync.needs_reconcile || ledger().projectionReady?.(s));
        if(!a?.verified || !Number.isSafeInteger(sh?.server_id) || sh.server_id<=0 || !matches(state))
            return null;
        const ticket=await ledger().getTicket(a.key,a.generation);
        if(!ticket)return null;
        const nonce=await challenge(state.device_id);
        const proof=await ledger().signBoardRead(a,nonce.challenge,nonce.server_time,sh.server_id);
        const payload=await post({protocol:PROTOCOL,op:"board",ticket,...proof},nonce.csrf_token,10000,response=>
            response.ok && response.headers.get("X-Operational-Fragment")==="operational-fragment-v1"?response.json():null);
        if(!payload)return null;
        const after=await ledger().read();
        if(!matches(after) || payload.contract!=="operational-fragment-v1" || payload.screen!=="dispatcher" ||
            !Number.isSafeInteger(payload.version) || payload.version<after.server_version || typeof payload.html!=="string")
            throw fail("board_scope_changed","Во время обновления изменилось состояние пульта.");
        if(after.outbox.length && payload.version!==after.sync.projected_version){
            if(payload.version>after.sync.projected_version)wake(payload.version);
            throw fail("board_scope_changed","Пульт получил более новую версию расстановки.");
        }
        return new Response(JSON.stringify(payload),{headers:{"Content-Type":"application/json"}});
    }
    async function readReport(path,actor){
        if(!win.FieldReports?.handles(path) || !path.startsWith("/mining-master/tablet/") || path.includes("#"))
            throw fail("report_not_allowed","Этот запрос не входит в отчёты мастера.");
        return readSignedReport(path,actor,30000);
    }
    async function readTruckReport(equipmentId,actor){
        if(!Number.isSafeInteger(equipmentId) || equipmentId<=0)
            throw fail("report_not_allowed","Не удалось определить самосвал.");
        const path="/mining-master/tablet/dispatcher/control/card/equipment/"+equipmentId+"/";
        const response=await readSignedReport(path,actor,6500);
        return response.json();
    }
    async function readSignedReport(path,actor,timeout){
        const state=await ledger().read();
        if(state.locked || !state.shift?.is_open || !sameLocal(actor,state.actor) || !state.actor?.verified)
            throw fail("auth","Нет открытой смены владельца отчёта.");
        const ticket=await ledger().getTicket(actor.key,actor.generation);
        if(!ticket)throw fail("auth","У этого сотрудника нет подписанного допуска для отчётов.");
        const nonce=await challenge(state.device_id), proof=await ledger().signReportRead(actor,nonce.challenge,nonce.server_time,path);
        const response=await post({protocol:PROTOCOL,op:"report",ticket,...proof},nonce.csrf_token,timeout);
        if(!response.ok || response.headers.get("X-Copper-Report-Read")!=="1")
            throw fail("report_unavailable","Система не вернула запрошенный отчёт мастера.");
        const after=await ledger().read();
        if(after.locked || !sameLocal(actor,after.actor) || !after.shift?.is_open || after.shift.local_shift_id!==state.shift.local_shift_id)
            throw fail("auth","Во время загрузки отчёта изменился сотрудник или смена.");
        return response;
    }
    async function signedQueueRequest(state,op,proofFor,localShift=state.shift?.local_shift_id){
        const a=state.actor;
        const ticket=a && await ledger().getTicket(a.key,a.generation);
        if(state.locked || !a?.verified || !ticket || !state.shift?.local_shift_id)
            throw fail("auth","Нужен подтверждённый личный вход мастера.");
        const nonce=await challenge(state.device_id);
        const proof=await proofFor(a,nonce.challenge,nonce.server_time,localShift);
        const {response,data}=await post({protocol:PROTOCOL,op,ticket,...proof},nonce.csrf_token,30000,async response=>({
            response,data:jsonResponse(response)?await response.json():null
        }));
        if(!response.ok || data?.protocol!==PROTOCOL || !Array.isArray(data.receipts))
            throw fail(data?.code || "receipt_unavailable", response.status===400 && data?.code==="invalid_event"
                ? "Сервер ещё не поддерживает сверку предыдущей смены. Записи остались на планшете."
                : data?.message || "Сервер пока не подтвердил архив очереди.");
        return {data,ticket};
    }
    async function queueReceipts(state,localShift){
        const {data}=await signedQueueRequest(state,"queue_receipts",(actor,nonce,time,shift)=>
            ledger().signQueueReceipts(actor,nonce,time,shift,state.outbox.map(event=>event.id)),localShift);
        return data;
    }
    async function archiveClosedQueue(state, originals, closedShift, prior=false){
        const localShift=prior?originals[0].event.local_shift_id:state.shift.local_shift_id;
        const entries=originals.map(({signed_bytes,signature})=>({signed_bytes,signature}));
        const seen=new Set([state.actor.generation]);
        for(const [index,record] of originals.entries()){
            const generation=record.event.actor_generation;
            if(!seen.has(generation)){
                seen.add(generation);
                const grant=await ledger().getTicket(record.event.actor_key,generation);
                if(grant)entries[index].original_grant=grant;
            }
        }
        const {data,ticket}=await signedQueueRequest(state,"archive_closed_queue",(actor,nonce,time,shift)=>
            ledger().signClosedQueueArchive(actor,nonce,time,shift,entries),localShift);
        let receipts=data.receipts;
        if(prior){
            // A separate authenticated read proves the transaction committed, even on retry.
            const final=await queueReceipts(state,localShift);
            if(final.contiguous_sequence<state.outbox.at(-1).sequence ||
                final.receipts.length!==originals.length)throw fail("archive_not_confirmed","Ожидаются серверные квитанции.");
            receipts=final.receipts;
        }
        const fresh=await readAs(state.actor,ticket);
        return ledger().acceptClosedQueueArchive(originals,receipts,fresh.snapshot,closedShift,prior);
    }
    let archiveRetryAt=0;
    async function reconcileHistorical(state,snapshot){
        if(snapshot.queue_archive_version!==2 || !win.FieldIdentity?.queueOriginals ||
            !state.prior_queue_head || performance.now()<archiveRetryAt)return;
        const events=ledger().historicalPrefix(state);
        if(!events.length || snapshot.shift?.server_id!==state.shift.server_id || !snapshot.shift.is_open)return;
        archiveRetryAt=performance.now()+60000;
        const batch={...state,outbox:events}, localShift=events[0].local_shift_id;
        try{
            const [originals,remote]=await Promise.all([win.FieldIdentity.queueOriginals(batch),queueReceipts(batch,localShift)]);
            if(remote.bound_shift && (!remote.bound_shift.closed_at || remote.bound_shift.id===state.shift.server_id))
                throw fail("archive_shift_active","Сервер не подтвердил закрытие предыдущей смены.");
            const binding=remote.bound_shift;
            const beforeBound=events.filter(e=>binding && Date.parse(e.occurred_at)<Date.parse(binding.opened_at)).length;
            const unproven=events.filter(e=>e.actor_generation!==events[0].actor_generation &&
                e.actor_generation!==state.actor.generation).length;
            archiveTrace("originals_checked",events,remote.receipts.length,state.pending_count,{
                bound:binding?.id || 0, beforeBound, unproven,
                wrongShift:events.filter(e=>e.server_shift_id!=null && e.server_shift_id!==binding?.id).length,
                afterStart:events.filter(e=>e.type!=="shift.close" && Date.parse(e.occurred_at)>=Date.parse(state.shift.opened_at)).length
            });
            const hashes=new Map(originals.map(e=>[e.id,e.fingerprint]));
            if(remote.receipts.some(r=>hashes.get(r.id)!==r.fingerprint))
                throw fail("archive_receipt_mismatch","Серверная квитанция не совпала с оригиналом.");
            const settled=await archiveClosedQueue(batch,originals,remote.bound_shift?.id??null,true);
            archiveTrace("confirmed",events,remote.receipts.length,settled.pending_count);
        }catch(error){
            const reason=error.message==="Нет подтверждения ранее подписанного входа."?"archive_grant_needed":error.code;
            archiveTrace(reason||"unavailable",events,-1,state.pending_count);
        }
    }
    function archiveTrace(code,events,known,pendingCount,details={}){
        try{win.CopperFieldPage?.postMessage(JSON.stringify({op:"queue_archive",code,count:events.length,
            first:events[0].sequence,last:events.at(-1).sequence,known,pending:pendingCount,...details}));}catch{}
    }
    async function readPortrait(actor){
        const state=await ledger().read();
        function current(s){
            return !s.locked && s.shift?.is_open && actor?.verified && actor.role===ROLE &&
                s.actor?.verified && sameLocal(actor,s.actor) && s.actor.id===actor.id && s.actor.access_id===actor.access_id;
        }
        if(!current(state))throw fail("auth","Нет открытой смены этого мастера.");
        const ticket=await ledger().getTicket(actor.key,actor.generation);
        if(!ticket)throw fail("auth","Нет персонального допуска для фотографии.");
        const nonce=await challenge(state.device_id);
        const proof=await ledger().signPortraitRead(actor,nonce.challenge,nonce.server_time);
        const res=await post({protocol:PROTOCOL,op:"portrait",ticket,...proof},nonce.csrf_token);
        if(!res.ok || !jsonResponse(res))throw fail("portrait_unavailable","Не удалось получить фотографию мастера.");
        const data=await res.json(), photo=data.portrait, after=await ledger().read();
        if(!current(after) || after.shift.local_shift_id!==state.shift.local_shift_id || data.protocol!==PROTOCOL ||
            !photo || photo.employee_id!==actor.id || photo.access_id!==actor.access_id ||
            typeof photo.revision!=="string" || !/^(?:[a-f0-9]{64})?$/.test(photo.revision) ||
            !(photo.data===null && photo.revision==="" || typeof photo.data==="string" && photo.revision &&
              photo.data.length<=128*1024 && /^data:image\/jpeg;base64,[A-Za-z0-9+/]+={0,2}$/.test(photo.data)))
            throw fail("portrait_unavailable","Система не подтвердила фотографию этого сотрудника.");
        return photo;
    }
    async function reuseOpenShift(state,snapshot){
        const [opening]=state.outbox;
        if(uiBusy() || state.outbox.length!==1 || opening.type!=="shift.open" ||
            opening.status!=="conflict" || !snapshot.shift?.is_open ||
            (await ledger().confirmation(opening.id))?.code!=="shift_occupied")return false;
        await ledger().resolveConflict(opening.id,{reuseOpenShift:true});
        return true;
    }
    function previousClosing(state){
        const [event]=state.outbox;
        if(state.outbox.length!==1 || event.type!=="shift.close" ||
            !Number.isSafeInteger(event.server_shift_id) || event.server_shift_id<=0)return null;
        return event;
    }
    function submitPending(cap){
        if(cap?.legacy)return Promise.resolve();
        if(outgoing)return outgoing;
        outgoing=(async()=>{
            const state=await ledger().read(),head=state.outbox[0];
            if(!head){
                if(cap)await ledger().flush(send);
                retryOnReconnect=false;
                return;
            }
            const sameActor=cap && state.actor?.verified && sameLocal(state.actor,cap.actor);
            if(sameActor && !uiBusy()){
                await reconcileHistorical(state,cap.snapshot);
                await reuseOpenShift(state,cap.snapshot);
            }
            // An active ticket can deliver the previous owner's signed records
            // even when the current WebView cookie has expired.
            if(await ledger().getTicket(head.actor_key,head.actor_generation)){
                let sent=await ledger().flush(send);
                const close=previousClosing(sent);
                if(close?.status==="auth" && (retryOnReconnect || lastRetriedCloseId!==close.id)){
                    lastRetriedCloseId=close.id;
                    retryOnReconnect=false;
                    sent=await ledger().retry(close.actor_key,close.actor_generation);
                }else if(sameActor && (retryOnReconnect || sent.outbox[0]?.status==="auth")){
                    retryOnReconnect=false;
                    sent=await ledger().retry(cap.actor.key,cap.actor.generation);
                }
                if(sameActor && head.status!=="conflict" && await reuseOpenShift(sent,cap.snapshot))
                    await ledger().flush(send);
            }
        })().finally(()=>{outgoing=null;});
        return outgoing;
    }
    async function cycle(streamVersion){
        let cap,own;
        const generation=networkGeneration;
        try{
            const local=await ledger().read();
            own=local.actor?.verified&&!local.locked?local.actor:null;
            const localTicket=own && await ledger().getTicket(own.key,own.generation);
            if(localTicket && Number.isSafeInteger(streamVersion) && stream &&
                status.snapshot_source==="device_ticket" && streamScope(local)===stream.scope){
                cap=await readAs(own,localTicket);
            }else{
                try{cap=await identify();}
                catch(e){
                    if(e.code!=="auth"||!localTicket)throw e;
                    cap=await readAs(own,localTicket);
                }
            }
            if(own && !cap.legacy && !sameLocal(own,cap.actor)){
                if(!localTicket)throw fail("auth","Сеанс сервера принадлежит другому мастеру. Сохранён ваш локальный пульт.");
                cap=await readAs(own,localTicket);
            }
            if(cap.legacy){update({connected:true,link:"weak",protocol:null,message:"Сервер ещё не принимает подписанные события мастера. Действия сохранены."});return cap;}
            update({connected:true,link:"ok",protocol:PROTOCOL,message:""});
            const ingested=await ledger().ingest(cap.snapshot,{defer:uiBusy(),receiptEpoch:local.sync.receipt_epoch??0});
            if(ingested===null){
                refreshAgain=true;
                return supersededSnapshot;
            }
            const settled=uiBusy()?await ledger().read():await ledger().reconcile();
            if(settled.actor?.verified && sameLocal(settled.actor,cap.actor) && settled.shift?.is_open && !settled.locked){
                Promise.resolve().then(()=>win.FieldPortrait?.observe(cap.actor,cap.snapshot,cap.via)).catch(()=>{});
            }
            update({last_snapshot_at:new Date().toISOString(),snapshot_source:cap.via});
            snapshotVersion=cap.snapshot.server_version;
            if(Number.isSafeInteger(streamVersion) && snapshotVersion>=streamVersion &&
                settled.server_version===snapshotVersion && !settled.outbox.length)
                reportStream("applied",snapshotVersion);
            streamAuditAt=performance.now()+STREAM_AUDIT_MS;
            openStream(settled,cap);
            const scope=pollScope(settled);
            recentRead=scope && networkGeneration===generation && cap.via==="device_ticket" && sameLocal(cap.actor,settled.actor) &&
                cap.snapshot.shift?.is_open && !cap.snapshot.blocking_shift && cap.snapshot.shift.server_id===settled.shift.server_id &&
                cap.snapshot.server_version===settled.server_version && cap.snapshot.live && cap.snapshot.inventory ?
                {scope,version:cap.snapshot.server_version,at:performance.now()} : null;
            if(reportedSource!==cap.via && win.CopperFieldPage && !settled.locked && sameLocal(cap.actor,settled.actor)
                && Number.isSafeInteger(cap.snapshot.server_version) && typeof cap.snapshot.shift?.is_open==="boolean"
                && cap.snapshot.live && cap.snapshot.inventory){
                try{
                    win.CopperFieldPage.postMessage(JSON.stringify({
                        op:"snapshot_received",protocol:PROTOCOL,via:cap.via,
                        remote_open:cap.snapshot.shift.is_open,local_open:settled.shift?.is_open===true,
                        pending:settled.outbox.length,
                        remote_shift:cap.snapshot.shift.server_id||0,local_shift:settled.shift?.server_id||0,
                        head_shift:settled.outbox[0]?.server_shift_id||0,tail:settled.outbox.at(-1)?.type||"",
                        same_shift_key:!!cap.snapshot.shift.local_shift_id && cap.snapshot.shift.local_shift_id===settled.outbox[0]?.local_shift_id,
                        head_before:Date.parse(settled.outbox[0]?.occurred_at)<Date.parse(cap.snapshot.shift.opened_at)
                    }));
                    reportedSource=cap.via;
                }catch{/* The receiver can disappear while the WebView is closing. */}
            }
            return cap;
        }catch(e){
            if(own && e.code==="personal_denied")await ledger().revokeActor(own);
            update({connected:e.code!=="network" && e.code!=="read_unavailable",
                link:e.code==="network" && !e.serverResponded?"lost":"weak",message:e.message});
            return null;
        }
    }
    function rememberStreamVersion(version){
        if(Number.isSafeInteger(version) && version>=0)
            queuedStreamVersion=Math.max(queuedStreamVersion??0,version);
    }
    function refresh(streamVersion){
        rememberStreamVersion(streamVersion);
        if(pending)return pending;
        clearTimeout(timer);timer=null;
        const requestedVersion=queuedStreamVersion;
        queuedStreamVersion=null;refreshAgain=false;
        pending=cycle(requestedVersion).then(cap=>{
            if(cap!==supersededSnapshot)void submitPending(cap).catch(()=>{});
            return cap;
        }).finally(()=>{
            pending=null;
            if(queuedStreamVersion!==null && snapshotVersion!==null && queuedStreamVersion<=snapshotVersion)
                queuedStreamVersion=null;
            if(refreshAgain || queuedStreamVersion!==null)scheduleRefresh();
        });
        return pending;
    }
    async function reconcileQueue(){
        let cap=await refresh();
        if(cap===supersededSnapshot)cap=await refresh();
        if(cap===supersededSnapshot)return null;
        await submitPending(cap);
        if(cap && !cap.legacy){
            const state=await ledger().retry(cap.actor.key,cap.actor.generation);
            const close=previousClosing(state);
            if(close?.status==="auth" &&
                (close.actor_key!==cap.actor.key || close.actor_generation!==cap.actor.generation) &&
                await ledger().getTicket(close.actor_key,close.actor_generation)){
                // Retry a bound closing with its original grant after the new
                // login refreshed CSRF. Do not substitute the next master's grant.
                await ledger().retry(close.actor_key,close.actor_generation);
            }
        }
        return refresh();
    }
    function streamScope(s){
        const a=s.actor,sh=s.shift;
        if(s.locked || !a?.verified || a.role!==ROLE || typeof a.key!=="string" || !a.generation ||
           !Number.isSafeInteger(a.id) || !Number.isSafeInteger(a.access_id) ||
           !(Date.parse(a.grant_until)>Date.now()) || !sh?.is_open || sh.server_id==null ||
           !Number.isSafeInteger(Number(sh.server_id)) || Number(sh.server_id)<=0)return null;
        return JSON.stringify([s.device_id,a.key,a.id,a.access_id,a.generation,sh.local_shift_id,Number(sh.server_id)]);
    }
    function stopStream(){
        const old=stream;stream=null;
        if(old){clearTimeout(old.timeout);old.controller.abort();}
        update({sse:false});
    }
    function resetStreamTimeout(current){
        clearTimeout(current.timeout);
        current.timeout=setTimeout(()=>current.controller.abort(),STREAM_SILENT_MS);
    }
    function reportStream(phase,version){
        try{win.CopperFieldPage?.postMessage(JSON.stringify({op:"field_sse",phase,version}));}
        catch{/* The receiver can disappear while the WebView is closing. */}
    }
    function onStreamFrame(current,frame){
        const lines=frame.split("\n");
        const name=lines.find(line=>line.startsWith("event:"))?.slice(6).trim();
        if(name==="reset")throw fail("stream_reset","Состояние смены изменилось.");
        if(name!=="heartbeat" && name!=="change")return;
        const payload=JSON.parse(lines.filter(line=>line.startsWith("data:")).map(line=>line.slice(5).trimStart()).join("\n"));
        if(!Number.isSafeInteger(payload.version) || payload.version<0)throw new Error("Invalid SSE version");
        resetStreamTimeout(current);
        update({sse:true});
        if(payload.version!==snapshotVersion){
            reportStream(name,payload.version);
            wake(payload.version);
        }
    }
    async function readStream(current,state){
        try{
            const actor=state.actor, ticket=await ledger().getTicket(actor.key,actor.generation);
            if(!ticket || stream!==current)return;
            const nonce=await challenge(state.device_id);
            const proof=await ledger().signStreamRead(actor,nonce.challenge,nonce.server_time,Number(state.shift.server_id));
            if(stream!==current || streamScope(await ledger().read())!==current.scope || stream!==current)return;
            const response=await wireFetch(STREAM,{
                method:"POST",credentials:"same-origin",cache:"no-store",redirect:"error",signal:current.controller.signal,
                headers:{Accept:"text/event-stream","Content-Type":"application/json","X-CSRFToken":nonce.csrf_token},
                body:JSON.stringify({protocol:PROTOCOL,ticket,...proof})
            });
            if(!response.ok || !response.headers.get("content-type")?.startsWith("text/event-stream") || !response.body?.getReader){
                if(stream===current)streamRetryAt=performance.now()+
                    ([404,405,200].includes(response.status)?STREAM_AUDIT_MS:30000);
                await response.body?.cancel();
                return;
            }
            const reader=response.body.getReader(), decoder=new TextDecoder();
            let buffer="";
            try{
                while(stream===current){
                    const {done,value}=await reader.read();
                    if(done || stream!==current)break;
                    buffer+=decoder.decode(value,{stream:true});
                    let end;
                    while((end=buffer.indexOf("\n\n"))>=0){
                        onStreamFrame(current,buffer.slice(0,end));
                        buffer=buffer.slice(end+2);
                    }
                    if(buffer.length>8192)throw new Error("Invalid SSE frame");
                }
            }finally{await reader.cancel().catch(()=>{});reader.releaseLock();}
        }catch{
            // The standard synchronization timer will retry even when the network remains associated.
        }finally{
            if(stream===current){
                const wasLive=status.sse;
                streamRetryAt=Math.max(streamRetryAt,performance.now()+(wasLive?3000:30000));
                stopStream();
                if(wasLive && !doc.hidden)wake();
            }
        }
    }
    function openStream(s,cap){
        const scope=streamScope(s);
        if(stream && stream.scope!==scope)stopStream();
        if(stream || doc.hidden || !scope || performance.now()<streamRetryAt || !win.ReadableStream ||
           typeof ledger().signStreamRead!=="function" || !sameLocal(s.actor,cap.actor) ||
           !cap.snapshot.shift?.is_open || cap.snapshot.blocking_shift ||
           Number(cap.snapshot.shift.server_id)!==Number(s.shift.server_id))return;
        const current={scope,controller:new AbortController(),timeout:null};
        stream=current;resetStreamTimeout(current);void readStream(current,s);
    }
    // The canonical realtime client's 401 terminates a browser session. On the
    // personal field archive, the tablet may still have a valid independent grant.
    async function personalRealtime(input,opts){
        if(stream && status.sse && status.connected){
            const current=stream,s=await ledger().read();
            if(pollScope(s) && streamScope(s)===current.scope && stream===current && status.sse)
                return realtimeSnapshot(s.actor,s.server_version);
        }
        let response;
        try{response=await wireFetch(input,opts);}catch(error){networkGeneration++;recentRead=null;throw error;}
        if(response.status!==401 && (!response.ok || !jsonResponse(response))){networkGeneration++;recentRead=null;return response;}
        const s=await ledger().read(),a=s.actor;
        const denied=()=>new Response(null,{status:401});
        if(!a?.verified || s.locked || !s.shift?.is_open || a.grant_cleared ||
            (a.grant_until && !(Date.parse(a.grant_until)>Date.now())))return denied();
        if(response.ok && a.grant_until){
            const remote=await response.clone().json();
            if(remote.authenticated && remote.session_role_code===ROLE && remote.role_app_code===ROLE &&
                String(remote.session_revision)===a.generation){recentRead=null;return response;}
        }
        if(!await ledger().getTicket(a.key,a.generation))return denied();
        const scope=pollScope(await ledger().read());
        if(scope && recentRead?.scope===scope && performance.now()-recentRead.at<25000)
            return realtimeSnapshot(a,recentRead.version);
        const cap=await refresh(),current=await ledger().read();
        if(!sameLocal(a,current.actor)||!current.actor?.verified||current.locked||!current.shift?.is_open)return denied();
        if(!(Date.parse(current.actor.grant_until)>Date.now()) || current.actor.grant_cleared)return denied();
        if(cap===supersededSnapshot)return new Response(null,{status:503});
        if(!cap)return status.connected?denied():new Response(null,{status:503});
        if(cap.protocol!==PROTOCOL||!sameLocal(a,cap.actor)||!Number.isSafeInteger(cap.snapshot.server_version))return denied();
        if(current.shift_blocked)return denied();
        if(!cap.snapshot.shift?.is_open){
            // A verified actor and a reconciled shift are separate facts. The
            // ledger can be retaining the open local shift while signed actions
            // are pending or the current interaction defers the server snapshot.
            return new Response(null,{status:409});
        }
        // This response is for the role-scoped event poll alone. It cannot grant
        // the browser a cookie or manufacture missed events. The snapshot above
        // already refreshed the authentic pult's state through its normal adapter.
        return realtimeSnapshot(a,cap.snapshot.server_version);
    }
    function scheduleRefresh(){
        if(timer!==null || pending)return;
        timer=setTimeout(()=>{timer=null;refresh().catch(()=>{});},180);
    }
    function wake(streamVersion){
        rememberStreamVersion(streamVersion);
        if(pending && !Number.isSafeInteger(streamVersion))refreshAgain=true;
        scheduleRefresh();
    }
    function setBusy(fn){uiBusy=typeof fn==="function"?fn:()=>false;ledger().setBusy(uiBusy);}
    function idle(){if(!uiBusy())return ledger().reconcile();}
    win.FieldTransport={identify,refresh,reconcileQueue,previousClosing,wake,setBusy,idle,status,wireFetch,readPortrait,readBoardFragment,readReport,readTruckReport,queueReceipts,archiveClosedQueue,personalRealtime,protocol:PROTOCOL};
    win.addEventListener("online",()=>{
        networkGeneration++;recentRead=null;reportedSource=null;streamRetryAt=0;retryOnReconnect=true;wake();
    });
    win.addEventListener("native-resume",wake);
    win.addEventListener("offline",()=>{
        stopStream();
        update({connected:false,link:"lost",message:"Нет связи. Действия сохраняются."});
    });
    win.addEventListener("pagehide",stopStream);
    win.addEventListener("fieldledgerchange",async()=>{
        const current=stream;
        const state=await ledger().read().catch(()=>null);
        if(current && stream===current && (!state || streamScope(state)!==current.scope))stopStream();
        const epoch=state?.sync.receipt_epoch??0;
        if(epoch>lastReceiptEpoch){
            lastReceiptEpoch=epoch;
            if(state.sync.needs_reconcile)wake();
        }
    });
    doc.addEventListener("visibilitychange",()=>{if(doc.hidden)stopStream();else wake();});
    // Ordinary foreground polling also catches server recovery with Wi-Fi still connected.
    setInterval(()=>{if(!doc.hidden && (!status.sse || !status.connected || performance.now()>=streamAuditAt))wake();},30000);
})(window,document);
