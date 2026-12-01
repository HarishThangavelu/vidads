// Shared by quick ads (/) and story ads (/story):
// website link -> ad details auto-filled (all editable), product picker for homepages, picking images.
// Kit.init({ max: 5, packshot: false, badge: true }) once; Kit.append(formData) on submit.
const Kit = (() => {
  const $ = s => document.querySelector(s);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let kit = null, picked = [], pack = null, o = {}, busy = false;
  let q = '', page = 0;                       // product picker: search text, page number
  const PER = 24;

  const css = `
  #kit { grid-column:1/-1; border:1px dashed var(--line); border-radius:10px; padding:14px; display:grid; gap:12px; }
  #kit .notes { font-size:13px; color:var(--muted); }
  #kit .sel { display:flex; gap:10px; align-items:baseline; flex-wrap:wrap; }
  #kit .sel b { color:var(--text); } #kit .price { color:var(--accent); font-weight:700; }
  #kit .was { text-decoration:line-through; color:var(--muted); font-size:13px; }
  #kit .off { background:var(--accent); color:#1a1300; border-radius:6px; padding:1px 6px; font-size:12px; font-weight:700; }
  #kit a.link { color:var(--accent); cursor:pointer; font-size:14px; }
  #kit .prods { display:grid; gap:10px; grid-template-columns:repeat(auto-fill,minmax(140px,1fr)); max-height:520px; overflow:auto; padding-right:4px; }
  #kit .prod { background:#0c0e12; border:2px solid var(--line); border-radius:10px; padding:6px; cursor:pointer; text-align:left;
               color:var(--text); font:inherit; font-size:13px; display:grid; gap:4px; align-content:start; }
  #kit .prod:hover { border-color:var(--accent); }
  #kit .prod .ph { width:100%; aspect-ratio:1; background:#fff; border-radius:6px; overflow:hidden; display:flex; align-items:center; justify-content:center; color:#888; }
  #kit .prod img { width:100%; height:100%; object-fit:contain; }
  #kit .prod .nm { line-height:1.3; max-height:3.9em; overflow:hidden; }
  #kit .pics { display:flex; gap:10px; flex-wrap:wrap; }
  #kit .pic { position:relative; width:104px; }
  #kit .pic button.im { background:#fff; padding:3px; border:3px solid transparent; border-radius:10px; width:104px; height:104px; cursor:pointer; }
  #kit .pic.on button.im { border-color:var(--accent); }
  #kit .pic img { width:100%; height:100%; object-fit:contain; display:block; }
  #kit .pic .no { position:absolute; top:4px; left:4px; background:var(--accent); color:#1a1300; border-radius:50%; width:22px; height:22px;
                  font-size:12px; font-weight:700; display:flex; align-items:center; justify-content:center; }
  #kit .pic .star { position:absolute; top:4px; right:6px; font-size:18px; cursor:pointer; color:#bbb; text-shadow:0 0 3px #000; }
  #kit .pic.pack .star { color:var(--accent); }
  #kit .pic .tag { font-size:11px; color:var(--muted); text-align:center; }
  #kit .find { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  #kit .find input { flex:1 1 220px; min-width:0; }
  #kit .pager { display:flex; gap:10px; align-items:center; justify-content:center; font-size:14px; color:var(--muted); }
  #kit .pager button { background:#0c0e12; color:var(--text); border:1px solid var(--line); border-radius:8px; padding:6px 12px; font-size:14px; font-weight:600; }
  #kit .pager button:disabled { opacity:.35; cursor:default; }
  .perm { flex-direction:row !important; align-items:flex-start; gap:8px !important; font-size:13px !important; }
  .perm input { margin-top:3px; }
  fieldset.details { border:1px solid var(--line); border-radius:10px; padding:14px; display:grid; gap:12px;
                     grid-template-columns:repeat(auto-fit,minmax(200px,1fr)); margin:0; }
  fieldset.details legend { color:var(--muted); font-size:14px; padding:0 6px; }
  .sws { display:flex; gap:4px; min-height:22px; }
  .sws span { width:22px; height:22px; border-radius:50%; border:2px solid var(--line); }
  #logoprev img { height:40px; max-width:140px; object-fit:contain; background:#fff; border-radius:6px; padding:3px; }`;
  document.head.insertAdjacentHTML('beforeend', `<style>${css}</style>`);

  async function api(url, opts = {}) {
    const r = await fetch(url, opts);
    let j = null; try { j = await r.json(); } catch {}
    if (!r.ok) throw new Error(j && typeof j.detail === 'string' ? j.detail : `Error ${r.status}`);
    return j;
  }
  const post = (url, body) => api(url, { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body) });
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  // website reads run in the server's one work queue (never at the same time as a video render): poll the task
  async function task(start, say) {
    const { task_id } = await start;
    for (;;) {
      const t = await api(`/api/brandkit/task/${task_id}`);
      if (t.status === 'done') return t.result;
      if (t.status === 'error') throw new Error(t.error);
      say(t.status === 'queued' ? `Waiting: the server is busy with ${t.waiting_for}. Reading starts right after…` : null);
      await sleep(1500);
    }
  }
  const field = n => document.querySelector(`[name=${n}]`);

  // fill a field if it is empty or still holds what we filled in before (never overwrite what the user typed)
  function setAuto(name, value) {
    const el = field(name); if (!el) return;
    if (el.value.trim() && el.dataset.auto !== '1') return;
    el.value = value || ''; el.dataset.auto = value ? '1' : '';
  }
  document.addEventListener('input', e => { if (e.target.dataset && e.target.dataset.auto) e.target.dataset.auto = ''; swatches(); });

  function fill() {
    const s = kit.selected || {};
    setAuto('company', kit.company);
    setAuto('product_name', s.name);
    if (s.regular_price_text) { setAuto('price', s.regular_price_text); setAuto('sale_price', s.price_text); }
    else { setAuto('price', s.price_text); setAuto('sale_price', ''); }
    setAuto('offer', kit.offer);
    setAuto('slogan', kit.slogan);
    setAuto('colors', (kit.colors || []).join(', '));
    if (o.badge) setAuto('badge', s.discount ? `-${s.discount}%` : '');
    const b = field('brand');
    if (b && !b.value.trim() && kit.company) { b.value = kit.company.toLowerCase(); b.dispatchEvent(new Event('change')); }
    swatches(); logoPreview();
  }

  function swatches() {
    const box = $('#sws'), el = field('colors'); if (!box || !el) return;
    box.innerHTML = el.value.split(/[\s,;]+/).filter(c => /^#[0-9a-f]{3}([0-9a-f]{3})?$/i.test(c)).slice(0, 3)
      .map(c => `<span style="background:${esc(c)}" title="${esc(c)}"></span>`).join('');
  }
  function logoPreview() {
    const box = $('#logoprev'); if (!box) return;
    box.innerHTML = kit && kit.logo_url ? `<img src="${esc(kit.logo_url)}" alt="logo"> <span class="hint">from the website: upload a file to replace it</span>` : '';
  }

  function defaultPicks() {
    const prod = kit.images.filter(im => im.kind === 'product').map(im => im.file);
    const all = prod.length ? prod : kit.images.map(im => im.file);
    picked = all.slice(0, o.max); pack = picked[0] || null;
  }

  function priceHtml(p) {
    return `${p.price_text ? `<span class="price">${esc(p.price_text)}</span>` : ''}
      ${p.regular_price_text ? `<span class="was">${esc(p.regular_price_text)}</span>` : ''}
      ${p.discount ? `<span class="off">-${p.discount}%</span>` : ''}`;
  }

  function render() {
    const box = $('#kit'); box.hidden = false;
    if (!kit) return;
    const notes = (kit.notes || []).map(n => `<div>${esc(n)}</div>`).join('');
    let h = notes ? `<div class="notes">${notes}</div>` : '';
    const choosing = kit.products.length && kit.selected_index == null && !kit.selected;
    if (choosing) {
      h += `<div class="sel"><b>Pick the product for this ad</b> <span class="hint">${kit.products.length} found${kit.images.length ? ' · or use the website pictures below' : ''}</span></div>
        <div class="find"><input type="search" id="kitq" placeholder="Search products…" value="${esc(q)}" autocomplete="off">
          <span class="hint" id="kitcount"></span></div>
        <div class="prods" id="kitprods"></div><div class="pager" id="kitpager"></div>`;
    } else if (kit.selected) {
      h += `<div class="sel"><b>${esc(kit.selected.name || 'Product')}</b> ${priceHtml(kit.selected)}
        ${kit.products.length ? '<a class="link" data-a="choose">choose another product</a>' : ''}</div>`;
    }
    if (kit.images.length) {
      const lim = o.max < 12 ? ` (up to ${o.max})` : '';
      h += `<span class="hint">Click pictures to use them${lim}; the number is the order.${o.packshot ? ' ★ marks the <b>packshot</b>: the main product image for product shots and the end card.' : ''}</span>
        <div class="pics">${kit.images.map(im => {
          const n = picked.indexOf(im.file);
          return `<div class="pic ${n >= 0 ? 'on' : ''} ${o.packshot && im.file === pack ? 'pack' : ''}" data-file="${esc(im.file)}">
            <button type="button" class="im" title="${esc(im.alt || '')}"><img src="${esc(im.url)}" alt="${esc(im.alt || '')}"></button>
            ${n >= 0 ? `<span class="no">${n + 1}</span>` : ''}
            ${o.packshot ? '<span class="star" title="Use as packshot">★</span>' : ''}
            <div class="tag">${im.kind === 'site' ? 'website' : 'product'}</div></div>`; }).join('')}</div>
        <span class="hint">${picked.length} of ${kit.images.length} picked.</span>`;
    } else if (!choosing) {
      h += '<span class="err">No pictures found on that website: please upload photos.</span>';
    }
    box.innerHTML = h;
    if (choosing) {
      renderProducts();
      box.querySelector('#kitq').addEventListener('input', e => { q = e.target.value; page = 0; renderProducts(); });
    }
    const ch = box.querySelector('[data-a=choose]');
    if (ch) ch.addEventListener('click', () => { kit.selected = null; kit.selected_index = null; render(); });
    box.querySelectorAll('.pic').forEach(el => {
      const f = el.dataset.file;
      el.querySelector('.im').addEventListener('click', () => {
        const i = picked.indexOf(f);
        if (i >= 0) { picked.splice(i, 1); if (pack === f) pack = picked[0] || null; }
        else if (picked.length >= o.max) { alert(`You can pick up to ${o.max} pictures.`); return; }
        else { picked.push(f); if (!pack) pack = f; }
        render();
      });
      const st = el.querySelector('.star');
      if (st) st.addEventListener('click', () => {
        if (!picked.includes(f)) { if (picked.length >= o.max) return; picked.push(f); }
        pack = f; render();
      });
    });
  }

  const norm = s => (s || '').toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, '');

  // only the grid and the pager are redrawn while searching, so the search box keeps its focus
  function renderProducts() {
    const words = norm(q).split(/\s+/).filter(Boolean);
    const list = kit.products.filter(p => words.every(w => norm(p.name).includes(w)));
    const pages = Math.max(1, Math.ceil(list.length / PER));
    page = Math.min(page, pages - 1);
    const shown = list.slice(page * PER, page * PER + PER);
    $('#kitcount').textContent = words.length ? `${list.length} of ${kit.products.length} match` : '';
    $('#kitprods').innerHTML = shown.length ? shown.map(p => `<button type="button" class="prod" data-i="${p.i}">
        <div class="ph">${p.thumb_url ? `<img src="${esc(p.thumb_url)}" alt="" loading="lazy">` : 'no picture'}</div>
        <div class="nm">${esc(p.name)}</div><div>${priceHtml(p)}</div></button>`).join('')
      : '<span class="hint">No product matches that search.</span>';
    $('#kitpager').innerHTML = pages > 1 ? `<button type="button" data-p="-1" ${page === 0 ? 'disabled' : ''}>‹ Back</button>
        <span>Page ${page + 1} of ${pages}</span>
        <button type="button" data-p="1" ${page >= pages - 1 ? 'disabled' : ''}>Next ›</button>` : '';
    $('#kitprods').querySelectorAll('.prod').forEach(b => b.addEventListener('click', () => pick(+b.dataset.i)));
    $('#kitpager').querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
      page += +b.dataset.p; renderProducts(); $('#kitq').scrollIntoView({ block:'nearest', behavior:'smooth' }); }));
  }

  async function load() {
    const url = $('#url').value.trim(); if (!url) { $('#url').focus(); return; }
    if (busy) return; busy = true;
    const btn = $('#load'); btn.disabled = true; btn.textContent = 'Loading…';
    $('#kit').hidden = false;
    const reading = '<span class="hint">Reading the website: products, prices, logo, colours, current offer (up to a minute)…</span>';
    $('#kit').innerHTML = reading;
    try {
      const b = field('brand'), perm = $('#perm');
      kit = await task(post('/api/brandkit', { url, brand: (b && b.value.trim()) || null, permission: !!(perm && perm.checked) }),
                       msg => { $('#kit').innerHTML = msg ? `<span class="hint">${esc(msg)}</span>` : reading; });
      q = ''; page = 0;
      defaultPicks(); fill(); render();
    } catch (e) { kit = null; picked = []; pack = null; $('#kit').innerHTML = `<span class="err">${esc(e.message)}</span>`; }
    finally { btn.disabled = false; btn.textContent = 'Load'; busy = false; }
  }

  async function pick(i) {
    if (busy) return; busy = true;
    const prev = kit;
    const loading = `<span class="hint">Loading the pictures of “${esc(kit.products[i].name)}”…</span>`;
    $('#kit').innerHTML = loading;
    try {
      kit = await task(post(`/api/brandkit/${kit.kit_id}/pick`, { index: i }),
                       msg => { $('#kit').innerHTML = msg ? `<span class="hint">${esc(msg)}</span>` : loading; });
      defaultPicks(); fill();
    }
    catch (e) { kit = prev; alert(e.message); }
    finally { busy = false; render(); }
  }

  return {
    init(opts) {
      o = Object.assign({ max: 5, packshot: false, badge: false }, opts);
      $('#load').addEventListener('click', load);
      $('#url').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); load(); } });
      $('#url').addEventListener('input', () => { if (!$('#url').value.trim()) { kit = null; picked = []; pack = null; $('#kit').hidden = true; logoPreview(); } });
      swatches();
    },
    count: () => picked.length,
    append(fd) {
      if (!kit) return;
      fd.append('kit_id', kit.kit_id);
      fd.append('kit_images', picked.join(','));
      if (o.packshot && pack && picked.includes(pack)) fd.append('packshot', pack);
    },
  };
})();
