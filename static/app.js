'use strict';

const $ = (s, el = document) => el.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

// ------------------------------------------------------------------ lokalizace (katalogy v static/i18n/*.yaml, viz i18n.py)

const I18N = { lang: 'en', locale: 'en-GB', texts: {}, plural: null };

/** Text v aktuálním jazyce s doplněnými {proměnnými}. Chybí-li, vrátí klíč (je hned vidět, co chybí). */
function t(key, params = {}) {
  let s = I18N.texts[key];
  if (s && typeof s === 'object') s = s[I18N.plural.select(params.count ?? 0)] ?? s.other;
  if (typeof s !== 'string') s = String(key ?? '');
  return s.replace(/\{([A-Za-z_][A-Za-z0-9_]*)\}/g, (m, k) => (k in params ? String(params[k]) : m));
}
/** Množné číslo: tn('messages.count', 5) → „5 zpráv“. */
const tn = (key, count, params = {}) => t(key, { ...params, count });
/** Bezpečné HTML z překladu: vše escapované, jediné formátování je **tučně** a prázdný řádek (odstavec). */
const tHtml = (key, params) => {
  const paras = esc(t(key, params)).replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').split(/\n\s*\n/);
  return paras.length < 2 ? paras[0] : paras.map(x => `<span class="para">${x.trim()}</span>`).join('');
};

/** Doplní texty do statického HTML: data-i18n (obsah), data-i18n-title, -placeholder, -aria-label. */
function applyI18n(root = document) {
  root.querySelectorAll('[data-i18n]').forEach(el => { el.innerHTML = tHtml(el.dataset.i18n); });
  for (const attr of ['title', 'placeholder', 'aria-label']) {
    root.querySelectorAll(`[data-i18n-${attr}]`).forEach(el => el.setAttribute(attr, t(el.dataset[
      'i18n' + attr.replace(/(^|-)([a-z])/g, (m, d, c) => c.toUpperCase())])));
  }
}

let i18nInfo = null;  // poslední odpověď /api/i18n (jazyky pro Nastavení)
async function loadI18n(reload = false) {
  i18nInfo = await api('/api/i18n' + (reload ? '?reload=1' : ''));
  state.i18nGeneration = i18nInfo.generation;  // verze katalogu: pollSync pozná aktualizaci překladu na pozadí
  const c = i18nInfo.catalog;
  Object.assign(I18N, { lang: c.language, locale: c.locale, texts: c.texts });
  try { I18N.plural = new Intl.PluralRules(c.locale); } catch { I18N.plural = new Intl.PluralRules('en'); }
  document.documentElement.lang = c.language;
  applyI18n();
  document.querySelectorAll('template').forEach(tpl => applyI18n(tpl.content));  // okna zprávy
}

const COLORS = ['#2563eb', '#db2777', '#059669', '#d97706', '#7c3aed', '#0891b2', '#dc2626', '#65a30d'];

const PRESETS = {
  gmail: { imap: ['imap.gmail.com', 993, 'ssl'], smtp: ['smtp.gmail.com', 465, 'ssl'],
    domains: ['gmail.com', 'googlemail.com'],
    note: 'preset.gmail' },
  seznam: { imap: ['imap.seznam.cz', 993, 'ssl'], smtp: ['smtp.seznam.cz', 465, 'ssl'],
    domains: ['seznam.cz', 'email.cz', 'post.cz', 'spoluzaci.cz', 'stream.cz'],
    note: 'preset.seznam' },
  centrum: { imap: ['imap.centrum.cz', 993, 'ssl'], smtp: ['smtp.centrum.cz', 465, 'ssl'],
    domains: ['centrum.cz'], note: '' },
  icloud: { imap: ['imap.mail.me.com', 993, 'ssl'], smtp: ['smtp.mail.me.com', 587, 'starttls'],
    domains: ['icloud.com', 'me.com', 'mac.com'],
    note: 'preset.icloud' },
  yahoo: { imap: ['imap.mail.yahoo.com', 993, 'ssl'], smtp: ['smtp.mail.yahoo.com', 465, 'ssl'],
    domains: ['yahoo.com'], note: 'preset.yahoo' },
  outlook: { imap: ['outlook.office365.com', 993, 'ssl'], smtp: ['smtp.office365.com', 587, 'starttls'],
    domains: ['outlook.com', 'hotmail.com', 'live.com', 'outlook.cz'],
    note: 'preset.outlook' },
};

const state = {
  accounts: [], folders: {}, folderErrors: {}, authErrors: {},
  view: { type: 'unified', filter: 'important' },  // výchozí pohled po startu: Důležité
  viewUnread: null,
  settings: null,         // nastavení aplikace (z /api/settings)
  userFolders: [],        // uživatelské složky (z /api/user-folders)
  editingFolder: null,    // id složky v dialogu konfigurace
  messages: [], page: 0, hasMore: false, query: '', listErrors: [], listLoading: false,
  unreadOnly: false,      // přepínač „Jen nepřečtené“ – platí jen do opuštění složky
  selected: new Set(),    // klíče vybraných zpráv (Ctrl/Shift + klik) – pro drag & drop a hromadné mazání
  anchor: null,           // klíč zprávy, od které se počítá výběr se Shiftem
  dragItems: null,        // právě přetahované zprávy
  trashTotal: 0,          // počet zpráv ve Smazaných (všechny, ne jen nepřečtené)
  spamUnread: 0,          // nepřečtené zprávy ve spamu (všechny účty)
  current: null,          // { accountId, folder, uid, data }
  context: [],            // související zprávy aktuální zprávy
  ctxSelected: new Set(), // klíče zpráv vybraných v Kontextu (Ctrl/Shift + klik) – pro hromadné akce
  ctxAnchor: null,        // klíč zprávy v Kontextu, od které se počítá výběr se Shiftem
  showImages: false,
  originalColors: false,  // otevřená HTML zpráva v tmavém režimu bez inverze barev („Zobrazit v původních barvách“)
  editingId: null,
};
let listToken = 0;

// Každá zpráva doručené pošty patří právě do jednoho z těchto pohledů (žádný souhrnný seznam navíc).
// ToDo: zprávy označené k vyřízení; číslo u něj je celkový počet zpráv, ne nepřečtené.
const UNIFIED_VIEWS = [['todo', 'view.todo'], ['important', 'view.important'], ['fyi', 'view.fyi'], ['unimportant', 'view.unimportant'],
                       ['notifications', 'view.notifications']];
const UNIFIED_LABELS = Object.fromEntries(UNIFIED_VIEWS);
const unifiedTitle = view => (UNIFIED_LABELS[view] ? t(UNIFIED_LABELS[view]) : '');  // mimo pohledy (složka, Archiv) prázdné
// Ikona přílohy (sponka) v seznamu zpráv a v Kontextu
const clipIcon = () => `<svg class="clip" viewBox="0 0 24 24" role="img" aria-label="${esc(t('message.attachment'))}"><title>${esc(t('message.hasAttachment'))}</title>`
  + '<path d="M21.4 11.1l-9.2 9.2a6 6 0 0 1-8.5-8.5l9.2-9.2a4 4 0 0 1 5.7 5.7l-9.2 9.2a2 2 0 0 1-2.8-2.8l8.5-8.5"/></svg>';
// Kategorie, které určuje uživatel (tlačítka v Třídění, pravidla v Nastavení)
const CATEGORIES = {
  unimportant: { act: 'unimportant', setting: 'unimp', get title() { return t('view.unimportant'); } },
  notifications: { act: 'notification', setting: 'notify', get title() { return t('view.notifications'); } },
};

// ------------------------------------------------------------------ utility

// Desktop: stránka běží na virtuální doméně WebView2 a Python volá přes most pywebview (žádný server).
// Vývoj (tools/dev_server.py): běžné HTTP požadavky na lokální server.
const DESKTOP = location.hostname === 'mailer-app.example';
const bridgeReady = new Promise(resolve => {
  if (window.pywebview?.api?.request) resolve();
  else window.addEventListener('pywebviewready', () => resolve(), { once: true });
});

async function api(path, { method = 'GET', body } = {}) {
  let r, data = null;
  if (DESKTOP) {
    await bridgeReady;
    const res = await window.pywebview.api.request(method, path, body === undefined ? null : body);
    r = { ok: res.status >= 200 && res.status < 300, status: res.status };
    data = res.data;
  } else {
    const opts = { method, headers: {} };
    if (method !== 'GET') opts.headers['X-Mailer'] = '1';
    if (body !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    r = await fetch(path, opts);
    try { data = await r.json(); } catch { /* prázdná odpověď */ }
  }
  if (!r.ok) {
    const err = new Error(data?.error || `Chyba serveru (${r.status})`);
    err.status = r.status;
    err.data = data;
    throw err;
  }
  return data;
}

let toastTimer;
function toast(msg, isError = false) {
  const el = $('#toast');
  el.textContent = msg;
  el.className = 'show' + (isError ? ' error' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.className = ''), isError ? 6000 : 3000);
}

const accById = id => state.accounts.find(a => a.id === id);
const accColor = id => COLORS[Math.max(0, state.accounts.findIndex(a => a.id === id)) % COLORS.length];
const enc = encodeURIComponent;

function fmtDate(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000), now = new Date();
  if (d.toDateString() === now.toDateString())
    return d.toLocaleTimeString(I18N.locale, { hour: '2-digit', minute: '2-digit' });
  if (d.getFullYear() === now.getFullYear())
    return d.toLocaleDateString(I18N.locale, { day: 'numeric', month: 'numeric' });
  return d.toLocaleDateString(I18N.locale);
}
const fmtFull = ts => (ts ? new Date(ts * 1000).toLocaleString(I18N.locale) : '');
const fmtDay = ts => new Date(ts * 1000).toLocaleDateString(I18N.locale);
function fmtSize(n) {
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(0) + ' kB';
  return (n / 1024 / 1024).toFixed(1) + ' MB';
}
function fmtAddr(a) {  // stejný tvar jako adresy vybrané z našeptávání
  return fmtContact({ name: a.name, email: a.addr });
}
const shortAddr = list => (list || []).map(a => a.name || a.addr).join(', ') || t('common.unknown');
const badge = n => (n ? `<span class="badge">${n}</span>` : '');
// Zprávy bez předmětu: backend posílá prázdný předmět, starší data v mezipaměti mají český zástupný text.
const realSubject = s => (s && s !== '(bez předmětu)' ? s : '');
const shownSubject = s => realSubject(s) || t('message.noSubject');
const zprav = n => tn('messages.count', n);
const keyOf = m => `${m.account_id}|${m.folder}|${m.uid}`;
const curKey = cur => (cur ? `${cur.accountId}|${cur.folder}|${cur.uid}` : null);
const selectedItems = () => state.messages.filter(m => state.selected.has(keyOf(m)));
const SPAM_ICON = '<svg class="folder-ico" viewBox="0 0 24 24"><path d="M12 2l9 4v6c0 5-4 9-9 10-5-1-9-5-9-10V6zM12 8v5M12 16v.5"/></svg>';
const SENT_ICON = '<svg class="folder-ico" viewBox="0 0 24 24"><path d="M22 2L11 13M22 2l-7 20-4-9-9-4z"/></svg>';
const ARCHIVE_ICON = '<svg class="folder-ico" viewBox="0 0 24 24"><path d="M3 4h18v4H3zM5 8v12h14V8M10 12h4"/></svg>';
const TRASH_ICON = '<svg class="folder-ico" viewBox="0 0 24 24"><path d="M3 6h18M8 6V4h8v2M6 6l1 14h10l1-14M10 10v7M14 10v7"/></svg>';

function folderRole(accountId, folder) {
  return (state.folders[accountId] || []).find(f => f.name === folder)?.role;
}

// ------------------------------------------------------------------ sidebar

async function loadAccounts() {
  state.accounts = await api('/api/accounts');
  renderSidebar();
  if ($('#settingsDialog').open) renderSettingsList();
  // Složky se načítají na pozadí – na ně se nečeká (seznam zpráv se zobrazí hned z databáze).
  state.accounts.forEach(a => loadFolders(a.id));
}

async function loadFolders(id) {
  try {
    state.folders[id] = await api(`/api/accounts/${id}/folders`);
    delete state.folderErrors[id];
  } catch (e) {
    state.folderErrors[id] = e.message;
  }
  renderSidebar();
}

const NAV_SEP = '<div class="nav-sep" role="separator"></div>';  // linka mezi skupinami položek levého sloupce

function renderSidebar() {
  let h = '';
  {  // pohledy jsou vidět vždy, i bez účtu (jen prázdné)
    const vu = state.viewUnread || {};
    for (const [filter, label] of UNIFIED_VIEWS) {
      const active = state.view.type === 'unified' && state.view.filter === filter;
      h += `<div class="nav-item unified ${active ? 'active' : ''}" data-unified="${filter}"
              ${filter === 'todo' ? `title="${esc(t('nav.todoTitle'))}"` : ''}>
              <span class="label">${esc(t(label))}</span>${badge(vu[filter])}</div>`;
      if (filter === 'todo') h += NAV_SEP;
    }
    h += NAV_SEP;
    // Archiv: archivované zprávy všech účtů; nepřečtené nepočítá
    h += `<div class="nav-item unified archive-item ${state.view.type === 'archive' ? 'active' : ''}" data-archive
            title="${esc(t('nav.archiveTitle'))}">${ARCHIVE_ICON}<span class="label">${esc(t('view.archive'))}</span></div>`;
    // vlastní složky aplikace: hned za Archivem
    if (state.accounts.length) {
      for (const f of state.userFolders) {
        const active = state.view.type === 'ufolder' && state.view.id === f.id;
        const facc = accById(f.account_id);
        const tip = facc ? `${f.name} – ${facc.name || facc.email}: ${decodeFolderName(f.imap_name)}` : t('nav.folderNoAccount', { name: f.name });
        h += `<div class="nav-item ufolder-item ${active ? 'active' : ''}" data-ufolder="${f.id}" title="${esc(tip)}">
            <svg class="folder-ico" viewBox="0 0 24 24" style="color:${facc ? accColor(facc.id) : 'var(--danger)'}"><path d="M3 6a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>
            <span class="label">${esc(f.name)}</span>${facc ? badge(f.unread) : `<span class="warn-mark" title="${esc(t('folder.setTargetAccount'))}">!</span>`}
            <button class="icon-btn small edit" data-edit-folder="${f.id}" title="${esc(t('nav.folderSettings'))}">⚙</button>
          </div>`;
      }
    }
    h += NAV_SEP;
    // Odeslané: odeslaná pošta všech účtů
    h += `<div class="nav-item unified sent-item ${state.view.type === 'sent' ? 'active' : ''}" data-sent
            title="${esc(t('nav.sentTitle'))}">${SENT_ICON}<span class="label">${esc(t('view.sent'))}</span></div>`;
    h += NAV_SEP;
    // Spam: spam všech účtů (kdyby tam něco spadlo omylem); číslo = nepřečtené
    h += `<div class="nav-item unified spam-item ${state.view.type === 'spam' ? 'active' : ''}" data-spam
            title="${esc(t('nav.spamTitle'))}">${SPAM_ICON}<span class="label">${esc(t('view.spam'))}</span>
            ${state.spamUnread ? `<span class="badge total">${state.spamUnread}</span>` : ''}</div>`;
    // Smazané: koše všech účtů; číslo = celkový počet zpráv (všechny jsou přečtené)
    h += `<div class="nav-item unified trash-item ${state.view.type === 'trash' ? 'active' : ''}" data-trash
            title="${esc(t('nav.trashTitle'))}">${TRASH_ICON}<span class="label">${esc(t('view.trash'))}</span>
            ${state.trashTotal ? `<span class="badge total">${state.trashTotal}</span>` : ''}</div>`;
    h += NAV_SEP;
  }
  if (!state.accounts.length) h += `<p class="muted pad">${esc(t('nav.noAccounts'))}</p>`;
  if (state.dragItems) setTimeout(markDropCandidates, 0);  // překreslení během přetahování
  if (state.accounts.length) h += `<div class="nav-section">${esc(t('nav.accounts'))}</div>`;
  for (const a of state.accounts) {
    // Účet není seznam zpráv (ty jsou v pohledech a složkách nahoře) – kliknutí otevře jeho nastavení.
    const authError = state.authErrors[a.id];
    const error = authError || state.folderErrors[a.id];
    h += `<div class="nav-item account-item" data-acc="${a.id}"
            title="${esc(error ? error : t('nav.accountSettings', { email: a.email }))}">
        <span class="dot" style="background:${accColor(a.id)}"></span>
        <span class="label">${esc(a.name || a.email)}</span>
        ${error ? `<button class="icon-btn small warn" data-retry="${esc(a.id)}"
          title="${esc(authError ? t('account.reauthWarning', { account: a.name, error }) : t('nav.accountError', { error }))}">!</button>` : ''}
      </div>`;
  }
  $('#accounts').innerHTML = h;
}

$('#accounts').addEventListener('click', e => {
  const el = e.target.closest('[data-edit-folder],[data-ufolder],[data-retry],[data-trash],[data-spam],[data-sent],[data-archive],[data-unified],[data-acc]');
  if (!el) return;
  if (el.hasAttribute('data-trash')) return setView({ type: 'trash' });
  if (el.hasAttribute('data-archive')) return setView({ type: 'archive' });
  if (el.hasAttribute('data-sent')) return setView({ type: 'sent' });
  if (el.hasAttribute('data-spam')) return setView({ type: 'spam' });
  if (el.dataset.editFolder) return openFolderDialog(+el.dataset.editFolder);
  if (el.dataset.ufolder) {
    const f = state.userFolders.find(x => x.id === +el.dataset.ufolder);
    return setView({ type: 'ufolder', id: +el.dataset.ufolder, title: f?.name || t('common.folder') });
  }
  if (el.dataset.retry) {
    if (state.authErrors[el.dataset.retry]) return openReauth(el.dataset.retry);
    api('/api/sync', { method: 'POST' }).catch(() => {});
    return loadFolders(el.dataset.retry);
  }
  if (el.dataset.unified) return setView({ type: 'unified', filter: el.dataset.unified });
  openAccountDialog(el.dataset.acc);
});

// --- kontextové menu položek levého panelu (pravé tlačítko myši)

/** Co položka panelu představuje: cíl pro „Označit vše jako přečtené“, počet nepřečtených a akce Nastavení. */
function navItemInfo(el) {
  if (el.hasAttribute('data-trash'))
    return { label: t('view.trash'), target: null, unread: 0, readNote: t('nav.trashAlwaysRead'),
             settings: () => openSettings('trash') };
  if (el.hasAttribute('data-archive'))
    return { label: t('view.archive'), target: null, unread: 0, readNote: t('nav.archiveNoUnread'),
             settings: () => openSettings('archive') };  // jen vysvětlení, nastavení nemá
  if (el.hasAttribute('data-sent'))
    return { label: t('view.sent'), target: null, unread: 0, readNote: t('nav.sentAlwaysRead'),
             settings: () => openSettings('sent') };  // jen vysvětlení, nastavení nemá
  if (el.hasAttribute('data-spam'))
    return { label: t('view.spam'), target: { type: 'spam' }, unread: state.spamUnread, settings: () => openSettings('spam') };
  if (el.dataset.unified) {
    const view = el.dataset.unified;
    return { label: unifiedTitle(view), target: { type: 'unified', view }, unread: state.viewUnread?.[view] || 0,
             settings: () => openSettings(view) };  // ToDo, Důležité a Vzít na vědomí: vysvětlení
  }
  if (el.dataset.ufolder) {
    const f = state.userFolders.find(x => x.id === +el.dataset.ufolder);
    if (!f) return null;
    return { label: f.name, target: accById(f.account_id) ? { type: 'ufolder', id: f.id } : null, unread: f.unread || 0,
             settings: () => openFolderDialog(f.id) };
  }
  if (el.dataset.acc) {
    const a = accById(el.dataset.acc);
    const inbox = (state.folders[el.dataset.acc] || []).find(x => x.role === 'inbox');
    return { label: a?.name || a?.email || '', target: { type: 'account', account_id: el.dataset.acc },
             unread: inbox?.unseen || 0, settings: () => openAccountDialog(el.dataset.acc) };
  }
  return null;
}

let ctxActions = [];
function openContextMenu(x, y, items) {
  const menu = $('#ctxMenu');
  ctxActions = items.map(i => i.run);
  menu.innerHTML = items.map((i, n) => i.separator ? '<div class="menu-sep" role="separator"></div>'
    : `<button type="button" role="menuitem" data-ctx="${n}" class="${i.danger ? 'danger' : ''}" ${i.disabled ? 'disabled' : ''} title="${esc(i.title || '')}">${esc(i.text)}</button>`).join('');
  menu.hidden = false;
  // v okně: menu nesmí přetéct přes pravý / dolní okraj
  const r = menu.getBoundingClientRect();
  menu.style.left = Math.min(x, innerWidth - r.width - 4) + 'px';
  menu.style.top = Math.min(y, innerHeight - r.height - 4) + 'px';
  menu.querySelector('button:not([disabled])')?.focus();
}
function closeContextMenu() {
  $('#ctxMenu').hidden = true;
  document.querySelectorAll('.ctx-target').forEach(el => el.classList.remove('ctx-target'));
}

$('#accounts').addEventListener('contextmenu', e => {
  const el = e.target.closest('.nav-item');
  const info = el && navItemInfo(el);
  if (!info) return;
  e.preventDefault();
  openContextMenu(e.clientX, e.clientY, [
    { text: t('menu.markAllRead'), disabled: !info.target || !info.unread,
      title: !info.target ? (info.readNote || t('nav.folderNoAccountShort')) : (!info.unread ? t('menu.noUnread') : ''),
      run: () => markAllRead(info) },
    { text: t('menu.settings'), disabled: !info.settings, title: info.settingsNote || '', run: info.settings },
  ]);
});
$('#ctxMenu').addEventListener('click', e => {
  const b = e.target.closest('[data-ctx]');
  if (!b || b.disabled) return;
  closeContextMenu();
  ctxActions[+b.dataset.ctx]?.();
});
document.addEventListener('mousedown', e => { if (!e.target.closest('#ctxMenu')) closeContextMenu(); });
// Escape: zavře kontextové menu; když žádné otevřené není, zruší výběr v Kontextu
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  if (!$('#ctxMenu').hidden) return closeContextMenu();
  if (state.ctxSelected.size && !anyModalOpen()) { clearContextSelection(); renderContext(); }
});
window.addEventListener('blur', closeContextMenu);
window.addEventListener('resize', closeContextMenu);
$('#accounts').addEventListener('scroll', closeContextMenu, { passive: true });
$('#messages').addEventListener('scroll', closeContextMenu, { passive: true });
$('#contextBody').addEventListener('scroll', closeContextMenu, { passive: true });

/** Označit vše jako přečtené – v UI hned (seznam i počty), server na pozadí. */
async function markAllRead(info) {
  const tg = info.target, v = state.view;
  const isCurrent = (tg.type === 'unified' && v.type === 'unified' && v.filter === tg.view)
    || (tg.type === 'ufolder' && v.type === 'ufolder' && v.id === tg.id)
    || (tg.type === 'spam' && v.type === 'spam')
    || (tg.type === 'account' && v.type === 'folder' && v.accountId === tg.account_id && v.folder === 'INBOX');
  if (isCurrent) {  // zobrazený seznam hned
    state.messages.forEach(m => { m.seen = true; });
    renderList();
  }
  try {
    const res = await api('/api/mark-all-read', { method: 'POST', body: tg });
    toast(res.count ? tn('menu.markedRead', res.count, { folder: info.label }) : t('menu.nothingUnread', { folder: info.label }));
  } catch (err) { toast(err.message, true); }
  await pollSync();                                    // počty v levém panelu
  loadList({ quiet: true, keepLoaded: true });         // seznam z databáze (může se překrývat s cílem)
}

/** Po opuštění Notifikací / Nedůležitých: vše označit jako přečtené (počty hned, server na pozadí). */
function markCategoryRead(cat) {
  const vu = state.viewUnread;
  if (vu && vu[cat]) {
    state.viewUnread = { ...vu, all: Math.max(0, vu.all - vu[cat]), [cat]: 0 };
    renderSidebar();
  }
  api(`/api/categories/${cat}/mark-read`, { method: 'POST' })
    .then(() => pollSync())
    .catch(err => toast(t('category.markReadFailed', { folder: CATEGORIES[cat].title, error: err.message }), true));
}

const viewCategory = v => (v.type === 'unified' && CATEGORIES[v.filter]) ? v.filter : null;

/** reveal = otevřená zpráva, kterou má nový seznam obsahovat a nalistovat (pořadí od serveru). */
function setView(view, reveal = null) {
  const left = viewCategory(state.view);
  if (left && left !== viewCategory(view) && state.settings?.[`${CATEGORIES[left].setting}_mark_read_on_leave`])
    markCategoryRead(left);
  state.view = view;
  if (!reveal) closeMessage();  // zpráva z předchozí sekce nezůstane otevřená
  setUnreadOnly(false);
  state.selected = reveal ? new Set([reveal.key]) : new Set();
  state.anchor = reveal ? reveal.key : null;
  state.query = '';
  $('#searchInput').value = '';
  if (view.type !== 'search') { $('#globalSearchInput').value = ''; state.beforeSearch = null; }
  renderSidebar();
  return loadList({ reveal });
}

function setUnreadOnly(on) {
  state.unreadOnly = on;
  $('#unreadOnly').checked = on;
}
$('#unreadOnly').addEventListener('change', e => {
  state.unreadOnly = e.target.checked;
  loadList();
});

const sameView = (a, b) => a.type === b.type && a.filter === b.filter && a.id === b.id
  && a.accountId === b.accountId && a.folder === b.folder;

/** Zprávu otevřenou mimo seznam (z pravého sloupce) najde v levém sloupci: přepne na pohled, kde je,
 *  načte seznam aspoň po ni a odroluje na ni. */
async function revealInList(cur) {
  let res;
  try {
    res = await api(`/api/accounts/${cur.accountId}/messages/${cur.uid}/locate?folder=${enc(cur.folder)}`);
  } catch { return; }  // nenalezeno – seznam zůstane, jak je
  if (state.current !== cur || !res.view) return;
  const key = curKey(cur);
  if (sameView(res.view, state.view) && !state.query && state.messages.some(m => keyOf(m) === key))
    return scrollToActive();
  const reveal = { key, position: res.position ?? 0 };
  if (sameView(res.view, state.view)) {  // stejný pohled, jen zpráva ještě není načtená (nebo je zapnuté hledání)
    state.query = '';
    $('#searchInput').value = '';
    setUnreadOnly(false);
    await loadList({ reveal, quiet: true });
  } else await setView(res.view, reveal);
  if (state.current === cur && cur.data) markListedSeen(cur);
}

function markListedSeen(cur) {
  const listed = state.messages.find(m => keyOf(m) === curKey(cur));
  if (listed && !listed.seen) { listed.seen = true; renderList(); }
}

function scrollToActive() {
  $('#messages .msg.active')?.scrollIntoView({ block: 'center' });
}

// ------------------------------------------------------------------ seznam zpráv

async function loadList({ append = false, quiet = false, keepLoaded = false, reveal = null } = {}) {
  const token = ++listToken;
  const v = state.view;
  const loaded = state.messages.length;
  if (!append && !keepLoaded) state.page = 0;
  state.listLoading = true;
  if (!append && !quiet) { state.messages = []; state.listErrors = []; $('#messages').scrollTop = 0; }
  renderList();
  try {
    const qs = new URLSearchParams({ page: state.page });
    if (state.unreadOnly) {  // jen nepřečtené; právě otevřená zpráva v seznamu zůstane, i když je přečtená
      qs.set('unread', '1');
      const cur = state.current;
      if (cur) { qs.set('keep_acc', cur.accountId); qs.set('keep_folder', cur.folder); qs.set('keep_uid', cur.uid); }
    }
    if (state.query) qs.set('q', state.query);                    // filtr (z uložených zpráv)
    const local = state.messages.filter(m => !m.remote).length;   // dohledané ze serveru jsou až na konci
    if (append) qs.set('offset', local);                           // pokračovat za zobrazenými
    else if (reveal) { qs.set('offset', 0); qs.set('limit', reveal.position + 20); }  // rovnou po hledanou zprávu
    else if (keepLoaded && local) { qs.set('offset', 0); qs.set('limit', local); }  // obnovit vše zobrazené
    let res;
    if (v.type === 'search') {
      if (v.adv) for (const [k, val] of Object.entries(v.adv)) { if (val) qs.set(k, val); }
      else qs.set('q', v.q);
      res = await api('/api/search?' + qs);
    }
    else if (v.type === 'unified') { qs.set('filter', v.filter); res = await api('/api/unified?' + qs); }
    else if (v.type === 'ufolder') res = await api(`/api/user-folders/${v.id}/messages?${qs}`);
    else if (v.type === 'trash') res = await api('/api/trash?' + qs);
    else if (v.type === 'spam') res = await api('/api/spam?' + qs);
    else if (v.type === 'sent') res = await api('/api/sent?' + qs);
    else if (v.type === 'archive') res = await api('/api/archive?' + qs);
    else { qs.set('folder', v.folder); res = await api(`/api/accounts/${v.accountId}/messages?${qs}`); }
    if (token !== listToken) return;
    if (append) {  // další stránka patří před dohledané ze serveru (a bez těch, které už tam jsou)
      const remote = state.messages.filter(m => m.remote);
      const have = new Set(state.messages.map(keyOf));
      state.messages = state.messages.filter(m => !m.remote)
        .concat(res.messages.filter(m => !have.has(keyOf(m))), remote);
    } else state.messages = res.messages;
    const cur = state.current, fresh = cur && findListItem(cur);
    if (fresh) { cur.item = fresh; delete cur.view; }  // zařazení otevřené zprávy podle serveru
    if (v.type === 'trash' && !state.query && !state.unreadOnly && res.total != null && res.total !== state.trashTotal) {
      state.trashTotal = res.total;
      renderSidebar();
    }
    if (!append) pruneSelection();
    if (keepLoaded && !state.query && !state.messages.length && loaded) state.page = 0;
    state.hasMore = v.type === 'search' ? false : res.has_more;  // hledání: jedna dávka (nejnovější výsledky)
    state.searchTruncated = v.type === 'search' && res.has_more;
    state.loadMoreFailed = false;
    if (!append || keepLoaded) state.listVersion = res.version ?? null;
    state.listErrors = res.errors || [];
    if (res.auth_errors) updateAuthErrors(res.auth_errors);
  } catch (e) {
    if (token !== listToken) return;
    if (append) { state.page--; state.loadMoreFailed = true; }  // tlačítko „Zkusit znovu“, ne smyčka
    else state.listErrors = [e.message];
  }
  state.listLoading = false;
  renderList();
  if (reveal) scrollToActive();
  setTimeout(maybeLoadMore, 0);  // seznam je pořád kratší než okno → načíst další hned
  if (!append && token === listToken) searchRemote();  // filtr / hledání: dohledat na serveru
}

