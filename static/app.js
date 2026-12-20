/* BrickID stage 1 -- front end.
   The camera is a capture tool, not an oracle: capture, then pick the match
   from the searchable gallery.  Confirming a piece grows the pile and re-runs
   the peeling engine, so the candidate set list narrows as you go. */

const $ = (s) => document.querySelector(s);
const el = (t, cls, txt) => {
  const n = document.createElement(t);
  if (cls) n.className = cls;
  if (txt !== undefined) n.textContent = txt;
  return n;
};
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

let COLORS = [];        // id -> name, from the color dropdown we build
let picked = null;      // {part, name}
let stream = null;

/* ------------------------------------------------------------------ status */
async function refreshMe() {
  try {
    const r = await fetch('/api/me');
    if (r.status === 401) { location.href = '/login'; return; }
    const d = await r.json();
    const who = $('#who');
    if (!who) return;
    who.textContent = '';
    const b = document.createElement('b');
    b.textContent = d.user.username;
    who.appendChild(b);
    const out = document.createElement('button');
    out.textContent = 'Sign out';
    out.onclick = async () => {
      await fetch('/api/logout', { method: 'POST', body: '{}' });
      location.href = '/login';
    };
    who.appendChild(out);
  } catch (e) { /* non-fatal */ }
}

async function refreshStatus() {
  const r = await fetch('/api/status').then(r => r.json());
  $('#status').textContent =
    `${r.sets.toLocaleString()} sets · ${r.parts.toLocaleString()} parts · ` +
    `engine ${r.load_seconds}s`;
}

/* ------------------------------------------------------------------ settings */
async function refreshSettings() {
  const box = $('#settings');
  if (!box) return;
  let r;
  try {
    const resp = await fetch('/api/settings');
    if (resp.status === 403 || resp.status === 401) { box.hidden = true; return; }
    r = await resp.json();
  } catch (e) { box.hidden = true; return; }
  box.hidden = false;                       // admins only reach this point
  const st = $('#key-state');
  if (r.rebrickable_api_key_set) {
    st.textContent = 'Key saved' +
      (r.rebrickable_api_key_hint ? ` (${r.rebrickable_api_key_hint})` : '') +
      ' — parts without a render or element photo will fall back to it.';
  } else {
    st.textContent = 'No key set — images come from keyless renders and element photos.';
  }
}

async function saveKey() {
  const inp = $('#rb-key');
  const btn = $('#btn-save-key');
  btn.disabled = true;
  try {
    const r = await fetch('/api/settings', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ rebrickable_api_key: inp.value.trim() }),
    }).then(r => r.json());
    if (r.error) { $('#key-state').textContent = 'Could not save: ' + r.error; return; }
    inp.value = '';
    await refreshSettings();
  } catch (e) {
    $('#key-state').textContent = 'Save failed: ' + e.message;
  } finally {
    btn.disabled = false;
  }
}

/* ------------------------------------------------------------------ camera */
function noCamera(message) {
  $('#cam-hint').textContent =
    'Camera unavailable: ' + message + ' — use Upload (works on plain HTTP).';
}

async function openCamera() {
  // navigator.mediaDevices is undefined on plain HTTP except on localhost,
  // because getUserMedia is a secure-context-only API.  Check before touching it.
  if (!window.isSecureContext) {
    noCamera('this page is not a secure context (HTTP on a LAN address)');
    return;
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    noCamera('this browser exposes no mediaDevices API');
    return;
  }
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: 'environment', width: { ideal: 1280 } },
      audio: false,
    });
    const v = $('#video');
    v.srcObject = stream;
    v.hidden = false;
    $('#shot').hidden = true;
    $('#btn-snap').disabled = false;
    $('#btn-cam').hidden = true;
    $('#btn-retake').hidden = true;
    $('#cam-hint').textContent =
      'Hold one piece in the frame, then Capture.';
  } catch (e) {
    stream = null;
    noCamera(e.message);
  }
}

