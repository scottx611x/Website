// /photography detail view in curate mode edits the PHOTO: its sheet shows
// the same title/species/location/date/tags as the grid card, saves to
// /photography/edit (never a bird endpoint), and the card picks up the edit.
// Every POST is intercepted in the browser, so nothing is written anywhere.
//   docs/revamp/probes/run.sh pgcurate      (server needs BIRDS_CURATE=1)
const {chromium} = require(process.env.SP + '/node_modules/playwright-core');
const fs = require('fs');
const dir = process.env.HOME + '/Library/Caches/ms-playwright';
const shell = fs.readdirSync(dir).filter(d => d.startsWith('chromium_headless_shell-')).sort().pop();
const EXE = `${dir}/${shell}/chrome-headless-shell-mac-arm64/chrome-headless-shell`;
const BASE = process.env.PROBE_SERVER || 'http://127.0.0.1:5055';
const OUT = process.env.OUT || '/tmp';

(async () => {
  const b = await chromium.launch({ executablePath: EXE });
  const ctx = await b.newContext({ viewport: { width: 1440, height: 900 } });
  await ctx.addCookies([{ name: 'curate', value: '1', url: BASE }]);
  const p = await ctx.newPage();
  const errs = []; p.on('pageerror', e => errs.push(e.message));
  const posts = [], blocked = [];
  let store = null;
  await p.route('**/*', route => {
    const rq = route.request();
    if (rq.method() !== 'POST') return route.continue();
    const url = new URL(rq.url()).pathname, body = rq.postDataJSON();
    posts.push({ url, body });
    if (url === '/photography/edit') {
      Object.assign(store, body);
      return route.fulfill({ json: { ok: true, photo: Object.assign({}, store) } });
    }
    blocked.push(url);
    return route.fulfill({ status: 500, body: 'blocked by probe' });
  });
  await p.goto(BASE + '/photography?sort=newest', { waitUntil: 'load' });
  const card = await p.evaluate(() => {
    const c = document.querySelector('#pg-grid .shot');
    const f = [...c.querySelectorAll('.pe-field')].map(i => i.value);
    return { id: c.dataset.id, title: f[0], species: f[1], location: f[2], date: f[3],
             tags: f[4].split(',').map(t => t.trim()).filter(Boolean),
             hidden: c.classList.contains('pg-hidden') };
  });
  store = Object.assign({}, card);
  // The other direction: an edit on the gallery card must reach the sheet.
  const LOC = 'Probe Field';
  await p.fill('#pg-grid .shot >> nth=0 >> .pe-field >> nth=2', LOC);
  await p.press('#pg-grid .shot >> nth=0 >> .pe-field >> nth=2', 'Tab');
  await p.waitForTimeout(500);
  card.location = LOC;
  await p.click('#pg-grid .shot img');
  await p.waitForSelector('#bf-over.open', { timeout: 15000 });
  await p.click('#bf-ocurate');
  await p.waitForTimeout(400);
  const sheet = () => p.evaluate(() => {
    const f = [...document.querySelectorAll('#bf-sheet-body .cur-field, #bf-sheet-body input[type=date]')];
    const hide = document.querySelector('#bf-sheet-body .cur-hide');
    return { vals: f.map(i => i.value), n: f.length,
             hidden: hide && hide.getAttribute('aria-pressed') === 'true',
             which: document.getElementById('bf-cwhich').textContent,
             birdOnly: !!document.querySelector('#bf-sheet-body .cur-reid, #bf-sheet-body .cur-area, #bf-sheet-body .cur-star') };
  });
  const before = await sheet();
  const NEW = card.title + ' (probe)';
  await p.fill('#bf-sheet-body .cur-field >> nth=0', NEW);
  await p.press('#bf-sheet-body .cur-field >> nth=0', 'Tab');
  await p.waitForTimeout(500);
  await p.click('#bf-sheet-body .cur-hide');
  await p.waitForTimeout(500);
  const after = await sheet();
  const cardAfter = await p.evaluate(id => {
    const c = document.querySelector(`#pg-grid .shot[data-id="${id}"]`);
    return { title: c.querySelector('.pe-field').value, hidden: c.classList.contains('pg-hidden'),
             caption: document.getElementById('bf-ocount').textContent };
  }, card.id);
  await p.screenshot({ path: OUT + '/pgcurate.png' });
  // order in the sheet: title, species, location, date, tags
  const want = [card.title, card.species, card.location, card.date, card.tags.join(', ')];
  const r = {
    card, before, after, cardAfter, posts, blocked, errs,
    sheetMatchesCard: JSON.stringify(before.vals) === JSON.stringify(want) && before.hidden === card.hidden,
    noBirdControls: !before.birdOnly,
    savedToPhotoStore: posts.length === 3 && posts.every(x => x.url === '/photography/edit' && x.body.id === card.id),
    cardFollowed: cardAfter.title === NEW && cardAfter.hidden === !card.hidden,
    sheetFollowed: after.vals[0] === NEW && after.hidden === !card.hidden,
  };
  r.ok = r.sheetMatchesCard && r.noBirdControls && r.savedToPhotoStore && !blocked.length
      && r.cardFollowed && r.sheetFollowed && !errs.length;
  console.log(JSON.stringify(r, null, 1));
  await b.close();
  process.exit(r.ok ? 0 : 1);
})();
