const $ = id => document.getElementById(id);
const STEPS = ['PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY', 'DELIVERED'];
const store = {
  get() { try { return JSON.parse(localStorage.getItem('twiggy')) || {}; } catch { return {}; } },
  set(v) { try { localStorage.setItem('twiggy', JSON.stringify(v)); } catch {} }
};
let session = store.get();          // { token, userId, budget }
let restaurants = [], dishes = [], current = null, preview = null, orderId = null;
const uid = () => session.userId || 'demo_user';

// Text always goes in through textContent, so restaurant data can never run as HTML.
function el(tag, props = {}, ...kids) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...kids);
  return node;
}
function status(text, bad) {
  $('status').textContent = text;
  $('status').className = bad ? 'err' : '';
}
function headers() {
  const h = { 'Content-Type': 'application/json' };
  if (session.token) h.Authorization = 'Bearer ' + session.token;
  return h;
}
async function api(url, method = 'GET', body) {
  const r = await fetch(url, { method, headers: headers(), body: body && JSON.stringify(body) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || d.detail || `Request failed (${r.status})`);
  return d;
}
const run = fn => async (...args) => {
  try { await fn(...args); } catch (e) { status(e.message, true); }
};

// Reads Server-Sent Events through fetch, because EventSource cannot send a bearer token.
async function readEvents(res, onEvent) {
  const reader = res.body.getReader(), decoder = new TextDecoder();
  let buffer = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += decoder.decode(value, { stream: true });
    const parts = buffer.split(/\r?\n\r?\n/);
    buffer = parts.pop();
    for (const p of parts) {
      const data = p.split(/\r?\n/).filter(l => l.startsWith('data:')).map(l => l.slice(5)).join('\n');
      if (data) onEvent(JSON.parse(data));
    }
  }
}

/* Restaurants and menu */
function showRestaurants() {
  const q = $('f-text').value.toLowerCase();
  const list = restaurants.filter(r =>
    `${r.name} ${r.cuisine}`.toLowerCase().includes(q) &&
    r.rating >= +$('f-rating').value &&
    r.eta_minutes <= +$('f-eta').value &&
    (!$('f-open').checked || r.is_open));
  $('restaurants').replaceChildren(...list.map(r =>
    el('div', { className: 'row' + (r.is_open ? '' : ' closed') },
      el('div', {}, el('strong', { textContent: r.name }),
        el('small', { textContent: `${r.cuisine || ''}, ${r.rating} stars, ${r.eta_minutes} min${r.is_open ? '' : ', closed'}` })),
      el('button', { textContent: 'Menu', onclick: run(() => loadMenu(r)) }))));
  if (!list.length) $('restaurants').textContent = 'No match. Try loosening a filter.';
}
async function loadMenu(r) {
  current = r;
  $('menu-title').textContent = `Menu: ${r.name}`;
  const data = await api(`/restaurants/${encodeURIComponent(r.id)}/menu`);
  if (current !== r) return;
  dishes = data;
  showMenu();
}
function showMenu() {
  if (!current) return;
  const max = +$('f-price').value || Infinity;
  const list = dishes.filter(d => d.price <= max && (!$('f-veg').checked || /^(veg|jain)$/i.test(d.diet)));
  $('menu').replaceChildren(...list.map(d =>
    el('div', { className: 'row' },
      el('div', {}, el('strong', { textContent: d.name }),
        el('small', { textContent: `₹${d.price}, ${d.diet}` }),
        el('small', { className: 'warn', textContent: d.is_safe_for_user === false ? d.blocked_reason : '' })),
      el('button', { textContent: 'Add', disabled: d.is_safe_for_user === false || !current.is_open,
        onclick: run(async () => {
          await api('/cart', 'POST', { item_id: d.id, qty: 1 });
          await loadCart();
          status(`${d.name} added`);
        }) }))));
  if (!list.length) $('menu').textContent = 'No dishes match these filters.';
}

/* Cart and order */
async function loadCart() { renderCart(await api(`/cart/${encodeURIComponent(uid())}`)); }
function renderCart(items = []) {
  let sum = 0;
  $('cart').replaceChildren(...items.map(i => {
    const qty = i.qty || 1, id = i.item_id || i.id;
    sum += i.price * qty;
    const change = n => run(async () => {
      await api(`/cart/items/${encodeURIComponent(id)}`, 'PUT', { qty: n });
      await loadCart();
    });
    return el('div', { className: 'row' }, el('span', { textContent: `${i.name}, ₹${i.price * qty}` }),
      el('span', { className: 'qty' },
        el('button', { textContent: '−', ariaLabel: 'Remove one', onclick: change(qty - 1) }), String(qty),
        el('button', { textContent: '+', ariaLabel: 'Add one', onclick: change(qty + 1) })));
  }));
  if (!items.length) $('cart').textContent = 'Your cart is empty.';
  const budget = session.budget || 500;
  $('total').textContent = items.length ? `Subtotal ₹${sum} of your ₹${budget} budget` : '';
  Object.assign($('budget'), { max: budget, value: sum, hidden: !items.length, className: sum > budget ? 'over' : '' });
  $('preview').disabled = !items.length;
}
async function openPreview() {
  preview = await api('/preview_order', 'POST');
  $('confirm-text').textContent = `Total to pay: ₹${preview.total}`;
  $('high').hidden = preview.total <= 2000;
  $('high-ok').checked = false;
  $('yes').disabled = preview.total > 2000;
  $('confirm').showModal();
}
async function placeOrder() {
  $('yes').disabled = true;
  try {
    const d = await api('/order', 'POST', {
      confirmation_id: preview.confirmation_id,
      high_value_confirmed: preview.total > 2000 && $('high-ok').checked
    });
    status(`Order ${d.order.order_id} placed`);
    await loadCart();
    track(d.order.order_id, d.order.status);
  } finally { $('confirm').close(); }
}
function showStep(s) {
  const at = STEPS.indexOf(s);
  $('steps').replaceChildren(...STEPS.map((name, i) =>
    el('li', { textContent: name.replaceAll('_', ' ').toLowerCase(), className: i <= at ? 'done' : '' })));
  $('cancel').hidden = at > 1 || s === 'CANCELLED';
}
async function track(id, first) {
  orderId = id;
  $('tracker').hidden = false;
  showStep(first);
  const res = await fetch(`/orders/${encodeURIComponent(id)}/events`, { headers: headers() });
  if (!res.ok) return status('Live tracking is unavailable.', true);
  await readEvents(res, e => { if (orderId === id) showStep(e.status); });
}