function capture() {
  const v = $('#video');
  const c = $('#canvas');
  c.width = v.videoWidth || 640;
  c.height = v.videoHeight || 480;
  c.getContext('2d').drawImage(v, 0, 0, c.width, c.height);
  const shot = $('#shot');
  shot.src = c.toDataURL('image/jpeg', 0.82);
  shot.hidden = false;
  v.hidden = true;
  $('#btn-snap').disabled = true;
  $('#btn-retake').hidden = false;
  $('#suggest-row').hidden = false;
  $('#cam-hint').textContent =
    'Photo captured — matching it against the catalogue…';
  // Detection runs automatically on capture: no second click required.
  doSuggest();
}

function retake() {
  $('#shot').hidden = true;
  $('#video').hidden = false;
  $('#btn-snap').disabled = false;
  $('#btn-retake').hidden = true;
  $('#suggest').innerHTML = '';
  $('#cam-hint').textContent = 'Hold one piece in the frame, then Capture.';
}

function onUpload(e) {
  const f = e.target.files && e.target.files[0];
  if (!f) return;
  const shot = $('#shot');
  shot.src = URL.createObjectURL(f);
  shot.hidden = false;
  $('#video').hidden = true;
  $('#btn-retake').hidden = false;
  $('#suggest-row').hidden = false;
  $('#cam-hint').textContent =
    'Photo loaded — matching it against the catalogue…';
  // Upload runs the same automatic detection as capture.
  let fired = false;
  const run = () => { if (!fired) { fired = true; doSuggest(); } };
  shot.onload = run;
  // A cached blob: URL can be already-complete, in which case onload may not
  // fire -- kick it once explicitly.
  if (shot.complete) setTimeout(run, 0);
}

/* ------------------------------------------------------------------ search */
let searchTimer = null;
async function doSearch() {
  const q = $('#q').value.trim();
  const color = $('#color').value;
  const results = $('#results');
  if (!q) { results.innerHTML = ''; return; }
  results.innerHTML = '<div class="empty">searching…</div>';
  try {
    const url = `/api/search?q=${encodeURIComponent(q)}&limit=48` +
      (color ? `&color=${encodeURIComponent(color)}` : '');
    const r = await fetch(url).then(r => r.json());
    if (!r.hits.length) {
      results.innerHTML = '<div class="empty">no parts matched</div>';
      return;
    }
    results.innerHTML = '';
    for (const h of r.hits) {
      const d = el('div', 'result');
      if (h.kind === 'minifig') d.classList.add('minifig');
      // an element search knows the colour: show it on the tile
      const sub = h.element
        ? `<div class="pn el">element ${esc(h.element)}</div>` : '';
      d.innerHTML =
        `<img loading="eager" src="${esc(h.thumb)}" onerror="this.classList.add('noimg')">` +
        `<div class="pn">${esc(h.part)}</div>` +
        `<div class="nm" title="${esc(h.name)}">${esc(h.name)}</div>` + sub;
      d.onclick = () => pick(h.part, h.name, h.color);
      results.appendChild(d);
    }
  } catch (e) {
    results.innerHTML = `<div class="empty">search failed: ${esc(e.message)}</div>`;
  }
}

