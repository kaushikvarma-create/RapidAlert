// The message shown when a camera is not added because the system has it already.
// Stands on its own: app.js calls DuplicateDialog.show() and falls back to a short notice when this
// file did not load. Names come from devices and people, so text is only ever set as text.
//
//   DuplicateDialog.show([{ name, camera, reason, detail }], onShow)
//     name    what was typed or ticked        camera  the camera that is in the way
//     reason  'stream' | 'name'               detail  the server's sentence
//     onShow  called with a camera's name when "Show existing camera" is clicked
(function () {
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    return node;
  };

  function sentence(item) {
    if (item.reason === 'stream') return `${item.name}: this camera is already in the system as ${item.camera}.`;
    return `${item.name}: ${item.detail || `the name is already used by ${item.camera}.`}`;
  }

  function show(items, onShow) {
    if (!Array.isArray(items) || !items.length) return;
    document.getElementById('duplicate-dialog')?.remove();
    const nameOnly = items.every(item => item.reason === 'name');
    const one = items.length === 1;
    const dialog = el('dialog', 'dup-dialog');
    dialog.id = 'duplicate-dialog';
    dialog.setAttribute('aria-labelledby', 'dup-title');
    const title = el('h3', '', nameOnly ? (one ? 'This name is already in use' : 'These names are already in use')
      : (one ? 'This camera is already added' : `${items.length} cameras were not added`));
    title.id = 'dup-title';
    const list = el('div', 'dup-list');
    for (const item of items) list.append(el('p', '', sentence(item)));
    const note = el('p', 'dup-note', nameOnly ? 'Every camera needs its own name. The existing camera was not changed.'
      : 'Each camera can be added only once. The existing camera was not changed.');
    const actions = el('div', 'dup-actions');
    if (one && items[0].camera && typeof onShow === 'function') {
      const open = el('button', 'btn-ghost', 'Show existing camera');
      open.type = 'button';
      open.addEventListener('click', () => { dialog.close(); onShow(items[0].camera); });
      actions.append(open);
    }
    const ok = el('button', 'btn-primary', 'OK');
    ok.type = 'button';
    ok.autofocus = true;
    ok.addEventListener('click', () => dialog.close());
    actions.append(ok);
    dialog.append(title, list, note, actions);
    dialog.addEventListener('close', () => dialog.remove());
    document.body.append(dialog);
    dialog.showModal();
  }

  window.DuplicateDialog = { show };
})();