/* Chat */
function addMsg(text, who) {
  const body = el('span', { textContent: text });
  const box = el('div', { className: 'msg ' + who }, body);
  $('chat').append(box);
  $('chat').scrollTop = $('chat').scrollHeight;
  return { box, body };
}
const addTool = (box, t) => box.append(el('details', {},
  el('summary', { textContent: `Used ${t.tool}` }), JSON.stringify(t.args)));

async function send(text) {
  addMsg(text, 'user');
  const { box, body } = addMsg('Thinking…', 'bot');
  try {
    const res = await fetch('/api/chat', { method: 'POST', headers: headers(), body: JSON.stringify({ message: text }) });
    if (!res.ok) throw new Error(`Genie could not reply (${res.status}). Try again.`);
    let reply = '';
    const handle = e => {
      if (e.token) body.textContent = reply += e.token;
      if (e.reply) body.textContent = reply = e.reply;
      if (e.tool) addTool(box, e);
      (e.tool_calls || []).forEach(t => addTool(box, t));
      if (e.cart) renderCart(e.cart.items);
      $('chat').scrollTop = $('chat').scrollHeight;
    };
    if (res.headers.get('content-type')?.includes('text/event-stream')) await readEvents(res, handle);
    else handle(await res.json());
    if ($('speak').checked && reply) speechSynthesis.speak(new SpeechSynthesisUtterance(reply));
  } catch (e) { body.textContent = e.message; }
}
function chips() {
  const h = new Date().getHours();
  const meal = h < 11 ? 'Breakfast ideas' : h < 16 ? 'Lunch ideas' : h < 19 ? 'Evening snacks' : 'Dinner ideas';
  $('chips').replaceChildren(...[meal, 'Mera usual', 'Kuch teekha, ₹300 ke andar', 'Make it two', 'Checkout']
    .map(t => el('button', { className: 'quiet', textContent: t, onclick: () => send(t) })));
}

/* Voice */
const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
if (!Speech) $('mic').hidden = true;
else $('mic').onclick = () => {
  const rec = new Speech();
  rec.lang = 'en-IN';
  rec.onresult = e => { $('chat-msg').value = e.results[0][0].transcript; };
  rec.onerror = () => status('Could not hear you. Check mic permission.', true);
  rec.start();
};

/* Account */
function showUser() { $('who').textContent = session.email || 'Guest'; $('auth-btn').textContent = session.token ? 'Log out' : 'Log in / Sign up'; }
$('auth-btn').onclick = () => {
  if (!session.token) return $('auth').showModal();
  store.set({});
  location.reload();
};
$('auth-close').onclick = () => $('auth').close();
$('auth-form').onsubmit = run(async e => {
  e.preventDefault();
  const f = Object.fromEntries(new FormData(e.target));
  const action = e.submitter.value;
  f.budget = +f.budget;
  f.allergens = f.allergens.split(',').map(a => a.trim().toLowerCase()).filter(Boolean);
  try {
    const d = await api(`/auth/${action}`, 'POST', f);
    session = { token: d.token, userId: d.user_id, budget: d.budget, email: f.email };
  } catch (err) { return alert(err.message); }
  store.set(session);
  location.reload();
});

/* Start */
['f-text', 'f-rating', 'f-eta', 'f-open'].forEach(id => $(id).oninput = showRestaurants);
['f-veg', 'f-price'].forEach(id => $(id).oninput = showMenu);
$('chat-form').onsubmit = e => {
  e.preventDefault();
  const text = $('chat-msg').value.trim();
  if (text) { $('chat-msg').value = ''; send(text); }
};
$('preview').onclick = run(openPreview);
$('yes').onclick = run(placeOrder);
$('no').onclick = () => $('confirm').close();
$('high-ok').onchange = e => { $('yes').disabled = !e.target.checked; };
$('clear').onclick = run(async () => {
  await api(`/cart/clear/${encodeURIComponent(uid())}`, 'POST');
  renderCart([]);
  status('Cart cleared');
});
$('cancel').onclick = run(async () => {
  await api(`/orders/${encodeURIComponent(orderId)}/cancel`, 'POST');
  showStep('CANCELLED');
  status('Order cancelled');
});

showUser();
chips();
addMsg('Namaste! Batao kya khana hai, ya neeche se koi option chuno.', 'bot');
renderCart([]);
run(async () => { restaurants = await api('/restaurants'); showRestaurants(); })();
run(loadCart)();