function renderListErrors() {
  const rows = state.listErrors.map(error => `<div class="list-error">${esc(error)}</div>`);
  for (const account of state.accounts) {
    const error = state.authErrors[account.id];
    if (error) {
      rows.push(`<button type="button" class="list-error" data-reauth="${esc(account.id)}">
        ${esc(t('account.reauthWarning', { account: account.name || account.email, error }))}
        <span class="reauth-action">${esc(t('account.reauthTitle'))}</span></button>`);
    }
  }
  $('#listErrors').innerHTML = rows.join('');
}

function updateAuthErrors(errors) {
  if (JSON.stringify(errors) === JSON.stringify(state.authErrors)) return;
  state.authErrors = errors;
  renderListErrors();
  renderSidebar();
}

$('#listErrors').addEventListener('click', e => {
  const button = e.target.closest('[data-reauth]');
  if (button) openReauth(button.dataset.reauth);
});

// --- dohledání na serveru: zprávy, které lokální filtr nenajde (shoda v textu zprávy, nestažené zprávy)

let remoteToken = 0, remoteTimer = null;

/** Text, který se v aktuálním seznamu hledá (hledání ve veškeré poště, nebo filtr složky). */
const activeQuery = () => (state.view.type === 'search' ? state.view.q : state.query) || '';
/** Pokročilé hledání: kritéria jsou jen v hlavičkách, takže stačí uložené zprávy (bez dohledání na serveru). */
const isAdvSearch = () => state.view.type === 'search' && !!state.view.adv;

function remoteScope() {
  const v = state.view, qs = new URLSearchParams({ q: activeQuery() });
  if (v.type === 'search') qs.set('scope', 'all');
  else if (v.type === 'unified') { qs.set('scope', 'unified'); qs.set('filter', v.filter); }
  else if (v.type === 'ufolder') { qs.set('scope', 'ufolder'); qs.set('id', v.id); }
  else if (['trash', 'spam', 'sent', 'archive'].includes(v.type)) qs.set('scope', v.type);
  else { qs.set('scope', 'folder'); qs.set('account', v.accountId); qs.set('folder', v.folder); }
  if (state.unreadOnly) qs.set('unread', '1');
  return qs;
}

function searchRemote() {
  const token = ++remoteToken;
  clearTimeout(remoteTimer);
  state.remoteStatus = null;
  if (activeQuery().length < 2) return;
  state.remoteStatus = 'searching';
  renderList();
  remoteTimer = setTimeout(async () => {  // až uživatel dopíše
    let res;
    try { res = await api('/api/search/remote?' + remoteScope()); } catch (e) {
      if (token !== remoteToken) return;
      state.remoteStatus = { error: e.message };
      return renderList();
    }
    if (token !== remoteToken || res.stale) return;
    const have = new Set(state.messages.map(keyOf));
    const ids = new Set(state.messages.map(m => m.message_id && `${m.account_id}|${m.message_id}`).filter(Boolean));
    const extra = res.messages.filter(m => !have.has(keyOf(m))
      && !(m.message_id && ids.has(`${m.account_id}|${m.message_id}`))).map(m => ({ ...m, remote: true }));
    state.messages = state.messages.concat(extra);
    state.remoteStatus = { found: extra.length, errors: res.errors || [] };
    renderList();
  }, 450);
}

/** Automatické načítání dalších zpráv, když se seznam posune blízko konce. */
function maybeLoadMore() {
  const el = $('#messages');
  if (!state.hasMore || state.listLoading || state.loadMoreFailed || !state.messages.length) return;
  if (el.scrollTop + el.clientHeight >= el.scrollHeight - 400) {
    state.page++;
    loadList({ append: true });
  }
}

function renderList() {
  const v = state.view;
  const acc = v.type === 'folder' ? accById(v.accountId) : null;
  const isSearch = v.type === 'search';
  const multi = ['unified', 'ufolder', 'trash', 'spam', 'sent', 'archive', 'search'].includes(v.type);  // zprávy z více účtů
  $('#listTitle').textContent = isSearch ? (v.adv ? t('search.titleAdv', { criteria: advSummary(v.adv) }) : t('search.title', { query: v.q })) : v.type === 'unified' ? unifiedTitle(v.filter)
    : v.type === 'trash' ? t('view.trash') : v.type === 'spam' ? t('view.spam') : v.type === 'sent' ? t('view.sent') : v.type === 'archive' ? t('view.archive') : v.type === 'ufolder' ? v.title
    : `${v.title || v.folder} · ${acc?.name || ''}`;
  $('#listTitle').title = $('#listTitle').textContent;
  $('#searchForm').hidden = isSearch;              // výsledky hledání se dál nefiltrují
  $('.unread-toggle').hidden = isSearch;
  $('#advSearchBtn').classList.toggle('on', isSearch && !!v.adv);
  renderTrashFooter();
  renderListErrors();

  const showTo = v.type === 'sent' || (v.type === 'folder' && ['sent', 'drafts'].includes(folderRole(v.accountId, v.folder)));
  const cur = state.current;
  const firstRemote = state.messages.findIndex(m => m.remote);
  $('#messages').innerHTML = state.messages.map((m, i) => {
    const sep = i === firstRemote
      ? `<li class="list-sep">${esc(t('list.moreOnServer'))}</li>` : '';
    const active = cur && cur.accountId === m.account_id && cur.folder === m.folder && cur.uid === m.uid;
    const sel = state.selected.has(keyOf(m));
    return `${sep}<li class="msg ${m.seen ? '' : 'unread'} ${active ? 'active' : ''} ${sel ? 'selected' : ''}" data-i="${i}" draggable="true">
      ${multi ? `<span class="strip" style="background:${accColor(m.account_id)}"></span>` : ''}
      <div class="row1">
        <span class="from">${esc(showTo ? t('list.to', { to: shortAddr(m.to) }) : shortAddr(m.from))}</span>
        ${m.has_attachments ? clipIcon() : ''}
        <span class="date">${m.snoozed_until ? `<span title="${esc(t('list.snoozedUntil', { when: fmtSnooze(m.snoozed_until) }))}">⏰</span> ` : ''}${m.flagged ? '★ ' : ''}${fmtDate(m.date)}</span>
      </div>
      <div class="subject">${esc(shownSubject(m.subject))}</div>
      ${msgTags(m, multi, isSearch)}
    </li>`;
  }).join('') + listTail();
}

/** Tag Vyřešený úkol – stejně v seznamu zpráv i v Kontextu. */
const RESOLVED_TAG = () => `<span class="tag resolved">${esc(t('tag.resolvedTask'))}</span>`;
/** Velikost příloh v MB: do 0,9 MB včetně na desetiny nahoru (0,1 MB…0,9 MB), větší na celé (1 MB, 40 MB). */
function fmtAttachSize(bytes) {
  const MB = 1024 * 1024;
  if (bytes <= 0.9 * MB) {
    const tenths = Math.max(1, Math.ceil(bytes * 10 / MB));
    return `${(tenths / 10).toLocaleString(I18N.locale, { minimumFractionDigits: 1 })} MB`;
  }
  return `${Math.round(bytes / MB).toLocaleString(I18N.locale)} MB`;
}
const attachSizeTag = bytes => `<span class="tag" title="${esc(t('tag.attachSizeTitle'))}">${fmtAttachSize(bytes)}</span>`;

/** Tag účtu zprávy – v seznamu zpráv z více účtů i v Kontextu. */
const accountTag = accId => `<span class="tag">${esc(accById(accId)?.name || '')}</span>`;

/** Tag zařazení zprávy (Důležité, Vzít na vědomí, Nedůležité, Notifikace, ToDo) – jen u zpráv, které do pohledu
 *  patří (doručená pošta, ToDo); jinde je místo ukazuje tag složky. */
const viewTag = view => (unifiedTitle(view) ? `<span class="tag view">${esc(unifiedTitle(view))}</span>` : '');

/** Řádek tagů pod předmětem v seznamu zpráv (vypadá stejně jako v Kontextu): zařazení, účet, ve výsledcích
 *  hledání složka, kde zpráva je, velikost příloh a Vyřešený úkol. */
function msgTags(m, multi, isSearch) {
  const tags = [viewTag(m.view)].filter(Boolean);
  if (multi) tags.push(accountTag(m.account_id));
  if (isSearch && m.folder_label) tags.push(`<span class="tag folder">${esc(m.folder_label)}</span>`);
  if (m.attach_size > 0) tags.push(attachSizeTag(m.attach_size));
  if (m.resolved) tags.push(RESOLVED_TAG());
  return tags.length ? `<div class="msg-tags">${tags.join('')}</div>` : '';
}

/** Smazané: dole počet zpráv a tlačítko Vyprázdnit. */
function renderTrashFooter() {
  const isTrash = state.view.type === 'trash';
  $('#listFooter').hidden = !isTrash;
  if (!isTrash) return;
  $('#trashInfo').textContent = state.trashTotal ? tn('trash.total', state.trashTotal) : t('trash.emptyFolder');
  $('#emptyTrashBtn').disabled = !state.trashTotal;
}

/** Poslední řádek seznamu: spinner při načítání, jinak stav (prázdno / chyba dalších zpráv / dohledávání). */
function listTail() {
  if (state.listLoading) return `<li class="list-tail"><span class="spinner" aria-label="${esc(t('common.loading'))}"></span></li>`;
  if (state.loadMoreFailed)
    return `<li class="list-tail">${esc(t('list.loadMoreFailed'))} <button class="link" id="retryMore">${esc(t('common.tryAgain'))}</button></li>`;
  if (state.hasMore) return '';  // další stránky se načtou při rolování
  const rs = activeQuery() ? state.remoteStatus : null;
  if (rs === 'searching')
    return `<li class="list-tail"><span class="spinner small" aria-hidden="true"></span> ${state.messages.length
      ? esc(t('list.searchingMore')) : esc(t('list.searchingServer'))}</li>`;
  const errs = rs?.errors?.length ? `<div class="error small">${rs.errors.map(esc).join('<br>')}</div>` : '';
  if (rs?.error) return `<li class="list-tail error">${esc(t('list.serverSearchFailed', { error: rs.error }))}</li>`;
  if (!state.messages.length && state.accounts.length && !state.listErrors.length)
    return `<li class="list-tail">${esc(activeQuery() || isAdvSearch() ? t('list.nothingFound') : state.unreadOnly ? t('list.noUnread') : t('list.noMessages'))}${errs}</li>`;
  const more = state.searchTruncated ? `<div class="small">${esc(t('list.truncated'))}</div>` : '';
  if (rs && !rs.found) return `<li class="list-tail muted">${esc(t('list.nothingMoreOnServer'))}${more}${errs}</li>`;
  if (more) return `<li class="list-tail muted">${more}</li>`;
  if (isAdvSearch() && state.messages.length)
    return `<li class="list-tail muted small">${esc(t('list.searchedLocal'))}</li>`;
  return errs ? `<li class="list-tail">${errs}</li>` : '';
}

// Klik = otevřít zprávu; Ctrl+klik = přidat/odebrat z výběru; Shift+klik = výběr rozsahu.
$('#messages').addEventListener('click', e => {
  const li = e.target.closest('li[data-i]');
  if (!li) return;
  const i = +li.dataset.i, m = state.messages[i], k = keyOf(m);
  if (e.shiftKey && state.anchor) {
    const a = state.messages.findIndex(x => keyOf(x) === state.anchor);
    if (a >= 0) {
      const [from, to] = a < i ? [a, i] : [i, a];
      state.selected = new Set(state.messages.slice(from, to + 1).map(keyOf));
      return afterSelectionChange();
    }
  }
  if (e.ctrlKey || e.metaKey) {
    if (state.current && !state.selected.size) state.selected.add(curKey(state.current));
    if (state.selected.has(k)) state.selected.delete(k); else state.selected.add(k);
    state.anchor = k;
    return afterSelectionChange();
  }
  openMessage(m);
});

/** Po změně výběru: jedna zpráva = otevřít ji, více zpráv = souhrn místo obsahu. */
function afterSelectionChange() {
  const items = selectedItems();
  if (items.length === 1) {
    if (curKey(state.current) === keyOf(items[0])) return renderList();
    return openMessage(items[0]);
  }
  if (!items.length) return clearCurrent();
  state.current = null;
  showReaderPlaceholder(`<div class="empty"><b>${esc(tn('list.selected', items.length))}</b><br>
    ${esc(t('list.selectedHint'))}</div>`);
  clearContext('');
  updateActions();
  renderList();
}

/** Výběr po obnovení seznamu: zprávy, které už v seznamu nejsou, z něj vypadnou. */
function pruneSelection() {
  const before = state.selected.size;
  const present = new Set(state.messages.map(keyOf));
  state.selected = new Set([...state.selected].filter(k => present.has(k)));
  if (before > 1 && !state.current && state.selected.size !== before) afterSelectionChange();
}
$('#messages').addEventListener('scroll', maybeLoadMore, { passive: true });
$('#messages').addEventListener('click', e => {
  if (e.target.id !== 'retryMore') return;
  state.loadMoreFailed = false;
  maybeLoadMore();
  if (!state.listLoading) { state.page++; loadList({ append: true }); }
});
$('#refreshBtn').addEventListener('click', () => refreshAll());
// Filtr ve 2. sloupci: při psaní hned z uložených zpráv, pak dohledání na serveru.
let filterTimer = null;
function applyFilter() {
  clearTimeout(filterTimer);
  const q = $('#searchInput').value.trim();
  if (q === state.query) return;
  state.query = q;
  loadList({ quiet: true });
}
$('#searchForm').addEventListener('submit', e => { e.preventDefault(); applyFilter(); });
$('#searchInput').addEventListener('input', () => { clearTimeout(filterTimer); filterTimer = setTimeout(applyFilter, 200); });
$('#searchInput').addEventListener('keydown', e => {
  if (e.key === 'Escape' && e.target.value) { e.target.value = ''; applyFilter(); }
});

// Hledání ve veškeré poště (nad seznamem): vlastní seznam výsledků; prázdné pole = zpět, kde uživatel byl.
let globalTimer = null;
function applyGlobalSearch() {
  clearTimeout(globalTimer);
  const q = $('#globalSearchInput').value.trim();
  if (!q) {
    if (state.view.type === 'search') {
      const back = state.beforeSearch || { type: 'unified', filter: 'important' };
      state.beforeSearch = null;
      setView(back);
    }
    return;
  }
  startSearch({ type: 'search', q });
}

/** Zobrazí výsledky hledání; odkud uživatel přišel, si pamatuje pro návrat (prázdné pole hledání). */
function startSearch(view) {
  if (state.view.type === 'search') {
    if (JSON.stringify(state.view) === JSON.stringify(view)) return;
    state.view = view;
    return loadList({ quiet: true });
  }
  const prev = state.view;
  setView(view);
  state.beforeSearch = prev;
}
$('#globalSearch').addEventListener('submit', e => { e.preventDefault(); applyGlobalSearch(); });
$('#globalSearchInput').addEventListener('input', () => { clearTimeout(globalTimer); globalTimer = setTimeout(applyGlobalSearch, 250); });
$('#globalSearchInput').addEventListener('keydown', e => {
  if (e.key === 'Escape' && e.target.value) { e.target.value = ''; applyGlobalSearch(); }
});

// Pokročilé hledání: odesílatel, příjemce, předmět, příloha (všechna vyplněná kritéria zároveň).
const ADV_FIELDS = ['from', 'to', 'subject'];

function advSummary(a) {
  const parts = [];
  if (a.from) parts.push(t('search.from', { value: a.from }));
  if (a.to) parts.push(t('search.to', { value: a.to }));
  if (a.subject) parts.push(t('search.subject', { value: a.subject }));
  if (a.att) parts.push(a.att === '1' ? t('search.withAttachment') : t('search.withoutAttachment'));
  return parts.join(', ');
}

$('#advSearchBtn').addEventListener('click', () => {
  const f = $('#advSearchForm'), a = state.view.type === 'search' && state.view.adv || {};
  for (const k of ADV_FIELDS) f.elements[k].value = a[k] || '';
  f.elements.att.value = a.att || '';
  $('#advSearchError').textContent = '';
  if (!state.contacts.length) loadContacts();
  $('#advSearchDialog').showModal();
  f.elements.from.focus();
});
$('#advSearchClear').addEventListener('click', () => {
  const f = $('#advSearchForm');
  for (const k of ADV_FIELDS) f.elements[k].value = '';
  f.elements.att.value = '';
  $('#advSearchError').textContent = '';
  f.elements.from.focus();
});
$('#advSearchForm').addEventListener('submit', e => {
  e.preventDefault();
  const f = e.target, adv = {};
  for (const k of ADV_FIELDS) adv[k] = f.elements[k].value.trim().split(/\s+/).join(' ');
  adv.att = f.elements.att.value;
  if (!ADV_FIELDS.some(k => adv[k])) {
    $('#advSearchError').textContent = t('search.fillSomething');
    return;
  }
  $('#advSearchDialog').close();
  $('#globalSearchInput').value = '';
  startSearch({ type: 'search', q: '', adv });
});

function adjustUnseen(accountId, folder, delta) {
  const f = (state.folders[accountId] || []).find(x => x.name === folder);
  if (f) f.unseen = Math.max(0, (f.unseen || 0) + delta);
  renderSidebar();
}

// ------------------------------------------------------------------ čtení zprávy

async function openMessage(m) {
  // item = položka ze seznamu: stačí pro většinu akcí, takže jsou dostupné hned (obsah se načítá na pozadí)
  state.current = { accountId: m.account_id, folder: m.folder, uid: m.uid, data: null, item: m, loading: null };
  state.selected = new Set([keyOf(m)]);
  state.anchor = keyOf(m);
  state.showImages = false;
  state.originalColors = false;
  renderList();
  updateActions();
  clearContext(t('common.loading'));
  showReaderPlaceholder(`<div class="empty">${esc(t('message.loading'))}</div>`);
  const cur = state.current;
  cur.loading = api(`/api/accounts/${m.account_id}/messages/${m.uid}?folder=${enc(m.folder)}`);
  try {
    const data = await cur.loading;
    if (cur.snoozedUntil !== undefined) data.snoozed_until = cur.snoozedUntil;   // odloženo během načítání
    cur.data = data;
    if (state.current !== cur) return;
    if (!m.seen) { m.seen = true; adjustUnseen(m.account_id, m.folder, -1); renderList(); }
    markListedSeen(cur);  // zpráva otevřená z pravého sloupce může být v seznamu jako jiná položka
    renderReader();
    updateActions();
    loadContext();
  } catch (e) {
    if (e.data?.gone) {  // na serveru už není (např. automaticky smazaná notifikace) – zastaralý seznam
      state.messages = state.messages.filter(x => x !== m);
      if (state.current === cur) clearCurrent(t('message.gone'));
      else renderList();
      loadList({ quiet: true, keepLoaded: true });
      return;
    }
    if (state.current !== cur) return;
    showReaderPlaceholder(`<div class="empty error">${esc(e.message)}</div>`);
    clearContext('');
  }
}

/** Čtecí část bez zprávy (načítání, chyba, nic nevybráno) – společné záhlaví se skryje. */
function showReaderPlaceholder(html) {
  $('#messageHead').hidden = true;
  $('#messageHead').innerHTML = '';
  $('#reader').innerHTML = html;
}

function clearCurrent(text = t('common.selectMessage')) {
  closeMessage(text);
  renderList();
}

/** Bez otevřené zprávy: čtení, Akce a Kontext se schovají (#app.no-message), dokud uživatel nevybere
 *  zprávu. Hlášku (např. že zpráva zmizela) necháme vidět. */
function closeMessage(text = t('common.selectMessage')) {
  state.current = null;
  state.selected = new Set();
  showReaderPlaceholder(`<div class="empty">${esc(text)}</div>`);
  clearContext();
  updateActions();
  $('#app').classList.toggle('no-message', text === t('common.selectMessage'));
}

