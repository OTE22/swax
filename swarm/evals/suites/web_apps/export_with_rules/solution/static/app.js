const $ = (id) => document.getElementById(id);
const state = { customer: 0 };

async function call(method, path, data) {
  const answer = await fetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: data ? JSON.stringify(data) : undefined });
  const body = await answer.json();
  if (!answer.ok) throw new Error(body.error || 'Something went wrong');
  return body;
}

function money(cents) {
  return `${Math.floor(cents / 100)}.${String(cents % 100).padStart(2, '0')}`;
}

async function showInvoices() {
  const list = await call('GET', '/api/invoices');
  $('invoices').replaceChildren(...list.map((x) => {
    const li = document.createElement('li');
    li.textContent = `${x.id} · ${x.day} · ${x.title} · ${x.customer} · ${money(x.total)}`;
    return li;
  }));
}

async function showCustomers() {
  const list = await call('GET', '/api/customers');
  $('customers').replaceChildren(...list.map((x) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = x.name;
    button.onclick = () => { state.customer = x.id; $('chosen').textContent = x.name; };
    return button;
  }));
}

$('login').onsubmit = async (e) => {
  e.preventDefault();
  try {
    const me = await call('POST', '/api/login', { name: e.target.elements.name.value, password: e.target.elements.password.value });
    $('who').textContent = me.name;
    $('login').hidden = true;
    $('desk').hidden = false;
    $('message').textContent = '';
    await showInvoices();
  } catch (problem) { $('message').textContent = problem.message; }
};

$('open').onclick = async () => {
  state.customer = 0;
  $('invoice').reset();
  $('chosen').textContent = 'nobody';
  $('problem').textContent = '';
  await showCustomers();
  $('new').showModal();
};
$('close').onclick = () => $('new').close();

$('invoice').onsubmit = async (e) => {
  e.preventDefault();
  if ($('save').disabled) return;
  $('save').disabled = true;
  const f = e.target.elements;
  try {
    await call('POST', '/api/invoices', { title: f.title.value, day: f.day.value, customer_id: state.customer, items: [{ name: f.article.value, price: f.price.value || 0, pieces: Number(f.pieces.value) }] });
    $('new').close();
    $('message').textContent = 'Invoice saved';
    await showInvoices();
  } catch (problem) { $('problem').textContent = problem.message; } finally { $('save').disabled = false; }
};

$('export').onclick = () => { location.href = `/api/export/${new Date().toISOString().slice(0, 7)}`; };
