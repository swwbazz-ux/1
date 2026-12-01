/* Secure-context browser test. Native bridge replies are simulated only for transport;
   the visibility/export actor checks, IndexedDB, hash and byte chunks are real. */
const {chromium}=require(process.env.COPPER_PLAYWRIGHT_MODULE||'playwright');
const fs=require('fs'),path=require('path'),assert=require('assert/strict'),crypto=require('crypto');
const base='https://mining-master.driverform.ru',home='/mining-master/tablet/',period=home+'reports/volume/?date_from=2026-11-01&date_to=2026-11-02',exp=period.replace('/volume/','/volume/export/'),unknown=period.replaceAll('11-0','10-0');
const out=path.resolve(process.argv[2]||path.join(__dirname,'../../../qa_artifacts/offline-reports'));fs.mkdirSync(out,{recursive:true});
const checks={},ok=(k,v,details)=>{assert(v,details?k+': '+JSON.stringify(details):k);checks[k]=true;};
(async()=>{
 const b=await chromium.launch({headless:true,channel:process.env.COPPER_CHROMIUM_CHANNEL}),ctx=await b.newContext(),p=await ctx.newPage();
 let offline=false,fileRequests=0;
 const documentBody=`<html><head><meta charset="utf-8"></head><body class="dispatcher-control-screen" data-native-app="false" data-app-role-code="mining_master" data-app-shell-version="mining-master-mobile-shell-v165">
 <main class="dispatcher-shell dispatcher-analytics-shell"><section class="dispatcher-analytics-board">
 <header class="dispatcher-topbar"><div class="dispatcher-header-row">
 <section class="dispatcher-command-identity"><div class="dispatcher-active-badge"><span class="dispatcher-active-text"><strong>Иванов Иван Иванович</strong></span></div></section>
 <section class="dispatcher-command-main"><div class="dispatcher-command-context"><strong>Витрина</strong><span class="dispatcher-command-shift-name">30.11.2026</span><span class="dispatcher-command-date">30.11.2026</span></div><nav class="dispatcher-nav"><a href="/mining-master/tablet/">Пульт</a><a href="/mining-master/tablet/dispatcher/management/">Аналитика</a><a href="/mining-master/tablet/dispatcher/journal/">Журнал</a><a href="/mining-master/tablet/#rasstanovka" data-cr-planning-tab><span>Расстановка</span></a><a href="#" data-cr-tv>На ТВ</a></nav></section>
 <section class="dispatcher-command-actions"><span class="dispatcher-shift-slot"><button>Завершить смену</button></span></section>
 <section class="dispatcher-radial-clock"><span class="dispatcher-radial-clock-face"><strong>15:30</strong></span></section>
 </div></header>
 <div class="dispatcher-analytics-toolbar"><div class="dispatcher-report-actions"><button>Печать</button></div></div>
 <div style="min-height: 1500px">Строка проверенного отчёта 14,25 т</div></section></main>
 <div data-app-realtime-update>На сервере появились новые данные.</div></body></html>`;
 const bytes=Buffer.alloc(110000,7);bytes.set([80,75,3,4]);
 await ctx.route('**/*',async r=>{const u=new URL(r.request().url());if(u.origin!==base)throw Error('External request');
    if(offline)return r.abort('internetdisconnected');
    if(u.pathname.endsWith('/export/')){fileRequests++;return r.fulfill({status:200,contentType:'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',headers:{'Content-Disposition':'attachment; filename=shift.xlsx'},body:bytes});}
    return r.fulfill({contentType:'text/html; charset=utf-8',body:documentBody});
 });
 try{
 await p.goto(base+home);
 await p.evaluate(()=>{
     const a={id:1,access_id:1,key:'A',generation:'A1',role:'mining_master',verified:true};
     window.localState={actor:a,shift:{is_open:true,local_shift_id:'S1'},locked:false};
     window.FieldLedger={read:async()=>structuredClone(localState)};
     window.notices=[];window.FieldIdentity={notice:m=>notices.push(m),confirmScope:async actor=>!window.testOffline&&actor.key===localState.actor.key};
     window.rendered=[];window.CopperFieldPage={postMessage:m=>rendered.push(JSON.parse(m))};
     window.chunks=[];window.CopperOfflineReport={postMessage(m){const o=JSON.parse(m);chunks.push(o);queueMicrotask(()=>this.onmessage({data:JSON.stringify({id:o.id,serial:o.serial,ok:true})}));}};
 });
 for(const file of ['field-archive','field-reports'])await p.addScriptTag({path:path.join(__dirname,'../profiles/mining_master_tablet/assets/tablet/'+file+'.js')});
 await p.evaluate(u=>FieldReports.open(u),period);
 const reportPage=await p.evaluate(()=>rendered.at(-1));
 ok('exact filter and save time reach the native bridge',reportPage.route===period&&/data-cr-field-report-at="\d+"/.test(reportPage.html));
 ok('cached HTML carries the actual native environment before startup',reportPage.html.includes('<body data-native-app="true"')&&!reportPage.html.includes('data-native-app="false"'));
 for(const width of [1280, 390]){
    const shown=await ctx.newPage({viewport:{width,height:760}});
    try{
        await shown.route(base+period,r=>r.fulfill({contentType:'text/html; charset=utf-8',body:reportPage.html}));
        const errors=[];shown.on('pageerror',error=>errors.push(error.message));
        const response=await shown.goto(base+period);
        const assets=path.join(__dirname,'../profiles/mining_master_tablet/assets/tablet');
        await shown.addStyleTag({path:path.join(assets,'mining-master-tablet.css')});
        for(const name of ['field-reports','mining-master-tablet'])
            await shown.addScriptTag({path:path.join(assets,name+'.js')});
        const state=await shown.evaluate(()=>{
            const shell=document.querySelector('.dispatcher-analytics-shell'),header=document.querySelector('.dispatcher-topbar');
            const before=header.getBoundingClientRect().top;
            shell.scrollTop=150;
            const headerFixed=Math.abs(header.getBoundingClientRect().top-before)<=1;
            const nav=header.querySelector('.dispatcher-nav');
            const tabs=[...nav.children].map(el=>el.getBoundingClientRect());
            const undo=header.querySelector('[data-cr-mm-undo-placement]');
            const undoBox=undo.getBoundingClientRect(),navBox=nav.getBoundingClientRect();
            return {text:document.querySelector('.dispatcher-report-actions [data-field-report-snapshot] time')?.textContent,
            button:document.querySelectorAll('[data-field-report-refresh]').length,
            duplicate:getComputedStyle(document.querySelector('[data-app-realtime-update]')).display,
            name:document.querySelector('.dispatcher-active-text strong').textContent,
            duplicateDate:!!document.querySelector('.dispatcher-command-shift-name'),
            sticky:getComputedStyle(header).position,scroll:shell.scrollTop,headerFixed,
            equalTabs:tabs.length===5&&tabs.every(t=>Math.abs(t.width-tabs[0].width)<=.5),
            title:header.querySelector('.dispatcher-command-context > strong').textContent,
            fixedUndo:undo.disabled&&undoBox.width>0&&undoBox.left>navBox.right&&
                Math.abs(undoBox.y-navBox.y)<=1&&Math.abs(undoBox.right-header.querySelector('.dispatcher-command-context').getBoundingClientRect().right)<=1,
            width:document.documentElement.scrollWidth,viewport:innerWidth};
        });
        ok('compact timestamp, one refresh and common header at '+width,response.ok()&&state.text?.includes('Данные на')&&
            state.button===1&&state.duplicate==='none'&&state.name==='Иванов И.И.'&&!state.duplicateDate&&state.sticky==='sticky'&&
            state.scroll===150&&state.headerFixed&&state.equalTabs&&state.fixedUndo&&state.title==='Горный мастер'&&state.width<=state.viewport&&!errors.length,{...state,errors});
    }finally{await shown.close();}
 }
 await p.evaluate(u=>FieldReports.open(u),exp);
 let chunks=await p.evaluate(()=>chunks);
 const copy=Buffer.concat(chunks.filter(c=>c.op==='chunk').map(c=>Buffer.from(c.bytes,'base64')));
 ok('real binary retained and written in bounded sequential chunks',copy.equals(bytes)&&chunks.filter(c=>c.op==='chunk').length===3&&chunks[0].sha256===crypto.createHash('sha256').update(bytes).digest('hex'));
 offline=true;await ctx.setOffline(true);await p.evaluate(()=>{window.testOffline=true;chunks.length=0;rendered.length=0;});
 await p.evaluate(u=>FieldReports.open(u),period);ok('exact cached period opens while offline',await p.evaluate(u=>rendered.at(-1).route===u,period));
 const before=fileRequests;await p.evaluate(u=>FieldReports.open(u),exp);
 chunks=await p.evaluate(()=>chunks);ok('offline export uses saved bytes and makes no new GET',chunks.at(-1).op==='commit'&&fileRequests===before);
 const missed=await p.evaluate(u=>FieldReports.open(u),unknown);
 ok('unavailable period remains pending; current report never used as substitute',!missed&&await p.evaluate(()=>rendered.length===1));
 await p.evaluate(()=>{localState.shift.local_shift_id='S2';});
 const deepLink=await p.evaluate(u=>FieldArchive.render(u),period);
 ok('cold report link cannot bypass generation and shift scope via generic archive',!deepLink&&await p.evaluate(()=>rendered.length===1));
 await p.evaluate(()=>{localState.shift.local_shift_id='S1';});
 await p.evaluate(()=>{localState.actor={...localState.actor,key:'B',generation:'B1',access_id:2};});
 const denied=await p.evaluate(u=>FieldReports.open(u),period);
 ok('new employee cannot read former employee report/export',!denied&&await p.evaluate(()=>rendered.length===1));
 await p.evaluate(()=>{localState.actor={...localState.actor,key:'A',generation:'A1',access_id:1};window.testOffline=false;});
 offline=false;await ctx.setOffline(false);await p.evaluate(()=>FieldReports.wake());await p.waitForTimeout(300);
 await ctx.setOffline(true);await p.evaluate(()=>window.testOffline=true);
 ok('deferred genuine period was fetched and is usable offline',await p.evaluate(u=>FieldReports.open(u),unknown));
 fs.writeFileSync(path.join(out,'results.json'),JSON.stringify({checks,productionRequests:0},null,2));console.log(Object.keys(checks).length+' report/period/export browser checks passed');
 }finally{await b.close();}
})().catch(e=>{fs.writeFileSync(path.join(out,'results.json'),JSON.stringify({checks,error:e.message},null,2));console.error(e);process.exitCode=1;});
