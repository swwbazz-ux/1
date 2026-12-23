/* Personal admission is verified online once for this shared tablet. The only
   offline credential stored is a salted verifier protected by a non-exportable key. */
(function(win,doc){
    "use strict";
    if(win.FieldIdentity)return;
    const ROOT="/mining-master/tablet/",LOGIN=ROOT+"login/", ACTIVATE=ROOT+"activate/", ROLE="mining_master";
    const ENTRY_NOTICE="cr-first-pin-notice";
    const encoder=new TextEncoder(),GRANT_TTL=30*86400000,AGAIN="Телефон или личный PIN не подошли.";
    const OCCUPIED="Смену на сервере уже занял другой мастер. Сохранённые действия ждут сверки.";
    const rawFetch=win.fetch.bind(win),ledger=()=>win.FieldLedger;
    let authBusy=false,paintPending=false,updateReservation=null,recoveredAfterSync=false;
    let lastQueue=null,lastQueueDiagnostic="",finishing=false,openingEntry=false;
    function fail(message,kind="denied"){return Object.assign(new Error(message),{kind});}
    async function request(path,opts={}){
        const ctl=new AbortController(), timer=setTimeout(()=>ctl.abort(),6000);
        try{
            const res=await rawFetch(path,{...opts,credentials:"same-origin",cache:"no-store",signal:ctl.signal});
            if(res.url && new URL(res.url).origin!==location.origin)throw fail("Система не подтвердила адрес.");
            if(res.status>=500)throw fail("Нет связи с системой.","network");
            return res;
        }catch(err){if(err.kind)throw err;throw fail("Нет связи с системой.","network");}
        finally{clearTimeout(timer);}
    }
    const docOf=text=>new DOMParser().parseFromString(text,'text/html');
    const csrf=doc=>doc?.querySelector('input[name=csrfmiddlewaretoken]')?.value || document.cookie.split(';').map(x=>x.trim()).find(x=>x.startsWith('csrftoken='))?.slice(10) || '';
    function digits(raw){let d=String(raw||'').replace(/\D/g,''); if(d.length===11 && /^[78]/.test(d)) d=d.slice(1); return d;}
    const hex=buffer=>Array.from(new Uint8Array(buffer),x=>x.toString(16).padStart(2,'0')).join('');
    const unhex=text=>Uint8Array.from(text.match(/../g)||[],pair=>parseInt(pair,16));
    const hash=async text=>hex(await crypto.subtle.digest('SHA-256',encoder.encode(text)));
    // IndexedDB never stores a PIN, clear phone, employee password, or exportable device key.
    let dbPromise;
    const db=()=>dbPromise ||= new Promise((resolve,reject)=>{
        const op=indexedDB.open('cr-master-personal-field-access-v2',1);
        op.onupgradeneeded=()=>op.result.createObjectStore('grants');
        op.onsuccess=()=>resolve(op.result); op.onerror=()=>reject(op.error);
    });
    async function vault(key,newValue,replace=true) {
        const database=await db();
        return new Promise((resolve,reject)=>{
            const txn=database.transaction('grants',newValue===undefined?'readonly':'readwrite'), shelf=txn.objectStore('grants');
            let value; const read=shelf.get(key); read.onsuccess=()=>{
                value=read.result;
                if(newValue!==undefined && (replace || value===undefined)){value=newValue;shelf.put(value,key);}
            };
            txn.oncomplete=()=>resolve(value); txn.onabort=txn.onerror=()=>reject(txn.error||new Error('Нет доступа к памяти планшета.'));
        });
    }
    async function deviceKey(){
        const current=await vault('device-key'); if(current) return current;
        const key=await crypto.subtle.generateKey({name:'HMAC',hash:'SHA-256'},false,['sign']);
        return vault('device-key',key,false);
    }
    async function proof(pin,salt){
        const protectedPin=await crypto.subtle.sign('HMAC',await deviceKey(),encoder.encode('master-personal-pin:'+pin));
        const key=await crypto.subtle.importKey('raw',protectedPin,'PBKDF2',false,['deriveBits']);
        return hex(await crypto.subtle.deriveBits({name:'PBKDF2',hash:'SHA-256',salt:unhex(salt),iterations:210000},key,256));
    }
    function same(a,b){let diff=a.length^b.length; for(let i=0;i<Math.max(a.length,b.length);i++) diff|=(a.charCodeAt(i)||0)^(b.charCodeAt(i)||0); return diff===0;}
    async function enroll(phoneKey,pin,actor){
        const salt=hex(crypto.getRandomValues(new Uint8Array(16)));
        await vault('grant:'+phoneKey,{actor,salt,proof:await proof(pin,salt),until:Date.now()+GRANT_TTL,failures:0,retry:0});
    }
    // Recover the original server deadline lost by pre-.45 ACKs. The PIN verifier's
    // local enrollment date is not the server ticket expiry.
    async function enrolledGrantUntil(actor){
        if(!actor?.verified || actor.role!==ROLE || !actor.id || !actor.access_id || !actor.generation)return null;
        const records=[await vault("scope:"+await hash(actor.generation))];
        if(/^phone:[a-f0-9]{64}$/.test(actor.key))records.push((await vault("grant:"+actor.key.slice(6)))?.actor);
        const deadlines=records.filter(r=>r?.verified && r.role===ROLE && r.key===actor.key && r.id===actor.id &&
            r.access_id===actor.access_id && r.generation===actor.generation && Object.hasOwn(r,"grant_until")).map(r=>r.grant_until);
        if(!deadlines.length || deadlines.some(value=>!(Date.parse(value)>Date.now())))return null;
        return deadlines.reduce((earlier,value)=>Date.parse(earlier)<=Date.parse(value)?earlier:value);
    }
    async function localAuth(phoneKey,pin){
        const verify=()=>verifyLocalPin(phoneKey,pin);
        return navigator.locks ? navigator.locks.request("cr-personal-pin:"+phoneKey,verify) : verify();
    }
    async function verifyLocalPin(phoneKey,pin){
        const key='grant:'+phoneKey, g=await vault(key);
        if(!g || g.until<Date.now()) throw fail('Для первого входа этого мастера на планшете нужна связь. После проверки можно работать без сети.');
        const prior=(await ledger().read()).actors[g.actor.key];
        if(prior && (!prior.verified || prior.grant_cleared || prior.generation!==g.actor.generation ||
            prior.grant_until && !(Date.parse(prior.grant_until)>Date.now())))
            throw fail('Система отозвала допуск. Для проверки доступа нужен вход с сетью.');
        if(g.retry>Date.now()) throw fail('Слишком много попыток. Повторите вход позже.');
        if(!same(g.proof,await proof(pin,g.salt))){
            g.failures=(g.failures||0)+1; g.retry=g.failures>=5?Date.now()+Math.min(3600000,30000*2**Math.min(g.failures-5,7)):0;
            await vault(key,g); throw fail(AGAIN);
        }
        g.retry=g.failures=0; await vault(key,g); return g.actor;
    }
    const pos=value=>{const n=Number(value);return Number.isSafeInteger(n)&&n>0?n:null;};

    async function role(){
        const res=await request("/realtime/state/?include_events=0&role_app_code=mining_master");
        if(!res.ok || !res.headers.get("content-type")?.includes("json"))throw fail("Истёк личный вход.","auth");
        const v=await res.json();
        if(!v.authenticated || !v.role_active || v.active_role_code!==ROLE || v.session_role_code!==ROLE || v.role_app_code!==ROLE)
            throw fail("Система не подтвердила действующий доступ горного мастера.","auth");
        return v;
    }
    async function confirmScope(actor){
        if(!actor?.verified || actor.role!==ROLE || !actor.generation)return false;
        const state=await role();
        return String(state.session_revision||"")===String(actor.generation);
    }
    function projected(page,remote,actor){
        const board=page.querySelector(".dispatcher-board[data-dispatcher-own-shift-open]");
        if(!board||page.body.dataset.observerMode==="true" || page.body.dataset.appRoleCode!==ROLE)
            throw fail("Подлинный личный пульт недоступен.","auth");
        const trucks=new Map(), excavators=new Map(), rows=[];
        function item(n,map){
            const id=pos(n.dataset.equipmentId);if(!id)return null;
            const number=(map===excavators?n.dataset.excavatorSlot:n.querySelector(":scope > strong")?.textContent)||n.dataset.equipmentName||String(id);
            map.set(id,{id,number:String(number).trim(),label:n.dataset.equipmentName||number});return id;
        }
        board.querySelectorAll('[data-dispatcher-drag="truck"][data-equipment-id]').forEach(n=>item(n,trucks));
        board.querySelectorAll('[data-dispatcher-drag="excavator"][data-equipment-id]').forEach(n=>item(n,excavators));
        board.querySelectorAll('[data-dispatcher-drop="complex"][data-equipment-id]').forEach(n=>{
            const id=item(n,excavators);if(id)rows.push({excavator_id:id,truck_ids:[...n.querySelectorAll('[data-dispatcher-drag="truck"]')].map(t=>pos(t.dataset.equipmentId)).filter(Boolean)});
        });
        const own=board.dataset.dispatcherOwnShiftOpen==="true";
        const person=board.querySelector(".dispatcher-active-badge:not(.is-muted) .dispatcher-active-text strong")?.textContent.trim();
        if(own&&person)actor.full_name=person;
        let details={};try{details=JSON.parse(page.getElementById("gd-equipment-cards-data")?.textContent||"{}");}catch{/* Never invent card facts. */}
        return {actor,server_version:Number(board.dataset.operationalStateVersion)||Number(remote.version)||0,
            inventory:{trucks:[...trucks.values()],excavators:[...excavators.values()]}, live:{excavators:rows},
            ...(Object.keys(details).length?{details}:{}),
            shift:{is_open:own,server_id:null}, occupied:!!board.querySelector(".dispatcher-active-badge:not(.is-muted)")&&!own};
    }
    async function verifiedState(page,phoneKey){
        const cap=await win.FieldTransport.identify();
        if(cap.actor && !cap.legacy)return {actor:cap.actor,snap:cap.snapshot,occupied:!!cap.snapshot.blocking_shift};
        const v=await role(),gen=String(v.session_revision||"");
        if(!gen)throw fail("Система не подтвердила личную сессию.","auth");
        let a=phoneKey?{key:"phone:"+phoneKey,role:ROLE,id:null,access_id:null,verified:true,generation:gen,full_name:"Горный мастер"}:
            await vault("scope:"+await hash(gen));
        const own=page.querySelector(".dispatcher-board")?.dataset.dispatcherOwnShiftOpen==="true";
        if(!a && own)a={key:"session:"+await hash(gen),id:null,access_id:null,role:ROLE,verified:true,generation:gen,full_name:"Горный мастер"};
        if(!a)throw fail("Начните смену по личному телефону и PIN.","auth");
        const snap=projected(page,v,a);
        return {actor:a,snap,occupied:snap.occupied};
    }
    function notice(message,kind="error"){
        const form=doc.querySelector("form[data-tablet-shift-entry]"),slot=form?.parentNode||doc.querySelector(".dispatcher-shell")||doc.body;
        if(!slot)return;
        let box=doc.querySelector("[data-field-notice]");
        if(!box){box=doc.createElement("div");box.dataset.fieldNotice="";box.setAttribute("role","status");
            slot.prepend(box);}
        box.className=form?(kind==="info"?"tablet-auth-help":"tablet-auth-error"):"dispatcher-messages";
        box.textContent=String(message);
    }
    function returnToEntry(message){
        sessionStorage.removeItem("cr-first-phone-key");
        sessionStorage.setItem(ENTRY_NOTICE,message);
        location.replace(LOGIN+"?intent=start_shift");
    }
    async function readWorkPage(result){
        const raw=await result.text(),page=docOf(raw);
        if(new URL(result.url).pathname!==ROOT||!result.ok)
            throw fail(page.querySelector(".tablet-auth-error")?.textContent.trim()||AGAIN);
        return {raw,page};
    }
    async function onlineLogin(phone,pin,activationForm,startShift){
        const gate=activationForm?null:await request(LOGIN+"?intent=login");
        if(gate&&!gate.ok)throw fail("Система не разрешила вход.");
        const token=activationForm?csrf(doc):csrf(docOf(await gate.text()));
        if(!token)throw fail("Форма входа устарела.");
        const data=activationForm?new URLSearchParams(new FormData(activationForm)):
            new URLSearchParams({phone:"+7"+phone,access_code:pin,intent:startShift?"start_shift":"login"});
        data.set("csrfmiddlewaretoken",token);
        let result;
        try{
            result=await request(activationForm?ACTIVATE:LOGIN,{method:"POST",body:data,headers:{"X-CSRFToken":token}});
        }catch(error){
            // The server may have opened the shift before the response was lost.
            // Repeat the idempotent online entry once connected instead of signing a second start.
            if(startShift && error.kind==="network")
                throw fail("Ответ на начало смены потерян. При появлении связи повторите вход для сверки.");
            throw error;
        }
        const route=new URL(result.url).pathname;
        if(!activationForm && route===ACTIVATE){
            sessionStorage.setItem("cr-first-phone-key",await hash("7"+phone));location.assign(ACTIVATE);
            throw fail("Создайте личный PIN на планшете.","activation");
        }
        if(activationForm && (result.status===403 || route===LOGIN)){
            returnToEntry("Не удалось подтвердить сохранение PIN. Попробуйте войти с новым PIN. Если он не подошёл, воспользуйтесь выданным кодом.");
            throw fail("Форма создания PIN закрыта.","activation");
        }
        return readWorkPage(result);
    }
    async function startVerifiedShift(page){
        // The server issued a one-use proof when the PIN was verified. The
        // normal shift action checks it and acquires the workplace lock again.
        const token=csrf(page);
        if(!token)throw fail("Обновите форму входа и повторите попытку.");
        const body=new URLSearchParams({action:"start_shift",csrfmiddlewaretoken:token});
        return readWorkPage(await request(ROOT,{method:"POST",body,headers:{"X-CSRFToken":token}}));
    }
    async function signIn(phoneValue,pin,activationForm=null){
        if(updateReservation)throw fail("Устанавливается обновление. Планшет вернётся к входу автоматически.");
        if(authBusy)throw fail("Вход уже выполняется.");
        authBusy=true;
        let activationSaved=false;
        try{
            const phone=digits(phoneValue), phoneKey=activationForm?sessionStorage.getItem("cr-first-phone-key"):await hash("7"+phone);
            if(!phoneKey||(!activationForm&&!/^\d{10}$/.test(phone))||!/^\d{6}$/.test(pin))throw fail(AGAIN);
            let before=await ledger().read();
            const key="phone:"+phoneKey;
            if(before.shift_blocked && navigator.onLine===false)
                throw fail(OCCUPIED);
            if(before.server_shift_closed && before.shift?.server_id && before.outbox.length)
                before=await syncClosedShift(before,phoneKey,pin);
            if(before.shift?.is_open && before.actor && before.actor.key!==key)
                throw fail("На планшете открыта смена другого мастера. Сначала завершите её.");
            let actor,snap,raw;
            try{
                if(navigator.onLine===false)throw fail("Нет сети.","network");
                let result=await onlineLogin(phone,pin,activationForm,!before.outbox.length);raw=result.raw;
                activationSaved=!!activationForm;
                let v=await verifiedState(result.page,phoneKey);
                const [opening,closing]=before.outbox;
                if(v.snap.can_archive_duplicate_shift===true && v.actor.key===key &&
                    v.actor.role===ROLE && v.actor.verified && before.outbox.length===2 &&
                    opening.type==="shift.open" && opening.status==="conflict" && closing.type==="shift.close" &&
                    opening.actor_key===key && closing.actor_key===key &&
                    opening.actor_id===v.actor.id && closing.actor_id===v.actor.id &&
                    opening.actor_access_id===v.actor.access_id && closing.actor_access_id===v.actor.access_id &&
                    (await ledger().confirmation(opening.id))?.code==="shift_occupied" &&
                    await ledger().getTicket(closing.actor_key,closing.actor_generation)){
                    await ledger().selectActor(v.actor);
                    const archived=await ledger().archiveDuplicateShift(opening.id,closing.id);
                    if(archived.outbox.some(e=>e.type==="conflict.resolve" && e.payload.event_id===opening.id)){
                        await win.FieldTransport.reconcileQueue();
                        v=await verifiedState(result.page,phoneKey);
                    }
                }
                const activeShift=v.snap.blocking_shift?.server_id || (v.snap.shift?.is_open?v.snap.shift.server_id:null);
                const sameClosing=pos(activeShift) && win.FieldTransport.previousClosing?.(before)?.server_shift_id===activeShift;
                if(before.outbox.length && (!v.occupied && !v.snap.shift?.is_open || sameClosing) &&
                    v.actor.key===key && v.actor.role===ROLE && v.actor.verified){
                    // Finish sending originals before creating another server shift.
                    await win.FieldTransport.reconcileQueue();
                    if(!(await ledger().read()).outbox.length){
                        if(sameClosing)v=await verifiedState(result.page,phoneKey);
                        if(!v.occupied && !v.snap.shift?.is_open){
                            result=activationForm?await startVerifiedShift(result.page):await onlineLogin(phone,pin,null,true);
                            raw=result.raw;
                            v=await verifiedState(result.page,phoneKey);
                        }
                    }
                }
                actor=v.actor;snap=v.snap;
                if(!snap.shift?.is_open || v.occupied){
                    win.FieldTransport.wake();
                    const message=result.page.querySelector(".dispatcher-messages")?.textContent.trim();
                    const reason=v.occupied
                        ?"Смену на сервере уже занял другой мастер."
                        :before.outbox.length?"Дождитесь сверки сохранённых действий и повторите вход."
                        :"Сервер не подтвердил вашу открытую смену. Проверьте пересменку и повторите вход.";
                    throw fail(message || reason);
                }
                if(actor.key!==key || actor.role!==ROLE || !actor.verified)throw fail("Не совпал подтверждённый доступ сотрудника.");
                await enroll(phoneKey,pin,actor);
                await vault("scope:"+await hash(actor.generation),actor);
                sessionStorage.removeItem("cr-first-phone-key");
            }catch(error){
                if(raw!==undefined||activationForm||error.kind!=="network")throw error;
                if(before.shift_blocked)throw fail(OCCUPIED);
                actor=await localAuth(phoneKey,pin);
            }
            // An authorized shell and park must exist before starting a new local shift.
            if(raw){
                try{
                    await win.FieldArchive.prime(actor,{raw});
                }catch(error){
                    if(!await win.FieldArchive.has(actor))throw error;
                }
            }
            if(!(await win.FieldArchive.has(actor)))throw fail("Для первой подготовки пульта этого мастера нужна связь.");
            await ledger().selectActor(actor);
            if(snap)await ledger().ingest(snap);
            if(!(await ledger().read()).shift.is_open){
                if(snap){
                    win.FieldTransport.wake();
                    throw fail("Смена открыта на сервере. Дождитесь сверки планшета и повторите вход.");
                }
                await ledger().openShift(actor);
            }
            win.FieldTransport.wake();
            if(!await win.FieldArchive.render(ROOT,{actor}))throw fail("Пульт недоступен.");
        }catch(error){
            if(!activationSaved)throw error;
            const next=error.kind?error.message:"Для начала смены снова войдите с новым PIN.";
            returnToEntry("Личный PIN сохранён. "+next);
        }finally{authBusy=false;}
    }
    async function showEntry(actor){
        if(openingEntry)return;
        openingEntry=true;
        try{
            if(!await win.FieldArchive.render(LOGIN,{actor}))location.replace(LOGIN+"?intent=start_shift");
        }catch(error){openingEntry=false;throw error;}
    }
    async function finish(){
        if(finishing)return;
        finishing=true;
        try{
            await ledger().closeShift();
            await ledger().lock();
            win.FieldTransport.wake();
            await showEntry(null);
        }finally{finishing=false;}
    }
    function releaseUpdate(token){if(updateReservation===token)updateReservation=null;}
    function entryIdle(){
        return location.pathname===LOGIN && doc.readyState!=="loading" &&
            ![...doc.querySelectorAll("dialog[open], [aria-modal=true]")].some(node=>
                !node.closest("[hidden]") && node.getClientRects().length>0 &&
                win.getComputedStyle(node).visibility==="visible") &&
            !doc.activeElement?.matches("input, textarea, select, [contenteditable=true]") &&
            ![...doc.querySelectorAll('form[data-tablet-shift-entry] input:not([type=hidden])')]
                .some(input=>input.value.trim()!=="" && !(input.name==="phone" && input.value.trim()==="+7"));
    }
    async function reserveUpdate(token){
        if(!/^[a-f0-9-]{36}$/.test(token) || !win.CopperFieldPage || updateReservation)return;
        updateReservation=token;
        let result="waiting";
        try{
            const s=await ledger().read();
            if(s.shift?.is_open || Object.values(s.shifts||{}).some(shift=>shift.is_open))result="shift";
            else if(!s.storage_ok || !s.snapshot_ready)result="journal";
            else if(s.pending_count!==0)result="queue";
            else if(!authBusy && s.locked && !s.actor && entryIdle())result="ready";
        }catch{result="journal";}
        if(updateReservation!==token)return;
        try{win.CopperFieldPage.postMessage(JSON.stringify({op:"tablet_update_window",token,state:result}));}
        catch{releaseUpdate(token);return;}
        if(result!=="ready")releaseUpdate(token);
    }
    function controlForm(form,submitter){
        if(!form || form.method.toLowerCase()!=="post")return null;
        // "action" is also the name of the shift button; on such a form
        // form.action resolves to the element, not to the destination URL.
        const u=new URL(form.getAttribute("action")||location.pathname,location.href);if(u.origin!==location.origin)return null;
        const action=submitter?.value || form.querySelector('[name="action"]')?.value;
        if(u.pathname===ROOT && ["start_shift","end_shift"].includes(action))return action;
        if(form.matches("form[data-tablet-shift-entry]") && u.pathname===LOGIN)return "login";
        if(form.matches("form[data-tablet-shift-entry]") && u.pathname===ACTIVATE && submitter?.value!=="cancel")return "activate";
        return null;
    }
    async function act(form,cmd){
        if(cmd==="end_shift")return finish();
        const p=form.elements.phone||form.elements.reauth_phone;
        const secret=form.elements.access_code||form.elements.reauth_access_code||form.elements.new_access_code;
        if(cmd==="start_shift"&&(!p||!secret)){
            return showEntry();
        }
        if(authBusy || form.hasAttribute("data-cr-entry-pending") || !form.reportValidity())return;
        const fields=win.CopperTabletEntryFields, phone=p?.value||"", pin=String(secret?.value||"").replace(/\D/g,"");
        form.parentElement?.querySelectorAll(":scope > .tablet-auth-error").forEach(box=>box.remove());
        fields?.setPending(form,cmd);
        let navigating=false;
        try{
            await signIn(phone,pin,cmd==="activate"?form:null);
            navigating=true;
        }catch(error){
            // First entry is moving to the PIN setup screen.
            if(error.kind!=="activation")throw error;
            navigating=true;
        }finally{
            if(secret)secret.value="";
            const repeat=form.elements.confirm_access_code;if(repeat)repeat.value="";
            if(!navigating)fields?.setPending(form,null);
        }
    }
    doc.addEventListener("submit",event=>{
        if(updateReservation || event.target.hasAttribute?.("data-cr-entry-pending")){
            event.preventDefault();event.stopImmediatePropagation();return;
        }
        const form=event.target,cmd=controlForm(form,event.submitter);
        if(!cmd)return;
        event.preventDefault();
        if((event.submitter?.dataset.confirm||form.dataset.confirm) && form.dataset.confirmed!=="1")return;
        event.stopImmediatePropagation();act(form,cmd).catch(e=>notice(e.message));
    },true);
    const priorSubmit=HTMLFormElement.prototype.submit;
    HTMLFormElement.prototype.submit=function(){
        if(updateReservation || this.hasAttribute("data-cr-entry-pending"))return;
        const cmd=controlForm(this);
        if(!cmd)return priorSubmit.call(this);
        if(cmd==="end_shift" && this.dataset.confirmed!=="1")return;
        act(this,cmd).catch(e=>notice(e.message));
    };
    function resumable(state){
        const actor=state.actor;
        return actor?.verified && actor.role===ROLE && !state.locked && state.shift?.is_open &&
            (!state.server_shift_closed || state.can_finish_local_shift) &&
            !actor.grant_cleared && (!actor.grant_until || Date.parse(actor.grant_until)>Date.now());
    }
    function reportRecovery(result,source){
        try{win.CopperFieldPage?.postMessage(JSON.stringify({op:"shift_restore",result,source}));}
        catch{/* The WebView may already be navigating to the restored page. */}
    }
    async function recover(){
        let route;
        try{route=decodeURIComponent((location.hash.split("#cr-saved-board=")[1]||ROOT).split("&startup=1")[0]);}catch{route=ROOT;}
        const startup=doc.documentElement.hasAttribute("data-cr-startup") || location.hash.endsWith("&startup=1");
        const state=await ledger().reconcile();
        if(state.can_finish_local_shift && resumable(state))route=ROOT;
        else if(!resumable(state) && route!==LOGIN+"?intent=start_shift")route=LOGIN;
        let restored=false;
        try{restored=await win.FieldArchive.render(route,{actor:state.actor});}
        catch{reportRecovery("archive_error","bootstrap");}
        reportRecovery(restored ? (route===LOGIN?"login":"archive") : "archive_missing","bootstrap");
        if(!restored && startup && navigator.onLine){
            location.replace(route.startsWith("/")?route:ROOT);return true;
        }
        return restored;
    }
    async function resumeFromLogin(){
        // Older server responses may redirect to a page without credential fields.
        if(location.pathname!==LOGIN || location.search || !doc.querySelector(".tablet-auth-welcome"))return;
        const state=await ledger().read();
        if(resumable(state)&&await win.FieldArchive.render(ROOT,{actor:state.actor})){
            reportRecovery("archive","login");return;
        }
        await showEntry(state.actor);
    }
    async function resumeFromBootstrapSnapshot(status){
        if(recoveredAfterSync || authBusy || status?.link!=="ok" || !status.last_snapshot_at ||
            win.CopperTabletPlanning?.isOpen())return;
        const atEntry=location.pathname===LOGIN && entryIdle();
        if(!atEntry && !(doc.documentElement.hasAttribute("data-cr-saved-board") && location.pathname===ROOT))return;
        // A cold WebView can present the read-only copy before its first signed
        // snapshot. Retry the personal archive after the ledger has settled.
        recoveredAfterSync=true;
        let restored=false;
        try{
            const state=await ledger().read();
            if(!resumable(state) || (atEntry && (!state.historical_queue_only || !entryIdle())))return;
            restored=await win.FieldArchive.render(ROOT,{actor:state.actor});
            reportRecovery(restored?"archive":"archive_missing","snapshot");
        }finally{recoveredAfterSync=restored;}
    }
    async function attach(){
        const marker=doc.documentElement;
        if(marker.hasAttribute("data-cr-saved-board"))return;
        if(location.pathname!==ROOT)return;
        const board=doc.querySelector(".dispatcher-board");if(!board)return;
        try{
            const state=await ledger().read();
            if(!marker.hasAttribute("data-cr-field-local")){
                const v=await verifiedState(doc);
                if(!state.locked && (!state.actor || state.actor.key===v.actor.key) && (v.snap.shift?.is_open||state.shift?.is_open)){
                    await ledger().selectActor(v.actor);await ledger().ingest(v.snap);
                    if(v.actor.generation)await vault("scope:"+await hash(v.actor.generation),v.actor);
                    win.FieldArchive.prime(v.actor).catch(err=>notice("Автономная копия: "+err.message));
                }else if(state.locked && state.outbox?.some(e=>e.type==="shift.close")){
                    await showEntry(null);return;
                }
            }
            await paint();win.FieldTransport.wake();
        }catch(error){await paint();notice(error.message);}
    }
    async function paint(){
        if(paintPending)return;paintPending=true;
        try{
            const state=await ledger().read(), board=doc.querySelector(".dispatcher-board");
            lastQueue=state;
            paintConnection();
            reportQueuedAction(state);
            if(!board){
                if(location.pathname===LOGIN && !authBusy){
                    if(state.can_finish_local_shift && resumable(state))
                        await win.FieldArchive.render(ROOT,{actor:state.actor});
                    else if(state.shift_blocked)notice(OCCUPIED);
                }
                return;
            }
            const closed=state.locked || state.server_shift_closed && !state.can_finish_local_shift ||
                (state.actor?.verified && state.snapshot_ready && state.shift?.is_open===false);
            if(closed && !authBusy && !finishing){
                if(!win.FieldLiveActions?.unsafe())await showEntry(state.actor);
                return;
            }
            const open=!!state.actor?.verified&&state.shift?.is_open&&!state.locked&&!state.server_shift_closed;
            if(doc.documentElement.hasAttribute("data-cr-field-local")||state.pending_count){
                board.dataset.dispatcherShiftOpen=String(open);
                board.dataset.dispatcherOwnShiftOpen=String(open);
                board.classList.toggle("is-readonly",!open);
                if(open || state.can_finish_local_shift){
                    if(open)doc.body.dataset.roleAccessActive="true";
                    const name=board.querySelector(".dispatcher-active-text strong");
                    const badge=board.querySelector(".dispatcher-active-badge"), avatar=badge?.querySelector(".dispatcher-active-avatar");
                    const parts=String(state.actor.full_name||"").trim().split(/\s+/);
                    const shortName=[parts[0],parts.slice(1).map(x=>x[0]+".").join("")].filter(Boolean).join(" ");
                    if(name && name.textContent!==shortName)name.textContent=shortName;
                    // Only the personal, verified header supplies a photo. Formatting the name must preserve it.
                    if(avatar && !avatar.querySelector("img")) {
                        const initials=parts.slice(0,2).map(x=>x[0]).join("").toUpperCase();
                        if(avatar.textContent!==initials)avatar.textContent=initials;
                    }
                    badge?.classList.remove("is-muted");
                    const slot=board.querySelector(".dispatcher-shift-slot");
                    if(slot&&!slot.querySelector('button[value=end_shift]')){
                        const f=doc.createElement("form");f.className="dispatcher-shift-form";f.method="post";f.action=ROOT;
                        const b=doc.createElement("button");b.type="submit";b.name="action";b.value="end_shift";b.className="dispatcher-shift-button is-danger";b.textContent="Завершить смену";
                        Object.assign(b.dataset,{confirm:"Завершить свою смену?",confirmVariant:"shift-end",confirmDelay:"10",
                            confirmPerson:state.actor.full_name,confirmDate:new Date(state.shift.opened_at).toLocaleDateString("ru"),
                            confirmTime:new Date(state.shift.opened_at).toLocaleTimeString("ru",{hour:"2-digit",minute:"2-digit"})});
                        f.append(b);slot.replaceChildren(f);
                        win.initAppConfirmForms?.(f);
                    }
                    const button=slot?.querySelector('button[value=end_shift]');
                    if(button && state.shift.opened_at){
                        const started=new Date(state.shift.opened_at);
                        button.dataset.confirmDate=started.toLocaleDateString("ru");
                        button.dataset.confirmTime=started.toLocaleTimeString("ru",{hour:"2-digit",minute:"2-digit"});
                        button.dataset.confirmPerson=state.actor.full_name;
                        const since=board.querySelector(".dispatcher-active-text em");
                        if(since)since.textContent="с "+button.dataset.confirmTime;
                    }
                }
            }
        }finally{paintPending=false;}
    }
    function paintConnection(){
        const badge=doc.querySelector(".app-connection-dot"), status=win.FieldTransport?.status;
        if(!badge || !status || !lastQueue)return;
        const text={unknown:"Проверяем связь…",ok:"Связь с сервером есть",weak:"Обмен с сервером ограничен",lost:"Связь с сервером потеряна"};
        const colors={unknown:"#8b9da3",ok:"#58df52",weak:"#ffd45b",lost:"#ff5a50"};
        const state=Object.hasOwn(text,status.link)?status.link:"unknown";
        const {blocked_count:blocked,pending_count:pending,rejections=[]}=lastQueue;
        const applied=doc.querySelector(".dispatcher-board")?.dataset.fieldAppliedAt;
        const lastApplied=applied ? "Пульт обновлён "+new Date(applied).toLocaleTimeString("ru") : "";
        const queue=blocked?"Нужна сверка: "+blocked:pending?"Ожидают подтверждения: "+pending:"";
        const rejected=rejections.length ? "Отклонено в этой смене: "+rejections.length : "";
        const label=[text[state],lastApplied,queue,rejected].filter(Boolean).join(". ");
        badge.style.setProperty("--app-connection-color",colors[state]);
        badge.title=label;
        badge.setAttribute("aria-label",label);
        badge.dataset.stateLabel=label;
        if(queue)badge.dataset.fieldPending="true";
        else delete badge.dataset.fieldPending;
        if(rejected)badge.dataset.fieldRejected="true";
        else delete badge.dataset.fieldRejected;
    }
    async function reportQueuedAction(state){
        const head=state.outbox?.[0];
        if(!win.CopperFieldPage)return;
        try{
            if(!head){
                if(lastQueue!==state || lastQueueDiagnostic==="empty")return;
                lastQueueDiagnostic="empty";
                win.CopperFieldPage.postMessage(JSON.stringify({op:"field_queue_status",pending:0,blocked:0,status:"empty"}));
                return;
            }
            const confirmation=["auth","conflict"].includes(head.status)?await ledger().confirmation(head.id):null;
            const previousAuthCodes={
                "Подтвердите личный вход мастера при наличии связи.":"ticket_invalid",
                "Допуск должен соответствовать зарегистрированному ключу планшета.":"signed_device_required",
                "Время действия выходит за срок проверенного доступа.":"grant_expired",
                "Допуск выдан другому планшету.":"device_mismatch",
                "Доступ сотрудника недоступен.":"access_revoked",
                "Доступ сотрудника изменён. Нужна проверка входа.":"access_revoked",
                "Допуск не подтверждает автора этого действия.":"actor_mismatch",
                "Действие относится к другому подтверждённому входу.":"generation_mismatch",
                "Номера сотрудника и допуска не совпадают.":"actor_mismatch",
                "Формат номера сотрудника не подтверждён.":"actor_mismatch",
                "Проверка подписи устройства не пройдена.":"invalid_signature",
                "Подпись устройства не подтверждена.":"invalid_signature",
                "Планшет ещё не зарегистрирован.":"enrollment_required",
                "Система не подтвердила защитный код запроса. Очередь сохранена.":"csrf_unavailable",
                "Не удалось подтвердить запрос планшета.":"csrf_unavailable",
                "Сервер не поддерживает проверку подписанного запроса.":"csrf_unavailable",
                "Для обмена нужен подтверждённый личный допуск автора этого действия.":"ticket_missing",
            };
            const code=confirmation?.code||(head.status==="auth"?previousAuthCodes[head.last_error]||"unknown_auth":"");
            const detail={op:"field_queue_status",pending:state.pending_count,blocked:state.blocked_count,
                    head:head.type,tail:state.outbox.length===2?state.outbox[1].type:"",status:head.status,
                    head_shift:pos(head.server_shift_id)||0,sequence:pos(head.sequence)||0,
                    code:/^[a-z0-9_]{0,48}$/.test(code)?code:""};
            const stamp=JSON.stringify(detail);
            if(lastQueue!==state || lastQueueDiagnostic===stamp)return;
            lastQueueDiagnostic=stamp;
            win.CopperFieldPage.postMessage(stamp);
        }catch{/* A native diagnostic never controls the ledger. */}
    }
    const actionTitles={"shift.open":"Начало смены","shift.close":"Завершение смены","live.assign":"Назначение техники",
        "live.move":"Изменение комплекса","draft.save":"Сохранение черновика","draft.apply":"Активация расстановки",
        "card.settings":"Настройки комплекса","downtime.close":"Завершение простоя","assignment.cancel":"Отмена назначения",
        "trip.cancel":"Отмена рейса","trip.complete":"Завершение рейса","trip.manual":"Ручной рейс",
        "worker_shift.close":"Завершение смены сотрудника","report.trip_correct":"Исправление рейса",
        "report.template_save":"Сохранение шаблона отчёта","conflict.resolve":"Сверка с сервером"};
    async function queueOriginals(state){
        return Promise.all(state.outbox.map(async pending=>{
            const stored=await ledger().journal(pending.id);
            if(!stored || stored.signed_bytes!==pending.signed_bytes || stored.signature!==pending.signature)
                throw fail("Исходная подпись в журнале не совпала. Сверка остановлена.");
            const {signed_bytes,signature,...event}=stored;
            const raw=Uint8Array.from(atob(signed_bytes.replace(/-/g,"+").replace(/_/g,"/")),c=>c.charCodeAt(0));
            const fingerprint=hex(await crypto.subtle.digest("SHA-256",raw));
            return {id:event.id,signed_bytes,signature,event,fingerprint};
        }));
    }
    async function syncClosedShift(state,phoneKey,pin){
        if(state.actor?.key!=="phone:"+phoneKey || navigator.onLine===false)
            throw fail("Не удалось синхронизировать предыдущую смену. Записи остались на планшете.");
        // Use the old, still-current device grant before online sign-in changes its generation.
        await localAuth(phoneKey,pin);
        const [originals,summary]=await Promise.all([queueOriginals(state),win.FieldTransport.queueReceipts(state)]);
        const closed=summary.bound_shift;
        if(!pos(closed?.id) || !closed.closed_at)
            throw fail("Сервер не подтвердил завершение предыдущей смены. Записи остались на планшете.");
        const fingerprints=new Map(originals.map(record=>[record.id,record.fingerprint]));
        if(summary.receipts.some(receipt=>fingerprints.get(receipt.id)!==receipt.fingerprint))
            throw fail("Серверная квитанция не совпала с оригиналом. Записи остались на планшете.");
        return win.FieldTransport.archiveClosedQueue(state,originals,closed.id);
    }
    async function queueDialog(){
        const state=await ledger().read();if(doc.querySelector("[data-field-queue]"))return;
        const modal=doc.createElement("dialog");modal.dataset.fieldQueue="";modal.className="app-confirm-dialog";
        modal.style.cssText="max-width:min(560px,94vw);max-height:78vh;overflow:auto;background:#142127;color:#f2f6f8";
        const title=doc.createElement("h2");title.textContent="Обмен с сервером";modal.append(title);
        const connection=doc.createElement("p");
        connection.textContent=doc.querySelector(".app-connection-dot[data-connection-indicator]")?.title||"";
        modal.append(connection);
        for(const e of [...state.outbox,...(state.rejections||[])]){
            const row=doc.createElement("p"),description=doc.createElement("strong");
            const truck=state.inventory.trucks.find(item=>item.id===(e.truck_id||e.payload?.truck_id));
            description.textContent=new Date(e.occurred_at).toLocaleTimeString("ru",{hour:"2-digit",minute:"2-digit"})+
                " · "+(actionTitles[e.type]||"Изменение смены")+(truck?" · Самосвал №"+truck.number:"");
            const detail=e.status==="rejected"?"Отклонено сервером. "+(e.message||"Изменение осталось в журнале."):
                e.last_error||e.message||(e.status==="conflict"?"Требуется сверка.":e.status==="auth"?
                    "Ожидает личного допуска.":"Ожидает подтверждения.");
            row.append(description,doc.createElement("br"),doc.createTextNode(detail));
            if(e.status==="conflict" && e.actor_key===state.actor?.key && !state.locked){
                const button=doc.createElement("button");button.type="button";button.className="secondary";button.textContent="Сверить";
                button.onclick=()=>{
                    const help=doc.createElement("p");help.textContent="Принять состояние сервера для этого действия? Исходная запись останется в журнале.";
                    const approve=doc.createElement("button");approve.className="danger";approve.textContent="Принять состояние сервера";approve.type="button";
                    approve.onclick=async()=>{try{await ledger().resolveConflict(e.id);win.FieldTransport.wake();modal.close();}
                        catch(err){help.textContent=err.message;}};
                    button.replaceWith(help,approve);
                };row.append(doc.createElement("br"),button);
            }
            modal.append(row);
        }
        const close=doc.createElement("button");close.type="button";close.className="secondary";close.textContent="Закрыть";close.onclick=()=>modal.close();
        modal.append(close);modal.onclose=()=>modal.remove();doc.body.append(modal);modal.showModal();
    }
    doc.addEventListener("click",event=>{
        if(!event.target.closest?.(".app-connection-dot[data-connection-indicator]")||!lastQueue?.actor?.verified)return;
        event.preventDefault();event.stopImmediatePropagation();
        queueDialog().catch(e=>notice(e.message));
    },true);
    win.FieldIdentity={queueOriginals,confirmScope,enrolledGrantUntil,notice,signIn,finish,recover,attach,paint,reserveUpdate,releaseUpdate};
    win.addEventListener("fieldboardpaint",paintConnection);
    win.addEventListener("fieldledgerchange",()=>paint().catch(()=>{}));
    win.addEventListener("fieldtransportchange",event=>{
        void paint().catch(()=>{});
        void resumeFromBootstrapSnapshot(event.detail).catch(()=>reportRecovery("archive_error","snapshot"));
    });
    win.addEventListener("operational-state-connection",()=>queueMicrotask(paintConnection));
    win.addEventListener("operational-state-refresh-applied",()=>queueMicrotask(paintConnection));
    if(doc.readyState==="loading")doc.addEventListener("DOMContentLoaded",()=>paint().catch(()=>{}),{once:true});
    else paint().catch(()=>{});
    function start(){
        void attach();
        if(location.pathname===LOGIN){
            const entryNotice=sessionStorage.getItem(ENTRY_NOTICE);
            if(entryNotice){
                sessionStorage.removeItem(ENTRY_NOTICE);
                notice(entryNotice,"info");
            }
            win.FieldTransport?.wake?.();
        }
        void resumeFromLogin().catch(()=>reportRecovery("archive_error","login"));
    }
    if(doc.readyState==="loading")doc.addEventListener("DOMContentLoaded",start,{once:true});else start();
})(window,document);