function hasRemoteContent(html) {
  return /(<img[^>]+src\s*=\s*["']?\s*(https?:)?\/\/)|url\(\s*["']?\s*(https?:)?\/\//i.test(html);
}

// Značky, které ve zprávě nemají co dělat: načítají cizí obsah mimo CSP (dns-prefetch / preconnect),
// přesměrovávají (meta refresh), mění cíl odkazů (base) nebo by spouštěly kód.
const FRAME_DROP = 'link, meta, base, script, iframe, frame, frameset, object, embed, applet, portal, template';

// Tmavý režim HTML zpráv (řídí se nastavením Windows, stejně jako celá aplikace):
//  - native: zpráva má vlastní tmavou verzi (@media prefers-color-scheme) – jen ji povolíme,
//  - invert: ostatní zprávy se barevně převrátí a obrázky se převrátí zpět (jako Gmail / Outlook),
//  - light: světlý režim, nebo uživatel zvolil „Zobrazit v původních barvách“.
const darkQuery = matchMedia('(prefers-color-scheme: dark)');
const FRAME_BASE = 'body{font-family:system-ui,sans-serif;font-size:14px;line-height:1.5;margin:16px;word-wrap:break-word}'
  + 'img{max-width:100%;height:auto}';
const FRAME_THEMES = {
  light: ':root{color-scheme:light}body{color:#111;background:#fff}',
  native: ':root{color-scheme:light dark}body{color:#111;background:#fff}'
    + '@media (prefers-color-scheme:dark){body{color:#e3e7ee;background:#1c2027}a{color:#8ab4f8}}',
  // bílé pozadí → téměř černé; obrázky, videa a pozadí z obrázků se převrátí zpět do původních barev
  invert: ':root{color-scheme:light;filter:invert(1) hue-rotate(180deg)}body{color:#111;background:#e3e3e3}'
    + 'img,picture,video,canvas,svg image,[background],[style*="background-image"],[style*="url("]'
    + '{filter:invert(1) hue-rotate(180deg)}',
};

/** Jak zprávu v aktuálním režimu zobrazit: light / native / invert. */
function frameTheme(html) {
  if (!darkQuery.matches || state.originalColors) return 'light';
  return /prefers-color-scheme\s*:\s*dark/i.test(html) ? 'native' : 'invert';
}

/** Obsah šablony zůstává inertní. Načítání může začít až ve výsledném rámci pod jeho CSP. */
function buildFrameDoc(html, allowRemote, theme = 'light', root = {}) {
  const remote = allowRemote ? ' https: http:' : '';
  const csp = `default-src 'none'; img-src data:${remote}; style-src 'unsafe-inline'${remote}; font-src data:${remote}`;
  const template = document.createElement('template');
  template.innerHTML = html;
  const content = template.content;
  content.querySelectorAll(FRAME_DROP).forEach(el => el.remove());
  content.querySelectorAll('form').forEach(form => form.replaceWith(...form.childNodes));  // obsah zůstane
  // odkazy vždy do prohlížeče: vlastní target (_self, pojmenovaný rámec) by cizí stránku načetl do rámce zprávy
  content.querySelectorAll('a, area').forEach(a => a.setAttribute('target', '_blank'));
  for (const el of content.querySelectorAll('*')) {
    for (const { name } of [...el.attributes]) {
      if (name.startsWith('on') || name === 'ping' || name === 'formaction' || name === 'http-equiv') el.removeAttribute(name);
    }
  }
  // Server posílá pouze povolené názvy atributů hlavičky dokumentu a těla.
  const attributes = tag => Object.entries(root[tag] || {})
    .map(([name, value]) => ` ${name}="${esc(value)}"`).join('');
  return `<!doctype html><html${attributes('html')}><head><meta http-equiv="Content-Security-Policy" content="${csp}">
    <meta charset="utf-8">
    <meta http-equiv="x-dns-prefetch-control" content="off">
    <base target="_blank">
    <style>${FRAME_BASE}${FRAME_THEMES[theme]}</style></head><body${attributes('body')}>${template.innerHTML}</body></html>`;
}

// Přílohy, které se po otevření spustí (programy, skripty, zástupci, obrazy disků, dokumenty s makry).

function renderReader() {
  const { data, accountId } = state.current;
  const acc = accById(accountId);
  const line = (label, list) => (list && list.length
    ? `<div><span class="muted">${esc(label)}:</span> ${list.map(a => esc(a.name ? `${a.name} <${a.addr}>` : a.addr)).join(', ')}</div>` : '');
  const atts = data.attachments.map(a => {
    const risky = a.risky;  // spustitelný soubor / makra (mail.is_risky_filename): jen uložit, neotevírat
    return `<a class="chip ${risky ? 'risky' : ''}" data-index="${a.index}" href="/api/accounts/${accountId}/messages/${data.uid}/attachments/${a.index}?folder=${enc(data.folder)}"
        download="${esc(a.filename)}" ${risky ? `title="${esc(t('message.riskyAttachment'))}"` : ''}>${risky ? '⚠' : '📎'} ${esc(a.filename)} <span class="muted">${fmtSize(a.size)}</span></a>`;
  }).join('');
  const remote = data.html && hasRemoteContent(data.html);
  const theme = data.html ? frameTheme(data.html) : 'light';
  const role = folderRole(accountId, data.folder);
  const folderNote = role && role !== 'inbox'
    ? `<span class="tag folder ${role === 'junk' ? 'spam' : ''}">${esc((state.folders[accountId] || []).find(f => f.name === data.folder)?.display || data.folder)}</span>` : '';

  // záhlaví je společné pro obsah, akce i kontext
  $('#messageHead').hidden = false;
  $('#messageHead').innerHTML = `
      ${placementButton(data.placement, data.todo)}
      <h2>${esc(shownSubject(data.subject))}</h2>
      <div class="meta">
        ${line(t('message.from'), data.from)}${line(t('message.to'), data.to)}${line(t('message.cc'), data.cc)}
        <div><span class="muted">${fmtFull(data.date)}</span>
          <span class="acc-tag" style="--c:${accColor(accountId)}">${esc(acc?.name || '')}</span> ${folderNote}</div>
      </div>
      ${atts ? `<div class="chips">${atts}</div>` : ''}
      ${data.truncated ? `<div class="banner">${esc(data.truncated)}</div>` : ''}
      ${suggestionBanner(data.suggestion)}
      ${data.snoozed_until ? `<div class="banner snooze">⏰ ${esc(t('message.snoozed', { when: fmtSnooze(data.snoozed_until) }))}
          <button class="link" data-act="unsnooze">${esc(t('message.unsnooze'))}</button></div>` : ''}
      ${remote && !state.showImages ? `<div class="banner">${esc(t('message.imagesBlocked'))}
          <button class="link" data-act="images">${esc(t('message.showImages'))}</button></div>` : ''}
      ${theme === 'invert' ? `<div class="colors-note muted">${esc(t('message.colorsAdjusted'))}
          <button class="link" data-act="original-colors">${esc(t('message.showOriginalColors'))}</button></div>`
        : data.html && state.originalColors && darkQuery.matches ? `<div class="colors-note muted">${esc(t('message.colorsOriginal'))}
          <button class="link" data-act="dark-colors">${esc(t('message.showDark'))}</button></div>` : ''}`;
  $('#reader').innerHTML = `
    ${data.html ? `<iframe class="body-frame ${theme}" sandbox="allow-same-origin allow-popups allow-popups-to-escape-sandbox"></iframe>
                   <div class="link-status" hidden></div>`
                : '<div class="body-text"></div>'}`;
  if (data.html) {
    const frame = $('#reader iframe');
    frame.addEventListener('load', () => { watchFrameLinks(frame); watchFrameMenu(frame); });
    frame.srcdoc = buildFrameDoc(data.html, state.showImages, theme, data.html_attrs);
  }
  else $('#reader .body-text').textContent = data.text || t('message.empty');
}

/** Při najetí na odkaz ve zprávě ukáže jeho skutečný cíl v liště vlevo dole (jako prohlížeč).
 *  Rámec má allow-same-origin jen kvůli tomuto čtení DOM zvenku; skripty v něm dál neběží
 *  (sandbox bez allow-scripts a CSP default-src 'none'). */
function watchFrameLinks(frame) {
  const doc = frame.contentDocument;
  const bar = frame.parentElement?.querySelector('.link-status');
  if (!doc || !bar) return;
  doc.addEventListener('mouseover', e => {
    const a = e.target.closest?.('a[href]');
    if (!a) return void (bar.hidden = true);
    bar.textContent = a.href;            // vyřešená adresa; doména s diakritikou jako punycode (proti podvrhům)
    bar.hidden = false;
  });
  doc.addEventListener('mouseleave', () => { bar.hidden = true; });
  frame.addEventListener('mouseleave', () => { bar.hidden = true; });
}

// Přepnutí světlého / tmavého režimu Windows za běhu: otevřenou HTML zprávu vykreslit v novém režimu.
darkQuery.addEventListener('change', () => { if (state.current?.data?.html) renderReader(); });

// V desktopové verzi ukládáme přílohy přes nativní dialog „Uložit jako“.
const desktop = () => window.pywebview?.api;
$('#messageHead').addEventListener('click', async e => {
  if (e.target.closest('[data-act="images"]') && state.current?.data) {
    state.showImages = true;
    return renderReader();
  }
  if (e.target.closest('[data-act="unsnooze"]') && state.current?.data) return unsnooze(state.current);
  if (e.target.closest('[data-act="why"]') && state.current?.data) return showPlacementInfo();
  if (e.target.closest('[data-act="suggest"]') && state.current?.data?.suggestion) {
    const sg = state.current.data.suggestion;
    return moveItems([itemOf(state.current)], sg.type === 'ufolder' ? { type: 'ufolder', id: sg.id }
      : { type: 'inbox', view: sg.view });
  }
  for (const [act, value] of [['original-colors', true], ['dark-colors', false]]) {
    if (e.target.closest(`[data-act="${act}"]`) && state.current?.data) {
      state.originalColors = value;
      return renderReader();
    }
  }
  const chip = e.target.closest('a.chip[data-index]');
  if (!chip || !desktop() || !state.current?.data) return;
  e.preventDefault();
  // kliknutí přílohu otevře; spustitelný soubor nebo dokument s makry jen uloží
  if (chip.classList.contains('risky')) saveAttachment(state.current, +chip.dataset.index);
  else openAttachment(state.current, +chip.dataset.index);
});

// ------------------------------------------------------------------ uložení zprávy a příloh (kontextové menu)

/** Výsledek uložení přes nativní dialog (desktop): chyba, zrušeno, nebo cesta. */
function savedToast(res, text) {
  if (res?.error) toast(res.error, true);
  else if (res?.ok) toast(text(res));
}

/** Prohlížeč (vývojový server): stažení přes odkaz. */
function browserDownload(href, filename = '') {
  const a = document.createElement('a');
  a.href = href;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
}

const attachmentHref = (cur, index) =>
  `/api/accounts/${cur.accountId}/messages/${cur.data.uid}/attachments/${index}?folder=${enc(cur.data.folder)}`;

async function saveAttachment(cur, index) {
  if (!desktop()) return browserDownload(attachmentHref(cur, index));
  const res = await desktop().save_attachment(cur.accountId, cur.data.folder, cur.data.uid, index);
  savedToast(res, r => t('message.saved', { path: r.path }));
}

/** Otevře přílohu v programu podle typu souboru (PDF v prohlížeči apod.); vývojový server: stáhne. */
async function openAttachment(cur, index) {
  if (!desktop()) return browserDownload(attachmentHref(cur, index));
  const res = await desktop().open_attachment(cur.accountId, cur.data.folder, cur.data.uid, index);
  if (res?.error) toast(res.error, true);
}

async function saveAllAttachments(cur) {
  if (!desktop()) return cur.data.attachments.forEach(a => browserDownload(attachmentHref(cur, a.index)));
  const res = await desktop().save_attachments(cur.accountId, cur.data.folder, cur.data.uid);
  savedToast(res, r => tn('message.savedAttachments', r.count, { path: r.path }));
}

async function saveMessage(cur, fmt) {
  if (!desktop())
    return browserDownload(`/api/accounts/${cur.accountId}/messages/${cur.data.uid}/export?folder=${enc(cur.data.folder)}&format=${fmt}`);
  const res = await desktop().save_message(cur.accountId, cur.data.folder, cur.data.uid, fmt);
  savedToast(res, r => t('message.saved', { path: r.path }));
}

/** Menu nad otevřenou zprávou (obsah nebo záhlaví); false = zpráva ještě není načtená. */
function openReaderMenu(x, y) {
  const cur = state.current;
  if (!cur?.data) return false;
  const n = cur.data.attachments.length, big = cur.data.truncated;  // obří zpráva: přílohy ani soubor nejdou
  openContextMenu(x, y, [
    { text: t('menu.saveAttachments'), disabled: !n, title: n ? '' : (big || t('menu.noAttachments')),
      run: () => saveAllAttachments(cur) },
    { text: t('menu.saveEml'), disabled: !!big, title: big || '', run: () => saveMessage(cur, 'eml') },
    { text: t('menu.saveTxt'), disabled: !!big, title: big || '', run: () => saveMessage(cur, 'txt') },
  ]);
  return true;
}

const isEditable = el => !!el.closest?.('input, textarea, select, [contenteditable="true"]');

$('#messageHead').addEventListener('contextmenu', e => {
  if (isEditable(e.target) || !state.current?.data) return;
  e.preventDefault();
  const chip = e.target.closest('a.chip[data-index]');
  if (!chip) return void openReaderMenu(e.clientX, e.clientY);
  const cur = state.current;
  const risky = chip.classList.contains('risky');
  openContextMenu(e.clientX, e.clientY, [
    { text: t('menu.openAttachment'), disabled: risky, title: risky ? t('message.riskyNoOpen') : '',
      run: () => openAttachment(cur, +chip.dataset.index) },
    { text: t('menu.saveAttachment'), run: () => saveAttachment(cur, +chip.dataset.index) },
  ]);
  chip.classList.add('ctx-target');
});

$('#reader').addEventListener('contextmenu', e => {
  if (isEditable(e.target)) return;
  if (openReaderMenu(e.clientX, e.clientY)) e.preventDefault();
});
$('#reader').addEventListener('scroll', closeContextMenu, { passive: true, capture: true });

/** Obsah HTML zprávy je v rámci – jeho události do stránky neprobublají, menu se otevírá zvlášť. */
function watchFrameMenu(frame) {
  const doc = frame.contentDocument;
  if (!doc) return;
  doc.addEventListener('mousedown', closeContextMenu);
  doc.addEventListener('scroll', closeContextMenu, { passive: true });
  doc.addEventListener('contextmenu', e => {
    const r = frame.getBoundingClientRect();
    if (openReaderMenu(r.left + e.clientX, r.top + e.clientY)) e.preventDefault();
  });
}

// ------------------------------------------------------------------ sloupec Akce

// Tlačítka Akcí podle toho, kde zpráva je. ToDo: bez Třídění, odložení a archivace (tu dělá Vyřešeno); Důležité tam, kde zpráva důležitá
// není; tlačítko kategorie, ve které zpráva už je, se nezobrazí; Spam: jen Není spam a Smazat; Smazané: jen Obnovit;
// Odeslané: bez Třídění, ToDo, odložení a archivace; Archiv: Do doručené pošty, odpověď, Třídění a Smazat.
const ALL_ACTIONS = ['restore', 'replyAll', 'forward', 'todo', 'snoozeDay', 'snoozeWeek', 'archive',
                     'important', 'unimportant', 'notification', 'spam', 'rule', 'delete'];
const SORTING_ACTIONS = ['important', 'unimportant', 'notification', 'spam', 'rule'];

function visibleActions(view) {
  const type = state.view.type;
  if (type === 'trash') return ['restore'];
  if (type === 'spam') return ['spam', 'delete'];
  if (type === 'sent') return ['replyAll', 'forward', 'delete'];
  if (type === 'archive')  // Třídění vytáhne zprávu z archivu do doručené pošty (nebo pravidlem do složky)
    return ['restore', 'replyAll', 'forward', 'important', 'unimportant', 'notification', 'spam', 'rule', 'delete'];
  if (view === 'todo') return ['replyAll', 'forward', 'todo', 'delete'];  // archivuje Vyřešeno
  return ALL_ACTIONS.filter(a => a !== 'restore'
    && (a !== 'important' || ['fyi', 'unimportant', 'notifications'].includes(view))
    && (a !== 'unimportant' || view !== 'unimportant')
    && (a !== 'notification' || view !== 'notifications'));
}

/** Pohled doručené pošty, kam otevřená zpráva patří (todo / important / fyi / unimportant / notifications);
 *  po akci v této relaci podle odpovědi serveru, jinak z načtené zprávy nebo položky seznamu. */
function msgView(cur) {
  if (cur.view !== undefined) return cur.view;
  return cur.item?.view ?? cur.data?.view ?? null;
}

function updateActions() {
  const ready = !!state.current;
  const multi = !ready && state.selected.size > 1;  // více vybraných zpráv – jde jen smazat, (ne)spam a obnovit
  if (ready || multi) $('#app').classList.remove('no-message');
  const v = state.view;
  const view = ready ? msgView(state.current) : (v.type === 'unified' ? v.filter : null);
  const shown = new Set(visibleActions(view));
  document.querySelectorAll('#actions [data-act]').forEach(b => {
    b.hidden = !shown.has(b.dataset.act);
    b.disabled = !(ready || (multi && ['delete', 'spam', 'restore'].includes(b.dataset.act)));
  });
  $('#actionsSep').hidden = !shown.has('replyAll');
  // nadpis Akce jen nad tlačítky horní části (ve Spamu jsou jen Není spam v Třídění a Smazat dole)
  $('#actionsTitle').hidden = ![...shown].some(a => !SORTING_ACTIONS.includes(a) && a !== 'delete');
  $('#actionsSorting').hidden = !SORTING_ACTIONS.some(a => shown.has(a));
  // ToDo jen pro zprávy doručené pošty a složek aplikace; ve zprávě v ToDo místo něj „Vyřešeno“
  const tb = $('#actions [data-act="todo"]'), todo = !!state.current && inTodo(state.current);
  if (ready && !todoAllowed(state.current)) tb.disabled = true;
  tb.querySelector('.label').textContent = todo ? t('action.todoResolved') : t('actions.todo');
  tb.title = todo ? t('action.todoResolvedTitle') : t('action.todoTitle');
  const rb = $('#actions [data-act="restore"]');
  rb.querySelector('span').textContent = v.type === 'archive' ? t('action.toInbox') : t('actions.restore');
  rb.title = v.type === 'archive' ? t('action.toInboxTitle') : t('actions.restoreTitle');
  const sb = $('#actions [data-act="spam"]');
  const inSpam = v.type === 'spam';
  sb.querySelector('.label').textContent = inSpam ? t('action.notSpam') : t('view.spam');
  sb.title = inSpam ? t('action.notSpamTitle') : t('action.spamTitle');
  for (const [cat, c] of Object.entries(CATEGORIES)) {
    const b = $(`#actions [data-act="${c.act}"]`);
    b.querySelector('.label').textContent = c.title;
    b.title = t(`category.${cat}.onTitle`);
  }
}

/** Zpráva změnila zařazení a do zobrazeného pohledu už nepatří: ze seznamu zmizí, ale zůstane otevřená,
 *  aby ji uživatel neztratil z očí (a mohl ji případně hned zařadit jinam). */
function leaveListKeepOpen(cur, alsoRemove = null) {
  const same = m => m.account_id === cur.accountId && m.folder === cur.folder && m.uid === cur.uid;
  state.messages = state.messages.filter(m => !same(m) && !(alsoRemove && alsoRemove(m)));
  renderList();
  if (state.current === cur) updateActions();
}

/** Opustí zpráva po přeřazení (do pohledu view) zobrazený pohled? */
function leavesUnified(cur, view) {
  const v = state.view;
  return v.type === 'unified' && v.filter !== 'all' && (cur.folder === 'INBOX' || v.filter === 'todo')
    && view !== v.filter;
}

const MOVE_DONE = { archive: 'action.archived', spam: 'action.movedToSpam', delete: 'action.movedToTrash' };

/** Jde zprávu dát do ToDo? Z doručené pošty, ze složky aplikace a v pohledu ToDo (tam už je). */
function todoAllowed(cur) {
  const v = state.view;
  return cur.folder === 'INBOX' || v.type === 'ufolder' || (v.type === 'unified' && v.filter === 'todo')
    || inTodo(cur);
}

/** Je zpráva v ToDo? (přepnuto v této relaci, z načtené zprávy, jinak z položky seznamu) */
function inTodo(cur) {
  if (cur.todo !== undefined) return cur.todo;
  return !!(cur.data ? cur.data.todo : cur.item?.todo);
}

/** ToDo: zpráva se přesune do pohledu ToDo. */
async function addTodo(cur, btn) {
  btn.classList.add('busy');
  try {
    await api(`/api/accounts/${cur.accountId}/messages/${cur.uid}/todo`,
      { method: 'POST', body: { folder: cur.folder, value: true } });
    cur.todo = true;
    if (cur.data) { cur.data.todo = true; cur.data.resolved = false; }
    const item = findListItem(cur);
    if (item) { item.todo = true; item.resolved = false; item.view = 'todo'; }
    cur.view = 'todo';
    toast(t('todo.added'));
    if (leavesUnified(cur, 'todo')) leaveListKeepOpen(cur);
    else { renderList(); updateActions(); }
    pollSync();  // počty v levém sloupci
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.classList.remove('busy');
  }
}

/** Vyřešeno: zpráva opustí ToDo, dostane tag Vyřešený úkol a archivuje se. V UI hned, server na pozadí.
 *  Zpráva ze složky aplikace se nearchivuje – zůstane ve své složce. */
async function resolveMessage(cur, btn) {
  if (cur.folder !== 'INBOX') return resolveInFolder(cur, btn);
  removeAndAdvance(cur);
  toast(t('todo.resolvedArchived'));
  try {
    await api(`/api/accounts/${cur.accountId}/messages/${cur.uid}/resolve`, { method: 'POST', body: { folder: cur.folder } });
  } catch (err) {
    toast(err.message, true);
    loadList({ quiet: true });  // vrátit skutečný stav
  }
  pollSync();
}

/** Vyřešeno u zprávy ze složky aplikace: opustí ToDo (ze seznamu ToDo zmizí, ale zůstane otevřená)
 *  a dostane tag Vyřešený úkol; ve své složce zůstává. */
async function resolveInFolder(cur, btn) {
  btn?.classList.add('busy');
  try {
    const res = await api(`/api/accounts/${cur.accountId}/messages/${cur.uid}/resolve`,
      { method: 'POST', body: { folder: cur.folder } });
    cur.todo = false;
    cur.view = null;
    if (cur.data) { cur.data.todo = false; cur.data.resolved = true; }
    const item = findListItem(cur);
    if (item) { item.todo = false; item.resolved = true; item.view = null; }
    toast(t('todo.resolvedInFolder', { folder: res.label || '' }));
    if (leavesUnified(cur, null)) leaveListKeepOpen(cur);
    else { renderList(); updateActions(); }
    pollSync();  // počty v levém sloupci
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn?.classList.remove('busy');
  }
}

/** Důležité: zpráva přestane patřit do kategorií (zruší se i pravidla, která jí odpovídají) a je označená
 *  jako důležitá – i když je jen v kopii. */
async function markImportant(cur, btn) {
  const target = { type: 'inbox', view: 'important' };
  const preview = await movePreview([itemOf(cur)], target);
  if (!preview || state.current !== cur) return;
  const scope = await askMoveScope([itemOf(cur)], target, preview);
  if (!scope || state.current !== cur) return;
  btn.classList.add('busy');
  try {
    const res = await api(`/api/accounts/${cur.accountId}/messages/${cur.uid}/important`,
      { method: 'POST', body: { folder: cur.folder, scope } });
    if (cur.folder === 'INBOX') cur.view = res.view || 'important';
    toast(t('action.markedImportant'));
    if (leavesUnified(cur, cur.view)) leaveListKeepOpen(cur);
    else updateActions();
    if (state.view.type === 'unified') loadList({ quiet: true, keepLoaded: true });  // zrušená pravidla
    pollSync();  // počty v levém sloupci
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.classList.remove('busy');
  }
}

/** Odpověď/přeposlání potřebují obsah zprávy – počkáme na jeho načtení. */
async function withLoadedMessage(cur, fn) {
  if (!cur.data) {
    try { await cur.loading; } catch { return; }
    if (state.current !== cur || !cur.data) return;
  }
  fn();
}

async function doAction(act, btn) {
  const cur = state.current;
  if (act === 'delete' && !cur && state.selected.size > 1) return moveItems(selectedItems(), { type: 'trash' });
  if (act === 'restore') {  // ze Smazaných do doručené pošty účtu, ze kterého zpráva je
    const items = !cur ? selectedItems() : [cur.item || { account_id: cur.accountId, folder: cur.folder, uid: cur.uid }];
    return moveItems(items, { type: 'inbox', view: 'all' });
  }
  if (act === 'spam' && (state.view.type === 'spam' || (!cur && state.selected.size > 1))) {
    const items = !cur ? selectedItems() : [cur.item || { account_id: cur.accountId, folder: cur.folder, uid: cur.uid }];
    return moveItems(items, state.view.type === 'spam' ? { type: 'inbox', view: 'all' } : { type: 'spam' });
  }
  if (!cur) return;
  // ve Smazaných se maže definitivně – přes hromadnou cestu s potvrzením
  if (act === 'delete' && state.view.type === 'trash')
    return moveItems([cur.item || { account_id: cur.accountId, folder: cur.folder, uid: cur.uid }], { type: 'trash' });
  if (act === 'replyAll') return withLoadedMessage(cur, () => reply(true));
  if (act === 'forward') return withLoadedMessage(cur, forward);
  // z Archivu: přesun do doručené pošty rovnou do zvoleného pohledu (jako přetažení, s volbou pravidla)
  const SORT_VIEWS = { important: 'important', unimportant: 'unimportant', notification: 'notifications' };
  if (state.view.type === 'archive' && SORT_VIEWS[act])
    return moveItems([itemOf(cur)], { type: 'inbox', view: SORT_VIEWS[act] });
  if (act === 'notification') return categorize(cur, 'notifications', btn);
  if (act === 'unimportant') return categorize(cur, 'unimportant', btn);
  if (act === 'important') return markImportant(cur, btn);
  if (act === 'rule') return openFolderRuleDialog(cur);
  if (act === 'todo') return inTodo(cur) ? resolveMessage(cur, btn) : addTodo(cur, btn);
  if (act === 'snoozeDay' || act === 'snoozeWeek') return snooze(cur, act === 'snoozeDay' ? 1 : 7, btn);
  if (!MOVE_DONE[act]) return;
  let scope;
  if (act === 'spam') {
    const preview = await movePreview([itemOf(cur)], { type: 'spam' });
    if (!preview || state.current !== cur) return;
    scope = await askMoveScope([itemOf(cur)], { type: 'spam' }, preview);
    if (!scope || state.current !== cur) return;
  }

  // Změna se v UI projeví okamžitě; server ji dostane na pozadí (při selhání přijde hlášení
  // a synchronizace zprávu vrátí do seznamu).
  removeAndAdvance(cur);
  toast(t(MOVE_DONE[act]));
  try {
    const res = await api(`/api/accounts/${cur.accountId}/messages/${cur.uid}/${act}`,
      { method: 'POST', body: { folder: cur.folder, scope } });
    if (act === 'spam' && res.job_id) watchSpamJob(res.job_id, res.sender);
  } catch (err) {
    toast(err.message, true);
    loadList({ quiet: true });  // vrátit skutečný stav
  }
}

// ------------------------------------------------------------------ odložení

/** Čas probuzení: za `days` dní v 8:00 místního času. */
function snoozeTime(days) {
  const d = new Date();
  d.setDate(d.getDate() + days);
  d.setHours(8, 0, 0, 0);
  return d.getTime() / 1000;
}
const fmtSnooze = ts => new Date(ts * 1000).toLocaleString(I18N.locale,
  { weekday: 'short', day: 'numeric', month: 'numeric', hour: '2-digit', minute: '2-digit' });

const findListItem = cur => state.messages.find(m =>
  m.account_id === cur.accountId && m.folder === cur.folder && m.uid === cur.uid);

async function snooze(cur, days, btn) {
  const until = snoozeTime(days);
  // okamžitě v UI, server na pozadí
  cur.snoozedUntil = until;
  if (cur.data) cur.data.snoozed_until = until;
  const item = findListItem(cur);
  if (item) item.snoozed_until = until;
  toast(t('list.snoozedUntil', { when: fmtSnooze(until) }));
  // zpráva zůstává v seznamu (přečtená), pokračujeme na další
  const idx = item ? state.messages.indexOf(item) : -1;
  const next = idx >= 0 ? state.messages[idx + 1] : null;
  if (state.current !== cur) renderList();
  else if (next) openMessage(next);
  else { if (cur.data) renderReader(); renderList(); }
  try {
    await api(`/api/accounts/${cur.accountId}/messages/${cur.uid}/snooze`,
      { method: 'POST', body: { folder: cur.folder, until } });
  } catch (err) {
    toast(err.message, true);
    cur.snoozedUntil = null;
    if (cur.data) cur.data.snoozed_until = null;
    if (item) item.snoozed_until = null;
    if (state.current === cur && cur.data) renderReader();
    renderList();
  }
}

async function unsnooze(cur) {
  try {
    await api(`/api/accounts/${cur.accountId}/messages/${cur.uid}/unsnooze`,
      { method: 'POST', body: { folder: cur.folder } });
    cur.data.snoozed_until = null;
    const item = findListItem(cur);
    if (item) item.snoozed_until = null;
    if (state.current === cur) renderReader();
    renderList();
    toast(t('message.unsnoozed'));
  } catch (err) { toast(err.message, true); }
}

/** Odebere zprávu (a případně další zprávy splňující `alsoRemove`) ze seznamu a otevře následující. */
function removeAndAdvance(cur, alsoRemove = null) {
  const same = m => m.account_id === cur.accountId && m.folder === cur.folder && m.uid === cur.uid;
  const remove = m => same(m) || (alsoRemove && alsoRemove(m));
  const idx = state.messages.findIndex(same);
  const after = idx >= 0 ? state.messages.slice(idx + 1).find(m => !remove(m)) : null;
  const before = idx >= 0 ? state.messages.slice(0, idx).reverse().find(m => !remove(m)) : null;
  state.messages = state.messages.filter(m => !remove(m));
  if (state.current !== cur) return renderList();  // uživatel mezitím otevřel jinou zprávu
  const next = after || before;
  if (next) openMessage(next);
  else clearCurrent(t('message.noNext'));
}

// Předmět bez Re:/Fw:/Odp: apod. – stejně jako mail.base_subject (podle něj se pravidlo pozná)
const SUBJECT_PREFIX_RE = /^\s*(?:\[[^\]]{0,40}\]\s*)*(?:re|fw|fwd|odp|př|aw|wg|tr|sv|vs|rv|antw|ref|réf)\s*(?:\[\d+\]|\(\d+\))?\s*[:：]\s*/i;
function baseSubject(s) {
  for (let prev = null; prev !== s;) { prev = s; s = s.replace(SUBJECT_PREFIX_RE, ''); }
  return s.split(/\s+/).filter(Boolean).join(' ');
}

/** Zpráva otevřená ve čtení jako položka pro přesun / náhled přesunu. */
const itemOf = cur => cur.item || { account_id: cur.accountId, folder: cur.folder, uid: cur.uid,
  from: cur.data?.from, subject: cur.data?.subject, date: cur.data?.date, seen: true };

function moveBody(items, target, extra = {}) {
  return { target, ...extra, items: items.map(m => ({ account_id: m.account_id, folder: m.folder, uid: m.uid,
    sender: m.from?.[0]?.addr || '', date: m.date || null, seen: !!m.seen })) };
}

/** Název cíle přesunu (pro nadpis dialogu). */
function targetName(target) {
  if (target.type === 'trash') return t('view.trash');
  if (target.type === 'spam') return t('view.spam');
  if (target.type === 'ufolder') return state.userFolders.find(f => f.id === target.id)?.name || '';
  if (target.account_id) { const a = accById(target.account_id); return a?.name || a?.email || ''; }
  return target.view && target.view !== 'all' ? t(`view.${target.view}`) : t('folder.inbox');
}

/** Návrh filtru podobnosti: „Podobné zprávy dáváte do X (93 %) – Přesunout“. */
function suggestionBanner(sg) {
  if (!sg) return '';
  const where = sg.type === 'ufolder' ? sg.name : t(`view.${sg.view}`);
  return `<div class="banner suggest">${esc(t('suggest.text', { target: where, score: Math.round(sg.score * 100) }))}
    <button class="link" data-act="suggest">${esc(t('suggest.move'))}</button></div>`;
}

/** Název třídy bayesovského filtru (spam, inbox, kategorie, folder:<id>). */
function className(cls) {
  if (cls === 'spam') return t('view.spam');
  if (cls === 'inbox') return t('folder.inbox');
  if (cls?.startsWith('folder:')) return state.userFolders.find(f => f.id === +cls.slice(7))?.name || t('bayes.deletedFolder');
  return CATEGORIES[cls]?.title || cls;
}

/** Vysvětlení, proč je zpráva tady (jen to, co se týká jejího místa): [{text, list?}] nebo null. */
function placementInfo(p, todo) {
  if (!p || todo) return null;
  if (p.layer === 'manual') return [{ text: t('placement.manualInfo') }];
  if (p.layer === 'rule' && p.rules.length) {
    const out = [{ text: tn('placement.ruleInfo', p.rules.length), list: p.rules.map(ruleText) }];
    if (p.changed) out.push({ text: t('placement.ruleChangedInfo') });
    return out;
  }
  if (p.layer === 'bayes') {
    const out = [{ text: t('placement.bayesInfo', { target: className(p.cls), score: Math.round(p.score * 100) }) }];
    if (p.tokens?.length) out.push({ text: t('placement.bayesTokensInfo'),
      list: p.tokens.map(tok => `${tok.token} (${Math.round(tok.p * 100)} %)`) });
    return out;
  }
  if (p.layer === 'default') return [{ text: t(`placement.defaultInfo.${p.target}`) }];
  return null;
}

/** Ikona „info“ vpravo nahoře v záhlaví zprávy: tooltip s vysvětlením, kliknutím okno. */
function placementButton(p, todo) {
  const info = placementInfo(p, todo);
  if (!info) return '';
  const title = info.map(x => [x.text, ...(x.list || [])].join('\n')).join('\n');
  return `<button type="button" class="icon-btn why-btn" data-act="why" title="${esc(title)}"
    aria-label="${esc(t('placement.title'))}"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.5"/></svg></button>`;
}

function showPlacementInfo() {
  const info = placementInfo(state.current?.data?.placement, state.current?.data?.todo);
  if (!info) return;
  $('#whyBody').innerHTML = info.map(x => `<p>${esc(x.text)}</p>`
    + (x.list ? `<ul>${x.list.map(l => `<li>${esc(l)}</li>`).join('')}</ul>` : '')).join('');
  $('#whyDialog').showModal();
}

/** Popis pravidla z náhledu přesunu: „Notifikace: odesílatel x@y.cz, předmět obsahuje „faktura““. */
function ruleText(r) {
  const where = r.type === 'folder' ? r.folder : r.type === 'spam' ? t('view.spam') : CATEGORIES[r.target]?.title || r.target;
  const conds = ['sender', 'recipient', 'subject'].filter(k => r[k]).map(k => t(`scope.cond.${k}`, { value: r[k] }));
  return `${where}: ${conds.join(', ')}`;
}

/** Dialog při ručním přesunu: jen tyto zprávy / pravidlo (odesílatel, předmět, vlastní) / zrušit pravidla,
 *  která zprávy řadí jinam. Ukazuje i varování z náhledu. Vrací zvolený rozsah, nebo null (zrušeno).
 *  Když není z čeho vybírat a nic nehrozí, rovnou vrátí 'message'. */
function askMoveScope(items, target, preview) {
  const { scopes, senders, subject, rules, warnings } = preview;
  const n = items.length;
  const simple = (r, field) => ['sender', 'recipient', 'subject'].every(k => k === field ? r[k] : !r[k]);
  const replaces = list => list.length ? ' ' + t('scope.replaces', { rules: list.map(ruleText).join('; ') }) : '';
  const choices = [{ value: 'message', label: n === 1 ? t('scope.onlyThis') : tn('scope.onlyThese', n),
    note: target.type === 'inbox' ? t('scope.onlyNoteLock') : t('scope.onlyNote') }];
  if (scopes.includes('sender') && senders.length) {
    choices.push({ value: 'sender',
      label: senders.length === 1 ? t('scope.allFrom', { sender: senders[0] }) : t('scope.allFromSenders', { count: senders.length }),
      note: (senders.length > 1 ? senders.join(', ') + ' – ' : '') + t('scope.ruleNote')
        + replaces(rules.filter(r => simple(r, 'sender') && senders.includes(r.sender))) });
  }
  if (scopes.includes('subject') && subject) {
    choices.push({ value: 'subject', label: t('scope.allWithSubject', { subject }),
      note: t('scope.ruleNote') + replaces(rules.filter(r => simple(r, 'subject') && r.subject === subject)) });
  }
  if (scopes.includes('custom') && n === 1)
    choices.push({ value: 'custom', label: t('category.customRule'), note: t('category.customRuleNote') });
  if (scopes.includes('release') && rules.length)
    choices.push({ value: 'release', label: t('scope.release'), note: rules.map(ruleText).join('; ') });
  if (choices.length === 1 && !warnings.length) return Promise.resolve('message');

  const m = items[0];
  $('#categoryTitle').textContent = t('scope.title', { target: targetName(target) });
  $('#categoryMessage').textContent = n === 1
    ? [m.from?.[0]?.addr, realSubject(m.subject) ? shownSubject(m.subject) : ''].filter(Boolean).join(' – ')
    : zprav(n);
  $('#categoryWarnings').innerHTML = warnings.map(w => `<li>${esc(w)}</li>`).join('');
  $('#categoryChoices').innerHTML = choices.map(c => `<button value="${c.value}" class="btn"><span>${esc(c.label)}</span>
    <span class="muted small wrap">${esc(c.note)}</span></button>`).join('');
  const dlg = $('#categoryDialog');
  dlg.returnValue = '';
  dlg.showModal();
  dlg.querySelector('button[value="message"]').focus();
  const allowed = choices.map(c => c.value);
  return new Promise(resolve => dlg.addEventListener('close', () =>
    resolve(allowed.includes(dlg.returnValue) ? dlg.returnValue : null), { once: true }));
}

/** Náhled přesunu ze serveru (varování a podklady pro dialog rozsahu); při chybě toast a null. */
async function movePreview(items, target) {
  try { return await api('/api/messages/move/preview', { method: 'POST', body: moveBody(items, target) }); }
  catch (err) { toast(err.message, true); return null; }
}

/** Vlastní pravidlo: okno úpravy pravidla předvyplněné ze zprávy. submit(rule) uloží pravidlo (chyba zůstane
 *  v okně); vrací jeho výsledek, nebo null, když uživatel okno zavřel. */
function askCustomCategoryRule(cur, cat, submit) {
  const m = cur.data || cur.item || {};
  const me = (accById(cur.accountId)?.email || '').toLowerCase();
  const rcpts = [...(m.to || []), ...(m.cc || [])].map(a => a.addr).filter(Boolean);
  const f = $('#categoryRuleForm').elements;
  f.sender.value = m.from?.[0]?.addr || '';
  f.recipient.value = rcpts.find(a => a.toLowerCase() === me) || rcpts[0] || '';  // přednostně moje adresa
  f.subject.value = realSubject(m.subject) ? baseSubject(m.subject) : '';
  f.subject_exact.value = '0';
  $('#ruleWhenWrap').hidden = $('#ruleIntro').hidden = true;
  $('#categoryRuleTitle').textContent = t('category.customRuleTitle', { category: CATEGORIES[cat].title });
  $('#categoryRuleSave').textContent = t('category.customRuleSave');
  $('#categoryRuleError').textContent = '';
  $('#categoryRuleSave').disabled = false;
  const dlg = $('#categoryRuleDialog');
  return new Promise(resolve => {
    let result = null;
    editingCategoryRule = { cat, create: async rule => { result = await submit(rule); } };
    dlg.addEventListener('close', () => { editingCategoryRule = null; resolve(result); }, { once: true });
    dlg.showModal();
    f.sender.focus();
  });
}

/** Nedůležité / Notifikace: zařadit (jen zprávu, nebo pravidlem). Ven z kategorie zprávu dostane tlačítko
 *  Důležité nebo druhá kategorie. */
async function categorize(cur, cat, btn) {
  const value = true;
  const preview = await movePreview([itemOf(cur)], { type: 'inbox', view: cat });
  if (!preview || state.current !== cur) return;
  const scope = await askMoveScope([itemOf(cur)], { type: 'inbox', view: cat }, preview);
  if (!scope || state.current !== cur) return;
  const send = rule => api(`/api/accounts/${cur.accountId}/messages/${cur.uid}/categorize`,
    { method: 'POST', body: { folder: cur.folder, category: cat, scope, value, rule } });
  let custom = null;
  if (scope === 'custom') {  // chyby (neplatná adresa…) ukazuje okno pravidla, ne toast
    custom = await askCustomCategoryRule(cur, cat, send);
    if (!custom) return;
  }
  btn.classList.add('busy');
  try {
    const res = custom || await send();
    // kam zpráva teď patří: odpověď serveru (uložená zpráva v doručené poště), jinak odhad
    const now = res.view || cat;
    if (cur.folder === 'INBOX') cur.view = res.view || null;
    const other = CATEGORIES[now] && now !== cat ? CATEGORIES[now] : null;
    toast(other ? t(`category.${now}.stays`)
      : scope === 'message' ? t(`category.${cat}.added`)
      : scope === 'custom' && res.view && now !== cat ? t('category.customNoMatch')
      : scope === 'custom' ? t(`category.${cat}.customSaved`)
      : scope === 'sender' ? t(`category.${cat}.senderSaved`, { sender: res.sender })
      : t(`category.${cat}.subjectSaved`, { subject: res.subject }));
    const v = state.view;
    if (leavesUnified(cur, now)) {
      const also = scope === 'sender' ? m => m.from.some(a => a.addr.toLowerCase() === res.sender)
        : scope === 'subject' ? m => m.base_subject === res.subject : null;
      leaveListKeepOpen(cur, also);
    } else updateActions();
    if (v.type === 'unified') loadList({ quiet: true, keepLoaded: true });  // další zprávy podle pravidla
    pollSync();  // počty v levém sloupci
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.classList.remove('busy');
  }
}

/** Sleduje hromadný přesun starších zpráv odesílatele do spamu (běží na serveru na pozadí). */
function watchSpamJob(jobId, sender, movedKey = 'spam.bulkMoved') {
  const timer = setInterval(async () => {
    let job;
    try { job = await api('/api/jobs/' + jobId); } catch { clearInterval(timer); return; }
    if (job.status !== 'done') return;
    clearInterval(timer);
    if (job.errors.length) toast(t('spam.bulkFailed', { errors: job.errors.join('; ') }), true);
    else if (job.moved) toast(tn(movedKey, job.moved, { sender }));
    if (job.moved) {
      loadList({ quiet: true });
      state.accounts.forEach(a => loadFolders(a.id));
    }
  }, 1500);
}

$('#actions').addEventListener('click', e => {
  const btn = e.target.closest('[data-act]');
  if (btn && !btn.disabled) doAction(btn.dataset.act, btn);
});

// Klávesa Delete smaže zobrazenou zprávu – ale ne při psaní (dialogy, textová pole).
// Klávesnice Macu klávesu Delete (vpřed) nemají: tam maže i Backspace (na klávesnici „delete“).
const IS_MAC = /Mac/.test(navigator.platform);
document.addEventListener('keydown', e => {
  if (!(e.key === 'Delete' || (IS_MAC && e.key === 'Backspace')) || e.repeat || e.ctrlKey || e.altKey || e.metaKey || e.shiftKey) return;
  if (anyModalOpen()) return;
  const el = document.activeElement;
  if (el && (el.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName))) return;
  if (state.ctxSelected.size) {  // zprávy vybrané v Kontextu
    e.preventDefault();
    return refreshContextAfter(moveItems(ctxSelectedItems(), { type: 'trash' }));
  }
  const btn = $('#actions [data-act="delete"]');
  if (btn.disabled || btn.classList.contains('busy')) return;  // nic vybraného
  e.preventDefault();
  doAction('delete', btn);
});