/* ------------------------------------------------------------------ suggest */
async function doSuggest() {
  const shot = $('#shot');
  const out = $('#suggest');
  if (!shot.src) { out.innerHTML = '<div class="empty">No photo yet — capture or upload one.</div>'; return; }
  // The shot may be a blob: URL from an upload; convert to a data URL so the
  // server can read it.
  let dataUrl = shot.src;
  if (!dataUrl.startsWith('data:')) {
    const c = document.createElement('canvas');
    c.width = shot.naturalWidth || shot.width;
    c.height = shot.naturalHeight || shot.height;
    c.getContext('2d').drawImage(shot, 0, 0);
    dataUrl = c.toDataURL('image/jpeg', 0.85);
  }
  const btn = $('#btn-suggest');
  btn.disabled = true;
  out.innerHTML = '<div class="empty">comparing photo against catalogue…</div>';
  try {
    const resp = await fetch('/api/recognise', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ image: dataUrl, colour: $('#color').value || null }),
    });
    // A proxy timeout or a post-logout redirect answers with an HTML page, so
    // r.json() used to throw "Unexpected token '<'".  Say what actually
    // happened instead of surfacing a parser message.
    const ctype = resp.headers.get('Content-Type') || '';
    const raw = await resp.text();
    if (!ctype.includes('application/json')) {
      if (resp.status === 401) {
        out.innerHTML = '<div class="empty">Session expired — sign in again, then retry.</div>';
      } else if (resp.status === 502 || resp.status === 504 || resp.status === 503) {
        out.innerHTML = '<div class="empty">Detection timed out at the proxy. Retry — the ' +
          'render cache now keeps progress between attempts.</div>';
      } else {
        out.innerHTML = '<div class="empty">Detection failed (HTTP ' + resp.status +
          ') — the server returned a non-JSON reply.</div>';
      }
      return;
    }
    const r = JSON.parse(raw);
    if (r.error) { out.innerHTML = `<div class="empty">${esc(r.error)}</div>`; return; }
    if (!r.hits || !r.hits.length) {
      out.innerHTML = '<div class="empty">No suggestions — try a colour filter, or search by name.</div>';
      return;
    }
    out.innerHTML = '';
    const head = el('div', 'suggest-head');
    let sub = `Suggestions (compared against ${r.pool} parts`;
    if (r.colour) sub += `, colour ${r.colour}`;
    else if (r.detected_colour_name) sub += `, photo looks ${r.detected_colour_name}`;
    sub += ') — tap the right one:';
    head.textContent = sub;
    out.appendChild(head);
    // The scores are CLIP cosine similarity, not probabilities.  Showing a
    // bare "0.771" invited people to read it as 77% confident when the
    // runner-up is typically within 0.01 -- say so, once, in the header.
    if (r.score_note) {
      const note = el('div', 'suggest-note');
      note.textContent = r.score_note;
      out.appendChild(note);
    }
    for (const h of r.hits) {
      const d = el('div', 'result');
      // Prefer the colour-matched render; fall back to the neutral library
      // render if the CDN has no render in that colour (or it fails to load).
      const src0 = h.thumb || h.thumb_neutral || '';
      d.innerHTML =
        `<img src="${esc(src0)}" onerror="this.classList.add('noimg')">` +
        `<div class="pn">${esc(h.part)}</div>` +
        `<div class="nm" title="${esc(h.name)}">${esc(h.name)}</div>` +
        `<div class="pn score" title="CLIP similarity, not a probability">~${h.score.toFixed(3)}</div>`;
      const im = d.querySelector('img');
      if (im) { im.onerror = () => { im.classList.add('noimg'); if (h.thumb_neutral && im.src.indexOf(h.thumb_neutral) < 0) im.src = h.thumb_neutral; }; }
      d.onclick = () => pick(h.part, h.name);
      out.appendChild(d);
    }
  } catch (e) {
    out.innerHTML = `<div class="empty">suggest failed: ${esc(e.message)}</div>`;
  } finally {
    btn.disabled = false;
  }
}

