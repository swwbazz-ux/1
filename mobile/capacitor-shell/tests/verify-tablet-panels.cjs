/* Real adapter + role-readonly + Dispatcher DnD/canvas/rack layout. All requests use local bytes.
   COPPER_PLAYWRIGHT_MODULE may point to a bundled Playwright package directory. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { chromium } = require(process.env.COPPER_PLAYWRIGHT_MODULE || 'playwright');
(async () => {
  const repo = path.resolve(__dirname, '../../..');
  const boardRepo = process.env.COPPER_PLACEMENT_SERVER_ROOT || repo;
  const output = path.resolve(process.argv[2] || path.join(repo, 'qa_artifacts/tablet-panels'));
  fs.mkdirSync(output, { recursive: true });
  const script = fs.readFileSync(path.join(__dirname, '../profiles/mining_master_tablet/assets/tablet/mining-master-tablet.js'), 'utf8');
  const css = fs.readFileSync(path.join(__dirname, '../profiles/mining_master_tablet/assets/tablet/mining-master-tablet.css'), 'utf8');
  const base = fs.readFileSync(path.join(repo, 'СИСТЕМА_MVP/backend/templates/base.html'), 'utf8');
  const legacyClock = base.match(/^    function initDispatcherRadialClocks\(\) \{[\s\S]*?^    initDispatcherRadialClocks\(\);/m)[0];
  const fixture = fs.readFileSync(path.join(__dirname, 'fixtures/mining-master-tablet-panels.html'), 'utf8')
    .replace('</body>', `<script>sessionStorage.setItem("dispatcher-radial-clock-music", "true");${legacyClock}</script></body>`);
  const java = fs.readFileSync(path.join(__dirname, '../android/app/src/main/java/ru/copperresources/mobile/StartupLoadingOverlay.java'), 'utf8');
  const probe = vm.runInNewContext(java.match(/private static final String READINESS_PROBE\s*=([\s\S]*?);\r?\n\r?\n/)[1]);
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  const page = await browser.newPage({ viewport: { width: 1333, height: 800 }, hasTouch: true });
  page.setDefaultTimeout(5000);
  const errors = [], requests = [], checks = [], keyboardCases = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (route.request().method() === 'GET' && url.origin === 'https://mining-master.driverform.ru') {
      if (url.pathname === '/mining-master/tablet/') return route.fulfill({ contentType: 'text/html', body: fixture.replace('</head>', `<style>${css}</style><script defer src="/tablet-tv.js"></script></head>`) });
      if (url.pathname === '/tablet-adapter.js') return route.fulfill({ contentType: 'application/javascript', body: script });
      if (url.pathname === '/tablet-tv.js') return route.fulfill({ contentType: 'application/javascript', path: path.join(__dirname,'../profiles/mining_master_tablet/assets/tablet/tablet-tv.js') });
      if (['/static/img/equipment/excavator-gray.png', '/static/img/equipment/truck-gray.png'].includes(url.pathname)) return route.fulfill({ path: path.join(boardRepo, 'СИСТЕМА_MVP/backend', url.pathname.slice(1)) });
      if (['/static/js/role-readonly.js', '/static/js/dispatcher-board-dnd-v1.js', '/static/js/dispatcher-canvas-v1.js', '/static/js/dispatcher-board-layout-v1.js', '/static/js/dispatcher-complex-truck-racks-v1.js'].includes(url.pathname)) return route.fulfill({ contentType: 'application/javascript', body: fs.readFileSync(path.join(boardRepo, 'СИСТЕМА_MVP/backend', url.pathname.slice(1)), 'utf8') });
    }
    requests.push({ method: route.request().method(), url: url.pathname }); return route.abort();
  });
  const handle = side => page.locator(`.cr-mm-panel-handle[data-cr-panel-side="${side}"]`);
  const open = () => page.locator('[data-cr-panel-state="open"]').getAttribute('data-cr-panel');
  async function tick(ms) { await page.clock.runFor(ms); }
  try {
    await page.goto('https://mining-master.driverform.ru/mining-master/tablet/');
    await page.waitForSelector('html.cr-mm-panels');
    await page.waitForFunction(probe => { const p=eval(probe).split('|');return p[0]==='complete'&&Number(p[2])>=8&&Number(p[3])>=240; },probe);
    const quiet = await page.evaluate(async probe => {
      const records = [], samples = [];
      const observer = new MutationObserver(items => records.push(...items.map(r => ({ attr: r.attributeName, same: r.oldValue === r.target.getAttribute(r.attributeName) }))));
      observer.observe(document.documentElement, { subtree: true, attributes: true, attributeOldValue: true, attributeFilter: ['class', 'style', 'hidden', 'disabled'] });
      for (let i = 0; i < 8; i++) CopperMiningMasterTablet.init();
      const start = performance.now();
      while (performance.now() - start < 800) { samples.push(eval(probe).split('|')); await new Promise(requestAnimationFrame); }
      observer.disconnect(); return { records, ready: samples.some(p => Number(p[2]) >= 8 && Number(p[3]) >= 240 && p[0] === 'complete') };
    }, probe);
    assert.equal(quiet.ready, true); assert.equal(quiet.records.length, 0); checks.push('native readiness and mutation-free repeated init');
    const clockWork = await page.evaluate(async () => {
      const board = document.querySelector('.dispatcher-board');
      const time = document.querySelector('.dispatcher-radial-clock-face strong');
      const previousBoard = board.querySelectorAll;
      const previousDoc = document.querySelectorAll;
      const counts = {sort:0,tv:0};
      board.querySelectorAll = function (selector) {
        if (selector === '.dispatcher-zone-grid > .dispatcher-complex-card') counts.sort++;
        return previousBoard.call(this,selector);
      };
      document.querySelectorAll = function (selector) {
        if (selector === '.dispatcher-nav') counts.tv++;
        return previousDoc.call(this,selector);
      };
      try {
        for (let i=0;i<4;i++) {
          time.replaceChildren(...Array.from(time.childNodes,node=>node.cloneNode(true)));
          await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
        }
        return counts;
      } finally {
        delete board.querySelectorAll;
        delete document.querySelectorAll;
      }
    });
    assert.deepEqual(clockWork,{sort:0,tv:0});
    checks.push('clock ticks do not rescan the board or the TV button');
    const hitZones = await page.evaluate(() => [...document.querySelectorAll('.cr-mm-panel-handle')].map(n => {
      const r=n.getBoundingClientRect(), side=n.dataset.crPanelSide, horizontal=side==='top'||side==='bottom';
      const base=horizontal?(side==='top'?r.top:r.bottom):(side==='left'?r.left:r.right), sign=side==='top'||side==='left'?1:-1;
      const hit=depth=>document.elementFromPoint(horizontal?r.x+r.width/2:base+sign*depth,horizontal?base+sign*depth:r.y+r.height/2)?.closest('.cr-mm-panel-handle');
      return {side,inside:hit(32)===n,outside:hit(40)===null};
    }));
    assert.equal(hitZones.every(z=>z.inside&&z.outside),true); checks.push('36px local handle hit zones leave the surrounding field available');
    await page.clock.install();
    const touch = await page.context().newCDPSession(page);
    const point = async locator => {
      const box = await locator.boundingBox();
      return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
    };
    const send = (type, p) => touch.send('Input.dispatchTouchEvent', { type, touchPoints: p ? [p] : [] });
    const sameSize = (preview, original) => {
      assert.ok(Math.abs(preview.width - original.width) < .6);
      assert.ok(Math.abs(preview.height - original.height) < .6);
    };
    for (const [width, height] of [[1333, 800], [1024, 600], [844, 390]]) {
      await page.setViewportSize({width, height});
      await page.reload();
      await page.waitForSelector('html.cr-mm-panels');
      await page.evaluate(() => {
        window.gripCount = 0;
        window.CopperFieldPage = { postMessage(message) {
          if (JSON.parse(message).op === 'card_grip') window.gripCount++;
        } };
      });
      const truck = page.locator('.complex-truck-tile[data-equipment-id="9"] img');
      const from = await point(truck);
      const original = await page.locator('.complex-truck-tile[data-equipment-id="9"]').boundingBox();
      const to = await point(page.locator('.dispatcher-complex-card[data-equipment-id="2"] h2'));
      await send('touchStart', from);
      await send('touchMove', { x: from.x - 16, y: from.y });
      assert.equal(await page.locator('.cr-mm-swipe-card').count(), 1, `grip at ${width}×${height}`);
      assert.equal(await page.evaluate(() => window.gripCount), 1, `feedback at ${width}×${height}`);
      const preview = page.locator('.cr-mm-swipe-truck');
      const previewBox = await preview.boundingBox();
      sameSize(previewBox, original);
      assert.ok(Math.abs(previewBox.x - original.x + 16) < .6);
      sameSize(await preview.locator('img').boundingBox(), await truck.boundingBox());
      assert.equal(await preview.locator('img').getAttribute('src'), await truck.getAttribute('src'));
      assert.equal(await preview.locator('span').textContent(), 'Назначена');
      await send('touchMove', to);
      await send('touchEnd');
      await page.waitForFunction(() => fixturePosts.length === 1);
      await page.locator('[data-cr-mm-placement-pending]').waitFor({state:'detached'});
      assert.equal(await page.locator('[data-cr-mm-preview-card]').count(), 0);
      assert.equal(await page.locator('.cr-mm-placement-count').count(), 0);
      const swipePosts = await page.evaluate(() => fixturePosts);
      assert.equal(swipePosts.length, 1, `one assignment at ${width}×${height}`);
      assert.equal(swipePosts[0].payload.truck_id, '9');
      assert.equal(swipePosts[0].payload.excavator_id, '2');
      assert.equal(await page.evaluate(() => fixtureDetails), 0);
      assert.equal(await page.locator('.cr-mm-swipe-card, .cr-mm-grabbed, .cr-mm-drop-ready').count(), 0);
      await send('touchStart', from);
      await send('touchMove', { x: from.x - 16, y: from.y });
      await send('touchCancel');
      assert.equal(await page.evaluate(() => fixturePosts.length), 1);
      assert.equal(await page.locator('.cr-mm-swipe-card').count(), 0);
      await truck.tap();
      assert.equal(await page.evaluate(() => fixtureDetails), 1, `tap at ${width}×${height}`);
    }
    await page.setViewportSize({width:1333,height:800});
    await page.reload();
    await page.waitForSelector('html.cr-mm-panels');
    checks.push('quick touch truck drag, one grip pulse, valid drop, pointer cancellation and regular tap');
    await page.evaluate(() => {
      window.fixtureUndoLabel = "";
      window.FieldLiveActions = {
        placementUndoLabel: () => window.fixtureUndoLabel,
        undoPlacement: () => {
          window.fixtureUndoLabel = "";
          window.dispatchEvent(new Event("cr-mm-placement-undo-change"));
        }
      };
    });
    await handle('top').tap();
    await tick(340);
    const header = page.locator('.dispatcher-topbar');
    await page.waitForFunction(()=>{
      const topbar=document.querySelector('.dispatcher-topbar');
      return topbar?.dataset.crPanelState==='open' &&
        topbar.getAnimations().every(animation=>animation.playState!=='running');
    });
    const clock = header.locator('.dispatcher-radial-clock');
    const ring = clock.locator('.dispatcher-radial-clock-ring');
    const face = clock.locator('.dispatcher-radial-clock-face');
    await ring.waitFor({state:'visible'});
    const faceBefore = await face.boundingBox();
    assert.equal(await clock.getAttribute('tabindex'), null);
    assert.equal(await clock.getAttribute('aria-pressed'), null);
    assert.match(await clock.locator('strong').textContent(), /^\d\d:\d\d$/);
    for (const action of [() => clock.tap(), () => clock.dispatchEvent('keydown', {key:'Enter'}), () => clock.tap()]) {
      await action();
      assert.equal(await clock.evaluate(node => node.matches('.is-music, .is-music-stopping')), false);
      assert.equal(await page.evaluate(() => sessionStorage.getItem('dispatcher-radial-clock-music')), null);
      assert.equal(await ring.evaluate(node => node.getAnimations().length), 1);
      assert.deepEqual(await face.boundingBox(),faceBefore);
    }
    await ring.evaluate(node=>Promise.all(node.getAnimations().map(animation=>animation.finished)));
    assert.equal(await ring.evaluate(node => node.getAnimations().length), 0);
    await page.emulateMedia({reducedMotion:'reduce'});
    await clock.tap();
    assert.equal(await ring.evaluate(node => node.getAnimations().length), 0);
    await page.emulateMedia({reducedMotion:'no-preference'});
    checks.push('clock ring animates briefly, leaves the face fixed and respects reduced motion');
    const links = header.locator('.dispatcher-nav > a');
    const readLinks = () => links.evaluateAll(elements => elements.map(el => {
      const {x,y,width,height}=el.getBoundingClientRect();
      return {x,y,width,height};
    }));
    assert.equal(await links.count(),5);
    assert.equal(await header.locator('[data-dispatcher-equipment-search-box]').count(),0);
    assert.equal(await header.locator('.dispatcher-active-text strong').textContent(),'Иванов И.Т.');
    const idleUndo = header.getByRole('button', {name:/^↶ Вернуть$/});
    await idleUndo.waitFor({state:'visible'});
    assert.equal(await idleUndo.isDisabled(),true);
    const navBefore = await readLinks();
    assert.ok(navBefore.every(link=>Math.abs(link.width-navBefore[0].width)<=.5));
    const beforeShift = await header.locator('.dispatcher-shift-button').boundingBox();
    await page.evaluate(() => {
      const readouts=document.createElement("div");
      readouts.className="cr-mm-device-status";
      readouts.textContent="73%";
      document.querySelector(".dispatcher-command-actions").append(readouts);
      window.fixtureUndoLabel = "Вернуть №9 в К-3";
      window.dispatchEvent(new Event("cr-mm-placement-undo-change"));
      CopperTabletTv.setState({phase:"stopping",name:"Кабинет"});
    });
    const liveUndo = header.getByRole('button', {name:/Вернуть №9 в К-3/});
    await liveUndo.waitFor();
    assert.equal(await liveUndo.isEnabled(),true);
    await page.waitForFunction(()=>document.querySelector('.dispatcher-topbar [data-cr-tv] span')?.textContent==='Останавливаем…');
    assert.deepEqual(await readLinks(),navBefore);
    assert.deepEqual(await header.locator('.dispatcher-shift-button').boundingBox(),beforeShift);
    const [undoBox,headerBox]=await Promise.all([liveUndo.boundingBox(),header.boundingBox()]);
    assert.ok(undoBox.height>=43.5 && undoBox.x>=navBefore[4].x+navBefore[4].width-.5 &&
      undoBox.x+undoBox.width<=headerBox.x+headerBox.width+.5 &&
      undoBox.y>=headerBox.y && undoBox.y+undoBox.height<=headerBox.y+headerBox.height+.5,
      JSON.stringify({undoBox,headerBox,navBefore}));
    assert.ok(Math.abs(undoBox.y-navBefore[0].y)<=1,"undo and navigation share a row");
    assert.ok(Math.abs(undoBox.y+undoBox.height/2-beforeShift.y-beforeShift.height/2)<=1,"shift and undo share a center");
    const sharedHeader = await page.evaluate(() => {
      const tab=document.querySelectorAll('.dispatcher-topbar .dispatcher-nav > a')[1];
      tab.href='/mining-master/tablet/dispatcher/management/';
      return CopperMiningMasterTablet.setReportHeader(new URL(tab.href).pathname);
    });
    assert.equal(sharedHeader,true);
    assert.equal(await links.nth(1).getAttribute('aria-current'),'page');
    assert.equal(await idleUndo.isDisabled(),true);
    assert.deepEqual(await readLinks(),navBefore);
    await page.evaluate(()=>CopperMiningMasterTablet.setReportHeader(''));
    assert.equal(await liveUndo.isEnabled(),true);
    await liveUndo.tap();
    await idleUndo.waitFor({state:'visible'});
    assert.equal(await idleUndo.isDisabled(),true);
    assert.deepEqual(await readLinks(),navBefore);
    await page.reload();
    await page.waitForSelector('html.cr-mm-panels');
    checks.push('five equal tabs stay fixed while the visible undo button enables and resets');
    const firstTruck = page.locator('.complex-truck-tile[data-equipment-id="9"] img');
    const firstFrom = await point(firstTruck);
    const firstTarget = await point(page.locator('.dispatcher-complex-card[data-equipment-id="2"] h2'));
    await send('touchStart', firstFrom);
    await send('touchMove', {x:firstFrom.x - 20, y:firstFrom.y});
    await send('touchMove', firstTarget);
    await firstTruck.evaluate(el => {el.closest('[data-equipment-id]').dataset.haulAssignmentStateId='22';});
    await send('touchEnd');
    assert.equal(await page.evaluate(() => fixturePosts.length), 0);
    const updatedFrom = await point(firstTruck);
    await send('touchStart', updatedFrom);
    await send('touchMove', {x:updatedFrom.x - 20, y:updatedFrom.y});
    await send('touchMove', firstTarget);
    await send('touchEnd');
    await page.waitForFunction(() => fixturePosts.length === 1);
    await handle('right').tap();
    const otherTruck = page.locator('.dispatcher-right [data-equipment-id="1"]');
    await otherTruck.click({trial:true});
    const otherPoint = await point(otherTruck);
    await send('touchStart',otherPoint);
    await send('touchMove',{x:otherPoint.x-18,y:otherPoint.y});
    await send('touchMove',await point(page.locator('[data-equipment-id="3"] h2')));
    await send('touchEnd');
    await page.waitForFunction(() => fixturePosts.length === 2);
    assert.deepEqual(await page.evaluate(()=>fixturePosts.map(p=>p.payload.truck_id)),['9','1']);
    await page.reload();
    await page.waitForSelector('html.cr-mm-panels');
    checks.push('a stale truck cannot be dropped and consecutive valid swipes save without waiting');
    await page.addStyleTag({ content: '.dispatcher-complex-card:not(.status-empty):active { transform: scale(.985); filter: saturate(1.05); }' });
    await page.evaluate(() => {
      const card = document.querySelector('.complex-truck-tile').closest('.dispatcher-complex-card');
      card.dataset.dispatcherDrag = 'complex';
      card.dataset.equipmentName = 'К-3';
      card.dataset.placementZone = 'active';
      card.draggable = true;
      fixtureBind();
    });
    const sourceComplex = page.locator('.dispatcher-complex-card[data-equipment-id="3"]');
    const nestedTruck = sourceComplex.locator('.complex-truck-tile');
    await nestedTruck.locator('img').click({trial:true});
    const nestedPoint = await point(nestedTruck.locator('img'));
    await send('touchStart', nestedPoint);
    await nestedTruck.locator('xpath=self::*[@data-cr-mm-truck-press]').waitFor({state:'attached'});
    assert.equal(await nestedTruck.getAttribute('data-cr-mm-truck-press'), '', 'truck press begins');
    await page.waitForTimeout(550);
    assert.equal(await nestedTruck.getAttribute('data-cr-mm-truck-press'), '', 'truck press survives long touch');
    assert.equal(await sourceComplex.evaluate(el => getComputedStyle(el).transform), 'none');
    assert.equal(await sourceComplex.evaluate(el => el.draggable), false);
    assert.equal(await page.locator('.is-complex-dragging').count(), 0);
    await send('touchMove', {x:nestedPoint.x - 22, y:nestedPoint.y});
    assert.equal(await nestedTruck.evaluate(el => el.classList.contains('cr-mm-grabbed')), true);
    assert.equal(await sourceComplex.evaluate(el => el.classList.contains('cr-mm-grabbed')), false);
    await send('touchCancel');
    assert.equal(await nestedTruck.getAttribute('data-cr-mm-truck-press'), null);
    assert.equal(await sourceComplex.evaluate(el => el.draggable), true);
    const freePoint = await point(sourceComplex.locator('h2'));
    await send('touchStart', freePoint);
    await send('touchMove', {x:freePoint.x + 22, y:freePoint.y});
    assert.equal(await sourceComplex.evaluate(el => el.classList.contains('cr-mm-grabbed')), true);
    assert.equal(await nestedTruck.evaluate(el => el.classList.contains('cr-mm-grabbed')), false);
    await send('touchMove', {x:freePoint.x + 22, y:freePoint.y + 280});
    const complexPreview = page.locator('.cr-mm-swipe-complex');
    const complexPreviewBox = await complexPreview.boundingBox();
    const complexSourceBox = await sourceComplex.boundingBox();
    sameSize(complexPreviewBox, complexSourceBox);
    assert.ok(Math.abs(complexPreviewBox.y - complexSourceBox.y - 280) < .6);
    sameSize(await complexPreview.locator('img').boundingBox(), await nestedTruck.locator('img').boundingBox());
    assert.equal(await complexPreview.locator('h2').textContent(), 'К-3');
    assert.equal(await complexPreview.locator('strong').textContent(), '9');
    assert.match(await complexPreview.textContent(), /Назначена/);
    assert.equal(await complexPreview.locator('[data-dispatcher-drag], [data-equipment-id]').count(), 0);
    await page.screenshot({path:path.join(output, 'complex-drag-preview.png')});
    await send('touchCancel');
    assert.equal(await complexPreview.count(), 0);
    assert.equal(await page.evaluate(() => fixturePosts.length), 0);
    await page.reload();
    await page.waitForSelector('html.cr-mm-panels');
    checks.push('holding a truck leaves its complex neutral; swiping the free part shows the full-size complex with its trucks');
    await handle('right').tap();
    const garageTruck = page.locator('.dispatcher-right [data-dispatcher-drag="truck"]');
    await garageTruck.click({trial:true});
    const garageBox = await garageTruck.boundingBox();
    const garagePoint = { x: garageBox.x + garageBox.width / 2, y: garageBox.y + garageBox.height / 2 };
    await send('touchStart', garagePoint);
    await send('touchMove', { x: garagePoint.x - 17, y: garagePoint.y });
    sameSize(await page.locator('.cr-mm-swipe-truck').boundingBox(), garageBox);
    assert.equal(await page.locator('.cr-mm-swipe-truck strong').textContent(), '58');
    await send('touchCancel');
    assert.equal(await page.evaluate(() => fixturePosts.length), 0);
    await page.reload();
    await page.waitForSelector('html.cr-mm-panels');
    checks.push('garage truck keeps its own size during pickup');
    await page.evaluate(() => {
      const slot=document.createElement('article');
      slot.className='dispatcher-complex-card status-empty';
      slot.dataset.dispatcherDrop='complex';
      document.querySelector('.dispatcher-zone-grid').append(slot);
      fixtureBind();
    });
    await handle('left').tap();
    const garageExcavator = page.locator('.dispatcher-left [data-dispatcher-drag="excavator"]');
    await page.waitForFunction(() => {
      const tile = document.querySelector('.dispatcher-left [data-dispatcher-drag="excavator"]');
      const {x, y, width, height} = tile.getBoundingClientRect();
      return tile.contains(document.elementFromPoint(x + width / 2, y + height / 2));
    });
    const pickup = await point(garageExcavator);
    await send('touchStart', pickup);
    await send('touchMove', { x: pickup.x, y: pickup.y + 24 });
    await send('touchEnd');
    assert.equal(await page.locator('.cr-mm-swipe-card').count(), 0);
    assert.equal(await page.evaluate(() => fixturePosts.length), 0);
    await send('touchStart', pickup);
    await send('touchMove', { x: pickup.x + 17, y: pickup.y });
    assert.equal(await page.locator('.cr-mm-swipe-card').count(), 1, 'excavator grip');
    await send('touchMove', await point(page.locator('.dispatcher-complex-card[data-equipment-id="2"] h2')));
    await send('touchEnd');
    await page.waitForFunction(() => fixturePosts.length === 1);
    await page.locator('[data-cr-mm-placement-pending]').waitFor({state:'detached'});
    const [movePost] = await page.evaluate(() => fixturePosts);
    assert.equal(movePost?.payload.excavator_id, '8');
    assert.equal(movePost?.payload.zone, 'active');
    await page.reload();
    await page.waitForSelector('html.cr-mm-panels');
    checks.push('vertical garage motion does not grab the card; horizontal swipe moves the excavator');
    await page.addScriptTag({ path: path.join(__dirname, '../profiles/mining_master_tablet/assets/tablet/tablet-planning-copy.js') });
    await page.evaluate(async () => {
      window.draftSaves = [];
      window.CopperTabletPlanningCache = {copyInitials() {}};
      let current = {revision: 0, payload: {excavators: [
        {excavator_id: 2, truck_ids: []}, {excavator_id: 3, truck_ids: [9]}
      ]}};
      let previous;
      window.CopperTabletDraft = {
        load: () => current,
        viewFromLedger: () => current,
        save: (payload, ctx) => {
          window.draftSaves.push(payload);
          previous = current.payload;
          current = {revision: current.revision+1, payload, undoLabel:ctx.placementLabel};
          return current;
        },
        undo: ctx => {
          assertRevision(ctx.revision, current.revision);
          window.draftSaves.push(previous);
          current = {revision: current.revision+1, payload:previous};
          return current;
        }
      };
      function assertRevision(expected, actual) { if (actual!==expected) throw Error("stale draft"); }
      await CopperTabletPlanning.open();
    });
    const draft = page.frameLocator('[data-cr-planning-frame]');
    assert.equal(await draft.locator('.dispatcher-topbar [data-dispatcher-equipment-search-box]').count(),0);
    assert.equal(await draft.locator('#cr-mm-toolbar [data-plan-search]').count(),1);
    const draftUndo = draft.locator('[data-cr-mm-undo-placement]');
    assert.equal(await draftUndo.isDisabled(),true);
    const draftTruck = draft.locator('.complex-truck-tile[data-equipment-id="9"]');
    // A draft-only complex can be displayed in the original board's slot for a different excavator.
    await draftTruck.evaluate(tile=>{tile.closest(".dispatcher-complex-card").dataset.zoneLabel="К-8";});
    const originalDraftTruck = await draftTruck.boundingBox();
    const draftFrom = await point(draftTruck);
    await send('touchStart', draftFrom);
    await send('touchMove', { x: draftFrom.x - 17, y: draftFrom.y });
    assert.equal(await draft.locator('.cr-mm-swipe-card').count(), 1);
    sameSize(await draft.locator('.cr-mm-swipe-truck').boundingBox(), originalDraftTruck);
    const draftTarget = draft.locator('.dispatcher-complex-card[data-equipment-id="2"]');
    await send('touchMove', await point(draftTarget));
    await send('touchEnd');
    await draftTarget.locator('.complex-truck-tile[data-equipment-id="9"]').waitFor();
    assert.equal(await draft.locator('[data-cr-mm-placement-pending]').count(), 0);
    const draftTop = draft.locator('.cr-mm-panel-handle[data-cr-panel-side="top"]');
    if (await draftTop.getAttribute('aria-expanded') !== 'true') await draftTop.tap();
    await tick(340);
    await draftUndo.waitFor({state:'visible'});
    assert.match(await draftUndo.textContent(), /Вернуть №9 в К-3/);
    assert.equal(await draftUndo.isEnabled(),true);
    await draftUndo.tap();
    await draft.locator('[data-equipment-id="3"] .complex-truck-tile[data-equipment-id="9"]').waitFor();
    assert.equal(await draftUndo.textContent(), '↶ Вернуть');
    assert.equal(await draftUndo.isDisabled(),true);
    assert.deepEqual(await page.evaluate(()=>draftSaves.map(p=>p.excavators)), [
      [{excavator_id: 2, truck_ids: [9]}, {excavator_id: 3, truck_ids: []}],
      [{excavator_id: 2, truck_ids: []}, {excavator_id: 3, truck_ids: [9]}]
    ]);
    assert.equal(await page.evaluate(() => fixturePosts.length), 0);
    await page.evaluate(() => {
      const liveBoard=document.querySelector('.dispatcher-board');
      const tile=liveBoard.querySelector('.dispatcher-trucks [data-dispatcher-drag="truck"]');
      const added=tile.cloneNode(true);
      added.dataset.equipmentId='88';
      added.querySelector('strong').textContent='88';
      tile.parentElement.append(added);
      CopperTabletPlanning.sync({
        draft:{payload:{}},inventory:{trucks:[9,58,88].map(id=>({id}))}
      });
    });
    await draft.locator('.dispatcher-trucks [data-equipment-id="88"]').waitFor({state:'attached'});
    assert.equal(await page.evaluate(() => {
      const saved=document.implementation.createHTMLDocument();
      saved.documentElement.setAttribute('data-cr-saved-board','');
      saved.body.append(saved.importNode(document.querySelector('.dispatcher-board'),true));
      return CopperTabletPlanning.projectSavedBoard(saved,{excavators:[{excavator_id:3,truck_ids:[9,88]}]}) &&
        !!saved.querySelector('.dispatcher-complex-card[data-equipment-id="3"] .complex-truck-tile[data-equipment-id="88"]');
    }),true);
    checks.push('planning refreshes the fleet in a retained frame and projects into a saved board without a draft undo button');
    await page.evaluate(() => CopperTabletPlanning.close());
    checks.push('a draft move and its one-step undo change only the draft');
    // Reproduce the CSS fallback of the real scriptless planning frame. The
    // live board has no complex rack for the excavator in its garage.
    await page.addStyleTag({content:`
      html[data-cr-plan-copy] .complex-truck-tile {
        height: var(--complex-truck-h, calc((100% - 66px) / 12));
      }
      html[data-cr-plan-copy] .complex-assigned-trucks:not(.is-rich-trucks) .complex-truck-tile img {
        display: none;
      }`});
    await page.addStyleTag({path: path.join(__dirname, '../profiles/mining_master_tablet/assets/tablet/tablet-planning-copy.css')});
    await page.evaluate(async () => {
      const liveRack = document.querySelector('[data-equipment-id="3"] .complex-assigned-trucks');
      const sample = liveRack.querySelector('.complex-truck-tile');
      const draftTrucks = Array.from({length:8}, (_,i) => 40+i);
      const liveTrucks = [9,20,21,22,23,24,25,26];
      for (const id of [...liveTrucks.slice(1), ...draftTrucks]) {
        const tile = sample.cloneNode(true);
        tile.removeAttribute('data-drag-bound');
        tile.dataset.equipmentId = tile.dataset.equipmentName = String(id);
        tile.querySelector('strong').textContent = String(id);
        if (draftTrucks.includes(id)) {
          tile.classList.remove('complex-truck-tile');
          tile.dataset.garageItem = 'truck';
          delete tile.dataset.complexTruck;
          document.querySelector('.dispatcher-trucks').append(tile);
        } else liveRack.append(tile);
      }
      fixtureBind();
      window.CopperTabletDraft.load = () => ({revision:2, payload:{excavators:[
        {excavator_id:3, truck_ids:liveTrucks}, {excavator_id:8, truck_ids:draftTrucks}
      ]}});
      await CopperTabletPlanning.open();
    });
    const draftOnly = draft.locator('.dispatcher-complex-card[data-equipment-id="8"]');
    const draftReference = draft.locator('.dispatcher-complex-card[data-equipment-id="3"] .complex-truck-tile:not([hidden])').first();
    const draftOnlyTrucks = draftOnly.locator('.complex-truck-tile:not([hidden])');
    assert.equal(await draftOnlyTrucks.count(), 8);
    await page.screenshot({path:path.join(output,'draft-excavator-from-garage.png')});
    const referenceTileBox = await draftReference.boundingBox();
    for (const truck of await draftOnlyTrucks.all()) {
      sameSize(await truck.boundingBox(), referenceTileBox);
      assert.equal(await truck.locator('img').isVisible(), true);
    }
    assert.equal(await page.locator('.dispatcher-left [data-equipment-id="8"]').count(), 1);
    assert.equal(await page.evaluate(() => fixturePosts.length), 0);
    await page.evaluate(() => CopperTabletPlanning.close());
    await page.reload();
    await page.waitForSelector('html.cr-mm-panels');
    checks.push('draft-only excavator displays all eight truck tiles at the normal rack size');

    if (process.argv.includes('--swipes-only')) {
      assert.deepEqual(errors, []); assert.deepEqual(requests, []);
      return;
    }
    await page.evaluate(() => { window.panelFrames=[];window.panelOverlap=[];function frame(){const field=document.querySelector('.dispatcher-complexes')?.getBoundingClientRect(),visible=[...document.querySelectorAll('[data-cr-panel]')].filter(n=>getComputedStyle(n).visibility==='visible');panelFrames.push(visible.length);if(field)visible.forEach(n=>{const r=n.getBoundingClientRect();panelOverlap.push(Math.max(0,Math.min(r.right,field.right)-Math.max(r.left,field.left))*Math.max(0,Math.min(r.bottom,field.bottom)-Math.max(r.top,field.top)));});requestAnimationFrame(frame);}requestAnimationFrame(frame); });
    await page.evaluate(()=>{const source=document.querySelector('[data-dispatcher-drop="complex"]');source.dataset.dispatcherDrag='complex';source.dataset.equipmentName='К-2';source.dataset.placementZone='active';source.draggable=true;fixtureBind();});
    for(const side of ['left','right']){
      const source=await page.locator('[data-dispatcher-drag="complex"] h2').boundingBox();
      await page.mouse.move(source.x+source.width/2,source.y+source.height/2);await page.mouse.down();
      await page.mouse.move(side==='left'?5:1328,400,{steps:15});await tick(500);
      assert.equal(await open(),side);assert.equal(await page.locator('html').getAttribute('data-cr-panel-native-drag'),'true');
      await page.clock.fastForward(15000);assert.equal(await open(),side);assert.equal(await page.evaluate(()=>fixturePosts.length),0);
      await page.keyboard.press('Escape');await page.mouse.up();await tick(500);
      assert.equal(await page.locator('html').getAttribute('data-cr-panel-native-drag'),null);assert.equal(await page.evaluate(()=>fixturePosts.length),0);
    }
    checks.push('real native drag reveals either edge, pauses idle, and cancellation submits nothing');
    /* A short, populated rack reproduces the real four-column cut-off. Merely
       shrinking the card does not resize the rack's intrinsic width. */
    await page.evaluate(()=>{
      const card=document.querySelector('[data-equipment-id="2"]'),sample=document.querySelector('.complex-truck-tile'),rack=card.querySelector('.complex-assigned-trucks');
      rack.dataset.truckNeed='7';
      for(let i=0;i<7;i++){const tile=sample.cloneNode(true);tile.hidden=false;tile.removeAttribute('data-drag-bound');tile.dataset.equipmentId=String(91+i);tile.dataset.equipmentName=String(91+i);tile.dataset.haulAssignmentStateId=String(101+i);tile.querySelector('strong').textContent=String(91+i);rack.appendChild(tile);}
      const grid=document.querySelector('.dispatcher-zone-grid');grid.style.gridAutoRows='220px';grid.style.alignContent='start';fixtureBind();
    });await tick(450);
    const geometry = () => page.evaluate(() => [...document.querySelectorAll('.dispatcher-complex-card,.complex-assigned-trucks,.complex-truck-tile')].map(n => { const r=n.getBoundingClientRect();return [r.x,r.y,r.width,r.height]; }));
    async function verifyKeyboard(width, fullHeight, imeHeight) {
      /* The fake clock advances idle/state timers, not compositor animation.
         Measure the actual final toolbar transform, not its entry frame. */
      const settleToolbar = () => page.locator('#cr-mm-toolbar').evaluate(node => Promise.all(node.getAnimations().map(animation => animation.finished.catch(() => {}))));
      const capture = () => page.evaluate(() => {
        const rect = selector => document.querySelector(selector).getBoundingClientRect().toJSON();
        const clipped = [...document.querySelectorAll('.complex-truck-tile:not([hidden])')].filter(tile => {
          const r = tile.getBoundingClientRect();
          return ['.dispatcher-complex-card', '.complex-assigned-trucks'].some(selector => {
            const box = tile.closest(selector).getBoundingClientRect();
            return r.left < box.left - .1 || r.right > box.right + .1 || r.top < box.top - .1 || r.bottom > box.bottom + .1;
          });
        }).map(tile => tile.dataset.equipmentId);
        return { field: rect('.dispatcher-complexes'), toolbar: rect('#cr-mm-toolbar'), canvas: rect('.dispatcher-canvas'),
          handle: rect('.cr-mm-panel-handle[data-cr-panel-side="bottom"]'),
          scale: document.documentElement.style.getPropertyValue('--cr-mm-scale'),
          focused: document.activeElement === window.imeSearchInput, query: window.imeSearchInput.value, clipped };
      });
      const showIme = async mechanism => {
        if (mechanism === 'innerHeight+visualViewport') await page.setViewportSize({ width, height: imeHeight });
        else await page.evaluate(height => {
          Object.defineProperty(visualViewport, 'height', { configurable: true, get: () => height });
          visualViewport.dispatchEvent(new Event('resize'));
        }, imeHeight);
        await page.waitForFunction(inset => document.documentElement.style.getPropertyValue('--cr-panel-keyboard-inset') === inset + 'px',fullHeight-imeHeight);
        await tick(350); await settleToolbar();
      };
      const hideIme = async mechanism => {
        if (mechanism === 'innerHeight+visualViewport') await page.setViewportSize({ width, height: fullHeight });
        else await page.evaluate(() => { delete visualViewport.height; visualViewport.dispatchEvent(new Event('resize')); });
        await page.waitForFunction(() => document.documentElement.style.getPropertyValue('--cr-panel-keyboard-inset') === '0px');
        await tick(350); await settleToolbar();
      };
      for (const mechanism of ['innerHeight+visualViewport', 'visualViewport-only']) {
        const panel = page.locator('#cr-mm-toolbar[data-cr-panel-state="open"]');
        await panel.waitFor();
        await page.locator('[data-cr-mm-assign-truck]').focus();
        await page.evaluate(() => { window.imeSearchInput = document.querySelector('[data-cr-mm-assign-truck]'); });
        await settleToolbar();
        const beforeIme = await capture(), beforeGeometry = await geometry();
        assert.equal(beforeIme.focused, true, width + " " + mechanism + " before IME");
        await showIme(mechanism);
        const shown = await capture();
        assert.ok(shown.field.bottom <= shown.toolbar.top + .1, JSON.stringify({ width, mechanism, shown }));
        assert.ok(Math.abs(shown.field.bottom - shown.toolbar.top) < .1, JSON.stringify({ width, mechanism, shown }));
        assert.ok(Math.abs(shown.toolbar.bottom - imeHeight) < .1);
        assert.ok(Math.abs(shown.handle.bottom - shown.toolbar.top) < .1);
        assert.equal(shown.toolbar.height, 64); assert.equal(shown.scale, beforeIme.scale); assert.deepEqual(shown.canvas, beforeIme.canvas);
        assert.equal(shown.focused, true, width + " " + mechanism + " with IME"); assert.equal(shown.query, beforeIme.query); assert.deepEqual(shown.clipped, []);
        await page.clock.fastForward(12000); assert.equal(await open(), 'bottom'); assert.equal((await capture()).focused, true);
        await page.evaluate(() => {
          window.imeMutations = [];
          window.imeObserver = new MutationObserver(records => imeMutations.push(...records.map(record => record.attributeName || record.type)));
          imeObserver.observe(document.documentElement, { subtree: true, childList: true, attributes: true, attributeFilter: ['class', 'style', 'hidden', 'disabled'] });
          for (let i = 0; i < 8; i++) CopperMiningMasterTablet.init();
        }); await tick(300);
        assert.deepEqual(await page.evaluate(() => { imeObserver.disconnect(); return imeMutations; }), []);
        await page.screenshot({ path: path.join(output, 'keyboard-' + mechanism + '-' + width + '.png') });
        await hideIme(mechanism);
        const restored = await capture();
        assert.deepEqual(restored.field, beforeIme.field); assert.deepEqual(restored.toolbar, beforeIme.toolbar);
        assert.deepEqual(await geometry(), beforeGeometry); assert.equal(restored.focused, true); assert.equal(restored.query, beforeIme.query);
        checks.push(width + ': ' + mechanism + ' reserves the visible field, keeps tiles/focus/scale, pauses 12s, restores and stays mutation-quiet');

        await showIme(mechanism);
        await handle('bottom').click(); await tick(250);
        assert.equal((await capture()).focused, false); assert.equal(await open(), 'bottom');
        assert.equal((await capture()).query, beforeIme.query);
        await hideIme(mechanism);
        assert.equal(await page.locator('[data-cr-panel-state="open"]').count(), 0);
        assert.equal((await capture()).query, beforeIme.query);
        assert.ok(Math.abs((await capture()).field.bottom - fullHeight) < .1);
        checks.push(width + ': explicit close finishes ' + mechanism + ' input, waits for IME exit and keeps the query');
        keyboardCases.push({ width, mechanism, before: beforeIme, shown, restored });
        await handle('bottom').click(); await tick(250); await page.locator('[data-cr-mm-assign-truck]').focus();
      }
    }
    const closedField = await geometry();
    for (const side of ['top', 'left', 'right', 'bottom']) {
      await handle(side).click(); await tick(450); assert.equal(await open(), side);
      const value=await page.evaluate(side=>{
        const panel=document.querySelector('[data-cr-panel="'+side+'"]'),r=panel.getBoundingClientRect(),f=document.querySelector('.dispatcher-complexes').getBoundingClientRect();
        const main=document.querySelector('.complex-truck-tile').getBoundingClientRect(),tile=panel.querySelector('[data-garage-item]')?.getBoundingClientRect(),grid=panel.querySelector('.dispatcher-excavators,.dispatcher-trucks');
        return {side,p:[r.x,r.y,r.width,r.height],f:[f.x,f.y,f.width,f.height],reserved:side==='top'?f.top>=r.bottom-.1:side==='bottom'?f.bottom<=r.top+.1:side==='left'?f.left>=r.right-.1:f.right<=r.left+.1,columns:grid&&getComputedStyle(grid).gridTemplateColumns,tile:tile&&[tile.width,tile.height],main:[main.width,main.height]};
      },side);
      assert.equal(value.reserved,true,JSON.stringify(value));
      if(value.tile){assert.ok(Math.abs(value.p[1])<1&&Math.abs(value.p[3]-800)<1);assert.equal(value.columns.trim().split(/\s+/).length,1);assert.ok(value.tile.every((n,i)=>Math.abs(n-value.main[i])<.01));}
      const clipped=await page.evaluate(()=>[...document.querySelectorAll('.complex-truck-tile:not([hidden])')].filter(tile=>{const r=tile.getBoundingClientRect(),c=tile.closest('.dispatcher-complex-card').getBoundingClientRect();return r.left<c.left-.1||r.right>c.right+.1||r.top<c.top-.1||r.bottom>c.bottom+.1;}).map(n=>({id:n.dataset.equipmentId,box:n.getBoundingClientRect().toJSON(),card:n.closest('.dispatcher-complex-card').getBoundingClientRect().toJSON(),rack:n.parentElement.style.cssText})));
      assert.deepEqual(clipped,[],side+' must reflow every visible truck inside its own card');
      if(side==='top'){
        const beforeHeader=await geometry();
        await page.evaluate(()=>{
          const header=document.querySelector('.dispatcher-topbar'), replacement=header.cloneNode(true);
          replacement.querySelector('[data-cr-tv]').remove();
          header.replaceWith(replacement);
          fixtureBind();
        });await tick(350);
        await page.locator('.dispatcher-topbar [data-cr-tv]').waitFor({state:'attached'});
        assert.equal(await page.locator('.dispatcher-topbar [data-cr-tv]').count(),1);
        assert.equal(await open(),'top');assert.deepEqual(await geometry(),beforeHeader);
        checks.push('a replaced open header retains its track and the TV button mounts once');
      }
      await page.screenshot({path:path.join(output,'reserved-'+side+'-1333.png')});
      const openField=await geometry();await handle(side).click();await tick(100);assert.deepEqual(await geometry(),openField);
      await tick(300);assert.deepEqual(await geometry(),closedField);
    }
    assert.equal(await page.evaluate(() => Math.max(...panelFrames)), 1);assert.ok(await page.evaluate(()=>Math.max(...panelOverlap))<2);
    checks.push('all four panels reserve space before entry and throughout closing; no frame covers the field');
    checks.push('side garages remain full-height, one vertical column, with exact live field tile dimensions');
    checks.push('dense racks recalculate columns through the real control resize hook without clipping visible trucks');
    assert.equal(await page.locator('.cr-mm-panel-backdrop').count(),0);checks.push('no dimming or pointer-intercepting backdrop remains');
    const fixedField = await geometry();
    await page.evaluate(()=>{window.dispatchEvent(new Event('resize'));visualViewport.dispatchEvent(new Event('resize'));});await tick(350);
    assert.deepEqual(await geometry(),fixedField);
    await page.setViewportSize({width:1333,height:776});await tick(350);assert.deepEqual(await geometry(),fixedField);
    await page.setViewportSize({width:1333,height:800});await tick(350);assert.deepEqual(await geometry(),fixedField);
    checks.push('real canvas/rack runtimes cannot reflow the field on resize or transient system bars');
    await page.evaluate(()=>document.querySelector('.dispatcher-board').classList.add('is-excavator-garage-empty','is-truck-garage-empty'));
    for(const side of ['left','right']){await handle(side).click();await tick(400);await page.locator('.dispatcher-'+side).waitFor({state:'visible'});}
    await page.evaluate(()=>document.querySelector('.dispatcher-board').classList.remove('is-excavator-garage-empty','is-truck-garage-empty'));
    checks.push('empty garage classes retain visible original drop targets');
    await handle('left').click(); await tick(250); await page.clock.fastForward(9000);
    await page.locator('.dispatcher-excavators').dispatchEvent('scroll'); await page.clock.fastForward(9000); assert.equal(await open(), 'left');
    const tile = await page.locator('.dispatcher-left [data-garage-item]').boundingBox();
    await page.mouse.move(tile.x + tile.width / 2, tile.y + tile.height / 2); await page.mouse.down();
    await page.clock.fastForward(30000); assert.equal(await open(), 'left'); await page.mouse.up();
    await page.clock.fastForward(9500); assert.equal(await open(), 'left'); checks.push('scroll resets idle and held pointer pauses with a fresh interval');
    await handle('bottom').click(); await tick(250);
    await page.locator('#cr-mm-toolbar').dispatchEvent('wheel');
    await page.clock.fastForward(9500); assert.equal(await open(), 'bottom'); await tick(1000);
    assert.equal(await page.locator('[data-cr-panel-state="open"]').count(), 0); checks.push('ten-second idle close');
    await handle('bottom').click(); await tick(220); await page.locator('[data-cr-mm-assign-truck]').fill('5');
    await page.clock.fastForward(30000); assert.equal(await open(), 'bottom');
    const before = await page.locator('[data-cr-mm-assign-truck]').inputValue();
    await page.evaluate(() => { window.beforeSearch=document.querySelector('[data-cr-mm-assign-truck]');const b=document.querySelector('.dispatcher-board');const copy=b.cloneNode(true);copy.querySelectorAll('[data-drag-bound],[data-dispatcher-drop-bound]').forEach(n=>{n.removeAttribute('data-drag-bound');n.removeAttribute('data-dispatcher-drop-bound')});b.replaceWith(copy);fixtureBind(); });
    await tick(300);
    assert.equal(await page.evaluate(() => document.activeElement===beforeSearch && document.querySelector('[data-cr-mm-assign-truck]')===beforeSearch), true);
    assert.equal(await open(), 'bottom'); assert.equal(await page.locator('[data-cr-mm-assign-truck]').inputValue(), before);
    assert.equal(await page.locator('.cr-mm-panel-backdrop').count(), 0); checks.push('focused search survives a background board fragment');
    await verifyKeyboard(1333, 800, 480);
    await page.setViewportSize({width:1333,height:480}); await tick(250); await page.clock.fastForward(15000);
    assert.equal(await open(), 'bottom');
    await page.locator('[data-cr-mm-assign-truck]').fill('58');
    await page.locator('[data-cr-mm-assign-submit]').click(); await tick(250);
    assert.equal(await open(), 'bottom');
    await page.setViewportSize({width:1333,height:800});
    await page.waitForFunction(() => document.documentElement.style.getPropertyValue('--cr-panel-keyboard-inset') === '0px');
    await tick(450);
    assert.equal(await open(), 'right');
    const found = page.locator('.dispatcher-right [data-equipment-id="1"].cr-mm-truck-hit');
    await found.waitFor();
    assert.equal(await page.locator('[data-cr-mm-assign-truck]').inputValue(), '58');
    await page.locator('.cr-mm-panel-handle[data-cr-panel-side="bottom"]').tap(); await tick(450);
    assert.equal(await page.locator('.cr-mm-truck-hit').count(), 0);
    assert.equal(await page.locator('[data-cr-mm-assign-truck]').inputValue(), '');
    checks.push('Find waits for the keyboard to hide, reveals the garage and clears the highlight at the next tap');
    await page.locator('[data-cr-mm-assign-truck]').fill(before);
    await handle('left').click(); await tick(250); assert.equal(await open(), 'left'); assert.equal(await page.locator('[data-cr-mm-assign-truck]').inputValue(), before);
    await handle('bottom').click(); await tick(250); await page.locator('[data-cr-mm-assign-truck]').focus();
    await handle('bottom').click(); await tick(250);
    assert.equal(await page.locator('[data-cr-panel-state="open"]').count(), 0); assert.equal(await page.locator('[data-cr-mm-assign-truck]').inputValue(), before); checks.push('manual switch and explicit close finish input without losing query');
    await handle('left').click();await tick(450);
    const countBefore=await page.evaluate(()=>fixtureDetails);await page.locator('.complex-truck-tile[data-equipment-id="91"]').click();
    assert.equal(await page.evaluate(()=>fixtureDetails),countBefore+1);assert.equal(await open(),'left');
    checks.push('ordinary field clicks reach the existing detail handler while a garage stays open');
    await handle('right').click(); await tick(250);
    const beforeGarageDetails=await page.evaluate(()=>fixtureDetails);
    await page.locator('.dispatcher-right [data-garage-item]').click(); assert.equal(await page.evaluate(() => fixtureDetails), beforeGarageDetails+1);
    await handle('bottom').click(); await tick(250);
    const destination=page.locator('[data-cr-mm-assign-excavator]');
    await destination.selectOption('2');
    await page.locator('[data-cr-mm-assign-truck]').fill('58');
    await page.locator('[data-cr-mm-assign-submit]').click(); await tick(450);
    assert.equal(await page.locator('[data-cr-panel-state="open"]').count(), 0);
    if (process.env.COPPER_PLACEMENT_SERVER_ROOT) {
      assert(await page.evaluate(() => (window.fixtureDirectPlacements || 0) > 0),
        'the live tablet passed its swipe directly to the shared placement command');
      checks.push('direct tablet placement through the same command as mouse drag');
    }
    const posts = await page.evaluate(() => fixturePosts); assert.equal(posts.length, 1); assert.equal(posts[0].url, '/mining-master/tablet/dispatcher/control/truck/assign/'); assert.equal(posts[0].payload.expected_assignment_state_id, 10);
    checks.push('the number form sends one assignment through the existing DnD contract and closes');
    await handle('top').click(); await tick(250); await page.locator('#fixture-dialog').click();
    await page.clock.fastForward(30000); assert.equal(await open(), 'top');
    await page.locator('#fixture-dialog-close').click(); await page.clock.fastForward(9500); assert.equal(await open(), 'top'); await tick(750);
    assert.equal(await page.locator('[data-cr-panel-state="open"]').count(), 0); checks.push('modal pause resumes with full interval');
    await handle('left').click(); await tick(250);
    await page.evaluate(() => { const b=document.querySelector('.dispatcher-board');const copy=b.cloneNode(true);copy.querySelectorAll('[data-drag-bound],[data-dispatcher-drop-bound]').forEach(n=>{n.removeAttribute('data-drag-bound');n.removeAttribute('data-dispatcher-drop-bound')});b.replaceWith(copy);fixtureBind(); });
    await tick(300); assert.equal(await page.locator('.cr-mm-panel-handle').count(), 4); assert.equal(await page.locator('[data-cr-panel-state="open"]').count(), 0);
    await page.evaluate(() => { document.body.dataset.appShellVersion='unknown'; }); await tick(100);
    assert.equal(await page.locator('.cr-mm-panel-handle').count(), 0); assert.equal(await page.locator('[data-cr-panel]').count(), 0);
    await page.evaluate(() => { document.body.dataset.appShellVersion='mining-master-mobile-shell-v165'; }); await tick(300);
    assert.equal(await page.locator('.cr-mm-panel-handle').count(), 4); await page.clock.fastForward(30000);
    assert.equal(await page.locator('[data-cr-panel-state="open"]').count(), 0); checks.push('fragment replacement and unknown-shell cleanup with no late timers');
    await page.setViewportSize({width:1024,height:600});await tick(350);
    assert.equal(await page.locator('.dispatcher-canvas').getAttribute('data-dispatcher-canvas'),'on');
    const narrowColumns=await page.evaluate(()=>['left','right'].map(side=>{const panel=document.querySelector('.dispatcher-'+side),grid=panel.querySelector('.dispatcher-excavators,.dispatcher-trucks'),first=grid.querySelector('[data-garage-item]'),copy=first.cloneNode(true);copy.removeAttribute('id');grid.appendChild(copy);const a=first.getBoundingClientRect(),b=copy.getBoundingClientRect();copy.remove();return Math.abs(a.x-b.x)<.01&&b.y>a.y&&grid.scrollWidth<=grid.clientWidth+1&&getComputedStyle(grid).overflowY==='auto';}));
    assert.deepEqual(narrowColumns,[true,true]);checks.push('phone CSS cannot turn either garage into a horizontal row');
    await handle('bottom').click(); await tick(300); await page.locator('[data-cr-mm-assign-truck]').fill('5');
    await verifyKeyboard(1024, 600, 360);
    await handle('bottom').click(); await tick(300);
    await page.evaluate(()=>{document.body.dataset.appShellVersion='unknown';});await tick(200);
    assert.equal(await page.locator('.dispatcher-canvas').getAttribute('data-dispatcher-canvas'),'off');
    assert.equal(await page.locator('html.cr-mm-panels').count(),0);
    assert.equal(await page.evaluate(()=>document.documentElement.style.getPropertyValue('--cr-panel-canvas-w')),'');
    assert.equal(await page.evaluate(()=>document.documentElement.style.getPropertyValue('--cr-panel-keyboard-inset')),'');
    assert.equal(await page.evaluate(()=>document.documentElement.style.getPropertyValue('--cr-panel-toolbar-inset')),'');
    checks.push('unknown shell restores the real narrow-screen canvas mode after adapter teardown');
    assert.deepEqual(errors, []); assert.deepEqual(requests, []);
  } catch (error) { process.exitCode = 1; checks.push({ failure: error.stack }); }
  finally { fs.writeFileSync(path.join(output, 'panels-results.json'), JSON.stringify({ checks, keyboardCases, errors, requests }, null, 2)); console.log(JSON.stringify({ checks, errors, requests }, null, 2)); await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
