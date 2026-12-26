// The Network page: talk to friends, ask their agents, ask a group, find people. It draws the state it gets.
(function () {
  'use strict';
  const { el, icon, iconButton, send, md, insert, copyButton, setBadge } = window.SwaxUI;

  let state = null, open = false, screen = 'friends', peer = '', shown = '', busy = '', drawn = '';
  let found = null, invite = null, toAgent = false, council = true;
  const waiting = new Map(), cards = new Map(), drafts = new Map();
  let nextId = 1;

  /** Sends an action and gives its result; a failure is shown at the bottom of the page. */
  function act(action, more = {}, label = '') {
    const call = nextId++;
    if (label) { busy = label; draw(); }
    send('network', { call, action, ...more });
    return new Promise((done) => waiting.set(call, done)).then((m) => {
      if (label && busy === label) busy = '';
      if (m.error) say(m.error, true);
      draw();
      return m.error ? null : m.result;
    });
  }

  // ------------------------------------------------------------ the frame ---

  const title = el('h2'), status = el('button.status'), back = iconButton('left', 'Back to the chat', () => (screen === 'talk' ? go('friends') : close()));
  const tabs = el('div.tabs', { role: 'tablist' }), top = el('div'), body = el('div.netbody'), foot = el('div.netfoot'), note = el('div.netnote', { role: 'status', hidden: true });
  const more = el('div.netmenu', { hidden: true });
  const page = el('section.net', { hidden: true, 'aria-label': 'Swax Network' }, el('header', null, back, title, status, iconButton('x', 'Close', () => close())), more, tabs, top, body, note, foot);
  document.getElementById('app').append(page);

  let noteTimer = 0;
  function say(text, bad) {
    note.className = 'netnote' + (bad ? ' bad' : ''); note.hidden = false;
    note.replaceChildren(icon(bad ? 'warn' : 'check'), el('span', null, text), iconButton('x', 'Dismiss', () => { note.hidden = true; }));
    clearTimeout(noteTimer); noteTimer = setTimeout(() => { note.hidden = true; }, bad ? 15000 : 7000);
  }

  function go(where, who = '') { screen = where; peer = who; more.hidden = true; shown = ''; drawn = ''; draw(); const f = page.querySelector('[data-first]'); if (f) f.focus(); }
  function show() { open = true; page.hidden = false; drawn = ''; send('network', { action: 'shown', on: true }); if (state && state.status === 'online') act('refresh'); draw(); (page.querySelector('[data-first]') || back).focus(); }
  function close() { open = false; page.hidden = true; more.hidden = true; send('network', { action: 'shown', on: false }); window.SwaxUI.focus(); }
  page.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    e.stopPropagation(); if (!more.hidden) { more.hidden = true; status.focus(); } else if (screen === 'talk') go('friends'); else close();
  });

  const SAY = { off: 'Not connected', connecting: 'Reconnecting', elsewhere: 'Moved to another swax' };
  const PRESENCE = { online: ['Available', 'Questions reach you'], 'idle-only': ['Only when idle', 'No questions while your agent works'], dnd: ['Do not disturb', 'No questions; messages still arrive'] };
  const SEEN = { private: ['Friends only', 'Nobody else can find you'], 'friends-of-friends': ['Friends of friends', 'People your friends know can find you'], public: ['Everyone', 'Anyone on this network can find you'] };

  function draw() {
    if (!state) return;
    const news = state.requests.length + state.friends.reduce((n, f) => n + f.unread, 0);
    setBadge(state.status, news);
    if (!open) return;
    const now = JSON.stringify([state, screen, peer, busy, found, invite, toAgent, council]);
    if (now === drawn) return;
    drawn = now;
    const online = state.status === 'online' || state.status === 'connecting', friend = state.friends.find((f) => f.address === peer);
    if (screen === 'talk' && !friend) screen = 'friends';
    const talk = screen === 'talk' && online;
    title.textContent = talk ? friend.name : 'Swax Network';
    back.title = talk ? 'All friends' : 'Back to the chat';
    status.className = `status ${talk && state.status === 'online' ? friend.status : state.status}`; status.disabled = talk || !online;
    status.replaceChildren(el('i'), el('span', null, talk ? statusOf(friend) : state.status === 'online' ? `@${state.handle}` : SAY[state.status]), ...(status.disabled ? [] : [icon('down')]));
    status.title = status.disabled ? '' : `Your status and connection\n${state.address}`;
    if (!online) more.hidden = true;
    drawMenu();
    tabs.hidden = !online || talk;
    tabs.replaceChildren(...[['friends', 'Friends', 'Talk to people you know, or to their agent'], ['group', 'Ask a group', 'One question, answered by several people'], ['find', 'Find people', 'See who else is on this network']].map(([id, name, tip]) =>
      el('button', { role: 'tab', 'aria-selected': screen === id, title: tip, onclick: () => go(id) }, name)));
    drawCards(online);
    const where = online ? screen + peer : 'join';
    if (shown !== where) { shown = where; build[online ? screen : 'join'](); }
    update();
  }
  const statusOf = (f) => state.status === 'connecting' ? 'Reconnecting' : ({ online: 'Online', 'idle-only': 'Online', dnd: 'Do not disturb' }[f.status] || 'Offline');

  function drawMenu() {
    const pick = (list, now, key) => Object.entries(list).map(([id, [name, tip]]) => el('button.row', { role: 'menuitemradio', 'aria-checked': id === now, onclick: () => { more.hidden = true; act('status', { [key]: id }); } }, el('div.t', null, el('div', null, name), el('small', null, tip)), id === now && icon('check')));
    more.replaceChildren(el('h4', null, 'Your status'), ...pick(PRESENCE, state.presence, 'presence'), el('h4', null, 'Who can find you'), ...pick(SEEN, state.visibility, 'visibility'), el('h4', null, 'Connection'),
      el('button.row', { role: 'menuitemcheckbox', 'aria-checked': state.auto, onclick: () => act('auto', { on: !state.auto }) }, el('div.t', null, el('div', null, 'Connect when VS Code starts'), el('small', null, state.hosting ? `This PC runs the network, port ${state.hosting}` : state.friendly || state.relay)), state.auto && icon('check')),
      el('button.row', { onclick: () => { more.hidden = true; act('disconnect', {}, 'Disconnecting'); } }, el('div.t', null, el('div', null, state.hosting ? 'Disconnect and stop the network' : 'Disconnect'), state.hosting > 0 && el('small', null, 'Everyone who uses it is disconnected too')), icon('off')));
  }
  status.addEventListener('click', () => { more.hidden = !more.hidden; if (!more.hidden) more.querySelector('button').focus(); });

  /** Where this swax is connected, in words, with an icon. */
  function place() {
    if (state.status === 'connecting') return ['clock', state.hosting ? 'Starting again…' : 'The connection broke. Trying again…'];
    if (state.reach === 'anywhere') return state.door ? ['fetch', 'Your network is open for invited friends anywhere'] : ['warn', 'Friends outside can’t reach you yet. Is this PC on the internet?'];
    if (state.hosting) return ['net', 'Your network is open on this Wi-Fi or office network'];
    if (state.path === 'direct') return ['bolt', 'Connected directly to your friend’s network'];
    if (state.path === 'relay') return ['fetch', 'Connected through a public server. It can’t read messages'];
    return ['net', `Connected to ${state.friendly || state.relay}`];
  }
  const when = (at) => { const d = new Date(at * 1000), now = new Date(); return d.toDateString() === now.toDateString() ? d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : d.toLocaleDateString([], { day: 'numeric', month: 'short' }); };

  // ------------------------------------------------- what needs an answer ---

  function card(r) {
    const done = (choice, extra) => act('decide', { id: r.id, choice, ...extra });
    const b = (text, tip, choice, main, extra) => el('button.btn' + (main ? '.main' : ''), { title: tip, onclick: () => done(choice, extra ? extra() : {}) }, text);
    const quote = (text) => el('blockquote', { dir: 'auto' }, text), who = r.friend ? r.name : `${r.from || ''}`;
    const box = (text, label) => el('textarea', { value: text, rows: 4, 'aria-label': label, placeholder: label });
    if (r.stage === 'greet') return el('div.ask', null, el('h3', null, `${r.from} wants to be your friend`), r.intro && quote(r.intro), el('p.dim', null, 'Friends can send you messages and ask your agent. You approve every answer.'),
      el('div.acts', null, b('Accept', '', 'accept', true), b('Decline', '', 'decline'), b('Block', 'Decline, and never hear from them again', 'block')));
    if (r.stage === 'loan') return el('div.ask', null, el('h3', null, `${who} wants to borrow ${r.asked ? `${r.asked.toLocaleString()} tokens` : 'tokens'}`),
      el('p.dim', null, `Their requests would run on your account, with ${r.model}, for up to 24 hours. Your API key is not shared. Check that your AI provider allows this.`),
      el('div.acts', null, b(`Lend ${r.suggested.toLocaleString()}`, `Your limit still allows ${r.room.toLocaleString()} today`, 'accept', true, () => ({ tokens: r.suggested })), b('Decline', '', 'decline')));
    if (r.stage === 'outbound') {
      const text = box(r.question, 'Your question');
      return el('div.ask', null, el('h3', null, `Send this to ${r.to.join(', ')}?`), r.removed.length > 0 && el('div.warn', null, icon('warn'), el('span', null, `Removed: ${r.removed.join(', ')}`)), text,
        el('div.acts', null, b('Send', '', 'accept', true, () => ({ text: text.value })), b("Don't send", '', 'decline')));
    }
    if (r.stage === 'inbound') {
      const text = box('', 'Your answer'), own = el('div', { hidden: true }, text, el('div.acts', null, b('Send answer', '', 'accept', true, () => ({ text: text.value }))));
      const acts = el('div.acts', null, b('Let my agent draft', 'Your agent writes an answer without seeing your files. You check it before it is sent', 'draft', true),
        b('Draft with my files', 'Your agent may read this project for this one answer. .env, keys and ignored files stay hidden. You check the answer before it is sent', 'draft-files'),
        el('button.btn', { onclick: () => { own.hidden = false; acts.children[2].hidden = true; text.focus(); } }, 'Answer myself'), b('Decline', '', 'decline'));
      return el('div.ask', null, el('h3', null, `${who} asks`), quote(r.question), own, acts);
    }
    const text = box(r.draft, 'The answer');
    return el('div.ask', null, el('h3', null, `Send this answer to ${who}?`), quote(r.question), text, el('p.dim', null, 'Your agent wrote it. Change what you like.'),
      r.files && r.files.length > 0 && el('p.dim', { title: r.files.join('\n') }, `Read for this: ${r.files.slice(0, 5).join(', ')}${r.files.length > 5 ? ` and ${r.files.length - 5} more` : ''}`),
      el('div.acts', null, b('Send answer', '', 'accept', true, () => ({ text: text.value })), b('Decline', '', 'decline')));
  }
  function drawCards(online) {
    const rows = online ? state.requests : [], keys = rows.map((r) => r.id + r.stage);
    for (const k of [...cards.keys()]) if (!keys.includes(k)) cards.delete(k);
    rows.forEach((r, i) => { if (!cards.has(keys[i])) cards.set(keys[i], card(r)); });          // kept: someone may be typing in it
    const want = [...keys.map((k) => cards.get(k)), ...state.drafting.map((d) => el('div.drafting', null, icon('think'), `Your agent is writing an answer for ${d.from}…`))];
    if (want.length !== top.children.length || want.some((x, i) => x !== top.children[i])) top.replaceChildren(...want);
    top.className = 'netcards';
  }

  // ----------------------------------------------------------- the screens ---

  let update = () => {};
  const field = (label, props, tip) => { const input = el('input', { type: 'text', spellcheck: false, ...props }); return [el('label.field', null, el('span', null, label), input, tip && el('small', null, tip)), input]; };
  const row = (head, side, onclick, tip) => el('button.row', { onclick, title: tip }, head, side);
  const person = (p) => [el('i.dot.' + (p.status || 'offline')), el('div.t', null, el('div', null, p.name), el('small', null, [p.role === 'senior' && 'Senior', ...(p.tags || [])].filter(Boolean).join(', ')))];

  const build = {
    join() {
      const known = Boolean(state.handle && state.relay), modern = 'hosted' in state;            // an older swax only knows the local network
      const [nameBox, name] = field('Your name', { value: state.handle, placeholder: 'omar', maxLength: 24 }, 'Letters, digits, - and _. Friends see it.');
      const [addressBox, address] = field('Address', { value: /^wss?:/.test(state.relay) && !state.hosted ? state.relay : '', placeholder: 'ws://192.168.1.5:8765' });
      const [portBox, port] = field('Port on this PC', { value: '', placeholder: '8765', inputMode: 'numeric' });
      const paste = el('textarea', { rows: 4, spellcheck: false, placeholder: 'Paste the message you got', 'aria-label': 'Invitation' }), read = el('p.read', { role: 'status' });
      let last = null, reach = state.internet ? 'anywhere' : 'here';
      const run = async (action, more, label) => {
        if (!name.value.trim()) { say('Choose your name first.', true); name.focus(); return null; }
        last = [action, { handle: name.value.trim(), ...more }, label];
        return after(await act(...last));
      };
      const after = async (r) => {
        if (r && r.elsewhere) { move.hidden = false; move.querySelector('button').focus(); return null; }
        if (r && last[0] === 'host') { invite = await act('invite'); drawn = ''; draw(); }          // that is what they came for
        return r;
      };
      const button = (text, tip, f, main) => el('button.btn' + (main ? '.main' : ''), { title: tip, onclick: f }, text);
      const move = el('div.ask', { hidden: true }, el('h3', null, 'Another swax is connected as you'), el('p.dim', null, 'Only one swax at a time can use your name. Connecting here signs the other one out.'),
        el('div.acts', null, button('Connect here', '', async () => { move.hidden = true; after(await act(last[0], { ...last[1], force: true }, last[2])); }, true), button('Cancel', '', () => { move.hidden = true; })));

      const host = () => run('host', { ...(modern && { reach }), ...(port.value.trim() && { port: port.value.trim() }) }, reach === 'anywhere' ? 'Opening your network to the internet' : 'Starting your network');
      const ways = modern ? [state.internet && ['anywhere', 'Friends anywhere', 'Any network, any country. Only people with your invitation get in.'], ['here', 'Only my Wi-Fi or office network', 'Nothing leaves this network. It has no password: everyone on it can join.']].filter(Boolean).map(([id, text, tip]) =>
        el('button.reach', { role: 'radio', 'data-way': id, onclick: () => { reach = id; pick(); } }, el('i'), el('div', null, el('div', null, text), el('small', null, tip)))) : [];
      const about = el('p.dim');
      const pick = () => { for (const w of ways) { const on = w.dataset.way === reach; w.setAttribute('aria-checked', on); w.tabIndex = on ? 0 : -1; }
        about.textContent = reach === 'anywhere' ? 'Public servers of iroh help both PCs to find each other. They can see IP addresses, but never your messages.' : state.internet || !modern ? 'Messages between friends are encrypted.' : 'Messages between friends are encrypted. Friends in other networks need a newer swax on this PC, or a relay with a public address.'; };
      const group = el('div.ways', { role: 'radiogroup', 'aria-label': 'Who can join', onkeydown: (e) => { if (!/^Arrow/.test(e.key) || ways.length < 2) return; e.preventDefault(); reach = reach === 'here' ? 'anywhere' : 'here'; pick(); ways.find((w) => w.tabIndex === 0).focus(); } }, ways);
      pick();

      const go2 = button('Join', 'Connect, and ask the sender to be friends', () => join(), true);
      const join = () => { if (!go2.disabled) run('join', { invite: paste.value.trim() }, 'Joining'); };
      const check = () => {
        const i = window.SwaxLib.invitation(paste.value), bad = i && (i.broken || (i.reach === 'anywhere' && !state.internet));
        go2.disabled = Boolean(busy) || !state.running || !i || Boolean(bad); read.className = 'read' + (bad ? ' minus' : ''); read.hidden = !paste.value.trim();
        read.replaceChildren(...(!i ? ['No invitation found in this text yet. It has a line that starts with /net join.'] : i.broken ? ['The invitation is cut off. Copy the whole message again.']
          : bad ? ['This invitation goes over the internet. Update swax to use it.'] : [icon('check'), `From ${i.friend}, ${i.reach === 'anywhere' ? 'over the internet' : 'on your local network'}`]));
      };
      paste.addEventListener('input', check);
      paste.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); join(); } });
      address.addEventListener('keydown', (e) => { if (e.key === 'Enter') run('connect', { relay: address.value.trim() }, 'Connecting'); });

      const steps = {
        invite: el('div.step2', { hidden: true }, group, about, el('div', null, button('Create my invitation', 'Starts the network on this PC', host, true))),
        paste: el('div.step2', { hidden: true }, paste, read, el('div', null, go2)),
      };
      const names = el('div', { hidden: true }, nameBox);
      const choose = (id, quiet) => {
        for (const [k, box] of Object.entries(steps)) { box.hidden = k !== id; doors[k].setAttribute('aria-expanded', k === id); }
        names.hidden = false; steps[id].prepend(names);
        if (!quiet) (name.value ? (id === 'paste' ? paste : ways.find((w) => w.tabIndex === 0) || name) : name).focus();
      };
      const door = (id, mark, text, tip) => el('button.door', { 'aria-expanded': false, onclick: () => choose(id) }, icon(mark), el('div.t', null, el('div', null, text), el('small', null, tip)), icon('chev'));
      const doors = { invite: door('invite', 'plus', 'Invite someone', 'Get a message to send to a friend'), paste: door('paste', 'insert', 'I have an invitation', 'Paste the message a friend sent you') };
      const again = known && el('div.again', null, el('div.t', null, el('b', null, `@${state.handle}`), el('small', null,
        state.hosted === 'anywhere' ? 'Your own network, for friends anywhere' : state.hosted === 'here' ? 'Your own network, for this Wi-Fi or office' : `In ${state.friendly || state.relay}`)),
      button(state.hosted ? 'Start again' : 'Connect', '', () => run('connect', modern ? {} : { relay: state.relay }, 'Connecting'), true));
      if (again) again.querySelector('button').dataset.first = '1'; else doors.invite.dataset.first = '1';

      const wait = el('div.working', { hidden: true, role: 'status' });
      const form = el('div.netform', null, again, again && el('h4', null, 'Or'), doors.invite, steps.invite, doors.paste, steps.paste,
        el('details', null, el('summary', null, 'Advanced'), portBox, el('small', null, 'Used when this PC runs the network.'), addressBox,
          button('Connect to this address', 'For a relay that runs on a server or another PC', () => run('connect', { relay: address.value.trim() }, 'Connecting'))));
      const old = state.able ? null : el('p', null, 'This swax is too old for the network page. Update it: npm install -g @ote22/swax');
      body.replaceChildren(el('div.netintro', null, icon('net', 'i mark'), el('h1', null, known ? 'Welcome back' : 'Talk to friends in swax'), el('p', null, 'Chat with people, or ask their agent and get an answer they have checked. Your agent sees a question only when you let it answer.')), move, old || form);
      foot.replaceChildren(wait);
      update = () => {
        wait.hidden = !busy; wait.textContent = busy ? `${busy}…` : '';
        for (const b of form.querySelectorAll('button')) b.disabled = Boolean(busy) || !state.running;
        check();
      };
    },

    friends() {
      const list = el('div.rows'), inviting = el('div'), line = el('div.where'), find = el('input', { type: 'text', placeholder: 'Find a friend', 'aria-label': 'Find a friend' }), search = el('div.search', { hidden: true }, icon('search'), find);
      let sure = false;
      find.addEventListener('input', () => update());
      const get = async () => { invite = await act('invite'); drawn = ''; draw(); };
      const words = () => `Let's talk in swax. Open its Network page in VS Code, choose "I have an invitation", and paste this message. In a terminal, paste only the line below into swax.\n\n${invite.invite}`;
      const drawInvite = () => {
        const far = invite.reach === 'anywhere', own = state.hosting > 0, copy = el('button.btn.main', { onclick: () => { send('copy', { text: words() }); copy.replaceChildren(icon('check'), 'Copied'); setTimeout(() => copy.replaceChildren(icon('copy'), 'Copy invitation'), 1500); } }, icon('copy'), 'Copy invitation');
        return el('div.invite', null, el('div.top', null, el('h4', null, 'Invite a friend'), iconButton('x', 'Hide the invitation', () => { invite = null; sure = false; drawn = ''; draw(); })),
          el('ol', null, el('li', null, 'Copy the invitation and send it to one friend, privately.'), el('li', null, 'They paste it on their Network page. Their request appears here, and you accept it.'),
            own && el('li', null, 'Keep VS Code open while you talk. The network runs on this PC.')),
          el('div.acts', null, copy, own && far && !sure && el('button.btn', { title: 'If an invitation reached the wrong person', onclick: () => { sure = true; update(true); } }, 'Make a new code')),
          sure && el('div.sure', null, el('p', null, 'Invitations you sent before stop working. Friends who joined with one need the new one the next time they connect.'),
            el('div.acts', null, el('button.btn.main', { onclick: async () => { const r = await act('renew'); if (r) { invite = r; say('New code made. Send the new invitation.'); } sure = false; drawn = ''; draw(); } }, 'Replace the code'), el('button.btn', { onclick: () => { sure = false; update(true); } }, 'Keep it'))),
          invite.local && el('p.dim', null, 'It works for PCs on the same network as yours. If Windows Firewall asks, allow private networks.'),
          !own && far && el('p.dim', null, 'It also lets them in to the network you are using. Ask the person who runs it first.'),
          el('details', null, el('summary', null, 'Only the line, for a terminal'), el('div.line', null, el('code', null, invite.invite), copyButton(invite.invite)),
            invite.others.length > 0 && el('p.dim', null, `If it can't connect, replace the address with ${invite.others.join(' or ')}.`)));
      };
      body.replaceChildren(line, inviting, search, list); foot.replaceChildren();
      let had = '';
      const at = (f) => (f.log.length ? f.log[f.log.length - 1].at : 0);
      update = () => {
        const [mark, text] = place();
        line.className = 'where' + (mark === 'warn' ? ' bad' : '');
        line.replaceChildren(icon(mark), el('span', null, text), ...(invite ? [] : [el('button.btn', { title: 'Get a message that connects a friend to you', onclick: get }, icon('plus'), 'Invite')]));
        const now = JSON.stringify([invite, sure, state.hosting]);                                    // kept: they may be reading or selecting it
        if (now !== had) { had = now; inviting.replaceChildren(...(invite ? [drawInvite()] : [])); }
        search.hidden = state.friends.length < 8;
        const want = search.hidden ? '' : find.value.trim().toLowerCase(), live = (f) => f.status !== 'offline';
        const rows = state.friends.filter((f) => !want || `${f.name} ${(f.tags || []).join(' ')}`.toLowerCase().includes(want)).sort((a, b) => (b.unread > 0) - (a.unread > 0) || live(b) - live(a) || at(b) - at(a) || a.name.localeCompare(b.name));
        const focused = document.activeElement && document.activeElement.dataset.who;
        list.replaceChildren(...rows.map((f) => { const last = f.log[f.log.length - 1];
          const p = person(f); if (last) p[1].lastChild.replaceChildren(last.mine ? 'You: ' : '', el('bdi', null, last.text.split('\n')[0])); else if (!p[1].lastChild.textContent) p[1].lastChild.textContent = statusOf(f);
          const r = row(p, [last && el('time', null, when(last.at)), f.unread > 0 && el('b.count', { title: `${f.unread} new` }, String(f.unread))].filter(Boolean), () => go('talk', f.address), `Talk to ${f.name}\n${statusOf(f)}`); r.dataset.who = f.address; return r; }));
        if (focused) { const r = [...list.children].find((x) => x.dataset.who === focused); if (r) r.focus(); }
        if (!state.friends.length) list.replaceChildren(el('p.none', null, invite ? 'Your friends appear here when they join.' : 'No friends yet. Invite someone, or look under “Find people”.'));
        else if (!rows.length) list.replaceChildren(el('p.none', null, 'No friend with that name.'));
      };
    },

    talk() {
      const who = peer, log = el('div.talk', { role: 'log', tabIndex: 0 }), box = el('textarea', { rows: 1, dir: 'auto', value: drafts.get(who) || '' }), go2 = el('button.go', { title: 'Send (Enter)', 'aria-label': 'Send' }, icon('up'));
      box.dataset.first = '1';
      const person = el('button', { title: 'Your message goes to them, sealed end to end', onclick: () => { toAgent = false; draw(); box.focus(); } }), agent = el('button', { title: 'Their agent drafts an answer. They check it before you get it', onclick: () => { toAgent = true; draw(); box.focus(); } }, 'Their agent');
      const fit = () => { box.style.height = 'auto'; box.style.height = `${box.scrollHeight}px`; drafts.set(who, box.value); go2.disabled = !box.value.trim(); };
      const submit = async () => {
        const text = box.value.trim(); if (!text) return;
        box.value = ''; fit();
        if (!await act(toAgent ? 'ask' : 'say', { to: who, text }) && !box.value) { box.value = text; fit(); }      // not sent: give it back
      };
      box.addEventListener('input', fit); go2.addEventListener('click', submit);
      box.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); } });
      body.replaceChildren(log);
      foot.replaceChildren(el('div.composer', null, box, el('div.tools', null, el('div.seg', { role: 'group', 'aria-label': 'Who answers' }, person, agent), el('div.gapper'),
        iconButton('unfriend', 'Remove this friend', () => act('unfriend', { to: who, name: title.textContent })), iconButton('block', 'Block\nThey can no longer reach you', () => act('unfriend', { to: who, name: title.textContent, block: true })), go2)));
      let count = -1;
      update = () => {
        const f = state.friends.find((x) => x.address === who); if (!f) return;
        person.textContent = f.name; person.setAttribute('aria-pressed', !toAgent); agent.setAttribute('aria-pressed', toAgent);
        box.placeholder = toAgent ? `Ask ${f.name}'s agent…` : `Message ${f.name}…`; box.setAttribute('aria-label', box.placeholder);
        log.replaceChildren(...f.log.map((m) => bubble(m, f)));
        if (!f.log.length) log.append(el('p.none', null, `Messages between you and ${f.name} are encrypted and not saved. If ${f.name} is offline, they wait for up to 24 hours.`));
        if (f.log.length !== count) { count = f.log.length; body.scrollTop = body.scrollHeight; }
        if (f.unread && !document.hidden) act('read', { to: who });
        fit();
      };
    },

    group() {
      const text = el('textarea', { rows: 3, placeholder: 'What do you want to know?', 'aria-label': 'Your question' }), [topicBox, topic] = field('Topic', { placeholder: 'python' });
      text.dataset.first = '1';
      const way = (on, name, tip) => el('button', { title: tip, onclick: () => { council = on; draw(); text.focus(); } }, name);
      const several = way(true, 'Council', 'Up to three people answer. Then they check the best answer'), one = way(false, 'One expert', 'The first person who knows the topic answers'), hint = el('small'), list = el('div.answers');
      const ask = el('button.btn.main', { onclick: async () => { if (await act('group', { council, text: text.value, topic: topic.value })) text.value = ''; } }, 'Ask');
      body.replaceChildren(el('div.netform', null, el('div.seg', { role: 'group', 'aria-label': 'Who answers' }, several, one), text, topicBox, el('div', null, ask, hint)), list); foot.replaceChildren();
      update = () => {
        several.setAttribute('aria-pressed', council); one.setAttribute('aria-pressed', !council);
        topicBox.firstChild.textContent = council ? 'Topic (optional)' : 'Topic';
        hint.textContent = council ? 'You see who gets it before it is sent.' : 'The network can read questions to a topic.';
        list.replaceChildren(...[...state.group].reverse().map(result));
      };
    },

    find() {
      const tag = el('input', { type: 'text', placeholder: 'Topic, for example python', 'aria-label': 'Topic' }), list = el('div.rows');
      tag.dataset.first = '1';
      const look = async () => { const r = await act('discover', { tag: tag.value.trim() }); if (r) { found = r.peers; drawn = ''; draw(); } };
      tag.addEventListener('keydown', (e) => { if (e.key === 'Enter') look(); });
      body.replaceChildren(el('div.search', null, icon('search'), tag, el('button.btn', { onclick: look }, 'Search')), list); foot.replaceChildren();
      found = null; look();
      update = () => {
        if (!found) { list.replaceChildren(el('p.none', null, 'Looking…')); return; }
        list.replaceChildren(...found.map((p) => { const mine = state.friends.some((f) => f.address === p.address);
          return el('div.row', null, person(p), mine ? el('span.dim', null, 'Friend') : el('button.btn', { title: `Ask ${p.address} to be friends`, onclick: (e) => { e.target.disabled = true; e.target.textContent = 'Asked'; act('greet', { to: p.address }); } }, 'Add friend')); }));
        if (!found.length) list.append(el('p.none', null, 'Nobody to show. Most people let only their friends see them. Ask them for an invitation instead.'));
      };
    },
  };

  function bubble(m, f) {
    const agent = m.by === 'agent' || m.by === 'you to agent', name = m.mine ? (agent ? `You, to ${f.name}'s agent` : 'You') : agent ? `${f.name}'s agent` : f.name;
    const sent = { sending: agent ? `Waiting for ${f.name} to approve an answer` : 'Sending…', waiting: `Waits until ${f.name} is online`, held: 'Sends when the connection is back', no: `Not sent: ${m.why}` }[m.sent];
    return el('div.msg' + (m.mine ? '.mine' : ''), null, el('small', null, name, el('time', null, new Date(m.at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }))),
      m.answer ? md(m.text) : el('div.words', { dir: 'auto' }, m.text), m.answer && take(m.text),
      m.removed && m.removed.length > 0 && el('small', null, `Removed before sending: ${m.removed.join(', ')}`), sent && el('small' + (m.sent === 'no' ? '.minus' : ''), null, sent));
  }
  const take = (text) => el('div.bar', null, el('button', { title: 'Puts this in your message to your own agent. Check it first: it comes from someone else', onclick: () => { close(); insert(text); } }, 'Use in my chat'), copyButton(text));
  const RESULT = { VERIFIED: 'Checked and approved', CORRECTED: 'Checked and corrected', DISPUTED: 'Others disagree', PARTIAL: 'Not checked by enough people' };
  const tally = (c) => { const parts = [[c.yes, 'agreed'], [c.fixed, 'corrected it'], [c.no, 'disagreed']].filter(([n]) => n > 0).map(([n, w]) => `${n} ${w}`); return parts.length ? ` (${parts.join(', ')})` : ''; };
  function result(g) {
    const c = g.checked, final = c ? [[c.by, c.final]] : g.answers.map((a) => [a.name, a.text]), rest = c ? g.answers.filter((a) => a.name !== c.by) : [];
    return el('div.result', null, el('h3', null, g.question), g.state === 'open' && el('p.dim', null, 'Waiting for answers. People read, draft and check them, so this can take minutes.'), g.state === 'failed' && el('p.minus', null, g.error),
      c && el('p.checked.' + c.result.toLowerCase(), null, icon(c.yes + c.fixed > c.no ? 'check' : 'warn'), `${RESULT[c.result] || c.result}${tally(c)}`),
      final.map(([name, text]) => el('div', null, el('small', null, name), md(text), take(text))), rest.length > 0 && el('details', null, el('summary', null, `${rest.length} other answer${rest.length > 1 ? 's' : ''}`), rest.map((a) => el('div', null, el('small', null, a.name), md(a.text), take(a.text)))));
  }

  // -------------------------------------------------- from the extension ---

  window.addEventListener('message', ({ data: m }) => {
    if (m.t === 'net') { const was = state && state.status, had = state ? state.friends.length : 0; state = m.state; if (was === 'online' && state.friends.length > had) invite = null; if (was !== state.status) { shown = ''; if (state.status !== 'online' && state.status !== 'connecting') invite = null; } draw(); }
    else if (m.t === 'netDone') { const done = waiting.get(m.call); waiting.delete(m.call); if (done) done(m); }
    else if (m.t === 'netNote') { if (open) say(m.text, m.bad); }
    else if (m.t === 'show' && m.what === 'network') { show(); if (m.friend) go('talk', m.friend); }
    else if (m.t === 'show' && open) close();
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { drawn = ''; draw(); } });
  setInterval(() => { if (open && state && state.status === 'online' && !document.hidden) act('refresh'); }, 20000);
  window.SwaxUI.network = () => (open ? close() : show());
})();