/* ------------------------------------------------------------------ pick + confirm */
async function pick(part, name, preferColor) {
  picked = { part, name };
  const r = await fetch(`/api/parts/${encodeURIComponent(part)}`).then(r => r.json());
  const box = $('#picked');
  box.hidden = false;
  box.innerHTML = `<h3>${esc(r.name)} <small style="color:var(--dim)">${esc(part)}</small></h3>`;

  // Minifigs are not parts: no colours, no LDraw render, and the number is a
  // catalogue figure number.  They still join the pile (colour = "").
  if (r.kind === 'minifig') {
    const preview = el('img', 'picked-preview');
    preview.alt = r.name;
    preview.src = `/render/${encodeURIComponent(part)}/fig.png`;
    preview.onerror = () => { preview.classList.add('noimg'); };
    box.appendChild(preview);
    box.appendChild(el('div', 'color-row',
      el('span', 'color-name',
        `minifigure — appears in ${r.in_sets.toLocaleString()} sets`)));
    const qtyRow = el('div', 'qty-row');
    const qty = el('input');
    qty.type = 'number'; qty.value = 1; qty.min = 1;
    const add = el('button', 'primary', 'Add to pile');
    add.onclick = async () => {
      add.disabled = true;
      await fetch('/api/confirm', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ part, color: '', qty: Number(qty.value) || 1 }),
      });
      box.hidden = true;
      picked = null;
      await refreshPile();
      await refreshPeel();
    };
    qtyRow.appendChild(qty); qtyRow.appendChild(add);
    box.appendChild(qtyRow);
    return;
  }

  // Live preview of the part in the selected colour.  The render endpoint
  // falls back to the part's default colour when the CDN has no render in
  // the one picked, so the preview is always a real picture.
  const preview = el('img', 'picked-preview');
  preview.alt = r.name;
  preview.src = `/render/${encodeURIComponent(part)}/auto.png`;
  preview.onerror = () => { preview.classList.add('noimg'); };
  box.appendChild(preview);

  const row = el('div', 'color-row');
  row.appendChild(el('span', 'color-name', `exists in ${r.colors.length} colours in ${r.in_sets.toLocaleString()} sets:`));
  let chosen = null;

  const swatches = [];
  function selectColor(cid) {
    chosen = cid;
    swatches.forEach(s => s.classList.toggle('sel', s.dataset.cid === cid));
    preview.style.opacity = 1;
    preview.src = `/render/${encodeURIComponent(part)}/${encodeURIComponent(cid || 'auto')}.png`;
  }

  for (const c of r.colors.slice(0, 40)) {
    const sw = el('span', 'swatch');
    sw.dataset.cid = String(c.color);
    sw.title = `${c.name} (${c.sets} sets)`;
    sw.style.background = colorHex(c.name);
    sw.onclick = () => selectColor(String(c.color));
    row.appendChild(sw);
    swatches.push(sw);
  }
  const sel = el('select');
  sel.innerHTML = '<option value="">pick colour…</option>' +
    r.colors.map(c => `<option value="${esc(c.color)}">${esc(c.name)} (${c.sets})</option>`).join('');
  sel.onchange = () => selectColor(sel.value);
  row.appendChild(sel);

  if (r.colors.length) {
    // An element lookup names the exact colour -- open on it, not the most
    // common one for the part.
    const pre = preferColor && r.colors.some(c => String(c.color) === String(preferColor));
    selectColor(String(pre ? preferColor : r.colors[0].color));
  } else if (preferColor) {
    selectColor(String(preferColor));
  }

  const qtyRow = el('div', 'qty-row');
  const qty = el('input');
  qty.type = 'number'; qty.value = 1; qty.min = 1;
  const add = el('button', 'primary', 'Add to pile');
  add.onclick = async () => {
    if (!chosen) { alert('Pick a colour first'); return; }
    add.disabled = true;
    await fetch('/api/confirm', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ part, color: chosen, qty: Number(qty.value) || 1 }),
    });
    box.hidden = true;
    picked = null;
    await refreshPile();
    await refreshPeel();
  };
  qtyRow.appendChild(el('span', 'color-name', 'quantity'));
  qtyRow.appendChild(qty);
  qtyRow.appendChild(add);

  box.appendChild(row);
  box.appendChild(qtyRow);
  box.appendChild(el('p', 'hint',
    'Colours are the ones this part actually appears in across the catalogue — ' +
    'rarer colours narrow the sets faster.'));
}

