// The mail recipients in Settings > Reports: one column for the reports, one for reports and logs.
// Stands on its own: app.js calls MailRecipients.open() when the tab is opened. Nothing is sent to the
// server before "Save". Addresses are only ever set as text.
//
//   MailRecipients.open(box, request)
//     box      the element to draw in
//     request  async (method, url, body) => the answer; throws an Error with a sentence for the person
(function () {
  const URL = '/api/mail/recipients';
  const COLUMNS = [
    { key: 'reports', title: 'Reports only', about: 'Get the scheduled PDF reports.', other: 'Move to reports and logs' },
    { key: 'logs', title: 'Reports and logs', about: 'Get the reports, plus fault mails with log details and machine status mails.', other: 'Move to reports only' },
  ];
  const NAMES = { reports: 'reports', faults: 'fault mails', status: 'machine status mails' };
  const state = { box: null, request: null, lists: { reports: [], logs: [] }, saved: '', without: {}, typed: {}, busy: false, message: ['', ''], ready: false };

  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    return node;
  };
  const button = (cls, text, onClick, label) => {
    const node = el('button', cls, text);
    node.type = 'button';
    node.disabled = state.busy;
    if (label) node.setAttribute('aria-label', label);
    node.addEventListener('click', onClick);
    return node;
  };
  const changed = () => state.ready && JSON.stringify(state.lists) !== state.saved;
  const say = (text, kind) => { state.message = [text, kind || '']; };

  function take(answer) {
    state.lists = { reports: [...answer.reports], logs: answer.reports_and_logs.map(entry => entry.address) };
    state.without = Object.fromEntries(answer.reports_and_logs.map(entry => [entry.address, entry.without]));
    state.saved = JSON.stringify(state.lists);
    state.ready = true;
  }

  // Takes what is typed in a column's field into its list. False when it cannot be added.
  function add(key) {
    const address = (state.typed[key] || '').trim();
    if (!address) return true;
    const same = a => a.toLowerCase() === address.toLowerCase();
    if (!/^[^\s@,;<>"]+@[^\s@,;<>"]+\.[^\s@,;<>"]+$/.test(address)) { say(`"${address}" is not a valid mail address.`, 'err'); return false; }
    for (const column of COLUMNS) {
      if (state.lists[column.key].some(same)) { say(`${address} is already under "${column.title}".`, 'err'); return false; }
    }
    state.lists[key].push(address);
    state.typed[key] = '';
    say('');
    return true;
  }

  function row(column, address) {
    const item = el('li', 'mailr-row');
    const text = el('div', 'mailr-address', address);
    const without = column.key === 'logs' ? (state.without[address] || []) : [];
    if (without.length) text.append(el('div', 'mailr-note', `Without ${without.map(name => NAMES[name]).join(' and ')}`));
    const drop = () => { state.lists[column.key] = state.lists[column.key].filter(a => a !== address); say(''); };
    const target = column.key === 'logs' ? 'reports' : 'logs';
    item.append(text,
      button('btn-ghost', 'Move', () => { drop(); state.lists[target].push(address); draw(); }, `${column.other}: ${address}`),
      button('btn-ghost', 'Remove', () => { drop(); draw(); }, `Remove ${address}`));
    item.children[1].title = column.other;
    return item;
  }

  function draw(focus) {
    const { box } = state;
    if (!box) return;
    box.textContent = '';
    const columns = el('div', 'mailr-columns');
    for (const column of COLUMNS) {
      const part = el('section', 'mailr-column');
      const list = el('ul', 'mailr-list');
      for (const address of state.lists[column.key]) list.append(row(column, address));
      if (state.ready && !state.lists[column.key].length) {
        list.append(el('li', 'mailr-none', column.key === 'logs' ? 'Nobody: faults will not be mailed to anyone.' : 'Nobody'));
      }
      const form = el('form', 'mailr-add');
      const input = el('input', 'input');
      input.type = 'text';
      input.inputMode = 'email';
      input.autocomplete = 'off';
      input.spellcheck = false;
      input.placeholder = 'name@example.com';
      input.value = state.typed[column.key] || '';
      input.disabled = state.busy || !state.ready;
      input.setAttribute('aria-label', `Add an address: ${column.title}`);
      input.addEventListener('input', () => { state.typed[column.key] = input.value; });
      const plus = el('button', 'btn-ghost', 'Add');
      plus.type = 'submit';
      plus.disabled = input.disabled;
      form.append(input, plus);
      form.addEventListener('submit', event => { event.preventDefault(); add(column.key); draw(column.key); });
      part.append(el('h5', 'mailr-title', column.title), el('p', 'mailr-about', column.about), list, form);
      columns.append(part);
      if (focus === column.key) setTimeout(() => input.focus(), 0);
    }
    const save = button('btn-primary', state.busy ? 'Saving…' : 'Save', store);
    save.disabled = state.busy || !state.ready;
    const actions = el('div', 'mailr-actions');
    actions.append(save);
    if (changed()) actions.append(button('btn-ghost', 'Undo changes', () => { state.lists = JSON.parse(state.saved); state.typed = {}; say(''); draw(); }));
    const [text, kind] = state.message;
    const status = el('span', `mailr-status${kind ? ` is-${kind}` : ''}`, text || (changed() ? 'Not saved yet' : ''));
    status.setAttribute('role', 'status');
    actions.append(status);
    box.append(el('h4', 'mailr-head', 'Who gets the mails'), columns, actions);
  }

  async function store() {
    if (state.busy) return;
    for (const column of COLUMNS) if (!add(column.key)) { draw(column.key); return; }    // typed, but "Add" not pressed
    if (!changed()) { say('Nothing to save.'); draw(); return; }
    state.busy = true;
    say('');
    draw();
    try {
      take(await state.request('PUT', URL, { reports: state.lists.reports, reports_and_logs: state.lists.logs }));
      say('Saved. The next mail goes to these addresses.', 'ok');
    } catch (e) {
      say(e.message, 'err');                    // what was typed stays, so it can be saved again
    }
    state.busy = false;
    draw();
  }

  async function open(box, request) {
    if (!box) return;
    Object.assign(state, { box, request });
    if (changed() || state.busy) { draw(); return; }          // unsaved changes survive another tab
    say(state.ready ? '' : 'Loading…');
    draw();
    try {
      take(await request('GET', URL));
      say('');
    } catch (e) {
      say(`The addresses could not be loaded: ${e.message}`, 'err');
    }
    draw();
  }

  window.MailRecipients = { open };
})();