// Ctrl+A v seznamu vybere všechny načtené zprávy (ne při psaní).
document.addEventListener('keydown', e => {
  if (e.key.toLowerCase() !== 'a' || !(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey) return;
  if (anyModalOpen()) return;
  const el = document.activeElement;
  if (el && (el.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName))) return;
  if (!state.messages.length) return;
  e.preventDefault();
  state.selected = new Set(state.messages.map(keyOf));
  afterSelectionChange();
});

// ------------------------------------------------------------------ přesun více zpráv (drag & drop, Delete)

/** Dialog s upozorněním; vrací true, pokud uživatel potvrdí. */
function confirmDialog({ title = t('confirm.warning'), lines = [], question = '', ok = t('confirm.continue'),
                         cancel = t('common.cancel'), danger = true }) {
  const dlg = $('#confirmDialog');
  $('#confirmTitle').textContent = title;
  $('#confirmLines').innerHTML = lines.map(l => `<li>${esc(l)}</li>`).join('');
  $('#confirmQuestion').textContent = question;
  $('#confirmOk').textContent = ok;
  $('#confirmOk').className = danger ? 'btn danger' : 'btn primary';
  $('#confirmCancel').textContent = cancel;
  dlg.returnValue = '';
  dlg.showModal();
  $('#confirmCancel').focus();
  return new Promise(resolve => dlg.addEventListener('close', () => resolve(dlg.returnValue === 'ok'), { once: true }));
}

/** Opustí zpráva aktuální pohled, když se přesune na cíl? (pro okamžité odebrání ze seznamu) */
function leavesView(m, target) {
  const v = state.view;
  if (target.type !== 'inbox') return true;                      // Smazané, složka
  if (v.type === 'unified' && v.filter === 'todo') return true;  // přesunutá zpráva opustí ToDo
  if (target.account_id && target.account_id !== m.account_id) return v.type !== 'unified';
  if (m.folder !== 'INBOX') return true;                         // ze složky / Smazaných do doručené
  if (v.type === 'unified' && CATEGORIES[target.view]) return v.filter !== target.view;
  if (v.type === 'unified' && ['important', 'fyi'].includes(target.view)) return !!CATEGORIES[v.filter];
  return false;
}

/** Odebere zprávy ze seznamu; pokud mezi nimi byla otevřená (nebo vybrané), otevře další. */
function removeItems(items) {
  if (!items.length) return;
  const keys = new Set(items.map(keyOf));
  const cur = state.current;
  const idx = state.messages.findIndex(m => keys.has(keyOf(m)));
  const affectsOpen = cur ? keys.has(curKey(cur)) : [...state.selected].some(k => keys.has(k));
  state.messages = state.messages.filter(m => !keys.has(keyOf(m)));
  state.selected = new Set([...state.selected].filter(k => !keys.has(k)));
  if (!affectsOpen) return renderList();
  if (!cur && state.selected.size) return afterSelectionChange();
  const next = idx >= 0 ? (state.messages[idx] || state.messages[idx - 1]) : null;
  if (next) openMessage(next); else clearCurrent(t('message.noNext'));
}

function targetLabel(target) {
  if (target.type === 'trash') return state.view.type === 'trash' ? t('move.deletedPermanently') : t('move.toTrash');
  if (target.type === 'spam') return t('move.toSpam');
  if (state.view.type === 'spam' && target.view === 'all' && !target.account_id) return t('move.notSpam');
  if (state.view.type === 'trash' && target.type === 'inbox' && !target.account_id) return t('move.restored');
  if (target.type === 'ufolder') return t('move.toFolder', { folder: state.userFolders.find(f => f.id === target.id)?.name || '' });
  if (target.account_id) { const a = accById(target.account_id); return t('move.toAccountInbox', { account: a?.name || a?.email || '' }); }
  return t(`move.to.${target.view}`);
}

/** Přesune (nebo smaže) zprávy. Nejdřív se zeptá serveru, co by se s nimi hned stalo (smazání starých
 *  notifikací, spam, pravidla složek, definitivní smazání), a případně zobrazí upozornění. */
async function moveItems(items, target) {
  if (!items.length) return;
  const preview = await movePreview(items, target);
  if (!preview) return;
  let scope = 'message';
  if (target.type === 'trash') {
    if (preview.warnings.length && !await confirmDialog({
      title: t('move.permanentTitle'), lines: preview.warnings,
      question: t('move.permanentQuestion'), ok: t('move.permanentOk'),
    })) return;
  } else {
    // ruční přesun: jen tyto zprávy, nebo pravidlo (zprávy se pak už automaticky nepřesouvají)
    scope = await askMoveScope(items, target, preview);
    if (!scope) return;
  }
  const body = moveBody(items, target, { scope });
  // ručně přesunutá zpráva už v ToDo není (server značku zruší)
  const leaveTodo = () => items.forEach(m => { for (const x of [m, listTwin(m)]) if (x) x.todo = false; });
  if (scope === 'custom') {  // vlastní pravidlo: chyby (neplatná adresa…) ukazuje okno pravidla
    const sent = await askCustomCategoryRule({ item: items[0], accountId: items[0].account_id }, target.view,
      async rule => { await api('/api/messages/move', { method: 'POST', body: { ...body, rule } }); return true; });
    if (!sent) return;
    leaveTodo();
    removeItems(items.filter(m => leavesView(m, target)));
    toast(t('move.result', { action: targetLabel(target), messages: zprav(items.length) }));
  } else {
    removeItems(items.filter(m => leavesView(m, target)));
    toast(t('move.result', { action: targetLabel(target), messages: zprav(items.length) }));
    try {
      await api('/api/messages/move', { method: 'POST', body });
      leaveTodo();
    } catch (err) { toast(err.message, true); }
  }
  loadList({ quiet: true, keepLoaded: true });
  if (target.type === 'ufolder') loadUserFolders();
  pollSync();
}

// --- drag & drop na položky levého sloupce

/** Cíl přesunu pro položku levého sloupce (nebo null, pokud na ni přetahované zprávy pustit nejde). */
function dropTarget(el) {
  const items = state.dragItems, v = state.view;
  if (!el || !items?.length) return null;
  if (el.hasAttribute('data-trash'))
    return v.type === 'trash' ? null : { type: 'trash' };
  if (el.hasAttribute('data-spam'))
    return v.type === 'spam' ? null : { type: 'spam' };
  if (el.dataset.ufolder) {
    const f = state.userFolders.find(x => x.id === +el.dataset.ufolder);
    if (!f || !accById(f.account_id) || (v.type === 'ufolder' && v.id === f.id)) return null;
    return { type: 'ufolder', id: f.id };
  }
  if (el.dataset.unified) {
    const view = el.dataset.unified;
    if (v.type === 'unified' && v.filter === view) return null;
    if (view === 'todo')  // ToDo není přesun, ale označení (jako tlačítko ToDo): doručená pošta a složky aplikace
      return items.every(m => !m.remote && !m.todo && (m.folder === 'INBOX' || isAppFolder(m))) ? { type: 'todo' } : null;
    return { type: 'inbox', view };
  }
  if (el.dataset.acc) {
    if (items.every(m => m.account_id === el.dataset.acc && m.folder === 'INBOX')) return null;
    return { type: 'inbox', account_id: el.dataset.acc };
  }
  return null;
}

function markDropCandidates() {
  document.querySelectorAll('#accounts .nav-item').forEach(el =>
    el.classList.toggle('drop-candidate', !!state.dragItems && !!dropTarget(el)));
}

function clearDropMarks() {
  document.querySelectorAll('#accounts .drop-over, #accounts .drop-candidate')
    .forEach(el => el.classList.remove('drop-over', 'drop-candidate'));
}

$('#messages').addEventListener('dragstart', e => {
  const li = e.target.closest('li[data-i]');
  if (!li) return;
  state.dragFromContext = false;
  const m = state.messages[+li.dataset.i];
  const items = state.selected.has(keyOf(m)) ? selectedItems() : [m];  // vybraná skupina, jinak jen tahle
  state.dragItems = items;
  const label = items.length === 1 ? shownSubject(m.subject) : zprav(items.length);
  e.dataTransfer.effectAllowed = 'move';
  e.dataTransfer.setData('text/plain', label);
  const ghost = $('#dragGhost');
  ghost.textContent = label;
  e.dataTransfer.setDragImage(ghost, 14, 14);
  markDropCandidates();
});

document.addEventListener('dragend', () => {  // i když se mezitím seznam překreslil
  state.dragItems = null;
  clearDropMarks();
});

$('#accounts').addEventListener('dragover', e => {
  const el = e.target.closest('.nav-item');
  const target = dropTarget(el);
  document.querySelectorAll('#accounts .drop-over').forEach(x => { if (x !== el) x.classList.remove('drop-over'); });
  if (!target) return;  // bez preventDefault = sem pustit nelze
  e.preventDefault();
  e.dataTransfer.dropEffect = 'move';
  el.classList.add('drop-over');
});

$('#accounts').addEventListener('dragleave', e => {
  if (!e.relatedTarget || !$('#accounts').contains(e.relatedTarget))
    document.querySelectorAll('#accounts .drop-over').forEach(x => x.classList.remove('drop-over'));
});

$('#accounts').addEventListener('drop', e => {
  const el = e.target.closest('.nav-item');
  const target = dropTarget(el);
  const items = state.dragItems;
  e.preventDefault();
  state.dragItems = null;
  clearDropMarks();
  if (!target || !items?.length) return;
  const done = target.type === 'todo' ? todoItems(items) : moveItems(items, target);
  if (state.dragFromContext) refreshContextAfter(done);
});

// --- Smazané: Vyprázdnit

$('#emptyTrashBtn').addEventListener('click', async () => {
  const n = state.trashTotal;
  const ok = await confirmDialog({
    title: t('trash.emptyTitle'),
    lines: [tn('trash.emptyLine', n)],
    question: t('trash.emptyQuestion'),
    ok: t('trash.empty'),
  });
  if (!ok) return;
  if (state.view.type === 'trash') { state.messages = []; state.hasMore = false; clearCurrent(t('trash.isEmpty')); }
  state.trashTotal = 0;
  renderSidebar();
  renderList();
  try {
    const res = await api('/api/trash/empty', { method: 'POST' });
    toast(tn('trash.emptied', res.deleted));
  } catch (err) { toast(err.message, true); }
  pollSync();
  if (state.view.type === 'trash') loadList({ quiet: true });
});

// ------------------------------------------------------------------ kontextové menu zpráv (pravé tlačítko)

// Hromadné akce nad zprávou nebo vybranou skupinou zpráv v seznamu a nad zprávou v Kontextu:
// ToDo, odložení, archivace, spam a (oddělené, na konci) smazání.

/** Kde zprávy jsou (podle toho se nabídnou akce): 'inbox' (doručená pošta, složky), 'archive', 'trash', 'spam', 'sent',
 *  nebo 'mixed' (skupina z Kontextu z různých složek – jde jen smazat). Doručená + archiv dohromady = 'archive'.
 *  V seznamu podle zobrazeného pohledu, v Kontextu podle složky zprávy. */
function menuPlace(items, fromList) {
  const byRole = role => role === 'junk' ? 'spam' : role === 'trash' ? 'trash'
    : ['sent', 'drafts'].includes(role) ? 'sent' : ['archive', 'all'].includes(role) ? 'archive' : 'inbox';
  if (!fromList) {  // Kontext: podle složek zpráv; zprávy z různých míst = 'mixed'
    const places = new Set(items.map(m => byRole(m.folder_role)));
    if (places.size === 1) return [...places][0];
    return [...places].every(x => ['inbox', 'archive'].includes(x)) ? 'archive' : 'mixed';
  }
  const v = state.view;
  if (['trash', 'spam', 'sent', 'archive'].includes(v.type)) return v.type;
  if (v.type === 'folder') return byRole(folderRole(v.accountId, v.folder));
  return 'inbox';
}

const isAppFolder = m => state.userFolders.some(f => f.account_id === m.account_id && f.imap_name === m.folder);

function openMessageMenu(x, y, items, fromList) {
  const place = menuPlace(items, fromList), v = state.view;
  const normal = place === 'inbox';
  const allTodo = items.every(m => m.todo);
  const todoOk = normal && items.every(m => !m.remote && (m.folder === 'INBOX' || m.todo || isAppFolder(m)));
  const todoView = fromList && v.type === 'unified' && v.filter === 'todo';  // v ToDo se neodkládá
  const run = act => () => menuAction(act, items, fromList, place);
  openContextMenu(x, y, [
    { text: allTodo ? t('action.todoResolved') : t('actions.todo'), disabled: !todoOk,
      title: allTodo ? t('action.todoResolvedTitle') : t('action.todoTitle'), run: run('todo') },
    { text: t('actions.snoozeDay'), title: t('actions.snoozeDayTitle'), disabled: !normal || todoView, run: run('snoozeDay') },
    { text: t('actions.snoozeWeek'), title: t('actions.snoozeWeekTitle'), disabled: !normal || todoView, run: run('snoozeWeek') },
    { text: t('actions.archive'), disabled: !normal || todoView, run: run('archive') },  // v ToDo archivuje Vyřešeno
    { text: place === 'spam' ? t('action.notSpam') : t('view.spam'), disabled: !['inbox', 'archive', 'spam'].includes(place),
      title: place === 'spam' ? t('action.notSpamTitle') : t('action.spamTitle'), run: run('spam') },
    { separator: true },
    { text: t('common.delete'), danger: true, run: run('delete') },
  ]);
}

/** Provede akce z kontextového menu. Jen otevřená zpráva = stejně jako tlačítko v Akcích (včetně přechodu
 *  na další zprávu); jinak hromadně – v UI hned, server na pozadí. */
async function menuAction(act, items, fromList, place) {
  const cur = state.current;
  if (items.length === 1 && cur && keyOf(items[0]) === curKey(cur)) {
    const btn = $(`#actions [data-act="${act}"]`);
    if (!btn.classList.contains('busy')) await doAction(act, btn);
  } else if (act === 'delete') {
    await moveItems(items, { type: 'trash' });
  } else if (act === 'spam') {
    await moveItems(items, place === 'spam' ? { type: 'inbox', view: 'all' } : { type: 'spam' });
  } else if (act === 'archive') {
    removeItems(items);
    toast(t('move.result', { action: t('move.archived'), messages: zprav(items.length) }));
    const res = await Promise.allSettled(items.map(m => api(`/api/accounts/${m.account_id}/messages/${m.uid}/archive`,
      { method: 'POST', body: { folder: m.folder } })));
    const failed = res.find(r => r.status === 'rejected');
    if (failed) { toast(failed.reason.message, true); loadList({ quiet: true, keepLoaded: true }); }
    pollSync();
  } else if (act === 'snoozeDay' || act === 'snoozeWeek') {
    await snoozeItems(items, act === 'snoozeDay' ? 1 : 7);
  } else if (act === 'todo') {
    if (items.every(m => m.todo)) await resolveItems(items); else await todoItems(items.filter(m => !m.todo));
  }
  if (!fromList && state.current) loadContext({ keepFilter: true });  // Kontext podle skutečného stavu
}

/** Stejná zpráva v seznamu (položka Kontextu je jiný objekt než položka seznamu). */
const listTwin = m => state.messages.find(x => keyOf(x) === keyOf(m));

async function snoozeItems(items, days) {
  const until = snoozeTime(days);
  const set = value => items.forEach(m => {
    for (const x of [m, listTwin(m)]) if (x) { x.snoozed_until = value; if (value) x.seen = true; }
  });
  set(until);
  renderList();
  toast(t('move.result', { action: t('list.snoozedUntil', { when: fmtSnooze(until) }), messages: zprav(items.length) }));
  const res = await Promise.allSettled(items.map(m => api(`/api/accounts/${m.account_id}/messages/${m.uid}/snooze`,
    { method: 'POST', body: { folder: m.folder, until } })));
  const failed = res.find(r => r.status === 'rejected');
  if (failed) { toast(failed.reason.message, true); loadList({ quiet: true, keepLoaded: true }); }
  pollSync();  // přečtené – počty v levém sloupci
}

/** ToDo pro více zpráv; zprávy, které do zobrazeného pohledu už nepatří, ze seznamu zmizí. */
async function todoItems(items) {
  const res = await Promise.allSettled(items.map(m => api(`/api/accounts/${m.account_id}/messages/${m.uid}/todo`,
    { method: 'POST', body: { folder: m.folder, value: true } })));
  const v = state.view, leaving = [];
  let error = null;
  res.forEach((r, i) => {
    if (r.status === 'rejected') { error = error || r.reason.message; return; }
    const m = items[i];
    for (const x of [m, listTwin(m)]) if (x) { x.todo = true; x.resolved = false; x.view = 'todo'; }
    if (v.type === 'unified' && v.filter !== 'all' && m.folder === 'INBOX' && v.filter !== 'todo')
      leaving.push(listTwin(m) || m);
  });
  const done = res.filter(r => r.status === 'fulfilled').length;
  if (done) toast(t('move.result', { action: t('move.toTodo'), messages: zprav(done) }));
  if (error) toast(error, true);
  if (leaving.length) removeItems(leaving); else renderList();
  pollSync();  // počty v levém sloupci
}

/** Vyřešeno pro více zpráv: opustí ToDo, dostanou tag Vyřešený úkol a archivují se (zprávy ze složek aplikace
 *  ve svých složkách zůstanou). V UI hned, server na pozadí. */
async function resolveItems(items) {
  const v = state.view, todoView = v.type === 'unified' && v.filter === 'todo';
  for (const m of items.filter(m => m.folder !== 'INBOX'))
    for (const x of [m, listTwin(m)]) if (x) { x.todo = false; x.resolved = true; x.view = null; }
  const leaving = items.filter(m => m.folder === 'INBOX' || todoView);
  if (leaving.length) removeItems(leaving.map(m => listTwin(m) || m)); else renderList();
  toast(t('move.result', { action: t('move.todoResolved'), messages: zprav(items.length) }));
  const res = await Promise.allSettled(items.map(m => api(`/api/accounts/${m.account_id}/messages/${m.uid}/resolve`,
    { method: 'POST', body: { folder: m.folder } })));
  const failed = res.find(r => r.status === 'rejected');
  if (failed) { toast(failed.reason.message, true); loadList({ quiet: true, keepLoaded: true }); }
  pollSync();
}

$('#messages').addEventListener('contextmenu', e => {
  const li = e.target.closest('li[data-i]');
  if (!li) return;
  e.preventDefault();
  const m = state.messages[+li.dataset.i];
  const group = state.selected.size > 1 && state.selected.has(keyOf(m));  // vybraná skupina, jinak jen tahle
  openMessageMenu(e.clientX, e.clientY, group ? selectedItems() : [m], true);
  if (!group) li.classList.add('ctx-target');
});

const ctxSelectedItems = () => state.context.filter(m => state.ctxSelected.has(keyOf(m)));

$('#contextBody').addEventListener('contextmenu', e => {
  const el = e.target.closest('.ctx[data-i]');
  if (!el) return;
  e.preventDefault();
  const m = state.context[+el.dataset.i];
  const group = state.ctxSelected.size > 1 && state.ctxSelected.has(keyOf(m));
  openMessageMenu(e.clientX, e.clientY, group ? ctxSelectedItems() : [m], false);
  if (!group) el.classList.add('ctx-target');
});

// ------------------------------------------------------------------ sloupec Kontext

const REASONS = { mine: 'context.reasonMine', cc: 'context.reasonCc' };
const HIDDEN_REASONS = ['sender', 'subject'];  // důvody, které se jako štítek nezobrazují
let ctxToken = 0;

function clearContext(text = t('common.selectMessage')) {
  ctxToken++;
  state.context = [];
  state.ctxSelected = new Set();
  state.ctxAnchor = null;
  contextFilterLabels(null);
  $('#contextCount').textContent = '';
  $('#contextBody').innerHTML = text ? `<div class="empty small">${esc(text)}</div>` : '';
}

/** Otevřená zpráva jako položka Kontextu (server ji mezi souvisejícími nevrací). */
function contextSelf(cur) {
  const d = cur.data;
  const folder = (state.folders[cur.accountId] || []).find(f => f.name === cur.folder);
  return { ...(cur.item || {}), account_id: cur.accountId, folder: cur.folder, uid: cur.uid,
           subject: d.subject, from: d.from, to: d.to, date: d.date, seen: true,
           has_attachments: d.attachments.length > 0, todo: inTodo(cur), reasons: [], self: true,
           folder_role: folder?.role || (cur.folder === 'INBOX' ? 'inbox' : null),
           folder_display: folder?.display || decodeFolderName(cur.folder) };
}

/** Načte Kontext otevřené zprávy. Výchozí filtr: Diskusní vlákno, pokud zpráva do nějakého patří,
 *  jinak Všechno; keepFilter = ponechat filtr, který si uživatel vybral (obnovení po akci). */
async function loadContext({ keepFilter = false } = {}) {
  const cur = state.current;
  const token = ++ctxToken;
  $('#contextBody').innerHTML = `<div class="empty small">${esc(t('context.searching'))}</div>`;
  try {
    const res = await api(`/api/accounts/${cur.accountId}/messages/${cur.uid}/context?folder=${enc(cur.folder)}`);
    if (token !== ctxToken || res.stale || state.current !== cur || !cur.data) return;
    // otevřená zpráva mezi ostatní podle data (seznam je od nejnovější)
    const self = contextSelf(cur), list = res.messages.slice();
    const at = list.findIndex(m => (m.date || 0) < (self.date || 0));
    list.splice(at < 0 ? list.length : at, 0, self);
    state.context = list;
    state.ctxSelected = new Set();
    state.ctxAnchor = null;
    if (!keepFilter) $('#contextFilter').value = res.messages.some(CONTEXT_FILTERS.thread) ? 'thread' : 'all';
    renderContext();
  } catch (e) {
    if (token === ctxToken) $('#contextBody').innerHTML = `<div class="empty small error">${esc(e.message)}</div>`;
  }
}

// Filtr v záhlaví Kontextu: které důvody (reasons ze serveru) do které volby patří
const CONTEXT_FILTERS = {
  all: () => true,
  thread: m => m.reasons.includes('thread'),
  sender: m => m.reasons.some(r => ['sender', 'mine', 'cc'].includes(r)),
  subject: m => m.reasons.includes('subject'),
};
$('#contextFilter').addEventListener('change', () => {  // volba platí pro otevřenou zprávu
  clearContextSelection();  // vybrané zprávy by mohly zůstat skryté
  renderContext();
});

/** Zruší výběr v Kontextu (Ctrl/Shift + klik). */
function clearContextSelection() {
  state.ctxSelected = new Set();
  state.ctxAnchor = null;
}

/** Popisky voleb filtru, s počty zpráv, když je otevřená zpráva s kontextem. */
function contextFilterLabels(items) {
  for (const opt of $('#contextFilter').options) {
    const label = t(`context.filter.${opt.value}`);
    opt.textContent = items ? `${label} (${items.filter(m => !m.self && CONTEXT_FILTERS[opt.value](m)).length})` : label;
  }
}