function colorHex(name) {
  const map = {
    black: '#1a1a1a', white: '#f2f2f2', red: '#c91a09', blue: '#0055bf',
    yellow: '#f2cd37', green: '#237841', "dark bluish gray": '#6c6e68',
    "light bluish gray": '#a0a5a9', "dark gray": '#57595d', "light gray": '#a0a5a9',
    tan: '#e4cd9e', brown: '#582a12', orange: '#fe8a18', lime: '#bbE90B',
    purple: '#81007b', pink: '#fc97ac', "dark red": '#720e0f',
    "dark blue": '#0a3463', "dark green": '#184632', azure: '#36aebf',
    "trans-clear": '#e8f0f2', "trans-red": '#c91a09', "trans-yellow": '#f5cd2f',
    "trans-blue": '#0f62a8', "trans-black": '#14181c', pearl: '#b8bcc0',
    reddish: '#a8551b', reddish_brown: '#a8551b',
  };
  const k = name.toLowerCase();
  if (map[k]) return map[k];
  for (const [kk, vv] of Object.entries(map)) {
    if (k.includes(kk)) return vv;
  }
  return '#5a6472';
}

/* ------------------------------------------------------------------ pile */
async function refreshPile() {
  const r = await fetch('/api/pile').then(r => r.json());
  $('#pile-count').textContent =
    `${r.count} entr${r.count === 1 ? 'y' : 'ies'} · ${r.distinct} distinct`;
  const box = $('#pile');
  box.innerHTML = '';
  for (const e of r.entries) {
    const chip = el('span', 'chip');
    chip.innerHTML =
      `<img loading="eager" src="${esc(e.thumb)}" onerror="this.classList.add('noimg')">` +
      `<span title="${esc(e.name)}">${esc(e.name.slice(0, 22))} · ${esc(e.color_name)} ×${e.qty}</span>`;
    const x = el('button', '', '×');
    x.title = 'remove';
    x.onclick = async () => {
      await fetch('/api/remove', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ part: e.part, color: e.color }),
      });
      await refreshPile(); await refreshPeel();
    };
    chip.appendChild(x);
    box.appendChild(chip);
  }
  if (!r.count) box.innerHTML = '<div class="empty">Pile is empty — identify a piece to start.</div>';
  $('#btn-undo').disabled = !r.count;
}

async function undo() {
  await fetch('/api/undo', { method: 'POST', body: '{}' });
  await refreshPile(); await refreshPeel();
}
async function clearPile() {
  if (!confirm('Empty the pile?')) return;
  await fetch('/api/pile/clear', { method: 'POST', body: '{}' });
  await refreshPile(); await refreshPeel();
}

/* ------------------------------------------------------------------ peel */
/* A set's catalogue image, served through our own /render/ proxy.  Missing
   images degrade to a neutral placeholder rather than a broken icon. */
function setThumb(c) {
  const img = document.createElement('img');
  img.alt = c.name || c.set;
  img.loading = 'eager';   // the panel sits below the fold; lazy never fires
  if (!c.img) { img.classList.add('noimg'); img.title = 'no image in catalogue'; return img; }
  img.src = c.img;
  img.onerror = () => { img.removeAttribute('src'); img.classList.add('noimg');
                        img.title = 'no image in catalogue'; };
  return img;
}

