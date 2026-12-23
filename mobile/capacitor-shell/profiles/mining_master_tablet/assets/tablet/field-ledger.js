/* Local projection and signed outbox for the authentic mining-master tablet.
   An event, its audit copy and its visible effect commit in the same IDB transaction. */
(function(win){
    "use strict";
    if(win.FieldLedger)return;
    const DB="copper-master-tablet-ledger-v2", SLOT="tablet", LEASE=30000;
    const uuid=()=>crypto.randomUUID(), clone=v=>v===undefined?undefined:structuredClone(v);
    const error=(code,message)=>Object.assign(new Error(message),{code});
    const empty=()=>({excavators:[]});
    let openDB, keyPromise, publicKeyPromise, draining, sender, timer, activeOwner=null,leaving=false,busy=()=>false;
    let channel;
    try{channel=new BroadcastChannel("copper-tablet-ledger-v2");channel.onmessage=()=>notify(false);}catch(_){}
    function notify(broadcast){win.dispatchEvent(new Event("fieldledgerchange"));if(broadcast)channel?.postMessage(true);}
    function initial(){
        return {rev:0,device_id:uuid(),sequence:0,last_event_id:null,actor:null,locked:false,actors:{},shifts:{},
            snapshot_ready:false,live:empty(),live_tokens:{},inventory:{trucks:[],excavators:[]},details:{},refs:{},
            draft:{revision:0,payload:empty(),dirty:false,initialized:false},outbox:[],receipts:{},lease:null,
            sync:{observed_version:0,applied_version:0,needs_reconcile:false},deferred:null};
    }
    function database(){
        if(!openDB)openDB=new Promise((resolve,reject)=>{
            const req=indexedDB.open(DB,2);
            req.onupgradeneeded=()=>{
                const db=req.result,has=name=>db.objectStoreNames.contains(name);
                if(!has("state"))db.createObjectStore("state").put(initial(),SLOT);
                if(!has("secrets"))db.createObjectStore("secrets");
                if(!has("journal"))db.createObjectStore("journal",{keyPath:"id"}).createIndex("sequence","sequence",{unique:true});
                if(!has("confirmations"))db.createObjectStore("confirmations",{keyPath:"id"});
            };
            req.onsuccess=()=>{req.result.onversionchange=()=>{req.result.close();openDB=null;};resolve(req.result);};
            req.onerror=req.onblocked=()=>reject(error("storage_unavailable","Не удалось открыть журнал планшета."));
        }).catch(e=>{openDB=null;throw e;});
        return openDB;
    }
    async function stateTx(write,operation){
        const db=await database();
        return new Promise((resolve,reject)=>{
            const tx=write?db.transaction(["state","journal","confirmations"],"readwrite",{durability:"strict"}):db.transaction("state","readonly");
            const shelf=tx.objectStore("state"), req=shelf.get(SLOT);
            let result,changed=false,failure;
            req.onsuccess=()=>{
                try{
                    const state=req.result;
                    if(!state)throw error("storage_corrupt","Отсутствует локальное состояние планшета.");
                    const before=write?JSON.stringify(state):"";
                    result=operation(state,tx);
                    changed=write&&before!==JSON.stringify(state);
                    if(changed){state.rev++;shelf.put(state,SLOT);}
                }catch(e){failure=e;tx.abort();}
            };
            tx.oncomplete=()=>{
                // A readonly get already returns an isolated structured copy from IndexedDB.
                resolve(write?clone(result):result);
                if(changed)notify(true);
            };
            tx.onerror=tx.onabort=()=>reject(failure||error("storage_write_failed","Не удалось сохранить действие. Изменение не применено."));
        });
    }
    async function secret(name,value,onlyMissing=false){
        const db=await database();
        return new Promise((resolve,reject)=>{
            const tx=db.transaction("secrets",value===undefined?"readonly":"readwrite"),s=tx.objectStore("secrets"),r=s.get(name);
            let result;r.onsuccess=()=>{
                result=r.result;
                if(value!==undefined && (!onlyMissing||result===undefined)){result=value;s.put(value,name);}
            };
            tx.oncomplete=()=>resolve(result);tx.onerror=tx.onabort=()=>reject(error("key_storage_failed","Хранилище ключей недоступно."));
        });
    }
    async function deviceKey(){
        if(!keyPromise)keyPromise=(async()=>{
            const present=await secret("p256");if(present)return present;
            // Losing a pinned key is a service condition, not permission to manufacture a replacement.
            if((await stateTx(false,s=>s.sequence))!==0)throw error("key_missing","Недоступен исходный ключ планшета. Очередь сохранена.");
            const keypair=await crypto.subtle.generateKey({name:"ECDSA",namedCurve:"P-256"},false,["sign","verify"]);
            return secret("p256",keypair,true);
        })().catch(e=>{keyPromise=null;throw e;});
        return keyPromise;
    }
    async function deviceIdentity(){
        publicKeyPromise ||= deviceKey()
            .then(pair=>crypto.subtle.exportKey("jwk",pair.publicKey))
            .catch(error=>{publicKeyPromise=null;throw error;});
        const [deviceId,{kty,crv,x,y}]=await Promise.all([stateTx(false,s=>s.device_id),publicKeyPromise]);
        return {device_id:deviceId,public_key:{kty,crv,x,y}};
    }
    const b64u=bytes=>{
        let binary="";for(const byte of bytes)binary+=String.fromCharCode(byte);
        return btoa(binary).replace(/\+/g,"-").replace(/\//g,"_").replace(/=+$/,"");
    };
    // Canonical JSON is sorted recursively and rejects values JSON.stringify would silently drop.
    function canonical(v){
        if(v===null||typeof v==="boolean"||typeof v==="string"||Number.isFinite(v))return JSON.stringify(v);
        if(Array.isArray(v))return "["+v.map(canonical).join(",")+"]";
        if(v && typeof v==="object" && Object.getPrototypeOf(v)===Object.prototype)
            return "{"+Object.keys(v).sort().map(k=>JSON.stringify(k)+":"+canonical(v[k])).join(",")+"}";
        throw error("invalid_payload","В событии присутствует недопустимое значение.");
    }
    async function sign(event){
        const bytes=new TextEncoder().encode(canonical(event));
        if(bytes.byteLength>256*1024)throw error("event_too_large","Действие слишком велико для подтверждения. Изменение не применено.");
        const signature=await crypto.subtle.sign({name:"ECDSA",hash:"SHA-256"},(await deviceKey()).privateKey,bytes);
        return {signed_bytes:b64u(bytes),signature:b64u(new Uint8Array(signature))};
    }
    async function signRead(actor,challenge,time,type,resource={}){
        const s=await read();
        if(!s.actor?.verified||s.locked||s.actor.key!==actor.key||s.actor.generation!==actor.generation||
           s.actor.id!==actor.id||s.actor.access_id!==actor.access_id)
            throw error("wrong_actor","Нет действующего локального входа этого мастера.");
        requireCurrentGrant(s.actor);
        const event={id:uuid(),type,format_version:2,device_id:s.device_id,
            actor_key:s.actor.key,actor_id:s.actor.id,actor_access_id:s.actor.access_id,actor_generation:s.actor.generation,
            occurred_at:time,challenge,...resource};
        return {event,...await sign(event)};
    }
    const positive=v=>Number.isSafeInteger(v)&&v>0?v:null;
    function verifiedActor(a){
        if(a?.verified!==true || (a.role||a.role_code)!=="mining_master")throw error("actor_not_verified","Нужен подтверждённый личный доступ горного мастера.");
        const key=String(a.key||"");
        if(!key || ["constructor","prototype","__proto__"].includes(key) || key.length>256)throw error("invalid_actor","Система не подтвердила личность мастера.");
        return {key,id:positive(a.id),access_id:positive(a.access_id),role:"mining_master",verified:true,full_name:String(a.full_name||""),generation:String(a.generation||""),grant_until:a.grant_until||null};
    }
    const shiftOf=s=>s.actor && s.shifts[s.actor.key] || {is_open:false,local_shift_id:null,server_id:null};
    function choose(s,raw){
        const a=verifiedActor(raw),prior=s.actors[a.key];
        if(s.actor&&s.actor.key!==a.key&&shiftOf(s).is_open)throw error("shift_handover_required","Сначала завершите открытую смену другого мастера.");
        if(prior && ((prior.id&&a.id&&prior.id!==a.id)||(prior.access_id&&a.access_id&&prior.access_id!==a.access_id)))
            throw error("actor_scope_conflict","Не совпадает подтверждённая личность сотрудника.");
        // An event receipt confirms the shift but does not issue or renew a personal grant.
        if(!Object.hasOwn(raw,"grant_until") && prior?.verified && a.id && a.access_id && a.generation &&
            prior.id===a.id && prior.access_id===a.access_id && prior.generation===a.generation){
            a.grant_until=prior.grant_until;
            if(prior.grant_cleared)a.grant_cleared=true;
        }
        if(Object.hasOwn(raw,"grant_until") && !a.grant_until)a.grant_cleared=true;
        if(s.deferred?.actor && s.deferred.actor.key!==a.key)s.deferred=null;
        s.actor=s.actors[a.key]=a;s.locked=false;return a;
    }
    function serverShiftProblem(s){
        const a=s.actor, sh=shiftOf(s), remote=s.deferred, owner=remote?.actor;
        if(s.locked || !sh.is_open || !sh.local_shift_id || !a?.verified || !owner?.verified ||
            owner.key!==a.key || owner.id!==a.id || owner.access_id!==a.access_id || owner.generation!==a.generation ||
            remote.shift?.is_open!==false || !Number.isSafeInteger(remote.server_version) ||
            remote.server_version<s.sync.applied_version)return null;
        const local=e=>e.actor_key===a.key && e.actor_generation===a.generation && e.local_shift_id===sh.local_shift_id;
        const opening=s.outbox.find(e=>e.type==="shift.open" && local(e));
        if(opening && !sh.server_id){
            if(positive(remote.blocking_shift?.server_id))return "occupied";
            if(opening.status==="conflict")return "unbound";
        }
        // A missing server shift alone does not invalidate a signed offline opening.
        const closed=opening ? opening.status==="conflict" :
            Boolean(sh.server_id) || s.outbox.some(e=>local(e) && e.status==="conflict");
        return closed?"closed":null;
    }
    const canFinishLocal=problem=>problem==="occupied" || problem==="unbound";
    function summary(s){
        let blocked=0;
        for(const event of s.outbox)if(event.status==="auth" || event.status==="conflict")blocked++;
        const shiftProblem=serverShiftProblem(s);
        const shift=shiftOf(s);
        const rejections=Object.entries(s.receipts).filter(([,row])=>row.status==="rejected" &&
            row.actor_key===s.actor?.key && row.local_shift_id===shift.local_shift_id).slice(-20)
            .map(([id,row])=>({id,...row}));
        return {...s,deferred:undefined,lease:undefined,truck_report_cache:undefined,shift,server_version:s.sync.applied_version,storage_ok:true,
            rejections,
            historical_queue_only:priorShiftQueue(s,s.actor,shiftOf(s)),
            server_shift_closed:!!shiftProblem,shift_blocked:shiftProblem==="occupied",can_finish_local_shift:canFinishLocal(shiftProblem),
            pending_count:s.outbox.length,blocked_count:blocked,
            sync:{...s.sync,status:blocked?"blocked":s.outbox.length?"pending":"local"}};
    }
    function read(){return stateTx(false,summary);}
    function requireWork(s,{closing=false}={}){
        if(!s.actor||s.locked||!s.actor.verified||!s.actors[s.actor.key]?.verified)throw error("actor_not_verified","Войдите под своей учётной записью.");
        requireCurrentGrant(s.actor);
        if(!s.snapshot_ready)throw error("initial_snapshot_required","Для первой загрузки парка нужна связь.");
        const problem=serverShiftProblem(s);
        if(!shiftOf(s).is_open || problem && !(closing && canFinishLocal(problem)))
            throw error("own_shift_required","Действие доступно в собственной открытой смене.");
    }
    function requireCurrentGrant(a){
        if(a.grant_cleared || (a.grant_until && !(Date.parse(a.grant_until)>Date.now())))throw error("grant_expired","Для продолжения обновите личный допуск при наличии связи.");
    }
    const readRaw=()=>stateTx(false,s=>s);
    function selectActor(a){return stateTx(true,s=>{choose(s,a);return summary(s);});}
    function revokeActor(actor){return stateTx(true,s=>{
        const a=s.actors[actor.key];
        if(a?.generation!==actor.generation || a.id!==actor.id || a.access_id!==actor.access_id)return;
        a.verified=false;
        if(s.actor?.key===actor.key && s.actor.generation===actor.generation){
            s.actor=null;s.locked=true;delete s.truck_report_cache;
        }
    });}
    function lock(){return stateTx(true,s=>{
        if(shiftOf(s).is_open)throw error("own_shift_open","Сначала завершите смену.");
        s.locked=true;s.actor=null;delete s.truck_report_cache;return summary(s);
    });}
    function checkedPlan(p,items){
        if(!Array.isArray(p?.excavators))throw error("invalid_plan","Недопустимая расстановка.");
        const knownTrucks=new Set(items?.trucks.map(t=>t.id)),knownExc=new Set(items?.excavators.map(t=>t.id));
        const exc=new Set(),trucks=new Set();
        const rows=p.excavators.map(r=>{
            if(!positive(r.excavator_id)||exc.has(r.excavator_id)||(items&&!knownExc.has(r.excavator_id))||!Array.isArray(r.truck_ids))
                throw error("invalid_plan","Не подтверждён экскаватор в расстановке.");
            exc.add(r.excavator_id);
            for(const id of r.truck_ids){
                if(!positive(id)||trucks.has(id)||(items&&!knownTrucks.has(id)))throw error("invalid_plan","Недопустимое назначение самосвала.");
                trucks.add(id);
            }
            return {excavator_id:r.excavator_id,truck_ids:[...r.truck_ids]};
        });
        return {excavators:rows};
    }
    function scopedDependencies(s,type,payload,shift,explicit){
        const dependencies=new Set(explicit);
        const topology=["live.assign","live.move","live.save","draft.apply","assignment.cancel"];
        for(const event of s.outbox){
            if(event.actor_key!==s.actor.key || event.local_shift_id!==shift.local_shift_id)continue;
            const opening=event.type==="shift.open" && !shift.server_id;
            const draft=(type==="draft.save" || type==="draft.apply") &&
                ["draft.save","draft.apply"].includes(event.type);
            const wholeBoard=(type==="live.save" || type==="draft.apply") && topology.includes(event.type);
            const settings=type==="card.settings" && event.type===type && event.payload.equipment_id===payload.equipment_id;
            const report=(type==="report.trip_correct" || type==="report.template_save") && event.type===type &&
                (payload.trip_id ? event.payload.trip_id===payload.trip_id :
                    payload.template_id && event.payload.template_id===payload.template_id);
            const manual=type==="trip.manual" && event.type==="live.assign" && event.payload.truck_id===payload.truck_id;
            if(opening || draft || wholeBoard || settings || report || manual)dependencies.add(event.id);
        }
        // Keep only the direct causal frontier. A long offline series of
        // moves for one truck already links each step to its predecessor.
        const covered=new Set();
        for(const event of [...s.outbox].reverse()){
            if(dependencies.has(event.id) || covered.has(event.id))
                for(const parent of event.depends_on)covered.add(parent);
        }
        return [...dependencies].filter(id=>!covered.has(id));
    }
    // Prepare outside IDB: an IDB transaction cannot be kept alive over subtle.sign().
    // The revision CAS prevents a signed snapshot based on a stale actor/shift/sequence.
    async function commit(build,existingId){
        const id=existingId||uuid(),time=new Date().toISOString();
        if(existingId && await journal(existingId))return read();
        let initiatingScope;
        for(let attempt=0;attempt<20;attempt++){
            const s=await readRaw(), rev=s.rev;
            if(existingId && (s.outbox.some(e=>e.id===existingId)||s.receipts[existingId]))return summary(s);
            const scope=JSON.stringify([s.actor?.key,s.actor?.generation,shiftOf(s).local_shift_id,s.locked]);
            if(attempt && scope!==initiatingScope)throw error("shift_changed","Сотрудник или смена изменились во время записи. Действие не выполнено.");
            initiatingScope=scope;
            const operation=build(s,id,time);
            if(!operation)return summary(s);
            const {type,payload,base_payload,reduce,extraDeps,independent}=operation,actor=s.actor,shift=shiftOf(s);
            const scoped=s.sync.queue_order_version===1;
            const deps=independent?[]:scoped?scopedDependencies(s,type,payload,shift,extraDeps):
                [...new Set([s.last_event_id,...(extraDeps||[])].filter(Boolean))];
            if(deps.length>64)throw error("too_many_dependencies","Часть связанных действий ждёт подтверждения. Повторите после синхронизации.");
            const wire={id,format_version:2,device_id:s.device_id,sequence:s.sequence+1,type,occurred_at:time,
                actor_key:actor.key,actor_id:actor.id,actor_access_id:actor.access_id,actor_generation:actor.generation,
                local_shift_id:shift.local_shift_id,server_shift_id:shift.server_id||null,depends_on:deps,payload:clone(payload)};
            if(base_payload!==undefined)wire.base_payload=clone(base_payload);
            if(scoped)wire.previous_event_id=s.last_event_id;
            const sig=await sign(wire);
            if(reduce && typeof reduce(s,clone(wire))?.then==="function")throw error("async_reducer","Действие должно обновлять проекцию атомарно.");
            const item={...wire,...sig,status:"pending",attempts:0,next_retry_at:0};
            s.sequence=wire.sequence;s.last_event_id=id;s.outbox.push(item);
            const committed=await stateTx(true,(current,tx)=>{
                if(current.rev!==rev)return null;
                tx.objectStore("journal").add({...wire,...sig});
                Object.assign(current,s);return summary(current);
            });
            if(committed){wake();return committed;}
        }
        throw error("write_contention","Пульт изменился во время записи. Повторите действие.");
    }
    function command(type,payload,options={}){
        return commit(s=>{
            requireWork(s);
            if(options.actor_key!=null && options.actor_key!==s.actor.key || options.local_shift_id!=null && options.local_shift_id!==shiftOf(s).local_shift_id)
                throw error("shift_changed","Действие относится к другой смене. Откройте карточку заново.");
            if(!/^[a-z][a-z0-9_.]{0,80}$/.test(type) || ["shift.open","shift.close","conflict.resolve"].includes(type))throw error("invalid_command","Неизвестная команда.");
            return {type,payload,base_payload:options.base_payload,reduce:options.reduce,extraDeps:options.depends_on};
        });
    }
    function openShift(actor,localId){
        return commit((s,id,time)=>{
            if(s.locked || !actor && !s.actor?.verified)throw error("actor_not_verified","Войдите с личным PIN перед началом смены.");
            if(actor)choose(s,actor);
            requireCurrentGrant(s.actor);
            if(shiftOf(s).is_open)return null;
            if(!s.snapshot_ready)throw error("initial_snapshot_required","Сначала загрузите парк на планшет.");
            const local=localId||id;
            if(!/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(local)||s.outbox.some(e=>e.local_shift_id===local)||Object.values(s.receipts).some(e=>e.local_shift_id===local))
                throw error("invalid_shift_id","Нельзя повторно использовать номер локальной смены.");
            s.shifts[s.actor.key]={is_open:true,local_shift_id:local,server_id:null,opened_at:time,closed_at:null,actor_key:s.actor.key};
            if(s.deferred?.shift?.is_open===false)s.deferred=null;
            return {type:"shift.open",payload:{}};
        });
    }
    function closeShift(){
        return commit(s=>{
            if(!shiftOf(s).is_open)throw error("own_shift_required","Нет открытой смены.");
            requireWork(s,{closing:true});return {type:"shift.close",payload:{},reduce:(st,e)=>{
                const sh=shiftOf(st);sh.is_open=false;sh.closed_at=e.occurred_at;st.locked=true;
            }};
        });
    }
    function expectedDraft(s,expected){
        if(expected!==undefined && s.draft.revision!==expected)throw error("draft_changed","Черновик изменился. Откройте обновлённую расстановку.");
    }
    function savePlan(name,value,expected,{placementLabel="",undo=false}={}){
        return commit(s=>{
            requireWork(s);
            const draft=name==="draft", old=draft?s.draft.payload:s.live;
            if(draft)expectedDraft(s,expected);
            const entry=s.draft_undo;
            if(undo && (entry?.revision!==s.draft.revision || entry.actor_key!==s.actor.key ||
                entry.actor_generation!==s.actor.generation || entry.local_shift_id!==shiftOf(s).local_shift_id))
                throw error("draft_changed","Черновик изменился. Последний перенос уже нельзя вернуть.");
            const desired=checkedPlan(undo?entry.payload:value,s.inventory);
            if(canonical(old)===canonical(desired)&&!(draft&&s.draft.imported_dirty))return null;
            return {type:draft?"draft.save":"live.save",payload:desired,base_payload:draft?(s.draft.sync_base||old):old,reduce:(state,event)=>{
                if(draft){
                    state.draft={payload:desired,revision:state.draft.revision+1,initialized:true,dirty:true};
                    state.draft_undo=placementLabel ? {
                        label:placementLabel,payload:clone(old),revision:state.draft.revision,
                        actor_key:event.actor_key,actor_generation:event.actor_generation,local_shift_id:event.local_shift_id
                    } : null;
                }else{
                    state.live=desired;
                    state.placement_undo=null;
                }
            }};
        });
    }
    function applyDraft(expected,migrationId){
        return commit(s=>{requireWork(s);
            expectedDraft(s,expected);
            const desired=checkedPlan(s.draft.payload,s.inventory);
            return {type:"draft.apply",payload:desired,base_payload:s.live,reduce:(state,event)=>{
                state.live=desired;state.draft.dirty=false;state.draft.imported_dirty=false;
                state.placement_undo=null;state.draft_undo=null;
                delete state.draft.sync_base;
                state.last_activation={id:event.id,actor_key:event.actor_key,local_shift_id:event.local_shift_id,
                    status:"queued",target:desired,base:event.base_payload};
            }};
        },migrationId);
    }
    function importDraft(old){
        return stateTx(true,s=>{
            if(s.legacy_imported)return summary(s);
            if(old && (old.dirty || old.activation && old.activation.status!=="applied" || !s.draft.initialized)){
                s.draft={...s.draft,revision:Math.max(s.draft.revision,Number(old.revision)||0)+1,
                    payload:checkedPlan(old.payload),dirty:!!old.dirty,initialized:true,imported_dirty:true,
                    sync_base:clone(s.draft.initialized?s.draft.payload:(old.base||old.payload))};
            }
            s.legacy_imported=true;
            return summary(s);
        });
    }
    function resolveConflict(id,{reuseOpenShift=false}={}){
        return commit(s=>{
            const problem=s.outbox.find(e=>e.id===id && e.status==="conflict");
            if(!problem)throw error("no_conflict","Конфликт уже разрешён или действие ещё не отправлено.");
            if(problem.id===s.prior_queue_head)throw error("prior_shift_receipt_required","Действие предыдущей смены ожидает сверки по исходным квитанциям.");
            if(s.actor?.key!==problem.actor_key || !s.actor?.verified || s.locked)throw error("wrong_actor","Сверка доступна первоначальному мастеру после входа.");
            if(reuseOpenShift){
                const remote=s.deferred,own=remote?.actor;
                // Never drop an opening if it has dependent queued operations
                // or the server has not confirmed this exact master's shift.
                if(s.outbox.length!==1 || problem.type!=="shift.open" || !shiftOf(s).is_open ||
                    !own?.verified || own.key!==s.actor.key || own.generation!==s.actor.generation ||
                    own.id!==s.actor.id || own.access_id!==s.actor.access_id ||
                    remote.shift?.is_open!==true || !Number.isSafeInteger(remote.shift.server_id) ||
                    remote.shift.server_id<1)return null;
            }
            requireCurrentGrant(s.actor);
            if(s.outbox.some(e=>e.type==="conflict.resolve"&&e.payload.event_id===id))return null;
            return {type:"conflict.resolve",payload:{event_id:id,decision:"accept_server"},independent:true};
        });
    }
    function archiveDuplicateShift(openId,closeId){
        return commit(s=>{
            const [opening,closing]=s.outbox, actor=s.actor, shift=shiftOf(s);
            const own=e=>e?.actor_key===actor?.key && e.actor_id===actor.id && e.actor_access_id===actor.access_id;
            if(s.outbox.length!==2 || !actor?.verified || s.locked || shift.is_open ||
                opening?.id!==openId || closing?.id!==closeId || opening.status!=="conflict" ||
                opening.type!=="shift.open" || closing.type!=="shift.close" || !own(opening) || !own(closing) ||
                opening.actor_generation!==closing.actor_generation || !opening.local_shift_id ||
                opening.local_shift_id!==closing.local_shift_id || shift.local_shift_id!==opening.local_shift_id ||
                opening.server_shift_id || closing.server_shift_id || shift.server_id ||
                closing.sequence!==opening.sequence+1 || s.sequence!==closing.sequence ||
                closing.depends_on?.length!==1 || closing.depends_on[0]!==opening.id)
                return null;
            requireCurrentGrant(actor);
            return {type:"conflict.resolve",payload:{event_id:opening.id,decision:"archive_duplicate_shift",
                close_event_id:closing.id},independent:true};
        });
    }
    function priorShiftQueue(s,actor,shift){
        if(!s.outbox.length || s.locked || !s.actor?.verified || !actor?.verified ||
            actor.role!=="mining_master" || actor.key!==s.actor.key || actor.generation!==s.actor.generation ||
            !positive(actor.id) || actor.id!==s.actor.id || !positive(actor.access_id) || actor.access_id!==s.actor.access_id ||
            !shift?.is_open || !positive(shift.server_id) || !shift.local_shift_id)return false;
        const bindings=new Map();
        for(const entry of [...Object.values(s.receipts),...Object.values(s.shifts)]){
            const id=positive(entry.server_shift_id)||positive(entry.server_id);
            if(entry.actor_key===actor.key && entry.local_shift_id && id)bindings.set(entry.local_shift_id,id);
        }
        const first=s.outbox[0],last=s.outbox.at(-1);
        // Older clients kept only a local UUID. A conflicted assignment predating this server
        // shift and its signed local close may be kept for reconciliation while the user enters.
        const closedBatch=first.status==="conflict" && ["live.assign","live.move","draft.save"].includes(first.type) &&
            last.type==="shift.close" && last.local_shift_id===first.local_shift_id &&
            Date.parse(first.occurred_at)<Date.parse(shift.opened_at);
        return s.outbox.every(event=>{
            const id=positive(event.server_shift_id)||bindings.get(event.local_shift_id);
            return event.actor_key===actor.key && event.actor_id===actor.id && event.actor_access_id===actor.access_id &&
                event.local_shift_id && event.local_shift_id!==shift.local_shift_id &&
                (id ? id!==shift.server_id : closedBatch && event.local_shift_id===first.local_shift_id &&
                    (event===last || ["live.assign","live.move","draft.save"].includes(event.type)));
        });
    }
    function currentShiftSnapshot(s,snap){
        const actor=s.actor, remote=snap.actor, shift=shiftOf(s);
        return !s.locked && actor?.verified && remote?.verified && remote.key===actor.key &&
            remote.id===actor.id && remote.access_id===actor.access_id && remote.generation===actor.generation &&
            shift.is_open && positive(shift.server_id) && snap.shift?.is_open===true &&
            snap.shift.server_id===shift.server_id && !snap.blocking_shift;
    }
    function stillEffective(s){
        const rejected=new Set(Object.entries(s.receipts).filter(([,row])=>row.status==="rejected").map(([id])=>id));
        return s.outbox.filter(event=>{
            if(Object.hasOwn(event,"previous_event_id") && event.depends_on.some(id=>rejected.has(id))){
                rejected.add(event.id);
                return false;
            }
            return true;
        });
    }
    function placementTargets(plan){
        return new Map((plan?.excavators||[]).flatMap(row=>row.truck_ids.map(id=>[id,row.excavator_id])));
    }
    function pendingTopology(events){
        const trucks=new Set(), zones=new Set();
        for(const {type,payload,base_payload:base} of events){
            if(type==="live.assign" && positive(payload.truck_id))trucks.add(payload.truck_id);
            if(type==="live.move" || type==="live.assign" && payload.action==="release_complex"){
                for(const id of base?.excavators?.find(row=>row.excavator_id===payload.excavator_id)?.truck_ids||[])trucks.add(id);
                if(type==="live.move")zones.add(payload.excavator_id);
            }
            if(type==="draft.apply" || type==="live.save"){
                const before=placementTargets(base), after=placementTargets(payload);
                for(const id of new Set([...before.keys(),...after.keys()]))
                    if(before.get(id)!==after.get(id))trucks.add(id);
                const active=new Set((base?.excavators||[]).map(row=>row.excavator_id));
                const desired=new Set(payload.excavators.map(row=>row.excavator_id));
                for(const id of new Set([...active,...desired]))
                    if(active.has(id)!==desired.has(id))zones.add(id);
            }
        }
        return {trucks,zones};
    }
    function updateSnapshotDetails(s,snap,local=[]){
        if(snap.details)s.details=clone(snap.details);
        if(!snap.cards)return;
        const details={};
        for(const [key,item] of Object.entries(snap.cards)){
            if(!item?.card || !/^(?:equipment|complex):[1-9][0-9]*$/.test(key))continue;
            const equipmentId=Number(key.split(":")[1]),saved=s.details[key];
            const changed=local.some(e=>e.type==="card.settings" && e.payload.equipment_id===equipmentId ||
                ["downtime.close","worker_shift.close"].includes(e.type) && e.base_payload?.equipment_id===equipmentId);
            details[key]=clone(changed && saved?saved:item.card);
        }
        s.details=details;
    }
    function projectPendingBoard(s,snap,version){
        if(version<s.sync.observed_version || version<(s.sync.projected_version??-1) ||
            (version===s.sync.projected_version && s.sync.projected_epoch===s.sync.receipt_epoch &&
                s.sync.projected_sequence===s.sequence) ||
            !currentShiftSnapshot(s,snap) || !Array.isArray(snap.inventory?.trucks) ||
            !Array.isArray(snap.inventory?.excavators))return;
        const shift=shiftOf(s);
        const effects=stillEffective(s);
        const local=effects.filter(event=>event.actor_key===s.actor.key && event.actor_id===s.actor.id &&
            event.actor_access_id===s.actor.access_id && event.local_shift_id===shift.local_shift_id &&
            (event.server_shift_id==null || event.server_shift_id===shift.server_id));
        const {trucks,zones}=pendingTopology(local);
        let live;
        try{live=checkedPlan(snap.live,snap.inventory);}
        catch(err){if(err.code==="invalid_plan")return;throw err;}
        const known=new Set(snap.inventory.trucks.map(truck=>truck.id));
        const knownZones=new Set(snap.inventory.excavators.map(excavator=>excavator.id));
        const byComplex=new Map(live.excavators.map(row=>[row.excavator_id,row]));
        const localZones=new Set(s.live.excavators.map(row=>row.excavator_id));
        for(const id of zones){
            if(localZones.has(id) && knownZones.has(id) && !byComplex.has(id))
                byComplex.set(id,{excavator_id:id,truck_ids:[]});
            if(!localZones.has(id) && byComplex.get(id)?.truck_ids.every(truck=>trucks.has(truck)))
                byComplex.delete(id);
        }
        const targets=placementTargets(s.live);
        for(const id of trucks){
            const target=targets.get(id);
            if(!known.has(id))continue;
            if(target && !byComplex.has(target)){
                if(!knownZones.has(target))continue;
                // The signed move is still pending. Keep its locally active
                // destination visible while a newer snapshot changes the zone.
                byComplex.set(target,{excavator_id:target,truck_ids:[]});
                zones.add(target);
            }
            for(const row of byComplex.values())row.truck_ids=row.truck_ids.filter(truck=>truck!==id);
            if(target)byComplex.get(target).truck_ids.push(id);
        }
        // Keep the optimistic placement and the original signed records intact.
        // The rest of the board can follow the server while the queue is blocked.
        const tokens=clone(snap.live_tokens||{});
        if(tokens.trucks)for(const id of trucks)delete tokens.trucks[id];
        if(tokens.zones)for(const id of zones)delete tokens.zones[id];
        s.live={excavators:[...byComplex.values()]};
        s.inventory=clone(snap.inventory);
        s.live_tokens=tokens;
        updateSnapshotDetails(s,snap,local);
        if(snap.refs)s.refs=clone(snap.refs);
        s.sync.projected_version=version;
        s.sync.projected_epoch=s.sync.receipt_epoch;
        s.sync.projected_sequence=s.sequence;
        s.sync.protected_trucks=[...trucks];
        s.sync.protected_excavators=[...zones];
    }
    function applySnapshot(s,snap,defer=false){
        if(snap.actor && (s.actor&&s.actor.key!==snap.actor.key || s.locked&&!s.actor))return;
        const version=Number(snap.server_version??snap.version??0);
        if(!Number.isSafeInteger(version)||version<0)throw error("invalid_snapshot","Некорректная версия данных смены.");
        s.sync.observed_version=Math.max(s.sync.observed_version,version);
        if(version<s.sync.observed_version || version<s.sync.applied_version)return;
        if(snap.actor&&s.actor?.key===snap.actor.key&&snap.actor.verified===false){
            s.actor.verified=false;s.actors[s.actor.key].verified=false;s.locked=true;return;
        }
        if(snap.queue_order_version===1 && snap.actor?.verified &&
            (!s.actor || snap.actor.id===s.actor.id && snap.actor.access_id===s.actor.access_id &&
                snap.actor.generation===s.actor.generation))s.sync.queue_order_version=1;
        const earlier=version>=s.sync.observed_version && !!snap.live && !!snap.inventory &&
            !snap.blocking_shift && priorShiftQueue(s,snap.actor,snap.shift);
        if(earlier && !defer && !s.outbox[0].server_shift_id && s.outbox[0].status==="conflict"){
            // Preserve the unresolved original for receipt-based reconciliation. Do not let a
            // generic conflict resolution replay this old batch (especially close) on the open shift.
            s.prior_queue_head=s.outbox[0].id;
        }
        if(snap.actor && !defer && !s.locked && (earlier || !s.outbox.some(e=>e.actor_key===snap.actor.key)) && (!s.actor || s.actor.key===snap.actor.key)){
            const a=choose(s,snap.actor),old=shiftOf(s),sh=snap.shift;
            if(sh)s.shifts[a.key]={...sh,actor_key:a.key,is_open:sh.is_open===true,
                local_shift_id:(old.server_id&&old.server_id===sh.server_id&&old.local_shift_id)||sh.local_shift_id ||
                    (old.is_open && sh.is_open && !old.server_id ? old.local_shift_id:null) || (sh.is_open?uuid():null)};
        }
        if((s.outbox.length && !earlier) || defer){
            if(s.deferred!==snap && (!s.deferred || version>=Number(s.deferred.server_version??s.deferred.version??0)))
                s.deferred=clone(snap);
            if(!defer && s.outbox.length)projectPendingBoard(s,snap,version);
            s.sync.needs_reconcile=true;return;
        }
        if(snap.inventory){
            if(!Array.isArray(snap.inventory.trucks)||!Array.isArray(snap.inventory.excavators))throw error("invalid_inventory","Неполные данные парка.");
            s.inventory=clone(snap.inventory);
        }
        if(snap.live)s.live=checkedPlan(snap.live);
        if(snap.live&&snap.live_tokens)s.live_tokens=clone(snap.live_tokens);
        if(snap.draft&&!s.draft.imported_dirty){
            const payload=checkedPlan(snap.draft.payload||snap.draft);
            // Local revisions are UI compare-and-swap counters, not server primary keys.
            s.draft={revision:s.draft.revision+(canonical(payload)===canonical(s.draft.payload)?0:1),payload,initialized:true,dirty:false};
        }
        else if(snap.live&&!s.draft.initialized)s.draft={revision:0,payload:clone(s.live),initialized:true,dirty:false};
        updateSnapshotDetails(s,snap);
        if(snap.refs)s.refs=clone(snap.refs);
        if(snap.live && snap.inventory)s.snapshot_ready=true;
        if(snap.live){
            delete s.sync.projected_version;
            delete s.sync.projected_epoch;
            delete s.sync.projected_sequence;
            delete s.sync.protected_trucks;
            delete s.sync.protected_excavators;
            s.sync.applied_version=version;s.sync.needs_reconcile=version<s.sync.observed_version;s.deferred=null;
        }
    }
    function projectionReady(s){
        return !s.server_shift_closed && Number.isSafeInteger(s.sync.projected_version) &&
            s.sync.projected_version===s.sync.observed_version && s.sync.projected_sequence===s.sequence &&
            s.sync.projected_epoch===s.sync.receipt_epoch;
    }
    function historicalPrefix(s){
        const head=s.outbox[0], sh=shiftOf(s), a=s.actor;
        if(!head || head.id!==s.prior_queue_head || head.status!=="conflict" || s.locked || !a?.verified ||
            !sh.is_open || !positive(sh.server_id) || sh.local_shift_id===head.local_shift_id ||
            !(Date.parse(head.occurred_at)<Date.parse(sh.opened_at)))return [];
        const end=s.outbox.findIndex(e=>e.type==="shift.close");
        if(end<1 || end>=64)return [];
        const prefix=s.outbox.slice(0,end+1);
        return prefix.every((e,i)=>e.local_shift_id===head.local_shift_id && e.actor_key===a.key &&
            e.actor_id===a.id && e.actor_access_id===a.access_id && e.server_shift_id!==sh.server_id &&
            e.sequence===head.sequence+i && (!i || (Object.hasOwn(e,"previous_event_id") ?
                e.previous_event_id===prefix[i-1].id : e.depends_on.includes(prefix[i-1].id))) &&
            (i===end || ["live.assign","live.move","draft.save"].includes(e.type))) &&
            s.outbox.slice(end+1).every(e=>e.local_shift_id!==head.local_shift_id) ? prefix : [];
    }
    function acceptClosedQueueArchive(originals,receipts,snapshot,closedServerShift,prior=false){
        return stateTx(true,(s,tx)=>{
            const a=s.actor, sh=shiftOf(s), prefix=prior?historicalPrefix(s):s.outbox;
            if(!a?.verified || s.locked || !sh.is_open || (s.lease && s.lease.until>Date.now()) ||
                !prefix.length || !Array.isArray(originals) || originals.length!==prefix.length ||
                !Array.isArray(receipts) || receipts.length!==originals.length ||
                snapshot.actor?.key!==a.key || snapshot.actor?.generation!==a.generation ||
                snapshot.actor?.id!==a.id || snapshot.actor?.access_id!==a.access_id ||
                !snapshot.actor?.verified || !snapshot.live || !snapshot.inventory || !snapshot.shift ||
                snapshot.server_version<s.sync.applied_version || snapshot.server_version<s.sync.observed_version ||
                (snapshot.shift.is_open && snapshot.shift.server_id===closedServerShift) ||
                (prior && (!snapshot.shift.is_open || snapshot.shift.server_id!==sh.server_id ||
                    snapshot.shift.local_shift_id===prefix[0].local_shift_id || snapshot.blocking_shift)))
                throw error("archive_scope_changed","Состояние смены изменилось. Очередь сохранена, повторите сверку.");
            for(const [index,original] of originals.entries()){
                const saved=s.outbox[index],receipt=receipts[index];
                if(saved.id!==original.id || saved.signed_bytes!==original.signed_bytes || saved.signature!==original.signature ||
                    saved.local_shift_id!==(prior?prefix[0].local_shift_id:sh.local_shift_id) || saved.actor_key!==a.key ||
                    (!prior && saved.actor_generation!==a.generation) ||
                    (prior && (Date.parse(receipt.occurred_at)!==Date.parse(saved.occurred_at) ||
                        receipt.type!=="master.field."+saved.type || (receipt.shift_id!=null && receipt.shift_id!==closedServerShift))) ||
                    receipt.id!==saved.id || receipt.sequence!==saved.sequence ||
                    receipt.local_shift_id!==saved.local_shift_id || receipt.fingerprint!==original.fingerprint ||
                    !(receipt.status==="accepted" || (receipt.status==="conflict" && (receipt.resolved || receipt.final===true))))
                    throw error("archive_receipt_mismatch","Квитанции не совпали с исходной очередью. Ничего не изменено.");
                tx.objectStore("confirmations").put({...receipt,received_at:new Date().toISOString()});
            }
            // The journal store is append-only. Keep the original signed records and remove only their pending references.
            s.outbox.splice(0,prefix.length);
            delete s.prior_queue_head;
            s.sync.receipt_epoch=(s.sync.receipt_epoch??0)+1;
            if(!prior)s.shifts[a.key]={...sh,is_open:false};
            applySnapshot(s,snapshot,busy());
            return summary(s);
        });
    }
    function ingest(snapshot,opts={}){
        return stateTx(true,s=>{
            if(opts.receiptEpoch!==undefined && opts.receiptEpoch!==(s.sync.receipt_epoch??0))return null;
            applySnapshot(s,snapshot,opts.defer||busy());
            return summary(s);
        });
    }
    function reconcile(){
        return stateTx(true,s=>{
            if(s.deferred && !busy())
                applySnapshot(s,s.deferred);
            return summary(s);
        });
    }
    function cacheDetails(key,data,version=0,actorKey=null){
        if(!key || ["__proto__","prototype","constructor"].includes(key))return Promise.reject(error("invalid_card","Некорректная карточка."));
        return stateTx(true,s=>{
            if(!s.actor?.verified || s.locked || actorKey!==s.actor.key || !Number.isSafeInteger(version) || version<s.sync.applied_version)return summary(s);
            const topologyOnly=["shift.open","draft.save","draft.apply","live.move","live.assign"];
            const firstRead=!Object.hasOwn(s.details,key) && s.outbox.every(e=>e.actor_key===actorKey && topologyOnly.includes(e.type));
            if(!s.outbox.length || firstRead)s.details[key]=clone(data);
            return summary(s);
        });
    }
    function truckReportScope(s){
        const a=s.actor,shift=shiftOf(s);
        return !s.locked && a?.verified && shift.is_open && shift.local_shift_id && !serverShiftProblem(s)
            ? JSON.stringify([a.key,a.generation,a.id,a.access_id,shift.local_shift_id]) : "";
    }
    function truckReportCache(id){
        return stateTx(false,s=>{
            const scope=truckReportScope(s),saved=s.truck_report_cache;
            return {scope,value:scope && saved?.scope===scope && positive(id) ? saved.reports[id] || null : null};
        });
    }
    function cacheTruckReport(id,scope,value){
        return stateTx(true,s=>{
            if(!positive(id) || !scope || scope!==truckReportScope(s))return false;
            if(s.truck_report_cache?.scope!==scope)s.truck_report_cache={scope,reports:{}};
            const reports=s.truck_report_cache.reports;
            if(reports[id]?.version>value.version)return false;
            reports[id]=clone(value);
            return true;
        });
    }
    const wireKeys=["id","format_version","device_id","sequence","type","occurred_at","actor_key","actor_id","actor_access_id","actor_generation","local_shift_id","server_shift_id","depends_on","previous_event_id","payload","base_payload"];
    function wireOf(item){return Object.fromEntries(wireKeys.filter(k=>Object.hasOwn(item,k)).map(k=>[k,clone(item[k])]));}
    function ackMatches(item,ack){
        return ack?.id===item.id && ack.actor_key===item.actor_key && ack.actor_id===item.actor_id && ack.actor_access_id===item.actor_access_id;
    }
    async function drain(send,browserLock=false){
        const owner=uuid();
        activeOwner=owner;
        while(!leaving){
            const item=await stateTx(true,s=>{
                if(s.lease && s.lease.until>Date.now() && s.lease.owner!==owner && !(browserLock&&s.lease.browserLock))return null;
                const first=s.outbox[0];
                if(first && first.id===s.prior_queue_head)return null;
                const candidate=first?.status==="conflict"?s.outbox.find(e=>e.type==="conflict.resolve"&&e.payload.event_id===first.id):first;
                if(!candidate||["auth","conflict"].includes(candidate.status)||(candidate.next_retry_at||0)>Date.now())return null;
                s.lease={owner,browserLock,until:Date.now()+LEASE};candidate.status="sending";candidate.attempts++;
                return candidate;
            });
            if(!item)break;
            let ack;
            const heartbeat=setInterval(()=>stateTx(true,s=>{if(s.lease?.owner===owner)s.lease.until=Date.now()+LEASE;}).catch(()=>{}),9000);
            try{ack=await send(wireOf(item),{signed_bytes:item.signed_bytes,signature:item.signature});}
            catch(e){ack={status:"retry",message:e.message};}
            finally{clearInterval(heartbeat);}
            let placementAccepted=false;
            const more=await stateTx(true,(s,tx)=>{
                if(s.lease?.owner!==owner)return false;
                s.lease=null;const current=s.outbox.find(e=>e.id===item.id);
                if(!current)return false;
                const valid=ackMatches(current,ack);
                const accepted=valid && ack.status==="applied";
                const rejected=valid && Object.hasOwn(current,"previous_event_id") &&
                    ack.status==="conflict" && ack.final===true;
                if(accepted || rejected){
                    if(current.type==="conflict.resolve"&&ack.resolved_event_id!==current.payload.event_id){
                        current.status="retry";current.next_retry_at=Date.now()+5000;return false;
                    }
                    placementAccepted=accepted && (current.type==="live.assign" || current.type==="live.move");
                    s.receipts[current.id]={sequence:current.sequence,local_shift_id:current.local_shift_id,actor_key:current.actor_key,server_shift_id:ack.server_shift_id||ack.shift_id||null};
                    if(rejected){
                        Object.assign(s.receipts[current.id],{status:"rejected",code:ack.code,
                            message:ack.message,type:current.type,occurred_at:current.occurred_at,
                            truck_id:current.payload.truck_id||null});
                        if(s.placement_undo?.id===current.id)s.placement_undo=null;
                    }
                    if(accepted && current.type==="live.assign" && current.payload.truck_id){
                        const id=current.payload.truck_id;
                        // A fresh snapshot is returned in the acceptance transaction. On
                        // retry only the original result can prove the assignment's ID.
                        const token=ack.deduplicated ? ack.topology_states?.[id] : ack.snapshot?.live_tokens?.trucks?.[id];
                        const target=current.payload.action==="assign"?current.payload.excavator_id:null;
                        if(token?.target===target && Number.isSafeInteger(token.id) && token.id>=0)
                            s.receipts[current.id].placement_state={id:token.id,target};
                    }
                    tx.objectStore("confirmations").put({id:current.id,...s.receipts[current.id],
                        status:rejected?"rejected":"applied",received_at:new Date().toISOString(),server_received_at:ack.server_received_at||null});
                    if(current.type==="conflict.resolve")s.receipts[ack.resolved_event_id]={resolved_by:current.id};
                    if(current.type==="conflict.resolve")tx.objectStore("confirmations").put({id:ack.resolved_event_id,status:"conflict",resolved_by:current.id});
                    const receiptKeys=Object.keys(s.receipts);
                    if(receiptKeys.length>512)delete s.receipts[receiptKeys[0]];
                    if(s.last_activation?.id===current.id){
                        s.last_activation.status=rejected?"conflict":"applied";
                        if(rejected)s.last_activation.message=ack.message;
                    }
                    if(s.last_activation?.id===ack.resolved_event_id && current.type==="conflict.resolve")s.last_activation.status="resolved";
                    s.outbox=s.outbox.filter(e=>e.id!==current.id && !(current.type==="conflict.resolve"&&e.id===ack.resolved_event_id));
                    const sh=s.shifts[current.actor_key];
                    if(current.type==="shift.open"&&sh?.local_shift_id===current.local_shift_id&&s.receipts[current.id].server_shift_id)
                        sh.server_id=s.receipts[current.id].server_shift_id;
                    // A read started before this receipt must not restore its old projection.
                    s.sync.receipt_epoch=(s.sync.receipt_epoch??0)+1;
                    s.sync.needs_reconcile=true;
                    s.deferred=null;
                    if(ack.snapshot && (!ack.snapshot.actor || s.actor?.key===ack.snapshot.actor.key))applySnapshot(s,ack.snapshot,busy());
                    return true;
                }
                current.status=valid && ["auth","conflict"].includes(ack.status)?ack.status:"retry";
                current.last_error=String(ack?.message||"Сервер не подтвердил подписанное действие. Оно сохранено.");
                if(s.last_activation?.id===current.id){s.last_activation.status=current.status==="retry"?"queued":current.status;s.last_activation.message=current.last_error;}
                current.next_retry_at=Date.now()+Math.min(60000,2000*2**Math.min(current.attempts,5));
                if(valid && current.status==="conflict" && ack.snapshot && (!ack.snapshot.actor || s.actor?.key===ack.snapshot.actor.key))applySnapshot(s,ack.snapshot,true);
                if(valid && current.status==="conflict")tx.objectStore("confirmations").put({id:current.id,status:"conflict",code:ack.code,message:current.last_error});
                return false;
            });
            if(placementAccepted){
                try{win.CopperFieldPage?.postMessage(JSON.stringify({
                    op:"placement_ack",type:item.type,sequence:item.sequence,
                }));}catch{/* A committed receipt does not depend on diagnostics. */}
            }
            if(more && ack.status==="applied" && item.type==="shift.close" && win.CopperFieldPage){
                try{
                    const {pending_count:pending}=await read();
                    win.CopperFieldPage.postMessage(JSON.stringify({
                        op:"shift_close_ack",sequence:item.sequence,shift:ack.server_shift_id||item.server_shift_id,
                        reconciliation:ack.reconciliation||"applied",pending,
                    }));
                }catch{/* A committed receipt does not depend on diagnostics. */}
            }
            if(!more)break;
        }
        return read();
    }
    async function flush(send=sender){
        if(typeof send!=="function")return read();
        sender=send;
        if(leaving)return read();
        if(!draining){
            // A browser lock is automatically released when WebView discards its
            // document. Its next owner can immediately reclaim that abandoned lease.
            const work=win.navigator?.locks?.request?
                win.navigator.locks.request("cr-master-signed-outbox",{ifAvailable:true},lock=>lock?drain(send,true):read()):drain(send);
            draining=work.finally(()=>{activeOwner=null;draining=null;scheduleRetry();});
        }
        return draining;
    }
    async function scheduleRetry(){
        clearTimeout(timer);
        if(!sender||leaving)return;
        const s=await read();
        let head=s.outbox[0];
        if(head && head.id===s.prior_queue_head)return;
        if(head?.status==="conflict")head=s.outbox.find(e=>e.type==="conflict.resolve"&&e.payload.event_id===head.id);
        if(head&&!["auth","conflict"].includes(head.status))timer=setTimeout(()=>flush().catch(()=>{}),Math.max(1200,Math.min(60000,(head.next_retry_at||0)-Date.now())));
    }
    function wake(){if(sender)setTimeout(()=>flush().catch(()=>{}),0);}
    win.addEventListener("pagehide",()=>{
        leaving=true;clearTimeout(timer);const owner=activeOwner;
        if(owner)stateTx(true,s=>{
            if(s.lease?.owner!==owner)return;
            s.lease=null;
            const last=s.outbox.find(e=>e.status==="sending");
            if(last){last.status="retry";last.next_retry_at=0;}
        }).catch(()=>{});
    });
    win.addEventListener("pageshow",()=>{leaving=false;wake();});
    if(win.document)win.document.addEventListener("visibilitychange",()=>{if(!win.document.hidden)wake();});
    async function retry(actorKey=null,generation=null){
        await stateTx(true,s=>{for(const e of s.outbox){
            if(e.status==="retry")e.next_retry_at=0;
            if(e.status==="auth" && actorKey===e.actor_key && generation===e.actor_generation){e.status="pending";e.next_retry_at=0;}
        }});return flush();
    }
    async function lookup(shelf,id){
        const db=await database();return new Promise((resolve,reject)=>{
            const r=db.transaction(shelf).objectStore(shelf).get(id);
            r.onsuccess=()=>resolve(clone(r.result));r.onerror=()=>reject(r.error);
        });
    }
    const journal=id=>lookup("journal",id);
    win.FieldLedger={read,ingest,reconcile,projectionReady,cacheDetails,truckReportCache,cacheTruckReport,selectActor,revokeActor,lock,openShift,closeShift,command,resolveConflict,archiveDuplicateShift,importDraft,
        saveDraft:(p,rev,placementLabel)=>savePlan("draft",p,rev,{placementLabel}),
        undoDraft:rev=>savePlan("draft",null,rev,{undo:true}),
        saveLive:p=>savePlan("live",p),applyDraft,flush,retry,journal,
        confirmation:id=>lookup("confirmations",id),remoteSnapshot:()=>stateTx(false,s=>s.deferred),deviceIdentity,
        signSnapshotRead:(actor,nonce,time)=>signRead(actor,nonce,time,"snapshot.read"),
        signQueueReceipts:(actor,nonce,time,local_shift_id,event_ids)=>
            signRead(actor,nonce,time,"queue_receipts.read",{local_shift_id,event_ids}),
        signClosedQueueArchive:(actor,nonce,time,local_shift_id,originals)=>
            signRead(actor,nonce,time,"archive_closed_queue.read",{local_shift_id,originals}),
        acceptClosedQueueArchive,historicalPrefix,
        signStreamRead:(actor,nonce,time,shiftId)=>signRead(actor,nonce,time,"stream.read",{shift_id:shiftId}),
        signBoardRead:(actor,nonce,time,shiftId)=>signRead(actor,nonce,time,"board.read",{shift_id:shiftId}),
        signPortraitRead:(actor,nonce,time)=>signRead(actor,nonce,time,"portrait.read"),
        signReportRead:(actor,nonce,time,path)=>signRead(actor,nonce,time,"report.read",{path}),
        setBusy:fn=>{busy=typeof fn==="function"?fn:()=>false;},
        // Tickets are scoped to the exact actor and generation, independently of today's cookie.
        putTicket:(key,generation,ticket)=>secret("ticket:"+key+":"+generation,ticket),
        getTicket:(key,generation)=>secret("ticket:"+key+":"+generation),Error:error};
})(window);