function renderContext() {
  const all = state.context;
  contextFilterLabels(all);
  // otevřená zpráva je vidět vždy (zvýrazněná), počty jsou jen za související zprávy
  const items = all.map((m, i) => ({ m, i })).filter(({ m }) => m.self || CONTEXT_FILTERS[$('#contextFilter').value](m));
  const related = items.filter(({ m }) => !m.self).length;
  $('#contextCount').textContent = related ? `(${related})` : '';
  const none = related ? '' : `<div class="empty small">${esc(t('context.none'))}</div>`;
  $('#contextBody').innerHTML = items.map(({ m, i }) => {
    const me = (accById(m.account_id)?.email || '').toLowerCase();
    const fromMe = m.from[0]?.addr.toLowerCase() === me;
    const who = fromMe ? t('context.meTo', { to: shortAddr(m.to) }) : shortAddr(m.from);
    const tags = m.reasons.filter(r => !HIDDEN_REASONS.includes(r)).map(r => `<span class="tag">${esc(REASONS[r] ? t(REASONS[r]) : r)}</span>`);
    if (m.resolved) tags.unshift(RESOLVED_TAG());
    if (m.attach_size > 0) tags.unshift(attachSizeTag(m.attach_size));
    if (m.folder_role !== 'inbox')
      tags.unshift(`<span class="tag folder ${m.folder_role === 'junk' ? 'spam' : ''}">${esc(m.folder_display)}</span>`);
    if (state.accounts.length > 1) tags.unshift(accountTag(m.account_id));
    if (viewTag(m.view)) tags.unshift(viewTag(m.view));
    const sel = state.ctxSelected.has(keyOf(m)) ? 'selected' : '';
    return `<div class="ctx ${m.seen ? '' : 'unread'} ${m.self ? 'active' : ''} ${sel}" data-i="${i}" draggable="true" title="${esc(shownSubject(m.subject))}">
      <div class="ctx-row1"><span class="ctx-who">${esc(who)}</span>${m.has_attachments ? clipIcon() : ''}<span class="ctx-date">${fmtDate(m.date)}</span></div>
      <div class="ctx-subject">${esc(shownSubject(m.subject))}</div>
      ${tags.length ? `<div class="ctx-tags">${tags.join('')}</div>` : ''}
    </div>`;
  }).join('') + none;
}

// Shift + klik v Kontextu nemá označovat text
$('#contextBody').addEventListener('mousedown', e => { if (e.shiftKey && e.target.closest('.ctx')) e.preventDefault(); });

/** Po hromadné akci se zprávami z Kontextu: Kontext podle skutečného stavu (výběr se zruší). */
function refreshContextAfter(promise) {
  Promise.resolve(promise).finally(() => { if (state.current) loadContext({ keepFilter: true }); });
}

// přetažení zpráv z Kontextu do levého sloupce: vybraná skupina, jinak jen tahle
$('#contextBody').addEventListener('dragstart', e => {
  const el = e.target.closest('.ctx[data-i]');
  if (!el) return;
  const m = state.context[+el.dataset.i];
  const items = state.ctxSelected.has(keyOf(m)) && state.ctxSelected.size > 1 ? ctxSelectedItems() : [m];
  state.dragItems = items;
  state.dragFromContext = true;
  const label = items.length === 1 ? shownSubject(m.subject) : zprav(items.length);
  e.dataTransfer.effectAllowed = 'move';
  e.dataTransfer.setData('text/plain', label);
  const ghost = $('#dragGhost');
  ghost.textContent = label;
  e.dataTransfer.setDragImage(ghost, 14, 14);
  markDropCandidates();
});

$('#contextBody').addEventListener('click', e => {
  const el = e.target.closest('.ctx[data-i]');
  if (!el) return;
  const m = state.context[+el.dataset.i], k = keyOf(m);
  if (e.shiftKey || e.ctrlKey || e.metaKey) {
    // stejně jako v seznamu zpráv: Shift = rozsah (mezi zobrazenými), Ctrl = přidat/odebrat
    const shown = [...$('#contextBody').querySelectorAll('.ctx[data-i]')].map(x => keyOf(state.context[+x.dataset.i]));
    const anchor = state.ctxAnchor ?? (state.current ? curKey(state.current) : null);
    const a = shown.indexOf(anchor), b = shown.indexOf(k);
    if (e.shiftKey && a >= 0) {
      state.ctxSelected = new Set(shown.slice(Math.min(a, b), Math.max(a, b) + 1));
    } else {
      if (state.ctxSelected.has(k)) state.ctxSelected.delete(k); else state.ctxSelected.add(k);
      state.ctxAnchor = k;
    }
    return renderContext();
  }
  if (state.ctxSelected.size) { state.ctxSelected = new Set(); state.ctxAnchor = null; renderContext(); }
  if (!m.self) openMessage(m);  // otevřenou zprávu jen najít v seznamu
  revealInList(state.current);  // a najít ji v levém sloupci
});

// ------------------------------------------------------------------ psaní zpráv

function quote(d) {
  const who = d.from[0] ? (d.from[0].name || d.from[0].addr) : '';
  return `\n\n${t('compose.quoteHeader', { date: fmtFull(d.date), who })}\n` + (d.text || '').split('\n').map(l => '> ' + l).join('\n');
}

function reply(all) {
  const { data: d, accountId } = state.current;
  const me = (accById(accountId)?.email || '').toLowerCase();
  const fromMe = d.from[0]?.addr.toLowerCase() === me;
  const primary = d.reply_to.length ? d.reply_to : (fromMe ? d.to : d.from);
  const seen = new Set(primary.map(a => a.addr.toLowerCase()).concat(me));
  const cc = [];
  if (all) {
    for (const a of [...d.to, ...d.cc]) {
      const k = a.addr.toLowerCase();
      if (k && !seen.has(k)) { seen.add(k); cc.push(fmtAddr(a)); }
    }
  }
  openCompose({
    title: all ? t('actions.replyAll') : t('compose.reply'),
    accountId, to: primary.map(fmtAddr).join(', '), cc: cc.join(', '),
    subject: /^(re|odp):/i.test(realSubject(d.subject)) ? d.subject : 'Re: ' + realSubject(d.subject),
    body: quote(d),
    inReplyTo: d.message_id,
    references: [d.references, d.message_id].filter(Boolean).join(' '),
  });
}

function forward() {
  const { data: d, accountId, folder, uid } = state.current;
  const list = l => l.map(a => (a.name ? `${a.name} <${a.addr}>` : a.addr)).join(', ');
  openCompose({
    title: t('actions.forward'),
    accountId,
    subject: /^(fwd?|př):/i.test(realSubject(d.subject)) ? d.subject : 'Fwd: ' + realSubject(d.subject),
    body: `\n\n---------- ${t('compose.fwdHeader')} ----------\n${t('message.from')}: ${list(d.from)}\n${t('compose.fwdDate')}: ${fmtFull(d.date)}\n` +
          `${t('common.subject')}: ${realSubject(d.subject)}\n${t('message.to')}: ${list(d.to)}\n${d.cc.length ? `${t('message.cc')}: ${list(d.cc)}\n` : ''}\n${d.text}`,
    forward: d.attachments.length ? { account_id: accountId, folder, uid, attachments: d.attachments.slice() } : null,
  });
}

// --- okna Nová zpráva: může jich být otevřených víc; jdou posouvat (za záhlaví) a kliknutím přepínat.
// Zbytek aplikace je pod nimi zablokovaný (vrstva #composeLayer, #app je inert), jako u modálního okna.

state.composeWins = [];  // [{el, form, data: {inReplyTo, references, files: [], forward}}], poslední = navrchu
let composeZ = 1;

const composeOpen = () => state.composeWins.length > 0;
/** Je otevřené nějaké modální okno (dialog nebo okno zprávy)? Pak klávesové zkratky seznamu neplatí. */
const anyModalOpen = () => !!document.querySelector('dialog[open]') || composeOpen();

function openCompose(opts = {}) {
  if (!state.accounts.length) { toast(t('compose.addAccountFirst'), true); return openAccountDialog(); }
  const el = $('#composeTpl').content.firstElementChild.cloneNode(true);
  const f = el.querySelector('form');
  const win = { el, form: f,
    data: { inReplyTo: opts.inReplyTo || '', references: opts.references || '', files: opts.files || [], forward: opts.forward || null } };
  const defaultAcc = opts.accountId || (state.view.type === 'folder' ? state.view.accountId : state.accounts[0].id);
  f.account_id.innerHTML = state.accounts.map(a =>
    `<option value="${a.id}" ${a.id === defaultAcc ? 'selected' : ''}>${esc(a.display_name ? `${a.display_name} <${a.email}>` : a.email)}</option>`).join('');
  for (const k of ['to', 'cc', 'bcc', 'subject', 'body']) f[k].value = opts[k] || '';
  el.querySelector('.compose-title').textContent = opts.title || t('compose.newTitle');
  el.querySelector('.compose-error').textContent = opts.error || '';
  wireComposeWindow(win);
  renderComposeAttachments(win);
  loadContacts();

  const layer = $('#composeLayer');
  layer.hidden = false;
  $('#app').inert = true;
  layer.append(el);
  // nové okno doprostřed, každé další o kus posunuté, aby byla vidět i ta pod ním
  const n = state.composeWins.length, r = el.getBoundingClientRect();
  el.style.left = Math.max(8, (innerWidth - r.width) / 2 + n * 28) + 'px';
  el.style.top = Math.max(8, (innerHeight - r.height) / 2 - 40 + n * 28) + 'px';
  state.composeWins.push(win);
  focusCompose(win);
  const focusEl = opts.focus === 'body' || (opts.to && opts.focus !== 'to') ? f.body : f.to;
  focusEl.focus();
  if (focusEl === f.body && !opts.keepCaret) f.body.setSelectionRange(0, 0);
  return win;
}

/** Okno dopředu (kliknutím do něj nebo po otevření). */
function focusCompose(win) {
  win.el.style.zIndex = ++composeZ;
  state.composeWins = state.composeWins.filter(w => w !== win).concat(win);
  for (const w of state.composeWins) w.el.classList.toggle('front', w === win);
}

function closeCompose(win) {
  acClose();
  win.el.remove();
  state.composeWins = state.composeWins.filter(w => w !== win);
  const top = state.composeWins.at(-1);
  if (top) { focusCompose(top); top.form.body.focus(); return; }
  $('#composeLayer').hidden = true;
  $('#app').inert = false;
}

function renderComposeAttachments(win) {
  const c = win.data;
  const fwd = (c.forward?.attachments || []).map((a, i) =>
    `<span class="chip">📎 ${esc(a.filename)} <button type="button" class="x" data-fwd="${i}">×</button></span>`);
  const files = c.files.map((file, i) =>
    `<span class="chip">📎 ${esc(file.name)} <span class="muted">${fmtSize(file.size)}</span>
       <button type="button" class="x" data-file="${i}">×</button></span>`);
  win.el.querySelector('.compose-attachments').innerHTML = fwd.concat(files).join('');
}

const draggingFiles = e => [...(e.dataTransfer?.types || [])].includes('Files');

/** Ovládání jednoho okna: přílohy, přetahování souborů, posouvání, zavření, odeslání. */
function wireComposeWindow(win) {
  const { el, form: f } = win;
  el.addEventListener('pointerdown', () => { if (state.composeWins.at(-1) !== win) focusCompose(win); }, true);
  el.querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', () => closeCompose(win)));
  el.addEventListener('keydown', e => {
    if (e.key === 'Escape' && !e.defaultPrevented) { e.preventDefault(); closeCompose(win); }
  });

  // posouvání za záhlaví
  el.querySelector('.compose-head').addEventListener('pointerdown', e => {
    if (e.button !== 0 || e.target.closest('button')) return;
    e.preventDefault();
    const head = e.currentTarget, sx = e.clientX - el.offsetLeft, sy = e.clientY - el.offsetTop;
    head.setPointerCapture(e.pointerId);
    const move = ev => {
      const maxX = innerWidth - 80, maxY = innerHeight - 40;
      el.style.left = Math.min(Math.max(ev.clientX - sx, 80 - el.offsetWidth), maxX) + 'px';
      el.style.top = Math.min(Math.max(ev.clientY - sy, 0), maxY) + 'px';
    };
    head.addEventListener('pointermove', move);
    head.addEventListener('pointerup', () => head.removeEventListener('pointermove', move), { once: true });
    head.addEventListener('pointercancel', () => head.removeEventListener('pointermove', move), { once: true });
  });

  el.querySelector('.compose-attachments').addEventListener('click', e => {
    const b = e.target.closest('button.x');
    if (!b) return;
    if (b.dataset.fwd !== undefined) win.data.forward.attachments.splice(+b.dataset.fwd, 1);
    else win.data.files.splice(+b.dataset.file, 1);
    renderComposeAttachments(win);
  });
  el.querySelector('.file-input').addEventListener('change', e => {
    win.data.files.push(...e.target.files);
    e.target.value = '';
    renderComposeAttachments(win);
  });

  // soubory přetažené z plochy / Průzkumníka = přílohy tohoto okna
  el.addEventListener('dragover', e => {
    if (!draggingFiles(e)) return;
    e.preventDefault();
    e.stopPropagation();  // globální handler na document by jinak přepsal dropEffect na 'none' a drop by nepřišel
    e.dataTransfer.dropEffect = 'copy';
    el.classList.add('drop-files');
  });
  el.addEventListener('dragleave', e => { if (!el.contains(e.relatedTarget)) el.classList.remove('drop-files'); });
  el.addEventListener('drop', e => {
    if (!draggingFiles(e)) return;
    e.preventDefault();
    e.stopPropagation();
    el.classList.remove('drop-files');
    const files = [], folders = [];
    for (const it of [...e.dataTransfer.items].filter(it => it.kind === 'file')) {
      const file = it.getAsFile(), entry = it.webkitGetAsEntry?.();
      if (entry?.isDirectory) folders.push(entry.name);
      else if (file) files.push(file);
    }
    if (files.length) {
      win.data.files.push(...files);
      renderComposeAttachments(win);
      focusCompose(win);
    }
    if (folders.length) toast(t('compose.noFolders', { folders: folders.join(', ') }), true);
  });

  el.querySelectorAll('input[data-addr]').forEach(bindAddrInput);
  f.addEventListener('submit', e => { e.preventDefault(); sendCompose(win); });
}

// Soubor puštěný mimo okno zprávy aplikaci nesmí „otevřít“ (prohlížeč by místo aplikace zobrazil soubor).
// Soubory a odkazy přetažené zvenku mimo okno zprávy / textové pole: nic (výchozí akce by okno přesměrovala).
// Zprávy přetahované uvnitř aplikace (state.dragItems) obsluhují vlastní handlery.
const foreignDrop = e => draggingFiles(e) || (!state.dragItems && !e.target.closest?.('input, textarea, [contenteditable]'));
document.addEventListener('dragover', e => {
  if (foreignDrop(e)) { e.preventDefault(); e.dataTransfer.dropEffect = 'none'; }
});
document.addEventListener('drop', e => { if (foreignDrop(e)) e.preventDefault(); });

const readBase64 = file => new Promise((resolve, reject) => {
  const r = new FileReader();
  r.onload = () => resolve(String(r.result).split(',', 2)[1] || '');
  r.onerror = () => reject(new Error(t('compose.fileReadFailed', { name: file.name })));
  r.readAsDataURL(file);
});

async function sendCompose(win) {
  const f = win.form, c = win.data, btn = f.querySelector('.send-btn'), err = win.el.querySelector('.compose-error');
  if (!f.to.value.trim() && !f.cc.value.trim() && !f.bcc.value.trim()) {
    err.textContent = t('compose.noRecipient');
    return;
  }
  btn.disabled = true;
  btn.textContent = t('compose.sending');
  err.textContent = '';
  try {
    const attachments = await Promise.all(c.files.map(async file => ({
      filename: file.name, content_type: file.type || 'application/octet-stream', data: await readBase64(file),
    })));
    const fwd = c.forward && c.forward.attachments.length
      ? { account_id: c.forward.account_id, folder: c.forward.folder, uid: c.forward.uid,
          indexes: c.forward.attachments.map(a => a.index) } : null;
    const draft = composeSnapshot(win);
    const res = await api('/api/send', { method: 'POST', body: {
      account_id: f.account_id.value, to: f.to.value, cc: f.cc.value, bcc: f.bcc.value,
      subject: f.subject.value, body: f.body.value,
      in_reply_to: c.inReplyTo, references: c.references, attachments, forward: fwd, delay: SEND_DELAY,
    } });
    closeCompose(win);
    if (res.pending_id) startPendingSend(res.pending_id, draft);
    else afterSent(res, draft.fields.account_id);
  } catch (e) {
    err.textContent = e.message;
    btn.disabled = false;
    btn.textContent = t('compose.send');
  }
}

$('#composeBtn').addEventListener('click', () => openCompose());

// --- odložené odeslání: zpráva je na serveru připravená a čeká; lišta nahoře odpočítává SEND_DELAY s.
// Zrušit odeslání = zpráva se znovu otevře k úpravám. Odeslat se serveru řekne až po zavření lišty,
// takže zrušení nikdy nepřijde pozdě.

const SEND_DELAY = 5;

/** Obsah okna – pro návrat k úpravám, když se odeslání zruší nebo nepovede. */
function composeSnapshot(win) {
  const f = win.form, c = win.data;
  return {
    title: win.el.querySelector('.compose-title').textContent,
    fields: Object.fromEntries(['account_id', 'to', 'cc', 'bcc', 'subject', 'body'].map(k => [k, f[k].value])),
    data: { ...c, files: c.files.slice(),
            forward: c.forward ? { ...c.forward, attachments: c.forward.attachments.slice() } : null },
  };
}

/** Znovu otevře zprávu ze zálohy v novém okně (se vším: adresáti, předmět, text, přílohy). */
function restoreCompose(draft, error = '') {
  const { account_id, ...fields } = draft.fields;
  return openCompose({ ...fields, ...draft.data, accountId: account_id, title: draft.title, error,
                       focus: 'body', keepCaret: true });
}

function afterSent(res, accountId) {
  toast(res.warning || t('compose.sent'), !!res.warning);
  const v = state.view;
  if (v.type === 'sent' || (v.type === 'folder' && v.accountId === accountId && folderRole(v.accountId, v.folder) === 'sent'))
    loadList({ quiet: true });
}