async function refreshPeel() {
  const k = Number($('#k').value) || 12;
  const yf = $('#year-from').value.trim();
  const yt = $('#year-to').value.trim();
  const cand = $('#candidates');
  cand.innerHTML = '<div class="empty">computing…</div>';
  try {
    const qs = new URLSearchParams({ k });
    if (yf) qs.set('year_from', yf);
    if (yt) qs.set('year_to', yt);
    const r = await fetch('/api/peel?' + qs.toString()).then(r => r.json());
    if (r.error) { cand.innerHTML = `<div class="empty">error: ${esc(r.error)}</div>`; return; }
    if (r.empty || !(r.matched || []).length) {
      cand.innerHTML = '<div class="empty">No candidate sets yet — add more distinct pieces (and prefer rare / unusual ones).</div>';
      $('#unexplained').textContent = '';
      return;
    }
    cand.innerHTML = '';

    /* Two views of the same pile:
       .matched    every set that could still explain the pile, ranked. This
                   starts in the thousands and shrinks as pieces are added --
                   that narrowing is the whole point of this panel.
       .candidates the greedy peel: the few sets that best account for what
                   has been identified so far. */
    const matched = r.matched || [];
    const total = r.matched_total || matched.length;

    const mhead = el('div', 'peel-head');
    mhead.innerHTML = `<b>${total.toLocaleString()} set${total === 1 ? '' : 's'} still possible</b>` +
      (r.pile_keys ? ` from ${r.pile_keys} distinct piece${r.pile_keys === 1 ? '' : 's'}` : '') +
      ` — showing the top ${matched.length}` +
      (total > matched.length ? '. Add more pieces to narrow it down.' : '');
    cand.appendChild(mhead);

    matched.forEach((c, i) => {
      const d = el('div', 'cand');
      d.appendChild(setThumb(c));
      const meta = el('div', 'meta');
      meta.innerHTML =
          `<div class="nm"><span class="setno">${esc(c.set)}</span> ${i + 1}. ${esc(c.name)}</div>` +
          `<div class="det">${esc(c.year)} · ${esc(c.theme)} · ${esc(c.num_parts)} pcs</div>` +
          `<div class="det">${c.matched} piece${c.matched === 1 ? '' : 's'} matched · ` +
          `set ${(c.completeness * 100).toFixed(1)}% present</div>`;
      d.appendChild(meta);
      d.appendChild(el('div', 'score', c.score.toFixed(3)));
      cand.appendChild(d);
    });

    if ((r.candidates || []).length) {
      const phead = el('div', 'peel-head');
      phead.innerHTML = '<b>Best-explaining sets</b> (greedy peel — subtracts each set\u2019s parts from the pile)';
      cand.appendChild(phead);
      r.candidates.forEach((c, i) => {
        const d = el('div', 'cand best');
        d.appendChild(setThumb(c));
        const meta = el('div', 'meta');
        meta.innerHTML =
            `<div class="nm"><span class="setno">${esc(c.set)}</span> ${i + 1}. ${esc(c.name)}</div>` +
            `<div class="det">${esc(c.year)} · ${esc(c.theme)} · ${esc(c.num_parts)} pcs</div>` +
            `<div class="det">covers ${(c.cov * 100).toFixed(0)}% of pile · ` +
            `set ${(c.completeness * 100).toFixed(0)}% present · ` +
            `${c.rare > 0 ? (c.rare * 100).toFixed(0) + '% rare' : 'no rare'} · removed ${c.removed}</div>`;
        d.appendChild(meta);
        d.appendChild(el('div', 'score', c.score.toFixed(3)));
        const b = el('button', '', 'Confirm');
        b.title = 'Subtract this set parts from the pile';
        b.onclick = async () => {
          if (!confirm(`Confirm ${c.set} — ${c.name}?\nThis subtracts its parts from the pile.`)) return;
          await fetch('/api/confirm-set', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ set: c.set }),
          });
          await refreshPile(); await refreshPeel();
        };
        d.appendChild(b);
        cand.appendChild(d);
      });
    }

    $('#unexplained').textContent =
      `${r.pile_keys} distinct pile keys · ${r.unexplained} still unexplained ` +
      `after ${r.candidates.length} set${r.candidates.length === 1 ? '' : 's'}`;
  } catch (e) {
    cand.innerHTML = `<div class="empty">peel failed: ${esc(e.message)}</div>`;
  }
}

/* ------------------------------------------------------------------ wire up */
function wire() {
  $('#btn-cam').onclick = openCamera;
  $('#btn-snap').onclick = capture;
  $('#btn-retake').onclick = retake;
  $('#file').onchange = onUpload;
  $('#btn-search').onclick = doSearch;
  $('#btn-suggest').onclick = doSuggest;
  $('#q').oninput = () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(doSearch, 260);
  };
  $('#q').onkeydown = (e) => { if (e.key === 'Enter') doSearch(); };
  $('#color').onchange = doSearch;
  $('#btn-undo').onclick = undo;
  $('#btn-clear').onclick = clearPile;
  $('#btn-peel').onclick = refreshPeel;
  const sk = $('#btn-save-key');
  if (sk) sk.onclick = saveKey;
  refreshStatus();
  refreshSettings();
  refreshMe();
  refreshPile();
  refreshPeel();
}

document.addEventListener('DOMContentLoaded', wire);