/** Adresáti pro lištu: jména / adresy bez lomených závorek, nejvýš dva a počet dalších. */
function shortRecipients(v) {
  const parts = v.split(/[,;]/).map(p => p.replace(/<.*?>/, '').replace(/"/g, '').trim() || p.trim()).filter(Boolean);
  return parts.length > 2 ? tn('compose.recipientsMore', parts.length - 2, { names: parts.slice(0, 2).join(', ') })
                          : parts.join(', ');
}

function startPendingSend(id, draft) {
  const bar = document.createElement('div');
  bar.className = 'send-bar';
  bar.innerHTML = `<span class="send-text"></span>
    <button type="button" class="btn small">${esc(t('compose.cancelSend'))}</button>
    <span class="send-progress" style="animation-duration:${SEND_DELAY}s"></span>`;
  const text = bar.querySelector('.send-text');
  const label = esc(shownSubject(draft.fields.subject));
  const to = esc(shortRecipients(draft.fields.to || draft.fields.cc || draft.fields.bcc));
  const end = Date.now() + SEND_DELAY * 1000;
  const tick = () => {
    const left = Math.max(0, Math.ceil((end - Date.now()) / 1000));
    text.innerHTML = `<b>${label}</b> <span class="muted">→ ${to}</span> · ${esc(tn('compose.sendsIn', left))}`;
  };
  tick();
  const timer = setInterval(tick, 250);
  $('#sendBars').append(bar);
  let done = false;  // lišta zavřená: zrušeno, nebo předáno k odeslání

  bar.querySelector('button').addEventListener('click', async () => {
    if (done) return;
    done = true;
    clearInterval(timer);
    bar.remove();
    try {
      await api(`/api/send/${id}/cancel`, { method: 'POST' });
    } catch (err) {  // nemělo by nastat (odeslání se spouští až po zavření lišty)
      return toast(err.message, true);
    }
    restoreCompose(draft);
  });

  setTimeout(async () => {
    if (done) return;
    done = true;
    clearInterval(timer);
    bar.remove();  // nejdřív zavřít lištu, teprve pak odeslat
    toast(t('compose.sendingSubject', { subject: shownSubject(draft.fields.subject) }));
    let res;
    try {
      res = await api(`/api/send/${id}/commit`, { method: 'POST' });
    } catch (err) {
      toast(t('compose.sendFailed'), true);
      return restoreCompose(draft, err.message);
    }
    afterSent(res, draft.fields.account_id);
  }, SEND_DELAY * 1000);
}

// ------------------------------------------------------------------ našeptávání adres (Komu / Kopie / Skrytá)

state.contacts = [];  // [{email, name, key}] seřazené od nejčastějších; key = text pro hledání
const foldText = s => s.toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, '');

async function loadContacts() {
  try {
    const { contacts } = await api('/api/contacts');
    state.contacts = contacts.map(c => ({ ...c, words: foldText(`${c.name} ${c.email}`).split(/[\s.@_+\-"'<>(),]+/).filter(Boolean),
                                          name0: foldText(c.name), email0: c.email }));
  } catch { /* bez našeptávání */ }
}

/** Rozsah právě psané adresy v poli kolem kurzoru. Adresy oddělují čárky / středníky mimo
 *  uvozovky; za hotovou adresou („Jméno <a@b>“ nebo „a@b “) začíná nová i bez čárky. */
function addrToken(input) {
  const v = input.value, pos = input.selectionStart ?? v.length;
  let start = 0, inQuote = false;
  for (let i = 0; i < pos; i++) {
    const ch = v[i];
    if (ch === '\\' && inQuote) { i++; continue; }
    if (ch === '"') inQuote = !inQuote;
    else if (inQuote) continue;
    else if (ch === ',' || ch === ';' || ch === '>') start = i + 1;
    else if (/\s/.test(ch) && /^[^\s<>"]+@[^\s<>"]+$/.test(v.slice(start, i).trim())) start = i + 1;
  }
  let end = v.length;
  inQuote = false;
  for (let i = start; i < v.length; i++) {
    const ch = v[i];
    if (ch === '\\' && inQuote) { i++; continue; }
    if (ch === '"') inQuote = !inQuote;
    else if (!inQuote && i >= pos && (ch === ',' || ch === ';')) { end = i; break; }
  }
  return { start, end, text: v.slice(start, end).trim() };
}

function contactMatches(q, input) {
  q = foldText(q);
  if (!q) return [];
  const used = new Set((input.value.match(/[^\s<>,;"']+@[^\s<>,;"']+/g) || []).map(a => a.toLowerCase()));
  const out = [];
  for (const c of state.contacts) {
    if (used.has(c.email)) continue;
    if (c.email0.startsWith(q) || c.name0.startsWith(q) || c.words.some(w => w.startsWith(q))) {
      out.push(c);
      if (out.length >= 8) break;
    }
  }
  return out;
}

/** Zvýrazní začátky slov, které odpovídají hledanému textu. */
function acHighlight(text, q) {
  const f = foldText(text), n = q.length;
  let html = '', i = 0;
  while (i < text.length) {
    const atWord = i === 0 || /[\s.@_+\-"'<>(),]/.test(text[i - 1]);
    if (n && atWord && f.slice(i, i + n) === q) {
      html += `<mark>${esc(text.slice(i, i + n))}</mark>`;
      i += n;
    } else { html += esc(text[i]); i++; }
  }
  return html;
}

const ac = { input: null, items: [], index: 0, el: null };

function acClose() {
  ac.el?.remove();
  Object.assign(ac, { input: null, items: [], index: 0, el: null });
}

function acRender() {
  if (!ac.items.length) return acClose();
  const input = ac.input, q = foldText(addrToken(input).text);
  if (!ac.el) {
    ac.el = document.createElement('div');
    ac.el.className = 'ac-list';
    ac.el.setAttribute('role', 'listbox');
    ac.el.addEventListener('mousedown', e => {  // mousedown: pole nesmí ztratit fokus
      e.preventDefault();
      const it = e.target.closest('.ac-item');
      if (it) acPick(+it.dataset.i);
    });
  }
  ac.el.style.left = input.offsetLeft + 'px';
  ac.el.style.width = input.offsetWidth + 'px';
  ac.el.innerHTML = ac.items.map((c, i) => `
    <div class="ac-item${i === ac.index ? ' active' : ''}" role="option" data-i="${i}">
      ${c.name ? `<span class="ac-name">${acHighlight(c.name, q)}</span>` : ''}
      <span class="${c.name ? 'ac-addr' : 'ac-name'}">${acHighlight(c.email, q)}</span>
    </div>`).join('');
  if (ac.el.parentElement !== input.parentElement) input.parentElement.appendChild(ac.el);
  ac.el.children[ac.index]?.scrollIntoView({ block: 'nearest' });
}

function acUpdate(input) {
  const tok = addrToken(input);
  ac.input = input;
  ac.items = tok.text.length >= 1 ? contactMatches(tok.text, input) : [];
  ac.index = 0;
  acRender();
}

function fmtContact(c) {
  if (!c.name) return c.email;
  const name = /[,;"<>@()[\]:\\]/.test(c.name) ? `"${c.name.replace(/["\\]/g, m => '\\' + m)}"` : c.name;
  return `${name} <${c.email}>`;
}

function acPick(i) {
  const input = ac.input, c = ac.items[i];
  if (!input || !c) return;
  const v = input.value, tok = addrToken(input);
  const before = v.slice(0, tok.start).replace(/\s*$/, '');
  const after = v.slice(tok.end).replace(/^[,;]?\s*/, '');
  if (input.dataset.addr === 'single') input.value = c.email;  // pokročilé hledání: jedna adresa
  else {
    const sep = !before ? '' : /[,;]$/.test(before) ? ' ' : ', ';  // za hotovou adresou bez čárky ji doplní
    const head = before + sep + fmtContact(c) + ', ';
    input.value = head + after;
    input.setSelectionRange(head.length, head.length);
  }
  acClose();
}

/** Našeptávání adres v poli (okna zprávy si ho zapínají při vytvoření). */
function bindAddrInput(input) {
  input.addEventListener('input', () => acUpdate(input));
  input.addEventListener('blur', () => { if (ac.input === input) acClose(); });
  input.addEventListener('keydown', e => {
    if (ac.input !== input || !ac.items.length) return;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      ac.index = (ac.index + (e.key === 'ArrowDown' ? 1 : -1) + ac.items.length) % ac.items.length;
      acRender();
    } else if (e.key === 'Enter' || (e.key === 'Tab' && !e.shiftKey)) {
      e.preventDefault();
      acPick(ac.index);
    } else if (e.key === 'Escape') {
      e.preventDefault();  // zavře jen našeptávání, ne celé okno
      e.stopPropagation();
      acClose();
    }
  });
}
document.querySelectorAll('#advSearchForm input[data-addr]').forEach(bindAddrInput);
$('#advSearchDialog').addEventListener('close', acClose);

// ------------------------------------------------------------------ nastavení účtů

function applyPreset(key) {
  const p = PRESETS[key], f = $('#accountForm');
  const editingOauth = accById(state.editingId)?.auth === 'oauth2';
  $('#presetNote').textContent = editingOauth || !p?.note ? '' : t(p.note);
  $('#googleBox').hidden = !(key === 'gmail' || editingOauth);
  state.gmailTab = 'google';  // změna poskytovatele = zpět na první záložku
  syncGmailTabs();
  if (!editingOauth) {
    const base = state.editingId ? t('account.keepPassword') : '';
    $('#pwHint').textContent = key === 'gmail' ? [base, t('account.gmailAppPassword')].filter(Boolean).join(' – ') : base;
  }
  if (!p) return;
  [f.imap_host.value, f.imap_port.value, f.imap_security.value] = p.imap;
  [f.smtp_host.value, f.smtp_port.value, f.smtp_security.value] = p.smtp;
  updatePasswordRequirement();
}

// Uložené heslo se posílá jen na server a pod jménem, pro které bylo zadané. Po změně je potřeba ho zadat znovu.
const LOGIN_FIELDS = ['username', 'imap_host', 'imap_port', 'imap_security', 'smtp_host', 'smtp_port', 'smtp_security'];

function loginChanged() {
  const acc = state.editingId ? accById(state.editingId) : null;
  if (!acc || acc.auth === 'oauth2') return false;
  const f = $('#accountForm');
  const norm = v => String(v ?? '').trim().toLowerCase();
  return LOGIN_FIELDS.some(k => norm(f.elements.namedItem(k).value) !== norm(acc[k]));
}

function updatePasswordRequirement() {
  if (!state.editingId) return;
  const changed = loginChanged(), pw = $('#accountForm').elements.namedItem('password'), hint = $('#pwHint');
  pw.required = changed;
  if (changed) { hint.textContent = t('account.passwordAgain'); hint.dataset.changed = '1'; }
  else if (hint.dataset.changed) { hint.textContent = t('account.keepPassword'); delete hint.dataset.changed; }
}
$('#accountForm').addEventListener('input', updatePasswordRequirement);
$('#accountForm').addEventListener('change', updatePasswordRequirement);

/** Účet se upravuje i přidává v Nastavení → Účty (bez id = nový účet). */
function openAccountDialog(id = null) {
  return openSettings('account', id || null);
}

/** Nastavení → Účty → účet (bez id = nový účet): formulář účtu v prostředním sloupci. */
function openAccountSettings(id) {
  id = id || null;
  if (id && !accById(id)) return showSettingsSection('none', 'accounts');
  settingsAccount = id;
  fillAccountForm(id);
  showSettingsSection('account');
  const note = $('#sessionCredentialsNote');
  note.hidden = true;
  api('/api/info').then(info => { note.hidden = info.keyring; }).catch(() => {});
}

function leaveAccountSettings() {
  stopGooglePolling();
}

/** Po uložení / smazání / přihlášení přes Google: v Nastavení ukázat uložený účet (po smazání seznam účtů). */
function accountDone(deleted = false) {
  if ($('#settingsDialog').open) {
    if (deleted) showSettingsSection('none', 'accounts');
    else openAccountSettings(state.editingId);
  }
}

function fillAccountForm(id) {
  const f = $('#accountForm');
  f.reset();
  state.editingId = id;
  const acc = id ? accById(id) : null;
  $('#accountTitle').textContent = acc ? t('account.editTitle') : t('account.addTitle');
  $('#deleteAccountBtn').hidden = !acc;
  $('#deleteAccountBtn').textContent = t('account.delete');
  delete $('#deleteAccountBtn').dataset.confirm;
  $('#accountError').textContent = '';
  $('#presetNote').textContent = '';
  $('#pwHint').textContent = acc ? t('account.keepPassword') : '';
  delete $('#pwHint').dataset.changed;
  f.elements.namedItem('password').required = false;
  if (acc) for (const k of Object.keys(acc)) {
    const input = f.elements.namedItem(k);
    if (input && k !== 'preset' && k !== 'password') input.value = acc[k] ?? '';
  }
  // Přihlášení přes Google
  const oauth = acc?.auth === 'oauth2';
  stopGooglePolling();
  $('#passwordLabel').hidden = oauth;
  // účet přes Google: servery a adresa jsou dané Googlem (server je stejně nepřijme jinak)
  for (const k of [...LOGIN_FIELDS, 'email', 'preset']) f.elements.namedItem(k).disabled = oauth;
  $('#googleConfig').hidden = true;
  $('#googleBtnText').textContent = oauth ? t('account.googleRelogin') : t('account.googleSignIn');
  $('#googleHint').textContent = oauth ? '' : t('account.googleHint');
  setGoogleStatus(oauth ? t('account.googleConnectedNote') : '', oauth ? 'ok' : '');
  const isGmail = acc && (acc.imap_host === 'imap.gmail.com');
  if (isGmail) f.elements.namedItem('preset').value = 'gmail';
  $('#googleBox').hidden = !(oauth || isGmail);
  state.gmailTab = 'google';
  syncGmailTabs();
}

/** Nový účet Gmail: záložky „Přihlásit přes Google“ / „Heslem aplikace“. Na záložce Google se skryje
 *  formulář s heslem a servery (účet uloží až přihlášení u Googlu), na druhé tlačítko Google.
 *  Úprava existujícího účtu a ostatní poskytovatelé záložky nemají. */
function syncGmailTabs() {
  const f = $('#accountForm');
  const tabs = !state.editingId && f.elements.namedItem('preset').value === 'gmail';
  const tab = tabs ? state.gmailTab || 'google' : null;
  $('#gmailTabs').hidden = !tabs;
  if (tabs) $('#presetNote').textContent = '';  // záložky mluví samy za sebe
  f.classList.toggle('gmail-google', tab === 'google');
  f.classList.toggle('gmail-password', tab === 'password');
  $('#appPasswordHelp').hidden = tab !== 'password';
  $('#googleNameNote').hidden = tab !== 'google';
  $('#gmailTabs').querySelectorAll('[data-gmail-tab]').forEach(b => {
    const on = b.dataset.gmailTab === tab;
    b.classList.toggle('active', on);
    b.setAttribute('aria-selected', on);
  });
  // skrytá povinná pole by jinak blokovala odeslání formuláře
  for (const n of ['email', 'imap_host', 'imap_port', 'smtp_host', 'smtp_port'])
    f.elements.namedItem(n).required = tab !== 'google';
}

$('#gmailTabs').addEventListener('click', e => {
  const b = e.target.closest('[data-gmail-tab]');
  if (!b) return;
  state.gmailTab = b.dataset.gmailTab;
  syncGmailTabs();
});

// ------------------------------------------------------------------ Google OAuth

let googleAttempt = null;
function stopGooglePolling() {
  googleAttempt?.abort();
  googleAttempt = null;
}

function setGoogleStatus(text, kind = '', el = $('#googleStatus')) {
  el.textContent = text;
  el.className = 'note' + (kind ? ' ' + kind : '');
}

async function signInWithGoogle(details, status, signal) {
  const { url, state: key } = await api('/api/oauth/start', { method: 'POST', body: details });
  if (signal.aborted) return null;
  const opened = desktop() ? await desktop().open_external(url) : !!window.open(url, '_blank', 'noopener');
  if (signal.aborted) return null;
  status.innerHTML = tHtml('account.googleFinishInBrowser') +
    (opened ? '' : ` <a href="${esc(url)}" target="_blank" rel="noopener">${esc(t('account.googleOpenLogin'))}</a>`);
  status.className = 'note';
  const deadline = Date.now() + 10 * 60 * 1000;
  while (!signal.aborted) {
    await new Promise(resolve => setTimeout(resolve, 1500));
    if (signal.aborted) return null;
    if (Date.now() > deadline) throw new Error(t('account.googleExpired'));
    let result;
    try { result = await api('/api/oauth/status?state=' + enc(key)); } catch { continue; }
    if (signal.aborted) return null;
    if (result.status === 'done') return result;
    if (result.status === 'error') throw new Error(result.error);
  }
  return null;
}

async function googleLogin() {
  stopGooglePolling();
  const attempt = googleAttempt = new AbortController();
  const f = $('#accountForm');
  const val = n => f.elements.namedItem(n).value.trim();
  const details = { account_id: state.editingId, name: val('name'), display_name: val('display_name'), email: val('email') };
  try {
    const cfg = await api('/api/google/config');
    if (attempt.signal.aborted) return;
    if (!cfg.configured) {
      $('#googleConfig').hidden = false;
      $('#gClientId').focus();
      setGoogleStatus('');
      return;
    }
    const result = await signInWithGoogle(details, $('#googleStatus'), attempt.signal);
    if (!result || attempt.signal.aborted) return;
    toast(t('account.googleConnected'));
    delete state.folders[result.account_id];
    await loadAccounts();
    if (attempt.signal.aborted) return;
    state.editingId = result.account_id;  // nový účet: Nastavení pak ukáže jeho nastavení
    accountDone();
    loadList({ quiet: true });
  } catch (err) {
    if (!attempt.signal.aborted) setGoogleStatus(err.message, 'bad');
  }
}

$('#googleLoginBtn').addEventListener('click', googleLogin);
$('#gSaveConfig').addEventListener('click', async () => {
  try {
    await api('/api/google/config', { method: 'POST', body: {
      client_id: $('#gClientId').value, client_secret: $('#gClientSecret').value } });
    $('#googleConfig').hidden = true;
    $('#gClientSecret').value = '';
    googleLogin();
  } catch (err) { setGoogleStatus(err.message, 'bad'); }
});

// ------------------------------------------------------------------ opětovné přihlášení z výstrahy účtu

let reauthSession = null;
const reauthDialog = $('#reauthDialog');

function openReauth(id) {
  const account = accById(id);
  if (!account || reauthDialog.open) return;
  reauthSession?.attempt?.abort();
  reauthSession = { account };
  const useGoogle = account.auth === 'oauth2';
  $('#reauthForm').reset();
  $('#reauthAccount').textContent = account.name && account.name !== account.email
    ? `${account.name} · ${account.email}` : account.email;
  $('#reauthPasswordField').hidden = useGoogle;
  $('#reauthPassword').required = !useGoogle;
  $('#reauthGoogleConfig').hidden = true;
  const submit = $('#reauthSubmit');
  submit.disabled = false;
  submit.textContent = t(useGoogle ? 'account.googleSignIn' : 'account.reauthSubmit');
  setGoogleStatus('', '', $('#reauthStatus'));
  reauthDialog.showModal();
  (useGoogle ? submit : $('#reauthPassword')).focus();
}

reauthDialog.addEventListener('close', () => {
  if (reauthDialog.open) return;
  reauthSession?.attempt?.abort();
  reauthSession = null;
  $('#reauthForm').reset();
});

$('#reauthForm').addEventListener('submit', async e => {
  e.preventDefault();
  const session = reauthSession, submit = $('#reauthSubmit'), status = $('#reauthStatus');
  if (!session || !reauthDialog.open || submit.disabled) return;
  const { account } = session;
  const useGoogle = account.auth === 'oauth2';
  const attempt = session.attempt = new AbortController();
  const current = () => reauthSession === session && reauthDialog.open && !attempt.signal.aborted;
  submit.disabled = true;
  setGoogleStatus(t('account.reauthChecking'), '', status);
  try {
    if (useGoogle) {
      const config = $('#reauthGoogleConfig');
      if (!config.hidden) {
        await api('/api/google/config', { method: 'POST', body: {
          client_id: $('#reauthClientId').value, client_secret: $('#reauthClientSecret').value,
        } });
        if (!current()) return;
        config.hidden = true;
        $('#reauthClientSecret').value = '';
      } else {
        const { configured } = await api('/api/google/config');
        if (!current()) return;
        if (!configured) {
          config.hidden = false;
          setGoogleStatus('', '', status);
          $('#reauthClientId').focus();
          return;
        }
      }
      const result = await signInWithGoogle({ account_id: account.id, reauth: true }, status, attempt.signal);
      if (!result || !current()) return;
    } else {
      await api('/api/accounts/' + enc(account.id) + '/password', { method: 'PUT', body: {
        password: $('#reauthPassword').value,
      } });
      if (!current()) return;
    }
    const otherErrors = { ...state.authErrors };
    delete otherErrors[account.id];
    updateAuthErrors(otherErrors);
    delete state.folderErrors[account.id];
    renderSidebar();
    reauthDialog.close();
    toast(t('account.reauthDone'));
    loadFolders(account.id);
    loadList({ quiet: true, keepLoaded: true });
  } catch (err) {
    if (current()) setGoogleStatus(err.message, 'bad', status);
  } finally {
    if (current()) submit.disabled = false;
  }
});

$('#presetSelect').addEventListener('change', e => applyPreset(e.target.value));
$('#accountForm').email.addEventListener('change', e => {
  const f = $('#accountForm');
  const domain = e.target.value.split('@')[1]?.toLowerCase();
  const key = Object.keys(PRESETS).find(k => PRESETS[k].domains.includes(domain));
  if (key && !f.imap_host.value) { f.preset.value = key; applyPreset(key); }
});

$('#accountForm').addEventListener('submit', async e => {
  e.preventDefault();
  if (e.target.classList.contains('gmail-google')) return;  // účet uloží přihlášení u Googlu
  const f = e.target, btn = $('#saveAccountBtn');
  const body = Object.fromEntries(new FormData(f));
  delete body.preset;
  btn.disabled = true;
  btn.textContent = t('account.verifying');
  $('#accountError').textContent = '';
  try {
    const id = state.editingId;
    const res = id ? await api(`/api/accounts/${id}`, { method: 'PUT', body })
                   : await api('/api/accounts', { method: 'POST', body });
    toast(id ? t('account.saved') : t('account.added'));
    delete state.folders[res.id];
    state.editingId = res.id;  // nový účet: Nastavení pak ukáže jeho nastavení
    await loadAccounts();
    accountDone();
    if (!id && state.accounts.length === 1) setView({ type: 'unified', filter: 'important' }); else loadList({ quiet: true });
  } catch (err) {
    $('#accountError').textContent = err.message;
  } finally {
    btn.disabled = false;
    btn.textContent = t('common.save');
  }
});

$('#deleteAccountBtn').addEventListener('click', async e => {
  const btn = e.currentTarget;
  if (!btn.dataset.confirm) {  // dvoukrokové potvrzení
    btn.dataset.confirm = '1';
    btn.textContent = t('account.reallyDelete');
    return;
  }
  const id = state.editingId;
  try {
    await api(`/api/accounts/${id}`, { method: 'DELETE' });
    delete state.folders[id];
    if (state.current?.accountId === id) clearCurrent();
    await loadAccounts();
    accountDone(true);
    setView({ type: 'unified', filter: 'important' });
    toast(t('account.deleted'));
  } catch (err) { $('#accountError').textContent = err.message; }
});

// ------------------------------------------------------------------ uživatelské složky

async function loadUserFolders() {
  try { state.userFolders = await api('/api/user-folders'); } catch { return; }
  if ($('#settingsDialog').open) renderSettingsList();
  if (state.view.type === 'ufolder' && !state.userFolders.some(f => f.id === state.view.id))
    setView({ type: 'unified', filter: 'important' });  // zobrazená složka byla smazána
  else renderSidebar();
}

// --- Nastavit pravidlo: zatřídění zprávy do složky + pravidlo pro další zprávy

let ruleFor = null;  // zpráva (state.current), pro kterou je okno otevřené

const stripPrefixes = s => String(s || '').replace(/^(\s*(re|fw|fwd|odp|vs|aw|wg)\s*(\[\d+\])?\s*:\s*)+/i, '').trim();

function openFolderRuleDialog(cur) {
  if (!cur) return;
  ruleFor = cur;
  const m = cur.data || cur.item || {};
  const f = $('#ruleForm').elements;
  $('#ruleForm').reset();
  $('#ruleError').textContent = '';
  $('#ruleMessage').textContent = `${shortAddr(m.from)} – ${shownSubject(m.subject)}`;
  $('#ruleMessage').title = realSubject(m.subject);
  const v = state.view;
  const folders = state.userFolders.filter(x => accById(x.account_id));
  $('#ruleFolder').innerHTML = folders.length
    ? folders.map(x => `<option value="${x.id}" ${v.type === 'ufolder' && v.id === x.id ? 'selected' : ''}>${esc(x.name)} · ${esc(accById(x.account_id)?.name || '')}</option>`).join('')
    : `<option value="">${esc(t('rule.noFolders'))}</option>`;
  $('#ruleSave').disabled = !folders.length;
  f.namedItem('sender').value = m.from?.[0]?.addr || '';
  const recips = [...new Set([...(m.to || []), ...(m.cc || [])].map(a => (a.addr || '').toLowerCase()).filter(Boolean))];
  $('#ruleRecipient').innerHTML = recips.length
    ? recips.map(a => `<option value="${esc(a)}">${esc(a)}</option>`).join('')
    : `<option value="">${esc(t('rule.noRecipients'))}</option>`;
  $('#ruleForm').querySelector('input[name="kind"][value="recipient"]').disabled = !recips.length;
  f.namedItem('subject').value = stripPrefixes(realSubject(m.subject));
  syncRuleForm();
  $('#ruleDialog').showModal();
  $('#ruleFolder').focus();
}

/** Aktivní je jen pole u zvoleného kritéria; poznámka popisuje, co se stane. */
function syncRuleForm() {
  const f = $('#ruleForm').elements;
  const kind = f.namedItem('kind').value;
  f.namedItem('sender').disabled = kind !== 'sender';
  f.namedItem('recipient').disabled = kind !== 'recipient';
  f.namedItem('subject').disabled = kind !== 'subject';
  const folder = state.userFolders.find(x => x.id === +f.namedItem('target').value);
  const inTarget = folder && ruleFor && folder.account_id === ruleFor.accountId && folder.imap_name === ruleFor.folder;
  const when = f.namedItem('when').value === 'read' ? 'read' : 'now';
  $('#ruleNote').textContent = folder
    ? (inTarget ? t('rule.alreadyInFolder') : t('rule.movesNow', { folder: folder.name }))
      + ' ' + t(`rule.next.${kind}.${when}`)
    : '';
}

$('#ruleForm').addEventListener('change', syncRuleForm);
$('#ruleCancel').addEventListener('click', () => $('#ruleDialog').close());
$('#ruleNewFolder').addEventListener('click', () => {
  $('#ruleDialog').close();
  openFolderDialog(null);
});

$('#ruleForm').addEventListener('submit', async e => {
  e.preventDefault();
  const cur = ruleFor;
  const f = $('#ruleForm').elements;
  const targetId = +f.namedItem('target').value;
  const target = state.userFolders.find(x => x.id === targetId);
  const kind = f.namedItem('kind').value;
  const value = f.namedItem(kind).value.trim();
  if (!cur || !target) return;
  if (!value) { $('#ruleError').textContent = t('rule.fillValue'); return; }
  const btn = $('#ruleSave');
  btn.disabled = true;
  $('#ruleError').textContent = '';
  let res;
  try {
    res = await api(`/api/accounts/${cur.accountId}/messages/${cur.uid}/to-folder`, { method: 'POST',
      body: { folder: cur.folder, target_id: targetId, kind, value, after_read: f.namedItem('when').value === 'read' } });
  } catch (err) {
    $('#ruleError').textContent = err.message;
    return;
  } finally { btn.disabled = false; }
  $('#ruleDialog').close();
  if (res.moved) removeAndAdvance(cur);
  toast((res.moved ? t('move.toFolder', { folder: res.folder }) + '. ' : '') + t(`rule.toast.${kind}`, { value: res.value, folder: res.folder }));
  loadUserFolders();
  loadList({ quiet: true, keepLoaded: true });  // pravidlo mohlo hned přesunout i další zprávy
});

// --- dialog konfigurace složky

function folderForm() { return $('#folderForm').elements; }

/** Dekódovaný název složky na serveru (modifikované UTF-7 → text) – podle seznamu složek účtu. */
function decodeFolderName(imapName) {
  for (const list of Object.values(state.folders)) {
    const hit = (list || []).find(x => x.name === imapName);
    if (hit) return hit.path;
  }
  return imapName;
}

const SYSTEM_ROLES = ['inbox', 'trash', 'junk', 'drafts', 'sent'];

/** Naplní výběr složek na serveru pro zvolený účet (+ volba nové složky). */
async function fillServerFolders(selected) {
  const accId = $('#folderAccount').value;
  if (!state.folders[accId]) await loadFolders(accId);
  const list = (state.folders[accId] || []).filter(x => !SYSTEM_ROLES.includes(x.role));
  $('#folderServer').innerHTML = list.map(x =>
    `<option value="${esc(x.name)}" ${x.name === selected ? 'selected' : ''}>${esc(x.path)}</option>`).join('')
    + `<option value="__new__" ${!list.some(x => x.name === selected) ? 'selected' : ''}>${esc(t('folder.newOnServer'))}</option>`;
  syncFolderTarget();
}

function syncFolderTarget() {
  const isNew = $('#folderServer').value === '__new__';
  $('#folderNewWrap').hidden = !isNew;
  const f = folderForm();
  if (isNew && !f.namedItem('new_folder').value) f.namedItem('new_folder').value = f.namedItem('name').value;
  const acc = accById($('#folderAccount').value);
  const others = state.accounts.length > 1;
  $('#folderTargetNote').textContent = acc
    ? t('folder.targetNote', { account: acc.name || acc.email }) + (others ? ' ' + t('folder.targetNoteOthers') : '')
    : '';
}

/** Konfigurace složky (id) nebo nové složky (null) – obrazovka v Nastavení. */
async function openFolderDialog(id) {
  if (!$('#settingsDialog').open) return openSettings('folder', id);
  const folder = id ? state.userFolders.find(f => f.id === id) : null;
  state.editingFolder = folder ? folder.id : null;
  const f = folderForm();
  $('#folderForm').reset();
  f.namedItem('name').value = folder?.name || '';
  const accId = folder?.account_id && accById(folder.account_id) ? folder.account_id
    : (state.view.type === 'folder' ? state.view.accountId : state.accounts[0]?.id);
  $('#folderAccount').innerHTML = state.accounts.map(a =>
    `<option value="${a.id}" ${a.id === accId ? 'selected' : ''}>${esc(a.name || a.email)}</option>`).join('');
  f.namedItem('mark_read').checked = !!folder?.mark_read;
  f.namedItem('auto_sort').checked = !!folder?.auto_sort;
  $('#folderTitle').textContent = folder ? t('folder.title', { name: folder.name }) : t('folder.newTitle');
  $('#folderSaveBtn').textContent = folder ? t('folder.saveChanges') : t('folder.create');
  $('#folderDeleteBtn').hidden = !folder;
  $('#folderDeletePanel').hidden = true;
  $('#folderError').textContent = folder && !folder.account_id
    ? t('folder.legacyNoAccount') : '';
  $('#folderRuleAddBtn').hidden = !folder;  // nová složka: pravidla až po vytvoření
  $('#folderRules').innerHTML = '';
  $('#folderRulesCount').textContent = '';
  showSettingsSection('folder');
  await fillServerFolders(folder?.account_id ? folder.imap_name : null);
  if (folder) renderFolderRules(); else f.namedItem('name').focus();
}

$('#folderAccount').addEventListener('change', () => fillServerFolders(null));
$('#folderServer').addEventListener('change', syncFolderTarget);

async function renderFolderRules(rules) {
  const id = state.editingFolder;
  if (!id) return;
  if (!rules) {
    $('#folderRules').innerHTML = `<li class="empty-rules">${esc(t('common.loading'))}</li>`;
    try { rules = await api(`/api/user-folders/${id}/rules`); } catch (e) {
      $('#folderRules').innerHTML = `<li class="empty-rules error">${esc(e.message)}</li>`;
      return;
    }
  }
  ruleCache.folder = rules;
  $('#folderRulesCount').textContent = rules.length ? `(${rules.length})` : '';
  $('#folderRules').innerHTML = rules.length ? rules.map(r => `
    <li class="rule">
      <div class="rule-main">
        <div class="rule-value" title="${esc(categoryRuleText(r))}">${esc(categoryRuleText(r))}</div>
        <div class="rule-meta">${esc(r.after_read ? t('rule.afterRead') : t('rule.immediately'))} · ${esc(t('rule.added', { date: fmtDay(r.created) }))} · ${esc(t('rule.movedTimes', { count: r.hits }))}</div>
      </div>
      ${editRuleButton('folder', r.id)}
      <button type="button" class="btn danger" data-folder-rule="${r.id}">${esc(t('common.delete'))}</button>
    </li>`).join('')
    : `<li class="empty-rules">${esc(t('folder.noRules'))}</li>`;
}

$('#folderForm').addEventListener('submit', async e => {
  e.preventDefault();
  const f = folderForm();
  const isNew = f.namedItem('server_folder').value === '__new__';
  const body = { name: f.namedItem('name').value, account_id: f.namedItem('account_id').value,
                 server_folder: isNew ? null : f.namedItem('server_folder').value,
                 new_folder: isNew ? (f.namedItem('new_folder').value.trim() || f.namedItem('name').value) : null,
                 mark_read: f.namedItem('mark_read').checked, auto_sort: f.namedItem('auto_sort').checked };
  const btn = $('#folderSaveBtn');
  btn.disabled = true;
  $('#folderError').textContent = '';
  try {
    if (state.editingFolder) {
      await api(`/api/user-folders/${state.editingFolder}`, { method: 'PUT', body });
      toast(t('folder.saved'));
      $('#folderTitle').textContent = t('folder.title', { name: body.name.trim() });
    } else {
      const created = await api('/api/user-folders', { method: 'POST', body });
      toast(t('folder.created', { name: created.name }));
      await loadUserFolders();
      openFolderDialog(created.id);  // pokračovat pravidly
    }
    loadUserFolders();
  } catch (err) {
    $('#folderError').textContent = err.message;
  } finally {
    btn.disabled = false;
  }
});

// --- ruční přidání pravidla v Nastavení (tlačítko Přidat pravidlo nad seznamem pravidel): okno pravidla
$('#settingsDialog').addEventListener('click', e => {
  const b = e.target.closest('[data-add-rule]');
  if (!b) return;
  const list = b.dataset.addRule;
  if (list === 'folder' && !state.editingFolder) return;
  openRuleDialog(list, null, CATEGORIES[list] ? async body => {
    await api(`/api/categories/${list}/rules`, { method: 'POST', body });
    toast(t(`category.${list}.customSaved`));
    await afterCategoryRuleChange(list);
  } : null);
});

$('#folderRules').addEventListener('click', async e => {
  const b = e.target.closest('[data-folder-rule]');
  if (!b) return;
  b.disabled = true;
  try {
    await api('/api/user-folder-rules/' + b.dataset.folderRule, { method: 'DELETE' });
    toast(t('rule.deleted'));
    renderFolderRules();
    loadUserFolders();
  } catch (err) { toast(err.message, true); b.disabled = false; }
});

$('#folderDeleteBtn').addEventListener('click', () => {
  const folder = state.userFolders.find(f => f.id === state.editingFolder);
  const acc = accById(folder?.account_id);
  const server = $('#folderDeleteServer');
  server.disabled = !acc;
  server.textContent = t('folder.deleteServer');
  delete server.dataset.confirm;
  $('#folderDeleteNote').textContent = acc
    ? tn('folder.deleteNote', folder.total ?? 0, { folder: decodeFolderName(folder.imap_name), account: acc.name || acc.email })
    : t('folder.deleteNoAccount');
  $('#folderDeletePanel').hidden = false;
  $('#folderDeleteBtn').hidden = true;
});

$('#folderDeletePanel').addEventListener('click', async e => {
  const b = e.target.closest('[data-del]');
  if (!b) return;
  if (b.dataset.del === 'cancel') {
    $('#folderDeletePanel').hidden = true;
    $('#folderDeleteBtn').hidden = false;
    return;
  }
  const onServer = b.dataset.del === 'server';
  if (onServer && !b.dataset.confirm) {  // nevratnější volba – potvrdit druhým kliknutím
    const folder = state.userFolders.find(f => f.id === state.editingFolder);
    b.dataset.confirm = '1';
    b.textContent = tn('folder.deleteConfirm', folder?.total ?? 0);
    return;
  }
  try {
    await api('/api/user-folders/' + state.editingFolder + (onServer ? '?server=1' : ''), { method: 'DELETE' });
    toast(onServer ? t('folder.deletingOnServer') : t('folder.removedFromApp'));
    state.editingFolder = null;
    await loadUserFolders();
    if (state.userFolders.length) openFolderDialog(state.userFolders[0].id);
    else showSettingsSection('app');
  } catch (err) { $('#folderError').textContent = err.message; }
});

// ------------------------------------------------------------------ nastavení

// Nastavení: skupiny (O aplikaci / Složky / Účty) → položky skupiny ve druhém sloupci → obrazovka položky.
// Sekce = obrazovka: 'app', pohledy a složky (todo … trash, 'folder' = uživatelská složka), 'account',
// 'none' = skupina bez vybrané položky.
let settingsSection = 'app';
let settingsGroup = 'app';
let settingsAccount = null;  // účet zobrazený v Nastavení → Účty
// složky bez vlastních nastavení: místo nich krátké vysvětlení, k čemu slouží a jak se do nich zprávy dostanou
const SETTINGS_INFO = { todo: 'view.todo', important: 'view.important', fyi: 'view.fyi', archive: 'view.archive', sent: 'view.sent' };
const SETTINGS_FOLDERS = [...UNIFIED_VIEWS.map(([key, label]) => [key, label]),
                          ['archive', 'view.archive', ARCHIVE_ICON], ['sent', 'view.sent', SENT_ICON], ['spam', 'view.spam', SPAM_ICON], ['trash', 'view.trash', TRASH_ICON]];
const settingsGroupOf = section => section === 'app' ? 'app' : section === 'account' ? 'accounts'
  : section === 'plugins' || section === 'plugin' ? 'plugins' : section === 'none' ? settingsGroup : 'folders';

/** Zobrazí obrazovku Nastavení (prostřední sloupec), u položek se skupinou i druhý sloupec, a pravidla. */
function showSettingsSection(section, group = settingsGroupOf(section)) {
  if (section !== 'account') leaveAccountSettings();
  settingsSection = section;
  settingsGroup = group;
  const dlg = $('#settingsDialog');
  const panel = SETTINGS_INFO[section] ? 'info' : section;
  dlg.querySelectorAll('[data-panel]').forEach(el => { el.hidden = el.dataset.panel !== panel; });
  if (panel === 'info') {
    $('#settingsInfoTitle').textContent = t(SETTINGS_INFO[section]);
    $('#settingsInfoText').innerHTML = tHtml('settings.info.' + section);
  }
  if (section === 'none') {
    $('#settingsPick').textContent = group === 'accounts'
      ? t(state.accounts.length ? 'settings.pickAccount' : 'nav.noAccounts') : t('settings.pickFolder');
  }
  // pravý sloupec jen pokud téma má pravidla (nová, ještě neuložená složka je nemá)
  const hasRules = section === 'folder' ? !!state.editingFolder
    : !!dlg.querySelector(`.settings-rules [data-panel="${panel}"]`);
  const body = dlg.querySelector('.settings-body');
  body.classList.toggle('no-rules', !hasRules);
  body.classList.toggle('no-list', group === 'app');
  body.classList.toggle('wide-main', group === 'plugins');  // plugin má k dispozici i místo pro nastavení
  renderSettingsList();
  if (section === 'app') renderAppInfo();
  closePluginPage();
  if (group === 'plugins') {
    $('#pluginEnabled').disabled = true;
    $('#pluginReenable').hidden = true;
    renderPlugins();
  }
}

/** Nastavení → O aplikaci: verze, portable režim, zástupci. */
async function renderAppInfo() {
  let info;
  try { info = await api('/api/app'); } catch { return; }
  $('#appVersion').textContent = t('settings.app.version', { version: info.version });
  $('#appPortable').hidden = !info.portable;
  $('#appDataDir').textContent = info.data_dir || '';
  const sc = info.shortcuts || {};
  $('#appShortcuts').hidden = !Object.keys(sc).length;  // jen v desktopové aplikaci
  $('#appShortcutStatus').textContent = sc.programs && sc.desktop ? t('settings.shortcut.both')
    : sc.programs ? t('settings.shortcut.start') : sc.desktop ? t('settings.shortcut.desktop') : '';
  renderLanguages();
  renderUpdate();
}

/** Nastavení → O aplikaci: stav automatické aktualizace (updater.py). */
let updateTimer = null, updatePage = null;
async function renderUpdate() {
  clearTimeout(updateTimer);
  let st;
  try { st = await api('/api/update'); } catch { return; }
  const v = { version: st.version, current: st.current }, busy = ['checking', 'downloading'].includes(st.status);
  const text = {
    checking: t('update.status.checking'),
    downloading: t('update.status.downloading', v),
    current: t('update.status.current', v),
    available: t(st.can_install ? 'update.status.manual' : 'update.status.devBuild', v),
    ready: t('update.status.ready', v),
    installed: t('update.status.installed', v),
    error: t('update.status.error', { error: st.error }),
  }[st.status] ?? (st.can_install ? t('update.status.idle') : '');  // spuštěno ze zdrojáků: bez hlášky
  const el = $('#updateStatus');
  el.textContent = text;
  el.className = 'note' + (st.status === 'error' ? ' bad' : ['current', 'ready'].includes(st.status) ? ' ok' : '');
  const notes = $('#updateNotes');
  notes.hidden = !(st.notes && ['available', 'downloading', 'ready'].includes(st.status));
  notes.textContent = notes.hidden ? '' : t('update.notes') + '\n' + st.notes;
  updatePage = st.download_page;
  $('#updateInstall').hidden = st.status !== 'ready';
  $('#updatePage').hidden = st.status !== 'available';
  $('#updateCheck').disabled = busy || st.status === 'installed';
  if (busy && $('#settingsDialog').open) updateTimer = setTimeout(renderUpdate, 1000);
}

async function installUpdate() {
  if (state.composeWins?.length) return toast(t('update.closeCompose'), true);
  try {
    await api('/api/update/install', { method: 'POST' });
    toast(t('update.restarting'));
  } catch (err) { toast(err.message, true); }
  if ($('#settingsDialog').open) renderUpdate();
}

$('#updateCheck').addEventListener('click', async () => {
  try { await api('/api/update/check', { method: 'POST' }); } catch (err) { return toast(err.message, true); }
  setTimeout(renderUpdate, 150);
});
$('#updateInstall').addEventListener('click', installUpdate);
$('#updateBtn').addEventListener('click', installUpdate);
$('#updatePage').addEventListener('click', () => {
  if (!updatePage) return;
  if (desktop()) desktop().open_external(updatePage); else window.open(updatePage, '_blank', 'noopener');
});

/** Tlačítko v levém panelu, jakmile je nová verze stažená (stav chodí s /api/sync/status). */
function renderUpdateButton(up) {
  const btn = $('#updateBtn'), ready = up?.status === 'ready';
  btn.hidden = !ready;
  if (ready) {
    btn.textContent = t('update.sidebar', { version: up.version });
    btn.title = t('update.sidebarTitle', { version: up.version });
  }
}

/** První spuštění s překlady ve složce s jazyky: modální výběr jazyka. Volba (i zavření Esc = angličtina)
 *  se uloží, takže se dialog už neukáže. Jiný jazyk než angličtina = znovu načíst celé rozhraní. */
async function chooseLanguage() {
  const dlg = $('#languageDialog');
  $('#languageChoices').innerHTML = i18nInfo.languages.map(l =>
    `<label class="option"><input type="radio" name="language" value="${esc(l.code)}"${l.code === I18N.lang ? ' checked' : ''}>
       <span lang="${esc(l.code)}">${esc(l.name)}</span></label>`).join('');
  dlg.showModal();
  await new Promise(resolve => dlg.addEventListener('close', resolve, { once: true }));
  const code = dlg.returnValue === 'ok' && dlg.querySelector('input[name=language]:checked')?.value || I18N.lang;
  try {
    state.settings = await api('/api/settings', { method: 'PUT', body: { language: code } });
  } catch (err) { toast(err.message, true); return; }
  if (code !== I18N.lang) {
    location.reload();
    await new Promise(() => {});  // stránka se načítá znovu – dál nepokračovat
  }
}

/** Výběr jazyka: vestavěné jazyky a soubory nalezené ve složce s jazyky (projde se znovu). */
async function renderLanguages() {
  let info;
  try { [info] = await Promise.all([api('/api/i18n?reload=1'), loadSettings()]); } catch { return; }
  i18nInfo = info;
  const sel = $('#languageSelect'), chosen = state.settings?.language ?? '';
  sel.innerHTML = info.languages.map(l =>
    `<option value="${esc(l.code)}">${esc(l.name)}</option>`).join('');
  sel.value = info.languages.some(l => l.code === chosen) ? chosen : info.catalog.language;  // nezvolený = angličtina
  const cur = info.languages.find(l => l.code === sel.value);
  $('#languageMissing').hidden = !cur?.missing;
  if (cur?.missing) $('#languageMissing').textContent = tn('settings.language.missing', cur.missing, { name: cur.name });
  const box = $('#languageProblems');
  box.hidden = !info.problems.length;
  box.innerHTML = info.problems.length ? `<p>${esc(t('settings.language.problems'))}</p><ul>`
    + info.problems.map(p => `<li><code>${esc(p.file)}</code>: ${esc(p.error)}</li>`).join('') + '</ul>' : '';
  // oficiální překlady, které ještě nejsou ve složce s jazyky: nabídnout ke stažení (bez internetu nic)
  let official = [];
  try { official = await api('/api/i18n/official'); } catch { return; }
  const have = new Set(info.languages.map(l => l.code));
  const extra = official.filter(l => !have.has(l.code));
  if (extra.length && sel.isConnected) {
    sel.insertAdjacentHTML('beforeend', `<optgroup label="${esc(t('settings.language.downloadGroup'))}">`
      + extra.map(l => `<option value="download:${esc(l.code)}">${esc(t('settings.language.download', { name: l.name }))}</option>`).join('')
      + '</optgroup>');
  }
}

$('#languageSelect').addEventListener('change', async e => {
  if (state.composeWins?.length) {
    toast(t('settings.language.closeCompose'), true);
    e.target.value = I18N.lang;
    return;
  }
  let code = e.target.value;
  try {
    if (code.startsWith('download:')) {  // oficiální překlad z GitHubu: stáhnout, pak přepnout
      code = code.slice(9);
      e.target.disabled = true;
      toast(t('settings.language.downloading'));
      await api('/api/i18n/install', { method: 'POST', body: { code } });
    }
    state.settings = await api('/api/settings', { method: 'PUT', body: { language: code } });
    location.reload();  // celé rozhraní znovu v novém jazyce
  } catch (err) {
    toast(err.message, true);
    e.target.disabled = false;
    e.target.value = I18N.lang;
  }
});
$('#appDataFolder').addEventListener('click', async () => {
  try { await api('/api/app/data-folder', { method: 'POST' }); } catch (err) { toast(err.message, true); }
});
$('#languageFolder').addEventListener('click', async () => {
  try { await api('/api/i18n/folder', { method: 'POST' }); } catch (err) { toast(err.message, true); }
});


$('#appShortcuts').addEventListener('click', async e => {
  const b = e.target.closest('[data-shortcut]');
  if (!b) return;
  b.disabled = true;
  try {
    await api('/api/app/shortcut', { method: 'POST', body: { where: b.dataset.shortcut } });
    toast(b.dataset.shortcut === 'desktop' ? t('settings.shortcut.addedDesktop') : t('settings.shortcut.addedStart'));
    renderAppInfo();
  } catch (err) { toast(err.message, true); }
  finally { b.disabled = false; }
});

// ------------------------------------------------------------------ Nastavení → Pluginy (plugins.py, docs/plugins.md)

let pluginsInfo = null, settingsPlugin = null, pluginTimer = null, pluginRequest = 0;
let pluginUpdating = false, pluginSettingsKey = null;
const PLUGIN_DOT = { loaded: 'ok', changed: 'wait', invalid: 'bad', incompatible: 'bad', legacy: 'bad' };
const pluginById = id => pluginsInfo?.plugins.find(p => p.id === id);
const pluginDialog = $('#pluginDialog');
let pluginDialogContext = null;
const MAX_PLUGIN_FILE = 64 * 1024;

function closePluginPage() {
  pluginRequest++;
  clearTimeout(pluginTimer);
  pluginDialogContext = null;
  if (pluginDialog.open) pluginDialog.close();
  pluginSettingsKey = null;
  $('#pluginSettingsFields').replaceChildren();
  $('#pluginActionMessage').textContent = '';
  $('#pluginButtons').replaceChildren();
  $('#pluginButtons').hidden = true;
  $('#pluginActionProgress').hidden = true;
  $('#pluginActionError').hidden = true;
}

function renderPluginSettings(p) {
  const form = $('#pluginSettingsForm');
  form.hidden = !p.settings.length;
  const key = form.hidden ? null : p.id + ':' + p.approval;
  if (key === pluginSettingsKey) return;
  pluginSettingsKey = key;
  $('#pluginSettingsFields').replaceChildren(...p.settings.map(field => {
    const label = document.createElement('label');
    const input = document.createElement('input');
    input.type = 'text';
    input.name = field.id;
    input.maxLength = 256;
    input.value = field.value;
    label.append(field.label, input);
    return label;
  }));
}

function renderPluginError(error) {
  const note = $('#pluginError');
  note.hidden = !error;
  note.textContent = error ? t('plugins.error', { error }) : '';
}

function renderPluginStatus(status) {
  const note = $('#pluginStatus');
  note.hidden = !status;
  if (note.textContent !== (status || '')) note.textContent = status || '';
}

function renderPluginFile(file) {
  const row = document.createElement('p');
  row.className = 'plugin-dialog-file';
  const filename = document.createElement('span');
  filename.textContent = file.name;
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'btn';
  button.textContent = t('common.save');
  button.addEventListener('click', async () => {
    button.disabled = true;
    try {
      if (desktop()) {
        const reply = await desktop().save_plugin_file(file);
        savedToast(reply, result => t('message.saved', {path: result.path}));
      } else {
        const bytes = Uint8Array.from(atob(file.base64), char => char.charCodeAt(0));
        const url = URL.createObjectURL(new Blob([bytes], {type: 'application/octet-stream'}));
        browserDownload(url, file.name);
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
    } catch (error) {
      toast(error.message, true);
    } finally {
      button.disabled = false;
    }
  });
  row.append(filename, button);
  return row;
}

function showPluginDialog(plugin, dialog, pending) {
  $('#pluginDialogSource').textContent = plugin.name;
  $('#pluginDialogTitle').textContent = dialog.title;
  $('#pluginDialogItems').replaceChildren(...dialog.items.map(item => {
    if (item.type === 'separator') return document.createElement('hr');
    if (item.type === 'file') return renderPluginFile(item.file);
    if (item.type === 'text_field') {
      const label = document.createElement('label');
      const input = document.createElement('input');
      input.type = 'text';
      input.readOnly = true;
      input.value = item.value;
      label.append(item.label, input);
      return label;
    }
    const paragraph = document.createElement('p');
    if (item.type === 'code') {
      const code = document.createElement('code');
      code.textContent = item.text;
      paragraph.append(code);
    } else {
      paragraph.textContent = item.text;
    }
    return paragraph;
  }));
  const confirm = $('#pluginDialogConfirm');
  const close = $('#pluginDialogClose');
  confirm.hidden = !dialog.confirm;
  confirm.textContent = dialog.confirm?.label || t('confirm.continue');
  close.textContent = dialog.confirm ? dialog.confirm.cancel_label || t('common.cancel') : t('common.close');
  close.classList.toggle('primary', !dialog.confirm);
  pluginDialogContext = {plugin, pending, confirm: dialog.confirm};
  pluginDialog.returnValue = '';
  pluginDialog.showModal();
}

pluginDialog.addEventListener('close', () => {
  $('#pluginDialogTitle').textContent = '';
  $('#pluginDialogSource').textContent = '';
  $('#pluginDialogItems').replaceChildren();
  const context = pluginDialogContext;
  pluginDialogContext = null;
  if (!context || settingsPlugin !== context.plugin.id || !$('#settingsDialog').open) return;
  const {plugin, pending, confirm} = context;
  const opener = $('#pluginButtons button[data-plugin-action="' + pending.name + '"]');
  if (opener?.closest('details') && !opener.closest('details').open) {
    opener.closest('details').querySelector('summary').focus();
  } else {
    opener?.focus();
  }
  const choice = pluginDialog.returnValue === 'confirm' ? 'confirm' : 'cancel';
  if (choice === 'confirm' ? confirm?.action : confirm?.cancel_action) {
    submitPluginAction(plugin, pending.name, 'dialog-response', () => ({action_id: pending.id, choice}));
  }
});

async function pollPluginStatus(request, id) {
  if (request !== pluginRequest) return;
  const pending = pluginById(id)?.pendingAction;
  const query = pending?.id ? '&action_id=' + enc(pending.id) : '';
  try {
    const statuses = await api('/api/plugins/status?details=1' + query);
    if (request !== pluginRequest) return;
    const live = Object.prototype.hasOwnProperty.call(statuses, id) ? statuses[id] : null;
    const plugin = pluginById(id);
    const current = live?.approval === plugin?.approval ? live : null;
    renderPluginStatus(live?.status);
    if (current) renderPluginError(current.error);
    if (plugin && !pluginUpdating) {
      const buttons = current?.buttons || [];
      const groups = current?.action_groups || [];
      const message = current?.action_message || '';
      const result = pending?.id ? current?.action_results?.[pending.id] : null;
      if (pending && pending === plugin.pendingAction && (result || !current)) {
        plugin.pendingAction = null;
        plugin.actionError = result?.error || ((!result || result.failed) ? t('plugins.actionFailed') : '');
        renderPluginActionFeedback(plugin);
        if (result?.dialog) showPluginDialog(plugin, result.dialog, pending);
      }
      if (message !== plugin.action_message || JSON.stringify(buttons) !== JSON.stringify(plugin.buttons)
          || JSON.stringify(groups) !== JSON.stringify(plugin.action_groups || [])) {
        plugin.buttons = buttons;
        plugin.action_groups = groups;
        plugin.action_message = message;
        renderPluginActions(plugin);
      }
      const origins = current?.pending_network_origins || [];
      if (origins.length && !$('#confirmDialog').open && !pluginDialog.open) {
        await confirmPluginOrigins(plugin, origins);
      }
    }
  } catch {
    if (request !== pluginRequest) return;
  }
  if (request === pluginRequest) {
    const delay = pluginById(id)?.pendingAction ? 400 : 3000;
    pluginTimer = setTimeout(() => pollPluginStatus(request, id), delay);
  }
}

async function renderPlugins() {
  clearTimeout(pluginTimer);
  const request = ++pluginRequest;
  let info;
  try { info = await api('/api/plugins'); } catch (err) { toast(err.message, true); return; }
  if (request !== pluginRequest) return;
  pluginsInfo = info;
  if (settingsGroup !== 'plugins' || !$('#settingsDialog').open) return;
  if (settingsSection === 'plugin' && !pluginById(settingsPlugin)) return showSettingsSection('plugins');
  renderSettingsList();
  $('#pluginsFolder').textContent = info.folder;
  $('#pluginsEmpty').hidden = info.plugins.length > 0;
  $('#pluginsSafeMode').hidden = !info.safe_mode;
  if (settingsSection === 'plugin') {
    const p = pluginById(settingsPlugin);
    renderPlugin(p);
    if (p.running) pluginTimer = setTimeout(() => pollPluginStatus(request, p.id), 3000);
  }
}

function renderPlugin(p) {
  $('#pluginName').textContent = p.name;
  $('#pluginVersion').textContent = p.version ? t('plugins.version', { version: p.version }) : '';
  const meta = $('#pluginMeta');
  meta.textContent = t('plugins.by', { author: p.author || '—' });
  if (/^https?:\/\//i.test(p.homepage)) {
    meta.append(' · ');
    const a = document.createElement('a');
    Object.assign(a, { href: p.homepage, target: '_blank', rel: 'noopener', textContent: t('plugins.homepage') });
    meta.append(a);
  }
  $('#pluginDescription').textContent = p.description || '—';
  const state = $('#pluginState');
  state.hidden = p.state === 'loaded' || p.state === 'disabled';
  state.textContent = state.hidden ? '' : t(`plugins.state.${p.state}`);
  state.className = 'note' + (PLUGIN_DOT[p.state] === 'bad' ? ' bad' : '');
  renderPluginError(p.error);
  renderPluginStatus(p.status);

  const toggle = $('#pluginEnabled');
  toggle.setAttribute('aria-checked', String(p.enabled || p.running));
  toggle.textContent = t(p.enabled || p.running ? 'plugins.on' : 'plugins.off');
  toggle.disabled = (!p.approval && !p.running) || pluginUpdating;
  $('#pluginReenable').hidden = p.state !== 'changed';
  $('#pluginReenable').disabled = pluginUpdating;
  renderPluginActions(p);
  renderPluginSettings(p);
}

function confirmPluginPermissions(permissions, origins, ok) {
  return confirmDialog({
    title: t('plugins.permissions'),
    lines: [
      ...permissions.map(scope => t(`plugins.permission.${scope}`)),
      ...origins.map(origin => t('plugins.allowOrigin', { origin })),
    ],
    ok,
    cancel: t('plugins.denyPermissions'),
    danger: false,
  });
}

async function confirmPluginOrigins(plugin, origins) {
  const allowed = await confirmPluginPermissions([], origins, t('plugins.allowPermissions'));
  try {
    for (const url of origins) {
      await api('/api/plugins/' + enc(plugin.id) + '/network-origin', {
        method: 'PUT', body: { approval: plugin.approval, url, allowed },
      });
    }
  } catch (err) { toast(err.message, true); }
}

function passwordControl(input, form = input.form) {
  const group = document.createElement('span');
  group.className = 'password-control';
  const reveal = document.createElement('button');
  reveal.type = 'button';
  reveal.className = 'btn';
  reveal.innerHTML = '<svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.6-6 10-6 10 6 10 6-3.6 6-10 6-10-6-10-6Z"/><circle cx="12" cy="12" r="2.5"/><path d="m3 3 18 18"/></svg>';
  const slash = reveal.querySelector('path:last-child');
  const setVisibility = show => {
    input.type = show ? 'text' : 'password';
    reveal.dataset.i18nTitle = show ? 'common.hidePassword' : 'common.showPassword';
    reveal.dataset.i18nAriaLabel = reveal.dataset.i18nTitle;
    reveal.title = t(reveal.dataset.i18nTitle);
    reveal.setAttribute('aria-label', reveal.title);
    slash.style.display = show ? '' : 'none';
  };
  setVisibility(false);
  reveal.addEventListener('click', () => setVisibility(input.type === 'password'));
  form?.addEventListener('reset', () => setVisibility(false));
  group.append(input, reveal);
  return group;
}

for (const input of document.querySelectorAll('input[type="password"]')) {
  const label = input.closest('label');
  if (!label) continue;
  const wrapper = document.createElement('div');
  wrapper.id = label.id;
  label.removeAttribute('id');
  input.id ||= 'account-password';
  label.htmlFor = input.id;
  const group = passwordControl(input);
  label.replaceWith(wrapper);
  wrapper.append(label, group);
}

function renderPluginActionFeedback(plugin) {
  $('#pluginButtons').hidden = Boolean(plugin.pendingAction) || !plugin.buttons.length;
  const progress = $('#pluginActionProgress');
  progress.hidden = !plugin.pendingAction;
  progress.textContent = plugin.pendingAction ? t('plugins.actionProgress') : '';
  const error = $('#pluginActionError');
  error.hidden = !plugin.actionError;
  error.textContent = plugin.actionError || '';
}

function renderPluginActionField(field, actionName, form) {
  const name = 'plugin-input-' + actionName + '-' + field.id;
  const wrapper = document.createElement('div');
  wrapper.className = 'plugin-code-field';
  const type = field.type || 'password';
  if (type === 'radio') {
    const group = document.createElement('fieldset');
    const legend = document.createElement('legend');
    legend.textContent = field.label;
    group.append(legend);
    for (const choice of field.options) {
      const label = document.createElement('label');
      label.className = 'option';
      const input = document.createElement('input');
      input.type = 'radio';
      input.name = field.id;
      input.value = choice.value;
      input.required = true;
      label.append(input, choice.label);
      group.append(label);
    }
    wrapper.append(group);
    return wrapper;
  }

  const label = document.createElement('label');
  label.htmlFor = name;
  label.textContent = field.label;
  const input = document.createElement(
    type === 'select' ? 'select' : type === 'textarea' ? 'textarea' : 'input',
  );
  input.id = name;
  input.name = field.id;
  input.required = true;
  if (type === 'select') {
    input.append(...field.options.map(choice => new Option(choice.label, choice.value)));
  } else if (type === 'textarea') {
    input.rows = 3;
    input.maxLength = 4096;
  } else {
    input.type = type === 'switch' ? 'checkbox' : type;
    input.autocomplete = 'off';
    if (type === 'number') input.step = 'any';
    if (type === 'text' || type === 'password') input.maxLength = 256;
  }
  if (input.type === 'checkbox') {
    input.required = false;
    label.className = 'option';
    if (type === 'switch') input.setAttribute('role', 'switch');
    label.prepend(input);
    wrapper.append(label);
  } else {
    wrapper.append(label, type === 'password' ? passwordControl(input, form) : input);
  }
  return wrapper;
}

async function pluginActionValues(action, form) {
  const data = new FormData(form);
  return Object.fromEntries(await Promise.all(action.inputs.map(async field => {
    let value = data.get(field.id);
    if (field.type === 'checkbox' || field.type === 'switch') {
      value = data.has(field.id);
    } else if (field.type === 'number') {
      value = form.elements.namedItem(field.id).valueAsNumber;
    } else if (field.type === 'file') {
      if (value.size > MAX_PLUGIN_FILE) throw new Error(t('plugins.fileTooLarge'));
      const bytes = new Uint8Array(await value.arrayBuffer());
      value = {name: value.name, base64: btoa(Array.from(bytes, byte => String.fromCharCode(byte)).join(''))};
    }
    return [field.id, value];
  })));
}

async function submitPluginAction(plugin, name, endpoint, readPayload) {
  if (plugin.pendingAction || pluginById(plugin.id) !== plugin || settingsPlugin !== plugin.id) return;
  const pending = {name};
  plugin.pendingAction = pending;
  plugin.actionError = '';
  renderPluginActionFeedback(plugin);
  try {
    const payload = await readPayload();
    if (pluginById(plugin.id) !== plugin || settingsPlugin !== plugin.id || !$('#settingsDialog').open) {
      plugin.pendingAction = null;
      return;
    }
    const reply = await api('/api/plugins/' + enc(plugin.id) + '/' + endpoint, {
      method: 'POST', body: {approval: plugin.approval, ...payload},
    });
    pending.id = reply.action_id;
    if (!pending.id) throw new Error(t('plugins.actionFailed'));
  } catch (error) {
    if (plugin.pendingAction !== pending) return;
    plugin.pendingAction = null;
    plugin.actionError = error.message;
    if (pluginById(plugin.id) === plugin && settingsPlugin === plugin.id) renderPluginActionFeedback(plugin);
  }
}

function renderPluginActionForm(plugin, action) {
  const button = document.createElement('button');
  button.type = 'submit';
  button.className = 'btn';
  button.textContent = action.label;
  button.dataset.pluginAction = action.id;
  const form = document.createElement('form');
  form.autocomplete = 'off';
  form.append(...action.inputs.map(field => renderPluginActionField(field, action.id, form)), button);
  form.addEventListener('submit', event => {
    event.preventDefault();
    submitPluginAction(plugin, action.id, 'action', async () => {
      const values = await pluginActionValues(action, form);
      form.reset();
      return {id: action.id, values};
    });
  });
  return form;
}

function renderPluginTabs(plugin, tabs, forms) {
  const block = document.createElement('div');
  block.className = 'plugin-action-tabs';
  const strip = document.createElement('div');
  strip.className = 'gmail-tabs';
  strip.setAttribute('role', 'tablist');
  strip.setAttribute('aria-label', plugin.name);
  block.append(strip);
  const buttons = [];
  const panels = [];
  for (const tab of tabs) {
    const button = document.createElement('button');
    button.type = 'button';
    button.id = 'plugin-tab-' + tab.id;
    button.textContent = tab.label;
    button.setAttribute('role', 'tab');
    const panel = document.createElement('div');
    panel.className = 'plugin-action-panel';
    panel.id = 'plugin-tab-panel-' + tab.id;
    panel.setAttribute('role', 'tabpanel');
    panel.setAttribute('aria-labelledby', button.id);
    panel.append(...tab.actions.map(id => forms.get(id)));
    button.setAttribute('aria-controls', panel.id);
    buttons.push(button);
    panels.push(panel);
    strip.append(button);
    block.append(panel);
  }
  function select(index, focus = false) {
    plugin.selectedTab = tabs[index].id;
    buttons.forEach((button, pos) => {
      const active = pos === index;
      button.tabIndex = active ? 0 : -1;
      button.classList.toggle('active', active);
      button.setAttribute('aria-selected', String(active));
      panels[pos].hidden = !active;
    });
    if (focus) buttons[index].focus();
  }
  buttons.forEach((button, index) => {
    button.addEventListener('click', () => select(index));
    button.addEventListener('keydown', event => {
      const count = buttons.length;
      const destinations = {ArrowLeft: (index + count - 1) % count, ArrowRight: (index + 1) % count,
                            Home: 0, End: count - 1};
      if (!Object.hasOwn(destinations, event.key)) return;
      event.preventDefault();
      select(destinations[event.key], true);
    });
  });
  select(Math.max(0, tabs.findIndex(tab => tab.id === plugin.selectedTab)));
  return block;
}

function renderPluginMenu(group, forms) {
  const menu = document.createElement('details');
  menu.className = 'plugin-action-menu';
  const summary = document.createElement('summary');
  summary.className = 'btn';
  summary.textContent = group.label;
  const panel = document.createElement('div');
  panel.className = 'menu';
  panel.append(...group.actions.map(id => forms.get(id)));
  menu.append(summary, panel);
  menu.addEventListener('contextmenu', event => {
    if (event.target !== summary) return;
    event.preventDefault();
    menu.open = true;
    summary.focus();
  });
  menu.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !menu.open) return;
    event.preventDefault();
    event.stopPropagation();
    menu.open = false;
    summary.focus();
  });
  return menu;
}

document.addEventListener('pointerdown', event => {
  for (const menu of document.querySelectorAll('#pluginButtons .plugin-action-menu[open]')) {
    if (!menu.contains(event.target)) menu.open = false;
  }
});

function renderPluginActions(plugin) {
  $('#pluginActionMessage').textContent = plugin.action_message || '';
  const groups = plugin.action_groups || [];
  const grouped = new Set(groups.flatMap(group => group.actions));
  const forms = new Map(plugin.buttons.map(action => [action.id, renderPluginActionForm(plugin, action)]));
  const items = [...forms].filter(([id]) => !grouped.has(id)).map(([, form]) => form);
  const tabs = groups.filter(group => group.type === 'tab');
  if (tabs.length) items.push(renderPluginTabs(plugin, tabs, forms));
  for (const group of groups.filter(group => group.type === 'menu')) {
    items.push(renderPluginMenu(group, forms));
  }
  $('#pluginButtons').replaceChildren(...items);
  renderPluginActionFeedback(plugin);
}

async function setPluginEnabled(plugin, enabled) {
  if (pluginUpdating) return;
  pluginUpdating = true;
  $('#pluginEnabled').disabled = true;
  $('#pluginReenable').disabled = true;
  try {
    if (enabled && !await confirmPluginPermissions(
      plugin.permissions, plugin.network_origins, t('plugins.allowAndEnable'),
    )) return;
    await api('/api/plugins/' + enc(plugin.id), {
      method: 'PUT', body: { enabled, approval: plugin.approval },
    });
  } catch (err) { toast(err.message, true); }
  finally {
    pluginUpdating = false;
    if (settingsGroup === 'plugins' && $('#settingsDialog').open) renderPlugins();
  }
}

$('#pluginEnabled').addEventListener('click', () => {
  const p = pluginById(settingsPlugin);
  if (p?.enabled || p?.running) return setPluginEnabled(p, false);
  if (p?.approval) return setPluginEnabled(p, true);
});
$('#pluginReenable').addEventListener('click', () => {
  const p = pluginById(settingsPlugin);
  if (p?.state === 'changed' && p.approval) return setPluginEnabled(p, true);
});
$('#pluginSettingsForm').addEventListener('submit', async e => {
  e.preventDefault();
  const p = pluginById(settingsPlugin);
  const submit = $('button[type=submit]', e.currentTarget);
  if (!p?.settings.length || submit.disabled || pluginSettingsKey !== p.id + ':' + p.approval) return;
  const values = Object.fromEntries(new FormData(e.currentTarget));
  submit.disabled = true;
  try {
    await api('/api/plugins/' + enc(p.id) + '/settings', { method: 'PUT', body: { approval: p.approval, values } });
  } catch (err) { toast(err.message, true); }
  finally { submit.disabled = false; }
});
$('#pluginsOpenFolder').addEventListener('click', async () => {
  try { await api('/api/plugins/folder', { method: 'POST' }); } catch (err) { toast(err.message, true); }
});
$('#pluginsRefresh').addEventListener('click', renderPlugins);
function renderSettingsList() {
  const list = $('#settingsList');
  const active = (sec, id) => sec === settingsSection
    && (sec === 'folder' ? id === state.editingFolder : sec === 'account' ? id === settingsAccount
      : sec === 'plugin' ? id === settingsPlugin : true) ? 'active' : '';
  if (settingsGroup === 'folders') {
    // stejné pořadí a separátory jako v levém panelu
    const item = ([key, label, icon]) =>
      `<button type="button" data-section="${key}" class="${active(key)}">${icon || ''}<span class="label">${esc(t(label))}</span></button>`;
    const byKey = Object.fromEntries(SETTINGS_FOLDERS.map(f => [f[0], f]));
    const [todo, ...views] = UNIFIED_VIEWS.map(([key]) => item(byKey[key]));
    const userFolders = state.userFolders.map(f => {
      const acc = accById(f.account_id);
      return `<button type="button" data-section="folder" data-folder-id="${f.id}" title="${esc(f.name)}" class="${active('folder', f.id)}">
        <svg class="folder-ico" viewBox="0 0 24 24" style="color:${acc ? accColor(acc.id) : 'var(--danger)'}"><path d="M3 6a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>
        <span class="label">${esc(f.name)}</span>${acc ? '' : `<span class="warn-mark" title="${esc(t('folder.setTargetAccount'))}">!</span>`}</button>`;
    }).join('');
    // nová složka: formulář složky bez id (bez účtu nejde složku k ničemu připojit)
    const addFolder = state.accounts.length ? `<button type="button" data-section="folder" class="add-item ${active('folder', null)}">
        <span class="label">${esc(t('nav.addFolder'))}</span></button>` : '';
    list.innerHTML = todo + NAV_SEP + views.join('') + NAV_SEP + item(byKey.archive) + userFolders + addFolder
      + NAV_SEP + item(byKey.sent) + NAV_SEP + item(byKey.spam) + item(byKey.trash);
  } else if (settingsGroup === 'accounts') {
    list.innerHTML = state.accounts.map(a =>
      `<button type="button" data-section="account" data-acc-id="${esc(a.id)}" title="${esc(a.email)}" class="${active('account', a.id)}">
        <span class="dot" style="background:${accColor(a.id)}"></span><span class="label">${esc(a.name || a.email)}</span></button>`
    ).join('') + `<button type="button" data-section="account" class="add-item ${active('account', null)}">
        <span class="label">${esc(t('sidebar.addAccount'))}</span></button>`;
  } else if (settingsGroup === 'plugins') {
    list.innerHTML = (pluginsInfo?.plugins || []).map(p =>
      `<button type="button" data-section="plugin" data-plugin-id="${esc(p.id)}" title="${esc(p.id)}" class="${active('plugin', p.id)}">
        <span class="dot plugin-dot ${PLUGIN_DOT[p.state] || ''}"></span><span class="label">${esc(p.name)}</span></button>`
    ).join('');
  } else list.innerHTML = '';
  $('#settingsDialog').querySelectorAll('.settings-nav [data-group]').forEach(b =>
    b.classList.toggle('active', b.dataset.group === settingsGroup));
}

/** Otevře Nastavení na daném tématu; bez argumentů tam, kde uživatel naposledy skončil.
 *  id = uživatelská složka (section 'folder') nebo účet (section 'account'). */
async function openSettings(section = settingsSection, id = section === 'account' ? settingsAccount : state.editingFolder) {
  if (section === 'folder' && id && !state.userFolders.some(f => f.id === id)) section = 'app';
  if (section === 'account' && id && !accById(id)) section = 'app';
  $('#spamRules').innerHTML = $('#notificationsRules').innerHTML = $('#unimportantRules').innerHTML =
    `<li class="empty-rules">${esc(t('common.loading'))}</li>`;
  renderSettingOptions();
  if (section !== 'folder' && section !== 'account') showSettingsSection(section);
  $('#settingsDialog').showModal();
  if (section === 'folder') openFolderDialog(id);
  if (section === 'account') openAccountSettings(id);
  await Promise.all([renderSpamRules(), ...Object.keys(CATEGORIES).map(renderCategoryRules), renderBayesStatus(),
                     loadSettings().then(renderSettingOptions)]);
}

$('#settingsDialog .settings-body').addEventListener('click', e => {
  const g = e.target.closest('.settings-nav [data-group]');
  if (g) return showSettingsSection(['app', 'plugins'].includes(g.dataset.group) ? g.dataset.group : 'none', g.dataset.group);
  const b = e.target.closest('.settings-list [data-section]');
  if (!b) return;
  if (b.dataset.section === 'plugin') {
    settingsPlugin = b.dataset.pluginId;
    return showSettingsSection('plugin');
  }
  if (b.dataset.section === 'folder') return openFolderDialog(+b.dataset.folderId);
  if (b.dataset.section === 'account') return openAccountSettings(b.dataset.accId);
  showSettingsSection(b.dataset.section);
});
$('#settingsDialog').addEventListener('close', () => { leaveAccountSettings(); closePluginPage(); });
// klik mimo dialog (na ztmavené pozadí) nastavení zavře
$('#settingsDialog').addEventListener('click', e => {
  if (e.target === e.currentTarget) e.currentTarget.close();
});

async function loadSettings() {
  try { state.settings = await api('/api/settings'); } catch { /* zůstanou poslední známé */ }
}

function renderSettingOptions() {
  document.querySelectorAll('[data-setting]').forEach(cb => {
    cb.checked = !!state.settings?.[cb.dataset.setting];
    cb.disabled = !state.settings;
  });
  const sens = $('#bayesSensitivity');
  sens.value = state.settings?.bayes_sensitivity || 'medium';
  sens.disabled = !state.settings || !state.settings.bayes_enabled;
}

$('#bayesSensitivity').addEventListener('change', async e => {
  try {
    state.settings = await api('/api/settings', { method: 'PUT', body: { bayes_sensitivity: e.target.value } });
  } catch (err) { toast(err.message, true); }
  renderSettingOptions();
});

// --- bayesovský filtr: stav učení (v Nastavení → O aplikaci)
let bayesTimer = null;
async function renderBayesStatus() {
  clearTimeout(bayesTimer);
  const el = $('#bayesStatus');
  let st;
  try { st = await api('/api/bayes'); } catch (e) { el.className = 'note bad'; el.textContent = e.message; return; }
  const b = st.bootstrap;
  let text;
  const list = obj => Object.entries(obj).sort((a, b) => b[1] - a[1])
    .map(([cls, n]) => `${className(cls)} ${n}`).join(', ');
  if (b.status === 'running') text = t('bayes.learning', { done: b.done, total: b.total || '?' });
  else if (!st.ready) text = t('bayes.notReady', { min: st.min_class })
    + (Object.keys(st.classes).length ? ' ' + t('bayes.learned', { list: list(st.classes) }) : '');
  else text = t('bayes.learned', { list: list(st.classes) }) + ' ' + t('bayes.words', { count: st.tokens })
    + (Object.keys(st.moved_week).length ? ' ' + t('bayes.movedWeek', { list: list(st.moved_week) }) : '');
  el.className = 'note' + (st.ready ? ' ok' : '');
  el.textContent = text;
  if (b.status === 'running' && $('#settingsDialog').open) bayesTimer = setTimeout(renderBayesStatus, 1500);
}

$('#bayesReset').addEventListener('click', async () => {
  const ok = await confirmDialog({
    title: t('bayes.resetTitle'),
    lines: [t('bayes.resetLine')],
    question: t('bayes.resetQuestion'), ok: t('bayes.resetOk'),
  });
  if (!ok) return;
  try { await api('/api/bayes/reset', { method: 'POST' }); } catch (err) { return toast(err.message, true); }
  renderBayesStatus();
});

document.querySelectorAll('[data-setting]').forEach(cb => cb.addEventListener('change', async () => {
  try {
    state.settings = await api('/api/settings', { method: 'PUT', body: { [cb.dataset.setting]: cb.checked } });
  } catch (err) {
    toast(err.message, true);
  }
  renderSettingOptions();
}));

/** Pravidla Nedůležitých / Notifikací v Nastavení (seznam #unimportantRules / #notificationsRules). */
async function renderCategoryRules(cat) {
  const list = $(`#${cat}Rules`);
  let rules;
  try { rules = await api(`/api/categories/${cat}/rules`); } catch (e) {
    list.innerHTML = `<li class="empty-rules error">${esc(e.message)}</li>`;
    return;
  }
  ruleCache[cat] = rules;
  $(`#${cat}RulesCount`).textContent = rules.length ? `(${rules.length})` : '';
  list.innerHTML = rules.length ? rules.map(r => `
    <li class="rule">
      <div class="rule-main">
        <div class="rule-value" title="${esc(categoryRuleText(r))}">${esc(categoryRuleText(r))}</div>
        <div class="rule-meta">${esc(t('rule.added', { date: fmtDay(r.created) }))}
          · ${esc(tn('rule.inInbox', r.messages))}</div>
      </div>
      ${editRuleButton(cat, r.id)}
      <button type="button" class="btn danger" data-category-rule="${r.id}" data-category="${cat}" title="${esc(t('rule.deleteTitle'))}">${esc(t('common.delete'))}</button>
    </li>`).join('')
    : `<li class="empty-rules">${esc(t(`category.${cat}.noRules`))}</li>`;
}

document.querySelectorAll('#unimportantRules, #notificationsRules').forEach(list => list.addEventListener('click', async e => {
  const btn = e.target.closest('[data-category-rule]');
  if (!btn) return;
  btn.disabled = true;
  const cat = btn.dataset.category;
  try {
    await api(`/api/categories/${cat}/rules/${btn.dataset.categoryRule}`, { method: 'DELETE' });
    toast(t('rule.deleted'));
    await afterCategoryRuleChange(cat);
  } catch (err) { toast(err.message, true); btn.disabled = false; }
}));

/** Po změně pravidla Nedůležitých / Notifikací: seznam pravidel, zobrazený seznam zpráv a počty. */
async function afterCategoryRuleChange(cat) {
  if (state.current) { delete state.current.view; updateActions(); }  // stav zjistí příští načtení
  await renderCategoryRules(cat);
  if (state.view.type === 'unified') loadList({ quiet: true });
  pollSync();
}

// --- úprava pravidel v Nastavení (přímo v řádku seznamu)

const ruleCache = {};  // poslední vykreslená pravidla podle seznamu: spam / unimportant / notifications / folder

/** Popis pravidla Nedůležitých / Notifikací: vyplněné podmínky. */
const categoryRuleText = r => [r.sender && t('rule.textSender', { value: r.sender }), r.recipient && t('rule.textRecipient', { value: r.recipient }),
                               r.subject && t(r.subject_exact ? 'rule.textSubjectExact' : 'rule.textSubject', { value: r.subject })]
  .filter(Boolean).join(' · ');

// --- okno pravidla (Nedůležité, Notifikace, Spam, složka aplikace): přidání a úprava z Nastavení, vlastní
// pravidlo u zprávy. Podmínky: odesílatel (i doména), příjemce, předmět (část / přesně); u složek i kdy přesouvat.
let editingCategoryRule = null;  // { cat: seznam pravidel, id } úprava, { cat, create } nové pravidlo (create uloží)

const editRuleButton = (list, id) =>
  `<button type="button" class="btn" data-edit-rule="${id}" data-list="${list}" title="${esc(t('rule.editTitle'))}">${esc(t('rule.edit'))}</button>`;

/** Název seznamu pravidel do titulku okna: kategorie, Spam, nebo upravovaná složka. */
function ruleListTitle(list) {
  if (CATEGORIES[list]) return CATEGORIES[list].title;
  if (list === 'spam') return t('view.spam');
  return state.userFolders.find(x => x.id === state.editingFolder)?.name || '';
}

/** Otevře okno pravidla seznamu list; r = upravované pravidlo (null = nové), create(body) = jak nové uložit
 *  (bez něj Spam a složka přes saveListRule). */
function openRuleDialog(list, r, create = null) {
  editingCategoryRule = { cat: list, id: r?.id, create };
  const form = $('#categoryRuleForm'), f = form.elements;
  form.reset();
  if (r) {
    f.sender.value = r.sender;
    f.recipient.value = r.recipient;
    f.subject.value = r.subject;
    f.subject_exact.value = r.subject_exact ? '1' : '0';
    f.when.value = r.after_read ? 'read' : 'now';
  }
  $('#ruleWhenWrap').hidden = list !== 'folder';
  const intro = list === 'spam' ? 'rule.addSpamIntro' : list === 'folder' ? 'folder.rulesIntro' : null;
  $('#ruleIntro').hidden = !intro || !!r;
  $('#ruleIntro').innerHTML = intro ? tHtml(intro) : '';
  const name = ruleListTitle(list);
  $('#categoryRuleTitle').textContent = t(r ? 'rule.editCategoryTitle' : 'rule.addCategoryTitle', { category: name });
  $('#categoryRuleSave').textContent = r ? t('common.save') : t('common.add');
  $('#categoryRuleError').textContent = '';
  $('#categoryRuleSave').disabled = false;
  $('#categoryRuleDialog').showModal();
  f.sender.focus();
}

$('#settingsDialog').addEventListener('click', e => {
  const b = e.target.closest('[data-edit-rule]');
  if (!b) return;
  const list = b.dataset.list, r = ruleCache[list]?.find(x => x.id === +b.dataset.editRule);
  if (r) openRuleDialog(list, r);
});

/** Uloží nové / upravené pravidlo Spamu nebo složky aplikace a obnoví seznam. */
async function saveListRule(list, id, body) {
  if (list === 'spam') {
    const res = await api(id ? `/api/spam-rules/${id}` : '/api/spam-rules', { method: id ? 'PUT' : 'POST', body });
    $('#categoryRuleDialog').close();
    toast(id ? t('rule.updated') : t('rule.spamSaved'));
    renderSpamRules();
    if (res.job_id) watchSpamJob(res.job_id, body.sender, 'spam.ruleMoved');
    return;
  }
  const fid = state.editingFolder, folder = ruleListTitle('folder');
  await api(id ? `/api/user-folder-rules/${id}` : `/api/user-folders/${fid}/rules`, { method: id ? 'PUT' : 'POST', body });
  $('#categoryRuleDialog').close();
  toast(id ? t('rule.updated') : t('rule.folderSaved', { folder }));
  renderFolderRules();
  loadUserFolders();
}
$('#categoryRuleCancel').addEventListener('click', () => $('#categoryRuleDialog').close());
$('#categoryRuleForm').addEventListener('submit', async e => {
  e.preventDefault();
  const { cat, id, create } = editingCategoryRule || {};
  if (!cat) return;
  const f = e.target.elements;
  const body = { sender: f.sender.value.trim(), recipient: f.recipient.value.trim(), subject: f.subject.value.trim(),
                 subject_exact: f.subject_exact.value === '1' };
  if (cat === 'folder') body.after_read = f.when.value === 'read';
  $('#categoryRuleSave').disabled = true;
  if (!create && !CATEGORIES[cat]) {  // Spam, složka aplikace
    try {
      await saveListRule(cat, id, body);
    } catch (err) {
      $('#categoryRuleError').textContent = err.message;
      $('#categoryRuleSave').disabled = false;
    }
    return;
  }
  if (create) {  // vlastní pravidlo z tlačítka Nedůležité / Notifikace: zprávu zařadí categorize()
    try {
      await create(body);
      $('#categoryRuleDialog').close();
    } catch (err) {
      $('#categoryRuleError').textContent = err.message;
      $('#categoryRuleSave').disabled = false;
    }
    return;
  }
  try {
    // zprávy zařazené podle původního znění zůstanou; starší zprávy podle nového znění jen se souhlasem
    const { count } = await api(`/api/categories/${cat}/rules/preview`, { method: 'POST', body });
    body.apply_existing = count > 0 && await confirmDialog({
      title: t('rule.applyTitle'),
      lines: [tn('rule.applyLine', count, { category: CATEGORIES[cat].title })],
      question: t('rule.applyQuestion'),
      ok: t('rule.applyYes'), cancel: t('rule.applyNo'), danger: false,
    });
    await api(`/api/categories/${cat}/rules/${id}`, { method: 'PUT', body });
    $('#categoryRuleDialog').close();
    toast(t('rule.updated'));
    await afterCategoryRuleChange(cat);
  } catch (err) {
    $('#categoryRuleError').textContent = err.message;
    $('#categoryRuleSave').disabled = false;
  }
});
async function renderSpamRules() {
  let rules;
  try { rules = await api('/api/spam-rules'); } catch (e) {
    $('#spamRules').innerHTML = `<li class="empty-rules error">${esc(e.message)}</li>`;
    return;
  }
  ruleCache.spam = rules;
  $('#spamRulesCount').textContent = rules.length ? `(${rules.length})` : '';
  $('#spamRules').innerHTML = rules.length ? rules.map(r => `
    <li class="rule">
      <div class="rule-main">
        <div class="rule-value" title="${esc(categoryRuleText(r))}">${esc(categoryRuleText(r))}</div>
        <div class="rule-meta">${esc(t('rule.added', { date: fmtDay(r.created) }))}
          · ${esc(t('rule.caughtTimes', { count: r.hits }))}</div>
      </div>
      ${editRuleButton('spam', r.id)}
      <button type="button" class="btn danger" data-rule="${r.id}" title="${esc(t('rule.deleteTitle'))}">${esc(t('common.delete'))}</button>
    </li>`).join('')
    : `<li class="empty-rules">${esc(t('spam.noRules'))}</li>`;
}

$('#spamRules').addEventListener('click', async e => {
  const btn = e.target.closest('[data-rule]');
  if (!btn) return;
  btn.disabled = true;
  try {
    await api('/api/spam-rules/' + btn.dataset.rule, { method: 'DELETE' });
    toast(t('rule.deleted'));
    await renderSpamRules();
  } catch (err) { toast(err.message, true); btn.disabled = false; }
});

$('#settingsBtn').addEventListener('click', () => openSettings('app'));
document.querySelectorAll('dialog [data-close]').forEach(b =>
  b.addEventListener('click', () => b.closest('dialog').close()));

// Zavírací křížek v pravém horním rohu každého modálního okna (Nastavení má vlastní v záhlaví).
// Přidává se na konec okna, aby po otevření nedostal fokus místo prvního pole.
document.querySelectorAll('dialog').forEach(dlg => {
  if (dlg.querySelector('.close-x')) return;
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'icon-btn close-x dialog-x';
  b.dataset.i18nTitle = 'common.closeEsc';      // texty doplní applyI18n po načtení katalogu
  b.dataset.i18nAriaLabel = 'common.close';
  b.textContent = '✕';
  b.addEventListener('click', () => { dlg.returnValue = ''; dlg.close(); });
  dlg.appendChild(b);
});

// ------------------------------------------------------------------ mazací křížek v textových polích

// Vyplněné textové pole má na konci křížek (kreslí ho CSS jako obrázek pozadí); klik na něj pole vymaže.
const CLEARABLE = 'input:is(:not([type]), [type="text"], [type="search"], [type="email"], [type="url"], [type="tel"])';
const CLEAR_ZONE = 26;  // šířka oblasti křížku u pravého okraje (px)

/** Bez placeholderu by CSS nepoznalo, zda je pole vyplněné (:placeholder-shown). */
function ensurePlaceholders(root = document) {
  if (root.matches?.(CLEARABLE) && !root.hasAttribute('placeholder')) root.setAttribute('placeholder', ' ');
  root.querySelectorAll?.(CLEARABLE + ':not([placeholder])').forEach(i => i.setAttribute('placeholder', ' '));
}
ensurePlaceholders();
new MutationObserver(records => records.forEach(r => r.addedNodes.forEach(n => n.nodeType === 1 && ensurePlaceholders(n))))
  .observe(document.body, { childList: true, subtree: true });

/** Je ukazatel nad křížkem vyplněného pole? */
function overClear(e) {
  const i = e.target;
  if (!(i instanceof HTMLInputElement) || !i.matches(CLEARABLE) || !i.value || i.disabled || i.readOnly) return false;
  const r = i.getBoundingClientRect();
  return e.clientX >= r.right - CLEAR_ZONE && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;
}
document.addEventListener('mousemove', e => {
  if (e.target instanceof HTMLInputElement) e.target.classList.toggle('clear-hover', overClear(e));
});
document.addEventListener('mousedown', e => {
  if (e.button !== 0 || !overClear(e)) return;
  e.preventDefault();  // žádný kurzor / výběr textu na místě kliku
  const i = e.target;
  i.value = '';
  i.classList.remove('clear-hover');
  i.focus();
  i.dispatchEvent(new Event('input', { bubbles: true }));   // filtry, hledání, našeptávání reagují jako na psaní
  i.dispatchEvent(new Event('change', { bubbles: true }));
});

// ------------------------------------------------------------------ start

async function refreshAll() {
  api('/api/sync', { method: 'POST' }).catch(() => {});  // synchronizace se serverem na pozadí
  await Promise.all([loadList({ quiet: true }), ...state.accounts.map(a => loadFolders(a.id))]);
}

/** Data se zobrazují z lokální databáze; synchronizace běží na pozadí. Každé 3 s se zeptáme,
 *  zda se databáze změnila (levný lokální dotaz), a případně překreslíme seznam a počty. */
let lastNoticeId = null;  // poslední zobrazené hlášení ze serveru
async function pollSync() {
  if (document.hidden || state.dragItems) return;  // během přetahování nepřekreslovat (zrušilo by tah)
  let st;
  try { st = await api('/api/sync/status'); } catch { return; }
  updateAuthErrors(st.auth_errors || {});
  let countsChanged = false;
  for (const a of state.accounts) {
    const inbox = (state.folders[a.id] || []).find(f => f.role === 'inbox');
    const n = st.unread[a.id] || 0;
    if (inbox && inbox.unseen !== n) { inbox.unseen = n; countsChanged = true; }
  }
  if (st.views && JSON.stringify(st.views) !== JSON.stringify(state.viewUnread)) {
    state.viewUnread = st.views;
    countsChanged = true;
  }
  // chyby připojení hlásí synchronizace na pozadí (vykřičník u účtu)
  let errorsChanged = false;
  for (const a of state.accounts) {
    const err = st.errors?.[a.id] || null;
    if ((state.folderErrors[a.id] || null) !== err) {
      if (err) state.folderErrors[a.id] = err; else delete state.folderErrors[a.id];
      countsChanged = errorsChanged = true;
    }
  }
  for (const f of state.userFolders) {
    const n = st.folders?.[f.id] ?? f.unread;
    if (n !== f.unread) { f.unread = n; countsChanged = true; }
  }
  if (st.spam != null && st.spam !== state.spamUnread) {
    state.spamUnread = st.spam;
    countsChanged = true;
  }
  if (st.trash != null && st.trash !== state.trashTotal) {
    state.trashTotal = st.trash;
    countsChanged = true;
    renderTrashFooter();
  }
  if (st.i18n != null && st.i18n !== state.i18nGeneration) {  // překlad se na pozadí aktualizoval
    try {
      await loadI18n();
      countsChanged = true;
      renderList();
      if ($('#settingsDialog').open) renderLanguages();
    } catch { /* příště */ }
  }
  if (countsChanged) renderSidebar();
  renderUpdateButton(st.update);
  if (st.db_reset) toast(st.db_reset, true);
  const notices = st.notices || [];
  const newest = notices.length ? notices[notices.length - 1][0] : 0;
  if (lastNoticeId !== null) notices.filter(([id]) => id > lastNoticeId).forEach(([, text, level]) => toast(text, level !== 'info'));
  lastNoticeId = Math.max(lastNoticeId ?? 0, newest);
  // Seznam vznikl z určité verze databáze; pokud se od té doby změnila, načteme ho znovu.
  // Hlášky nad seznamem (účet offline, chyba přihlášení) jsou ze stejných chyb – po jejich změně (třeba po
  // novém přihlášení ke Googlu) se obnoví, i když se v databázi nic nezměnilo.
  if (!state.listLoading && state.listVersion != null && !activeQuery()
      && (st.version !== state.listVersion || (errorsChanged && state.view.type === 'unified')))
    loadList({ quiet: true, keepLoaded: true });
}

// ------------------------------------------------------------------ šířka sloupců

// V úzkém okně jsou akce jen ikony – popisek ukáže bublina (tlačítka s vlastní nápovědou si ji nechají).
document.querySelectorAll('#actions .action').forEach(b => { if (!b.title) b.title = b.textContent.trim(); });

// Šířku lze měnit levému panelu, seznamu a kontextu (tažením úchytu na okraji, dvojklik = výchozí šířka).
// Čtecí část vezme zbytek (nejméně READER_MIN), sloupec Akce má pevnou šířku.
const COLUMNS = {
  sidebar: { el: '#sidebar', prop: '--w-sidebar', edge: 'right', min: 150, max: 420 },
  list:    { el: '#list',    prop: '--w-list',    edge: 'right', min: 220, max: 760 },
  context: { el: '#context', prop: '--w-context', edge: 'left',  min: 180, max: 640 },
};
const READER_MIN = 320;
const COLUMNS_KEY = 'mailer.columns';

function applyColumnWidths(saved) {
  for (const [name, c] of Object.entries(COLUMNS)) {
    const w = +saved?.[name];
    if (w >= c.min && w <= c.max) $('#app').style.setProperty(c.prop, `${w}px`);
    else $('#app').style.removeProperty(c.prop);
  }
  fitColumns();
}

/** Šířky jsou uložené ve window.json spolu s polohou okna (/api/ui, layout.py). Úložiště okna (localStorage) je jen rychlá
 *  mezipaměť, aby sloupce při startu neposkočily: WebView2 při ukončení aplikace poslední zápisy
 *  nestihne dopsat a při dalším spuštění je zahodí, takže samo o sobě spolehlivé není. */
async function loadColumnWidths() {
  let cached = null;
  try { cached = JSON.parse(localStorage.getItem(COLUMNS_KEY) || 'null'); } catch { /* úložiště nedostupné */ }
  if (cached) applyColumnWidths(cached);
  else fitColumns();
  let prefs;
  try { prefs = await api('/api/ui'); } catch { return; }
  if (prefs.columns) applyColumnWidths(prefs.columns);
  else if (cached) saveColumnWidths();  // šířky z dřívější verze (jen v okně) převezme databáze
}

function saveColumnWidths() {
  const out = {};
  for (const [name, c] of Object.entries(COLUMNS)) {
    const v = $('#app').style.getPropertyValue(c.prop);
    if (v) out[name] = parseFloat(v);
  }
  try { localStorage.setItem(COLUMNS_KEY, JSON.stringify(out)); } catch { /* úložiště nedostupné */ }
  api('/api/ui', { method: 'PUT', body: { columns: out } }).catch(() => {});
}

const colWidth = name => $(COLUMNS[name].el).getBoundingClientRect().width;
/** Místo, které zbývá na čtecí část (její vlastní šířka pod minimum neklesne – rozvržení by přeteklo). */
const readerSpace = () => $('#detail').getBoundingClientRect().width - $('#actions').getBoundingClientRect().width;

/** Když se okno zmenší, aby čtecí část neklesla pod minimum: ubrat nejdřív kontextu, pak seznamu a panelu. */
function fitColumns() {
  if (innerWidth <= 760) return;  // úzké okno: sloupce pod sebou
  let lack = READER_MIN - readerSpace();
  for (const name of ['context', 'list', 'sidebar']) {
    if (lack <= 0.5) break;
    const c = COLUMNS[name], w = colWidth(name);
    const nw = Math.max(c.min, w - lack);
    if (nw < w) {
      $('#app').style.setProperty(c.prop, `${nw}px`);
      lack -= w - nw;
    }
  }
}

for (const [name, c] of Object.entries(COLUMNS)) {
  const handle = document.createElement('div');
  handle.className = `col-resizer ${c.edge}`;
  handle.dataset.i18nTitle = 'column.resize';  // text doplní applyI18n
  $(c.el).append(handle);
  handle.addEventListener('pointerdown', e => {
    if (e.button !== 0) return;
    e.preventDefault();
    const startX = e.clientX, startW = colWidth(name);
    const max = Math.min(c.max, startW + readerSpace() - READER_MIN);
    handle.setPointerCapture(e.pointerId);
    handle.classList.add('dragging');
    document.body.classList.add('resizing');
    const move = ev => {
      const dx = ev.clientX - startX;
      const w = Math.round(Math.min(Math.max(startW + (c.edge === 'right' ? dx : -dx), c.min), Math.max(c.min, max)));
      $('#app').style.setProperty(c.prop, `${w}px`);
    };
    const end = () => {
      handle.removeEventListener('pointermove', move);
      handle.classList.remove('dragging');
      document.body.classList.remove('resizing');
      saveColumnWidths();
    };
    handle.addEventListener('pointermove', move);
    handle.addEventListener('pointerup', end, { once: true });
    handle.addEventListener('pointercancel', end, { once: true });
  });
  handle.addEventListener('dblclick', () => {
    $('#app').style.removeProperty(c.prop);
    fitColumns();
    saveColumnWidths();
  });
}
window.addEventListener('resize', fitColumns);
loadColumnWidths();

(async () => {
  try { await loadI18n(); } catch (e) { console.error('Katalog textů se nenačetl', e); }
  if (i18nInfo?.choose) await chooseLanguage();
  try {
    await loadAccounts();  // jen seznam účtů z lokálního úložiště – okamžité
    if (!state.accounts.length) openAccountDialog();
    loadList();            // zprávy z lokální databáze
    pollSync();            // počty nepřečtených hned, ne až za 3 s
    loadSettings();
    loadUserFolders();
  } catch (e) { toast(e.message, true); }
  setInterval(pollSync, 3000);
  // seznam složek (a případné chyby připojení) občas obnovíme ze serveru
  setInterval(() => { if (!document.hidden) state.accounts.forEach(a => loadFolders(a.id)); }, 300000);
})();

// --- textový filtr nad seznamy pravidel v Nastavení (filtruje i po každém novém vykreslení seznamu)
function filterRules(list) {
  const input = document.querySelector(`.rule-filter[data-filter="${list.id}"]`);
  const rules = [...list.querySelectorAll(':scope > li.rule')];
  input.hidden = rules.length < 2 && !input.value;
  const q = foldText(input.value.trim());
  let shown = 0;
  for (const li of rules) {
    li.hidden = !!q && !foldText(li.textContent).includes(q);
    if (!li.hidden) shown++;
  }
  let none = list.querySelector(':scope > li.no-match');
  if (q && rules.length && !shown) {
    if (!none) {
      none = document.createElement('li');
      none.className = 'empty-rules no-match';
      none.textContent = t('list.nothingFound');
      list.append(none);
    }
  } else none?.remove();
}
document.querySelectorAll('.rule-filter').forEach(input => {
  const list = document.getElementById(input.dataset.filter);
  input.addEventListener('input', () => filterRules(list));
  new MutationObserver(muts => {
    if (muts.some(m => [...m.addedNodes].some(n => n.classList?.contains('rule')))) filterRules(list);
  }).observe(list, { childList: true });
  filterRules(list);
});
