// ============================================================
// SMS Web Viewer — API-driven Frontend
// ============================================================

const API_BASE = '/api';

// Fetch Interceptor for 401 Unauthorized
const originalFetch = window.fetch;
window.fetch = async function(...args) {
    const response = await originalFetch(...args);
    if (response.status === 401) {
        // Show login modal if not already open
        const loginModalEl = document.getElementById('loginModal');
        if (loginModalEl && !loginModalEl.classList.contains('show')) {
            const modal = new bootstrap.Modal(loginModalEl);
            modal.show();
        }
    }
    return response;
};

// State
let currentContact = null;
let contactsData = [];
const groupMembers = new Map(); // of each group that was in the contact list or a search result, by its address
let conversationData = null; // all messages of the open conversation, once they have arrived
let callsData = null; // the same for its calls
let openedCalls = false; // see showTabFor
let currentMessagesToRender = [];
let lastRequest = 0; // numbers the requests for contacts and conversations, in the order they are made
let latestView = 0; // see startView
let latestContacts = 0; // the number of the request that the contact list comes from
let messageToShow = null; // the search result to jump to in the open conversation, once it has arrived
let jump = null; // a promise that ends when the page has scrolled to that search result
let renderedCount = 0;
const CHUNK_SIZE = 50;
let maxUploadGB = null; // set by the server
let mustChangePassword = false; // see requireNewPassword

// DOM Elements
const contactList = document.getElementById('contact-list');
const chatWindow = document.getElementById('chat-window');
const callsWindow = document.getElementById('calls-window');
const groupInfo = document.getElementById('group-info');
const contactSearch = document.getElementById('contact-search');
const contactFilter = document.getElementById('contact-filter');
const conversationSearch = document.getElementById('conversation-search');
const searchStartDate = document.getElementById('search-start-date');
const searchEndDate = document.getElementById('search-end-date');
const darkModeToggle = document.getElementById('dark-mode-toggle');
const syncDot = document.getElementById('sync-dot');
const syncText = document.getElementById('sync-text');
const manualUploadBtn = document.getElementById('manual-upload-btn');
const xmlUploadInput = document.getElementById('xml-upload-input');
const syncStats = document.getElementById('sync-stats');
const syncBtn = document.getElementById('sync-btn');
const exportBtnCSV = document.getElementById('export-csv');
const exportBtnPDF = document.getElementById('export-pdf');
const exportBtnJSON = document.getElementById('export-json');
const exportBtnMedia = document.getElementById('export-media');

// ---- API Functions ----
async function fetchContacts(search = '', filter = 'all') {
    const params = new URLSearchParams();
    if (search) params.set('search', search);
    if (filter && filter !== 'all') params.set('filter', filter);
    const url = `${API_BASE}/contacts?${params.toString()}`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Failed to fetch contacts: ${res.status}`);
    return res.json();
}

async function fetchConversation(normalizedAddress, search = '') {
    const params = new URLSearchParams();
    if (search) params.set('search', search);
    const url = `${API_BASE}/conversations/${encodeURIComponent(normalizedAddress)}?${params.toString()}`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Failed to fetch conversation: ${res.status}`);
    return res.json();
}

async function fetchCalls(normalizedAddress) {
    const url = `${API_BASE}/calls/${encodeURIComponent(normalizedAddress)}`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Failed to fetch calls: ${res.status}`);
    return res.json();
}

async function fetchSyncStatus() {
    const res = await fetch(`${API_BASE}/sync/status`);
    if (!res.ok) return null;
    return res.json();
}

// Call this before loading a conversation or a search, so that nothing is left of the previous one.
// Answers can arrive in any order. Use one only if `latestView` is still the number returned here.
// A refresh has a higher number, which `latestView` becomes once its answer is used.
function startView(contact) {
    currentContact = contact;
    conversationData = null;
    callsData = null;
    currentMessagesToRender = [];
    jump = null;
    groupInfo.open = false;
    showGroupInfo();
    latestView = ++lastRequest;
    return latestView;
}

// What to call a thread, if anything is known. The backup says "(Unknown)" for everyone who isn't in the phone's
// contacts, but some have a name or an email address instead of a number. Messages without an address share a thread.
function threadName(contactName, address) {
    if (contactName && contactName !== '(Unknown)') return contactName;
    if (!address.trim()) return 'No number';
    return /[\p{L}@]/u.test(address) ? address : contactName;
}

// ---- Groups ----
function rememberGroups(threads) {
    for (const thread of threads) {
        if (thread.is_group) groupMembers.set(thread.normalized_address, thread.members);
    }
}

// Lists the members above the conversation if it is with a group
function showGroupInfo() {
    const members = groupMembers.get(currentContact);
    groupInfo.hidden = !members;
    if (!members) return;
    groupInfo.querySelector('.group-title').replaceChildren(groupMark(members), `: ${groupName(members)}`);
    groupInfo.querySelector('ul').replaceChildren(...members.map(member => make('li', {},
        member.name || member.address,
        member.name ? make('div', { className: 'contact-number' }, member.address) : null)));
}

function groupName(members) {
    return members.map(member => member.name || member.address).join(', ');
}

function groupMark(members) {
    return make('span', { className: 'group-mark' },
        make('i', { className: 'fas fa-users', ariaHidden: 'true' }), ` Group of ${members.length}`);
}

// ---- Senders in a Group ----
function senderName(msg) {
    return msg.sender ? msg.sender.name || msg.sender.address : 'Unknown sender';
}

// How a message got here, such as "Sent", or "Received from Ada Example" if that was in a group
function statusInGroup(msg) {
    if (msg.type !== 1) return msg.status;
    return `${msg.status} from ${msg.sender ? senderName(msg) : 'an unknown sender'}`;
}

// ---- Global Search ----
const globalSearchEl = document.getElementById('global-search');
globalSearchEl.addEventListener('keypress', async (e) => {
    if (e.key === 'Enter') {
        const query = globalSearchEl.value.trim();
        if (!query) return;
        
        document.getElementById('messages-tab').click();
        // Phones show one panel at a time; switch now so the spinner and errors are visible too
        document.getElementById('app-container').classList.add('mobile-chat-active');
        const view = startView(null);
        document.querySelectorAll('.list-group-item').forEach(el => el.classList.remove('active'));
        callsWindow.innerHTML = `
            <div class="empty-state">
                <i class="fas fa-phone d-block"></i>
                <p>Select a contact to view call history</p>
            </div>`;
        chatWindow.innerHTML = '<div class="text-center p-4"><div class="spinner-border text-primary" role="status"></div></div>';
        chatWindow.scrollTop = 0;
        
        try {
            const res = await fetch(`${API_BASE}/search/global?q=${encodeURIComponent(query)}`);
            const data = await res.json();
            rememberGroups(data);
            if (view === latestView) renderGlobalSearchResults(data, query);
        } catch (e) {
            console.error('Global search failed', e);
            if (view === latestView) chatWindow.innerHTML = '<div class="alert alert-danger m-3">Search failed</div>';
        }
    }
});

function renderGlobalSearchResults(messages, query) {
    if (!messages || messages.length === 0) {
        chatWindow.replaceChildren(make('div', { className: 'empty-state' },
            make('i', { className: 'fas fa-search d-block' }),
            make('p', {}, `No messages found matching "${query}"`)));
        return;
    }
    
    const cards = messages.map(msg => {
        const d = new Date(msg.date_ms);
        const dateStr = msg.readable_date || d.toLocaleString();
        
        const address = msg.normalized_address;
        const name = threadName(msg.contact_name, address);
        let displayContact = name && address && name !== address
            ? [` ${name} `, make('small', { className: 'text-muted fw-normal ms-1' }, `(${address})`)]
            : [` ${name || address}`];
        if (msg.is_group) {
            displayContact = [make('span', { className: 'group-names', title: name }, name),
                make('small', { className: 'text-muted fw-normal' }, groupMark(msg.members))];
        }
        
        const isIncoming = msg.source === 'sms' ? msg.type === 1 : msg.type === 1;
        const icon = isIncoming ? 'fas fa-arrow-down text-success' : 'fas fa-arrow-up text-primary';
        
        const card = make('div', { className: 'card mb-2 border shadow-sm', style: 'cursor: pointer; transition: transform 0.2s;', tabIndex: 0 },
            make('div', { className: 'card-body p-3' },
                make('div', { className: 'd-flex justify-content-between mb-1' },
                    make('strong', {}, msg.is_group ? null : make('i', { className: 'fas fa-user-circle text-muted me-1' }), displayContact),
                    make('small', { className: `text-muted${msg.is_group ? ' beside-group' : ''}` }, dateStr)),
                notSentMark(msg)
                    || make('div', { className: 'small text-muted mb-2' }, make('i', { className: icon }), ` ${msg.is_group ? statusInGroup(msg) : msg.status}`),
                make('div', { className: `message-bubble w-100 ${isIncoming ? 'incoming' : 'outgoing'}`, style: 'max-width: 100%' },
                    highlighted(msg.body || '', query))));
        card.setAttribute('role', 'button');

        const open = () => loadGlobalResult(msg.normalized_address, `${msg.source}-${msg.id}`);
        card.addEventListener('click', open);
        card.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                open();
            }
        });
        const lift = () => { card.style.transform = 'translateY(-2px)'; };
        const lower = () => { card.style.transform = 'translateY(0)'; };
        card.addEventListener('mouseover', lift);
        card.addEventListener('mouseout', lower);
        card.addEventListener('focus', lift);
        card.addEventListener('blur', lower);
        return card;
    });
    
    chatWindow.replaceChildren(
        make('h5', { className: 'mb-3 border-bottom pb-2' }, `Global Search Results: "${query}"`),
        ...cards);
}

async function loadGlobalResult(normalizedAddress, targetMsgId) {
    globalSearchEl.value = '';
    await selectContact(normalizedAddress, targetMsgId);
}

// ---- Refreshing Lists ----
// Waits until a list is shown. A hidden one, such as the conversation on a phone that shows the contacts,
// can't be measured or scrolled.
function shown(list) {
    return new Promise(resolve => {
        if (list.clientHeight) return resolve();
        const observer = new ResizeObserver(() => {
            if (!list.clientHeight) return;
            observer.disconnect();
            resolve();
        });
        observer.observe(list);
    });
}

// The newest contact is at the top, the newest message or call at the bottom
function atNewest(list) {
    if (list === contactList) return list.scrollTop === 0;
    return list.scrollHeight - list.clientHeight - list.scrollTop < 50;
}

function updateRow(old, row) {
    if (old.isEqualNode(row)) return;
    old.className = row.className;
    old.replaceChildren(...row.childNodes);
}

// Changes a list to these rows without moving what someone is looking at, or keeps them at the newest row.
// A row with the same id as before isn't replaced but updated, so it keeps its focus and open attachments.
function updateList(list, rows, update = updateRow) {
    const newestRow = () => list === contactList ? list.firstElementChild : list.lastElementChild;
    const oldNewestRow = atNewest(list) ? newestRow() : null;
    const focused = document.activeElement;
    const top = (node) => node.getBoundingClientRect().top;
    const oldRows = [...list.children].filter(row => row.id);
    // One of the date labels always covers the top of a conversation
    const visibleFrom = top(list) + (list.querySelector('.date-divider')?.offsetHeight ?? 0);
    const inView = oldRows.filter(row => row.getBoundingClientRect().bottom > visibleFrom)
        .map(row => ({ row, top: top(row) }));

    const oldById = new Map(oldRows.map(row => [row.id, row]));
    rows = rows.map(row => {
        const old = oldById.get(row.id);
        if (old) update(old, row);
        return old || row;
    });
    const staying = new Set(rows);
    for (const node of [...list.childNodes]) {
        if (!staying.has(node)) node.remove();
    }
    const moved = new Set();
    let next = list.firstChild;
    for (const row of rows) {
        if (row === next) {
            next = row.nextSibling;
        } else {
            list.insertBefore(row, next);
            moved.add(row);
        }
    }

    // A row that moves loses the keyboard focus
    if (focused !== document.activeElement && list.contains(focused)) focused.focus({ preventScroll: true });
    if (oldNewestRow && oldNewestRow !== newestRow()) {
        list.scrollTop = list === contactList ? 0 : list.scrollHeight;
        return;
    }
    if (oldNewestRow && list !== contactList) inView.reverse(); // it is at the bottom, and should stay in view
    const place = inView.find(({ row }) => staying.has(row) && !moved.has(row));
    const distance = place ? top(place.row) - place.top : 0;
    if (distance) list.scrollTop += distance; // even adding 0 would stop a scroll that is still going on
}

// ---- Messages Tab Rendering ----
async function renderContacts(contacts) {
    await shown(contactList);
    if (contacts !== contactsData) return; // there are newer ones

    if (contacts.length === 0) {
        contactList.innerHTML = `
            <li class="empty-state">
                <i class="fas fa-address-book d-block"></i>
                <span>No contacts found</span>
            </li>`;
        return;
    }
    updateList(contactList, contacts.map(c => {
        const li = document.createElement('li');
        li.id = `contact-row-${c.normalized_address}`;
        li.className = 'list-group-item d-flex justify-content-between align-items-center';
        if (currentContact === c.normalized_address) li.classList.add('active');
        li.setAttribute('role', 'button');
        li.setAttribute('tabindex', '0');
        li.dataset.address = c.normalized_address;
        const name = threadName(c.display_name, c.normalized_address) || 'Unknown';
        li.append(
            make('div', {},
                c.is_group ? make('div', { className: 'contact-name group-names', title: name }, name)
                    : make('div', { className: 'contact-name' }, name),
                make('div', { className: 'contact-number' },
                    c.is_group ? groupMark(c.members) : name === c.normalized_address ? '' : c.normalized_address)),
            make('span', { className: 'contact-count' },
                c.message_count || `${c.call_count} call${c.call_count === 1 ? '' : 's'}`));
        li.addEventListener('click', () => selectContact(c.normalized_address));
        li.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                selectContact(c.normalized_address);
            }
        });
        return li;
    }));
}

function renderMessages(messages, append = false, forceChunkSize = null) {
    if (!append) {
        chatWindow.innerHTML = '';
        renderedCount = 0;
    }

    if (messages.length === 0) {
        chatWindow.innerHTML = `
            <div class="empty-state">
                <i class="fas fa-comments d-block"></i>
                <p>No messages found</p>
            </div>`;
        return;
    }

    const endIdx = messages.length - renderedCount;
    if (endIdx <= 0) return; // All rendered
    
    const currentChunkSize = forceChunkSize || CHUNK_SIZE;
    const startIdx = Math.max(0, endIdx - currentChunkSize);
    const chunk = messages.slice(startIdx, endIdx);
    const fragment = messageRows(chunk);

    const oldScrollHeight = chatWindow.scrollHeight;

    if (append) {
        // The label at the top is in the way now if these messages end on the same day
        const label = chatWindow.querySelector('.date-divider');
        const newLabels = fragment.querySelectorAll('.date-divider');
        if (label?.textContent === newLabels[newLabels.length - 1].textContent) label.remove();
        chatWindow.insertBefore(fragment, chatWindow.firstChild);
        chatWindow.scrollTop = chatWindow.scrollHeight - oldScrollHeight;
    } else {
        chatWindow.appendChild(fragment);
        openAt(chatWindow, 'end');
    }
    
    renderedCount += chunk.length;
}

// Scrolls a list that was just filled to its start or end. If it is behind the other tab or the contacts, this waits
// until it is shown, unless it has been filled with something else by then.
function openAt(list, side) {
    const row = list.lastElementChild;
    const scroll = () => {
        if (row === list.lastElementChild) list.scrollTop = side === 'end' ? list.scrollHeight : 0;
    };
    list.clientHeight ? scroll() : shown(list).then(scroll);
}

function dayName(ms) {
    return new Date(ms).toLocaleDateString(undefined, { weekday: 'long', year: 'numeric', month: 'short', day: 'numeric' });
}

// Marks a draft, a failed message and any other that was neither received nor sent. The rest have no mark.
function notSentMark(msg) {
    if (msg.type === 1 || msg.type === 2) return null;
    return make('div', { className: 'message-status mb-1' },
        make('i', { className: 'fas fa-exclamation-circle me-1', ariaHidden: 'true' }), msg.status);
}

// Whether two messages in a row look like one block. In a group that takes the same sender, and only the first message
// of a block shows the name, so a date label can't be in between.
function belongTogether(msg, nextMsg, inGroup) {
    if (!msg || !nextMsg || msg.type !== nextMsg.type || nextMsg.date_ms - msg.date_ms >= 120000) return false;
    if (!inGroup || msg.type !== 1) return true;
    return Boolean(msg.sender) && msg.sender.address === nextMsg.sender?.address
        && dayName(msg.date_ms) === dayName(nextMsg.date_ms);
}

function messageRows(chunk) {
    const fragment = document.createDocumentFragment();
    const inGroup = groupMembers.has(currentContact);
    let prevMsg = null;

    chunk.forEach((msg, i) => {
        const dateStr = dayName(msg.date_ms);
        if (!prevMsg || dateStr !== dayName(prevMsg.date_ms)) {
            fragment.appendChild(make('div', { className: 'date-divider' }, make('span', {}, dateStr)));
        }

        const isIncoming = msg.type === 1;
        const row = document.createElement('div');
        row.id = `msg-${msg.source}-${msg.id}`;
        row.className = `message-row ${isIncoming ? 'incoming' : 'outgoing'}`;

        let clusterCls = '';
        const nextMsg = chunk[i+1];
        const isSamePrev = belongTogether(prevMsg, msg, inGroup);
        const isSameNext = belongTogether(msg, nextMsg, inGroup);
        
        if (isSamePrev && isSameNext) clusterCls = 'cluster-middle';
        else if (isSamePrev) clusterCls = 'cluster-bottom';
        else if (isSameNext) clusterCls = 'cluster-top';
        
        if (isSamePrev) row.classList.add('clustered');

        const bubble = document.createElement('div');
        bubble.className = `message-bubble ${isIncoming ? 'incoming' : 'outgoing'} ${clusterCls}`;

        if (inGroup && isIncoming) {
            // Screen readers say the name for each message, also where it can't be seen
            bubble.appendChild(make('div', {
                className: `message-sender ${isSamePrev ? 'visually-hidden' : ''}`, title: msg.sender?.address ?? '',
            }, msg.sender ? highlighted(senderName(msg), conversationSearch.value.trim()) : senderName(msg)));
        }

        if (msg.body) {
            bubble.appendChild(make('div', {}, highlighted(msg.body, conversationSearch.value.trim())));
        }

        if (msg.has_media && msg.source === 'mms' && msg.media_parts && msg.media_parts.length > 0) {
            const mediaContainer = document.createElement('div');
            mediaContainer.className = 'message-media-container mt-2';
            
            const btn = document.createElement('button');
            btn.className = 'btn btn-sm btn-outline-secondary';
            btn.append(make('i', { className: 'fas fa-paperclip' }), ` Load ${msg.media_parts.length} Attachment(s)`);
            
            btn.addEventListener('click', () => {
                btn.style.display = 'none';
                msg.media_parts.forEach(part => {
                    const url = `${API_BASE}/mms/${msg.id}/media/${part.id}`;
                    const type = part.display_type || '';
                    let el;
                    if (type.startsWith('image/')) {
                        el = document.createElement('img');
                        el.src = url;
                        el.className = 'img-fluid rounded mt-1 mb-1 d-block';
                        el.addEventListener('click', () => openLightbox(url, 'image'));
                    } else if (type.startsWith('video/')) {
                        el = document.createElement('video');
                        el.src = url;
                        el.controls = true;
                        el.className = 'img-fluid rounded mt-1 mb-1 d-block';
                        el.style.maxWidth = '250px';
                    } else if (type.startsWith('audio/')) {
                        el = document.createElement('audio');
                        el.src = url;
                        el.controls = true;
                        el.className = 'mt-1 mb-1 d-block';
                    } else {
                        el = document.createElement('a');
                        el.href = url;
                        el.download = '';
                        el.textContent = `Download ${part.file_name}` + (part.content_type ? ` (${part.content_type})` : '');
                        el.className = 'd-block mt-1 mb-1';
                    }
                    mediaContainer.appendChild(el);
                });
            });
            mediaContainer.appendChild(btn);
            bubble.appendChild(mediaContainer);
        }

        const mark = notSentMark(msg);
        if (mark) bubble.appendChild(mark);

        const timeEl = document.createElement('div');
        timeEl.className = 'message-time';
        timeEl.textContent = new Date(msg.date_ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        bubble.appendChild(timeEl);

        row.appendChild(bubble);
        fragment.appendChild(row);
        prevMsg = msg;
    });
    return fragment;
}

// Shows what a refresh has changed in the open conversation
async function updateMessages(messages) {
    await jump;
    await shown(chatWindow);
    if (messages !== conversationData) return; // there are newer ones, or something else is open

    filterMessages();
    const total = currentMessagesToRender.length;
    const oldest = chatWindow.querySelector('.message-row');
    if (!total || !oldest) {
        renderMessages(currentMessagesToRender);
        return;
    }
    let start = total - Math.max(renderedCount, CHUNK_SIZE);
    if (!atNewest(chatWindow)) {
        start = currentMessagesToRender.findIndex(msg => `msg-${msg.source}-${msg.id}` === oldest.id);
        // Scrolling to the top adds older messages. Someone who is there already can't do that, so add them now
        if (chatWindow.scrollTop === 0) start -= CHUNK_SIZE;
    }
    start = Math.max(0, start);
    renderedCount = total - start;

    updateList(chatWindow, [...messageRows(currentMessagesToRender.slice(start)).children], (old, row) => {
        // A message never changes, but its corners depend on the messages around it, and its sender can become known
        const bubble = old.querySelector('.message-bubble');
        const highlight = bubble.classList.contains('highlight-pulse');
        old.className = row.className;
        bubble.className = row.querySelector('.message-bubble').className;
        bubble.classList.toggle('highlight-pulse', highlight);
        bubble.querySelector('.message-sender')?.replaceWith(row.querySelector('.message-sender'));
    });
}

chatWindow.addEventListener('scroll', async () => {
    await shown(chatWindow); // while it is hidden, it seems to be at the top
    if (chatWindow.scrollTop === 0 && renderedCount < currentMessagesToRender.length) {
        renderMessages(currentMessagesToRender, true);
    }
});

function openLightbox(url, type) {
    const lb = document.getElementById('lightbox');
    const container = document.getElementById('lightbox-container');
    container.innerHTML = '';
    if (type === 'image') {
        const img = document.createElement('img');
        img.src = url;
        img.id = 'lightbox-content';
        container.appendChild(img);
    }
    lb.classList.add('active');
}

document.getElementById('lightbox-close').addEventListener('click', () => {
    document.getElementById('lightbox').classList.remove('active');
});
document.getElementById('lightbox').addEventListener('click', (e) => {
    if (e.target.id === 'lightbox' || e.target.id === 'lightbox-container') {
        document.getElementById('lightbox').classList.remove('active');
    }
});

function escapeRegExp(string) {
    return string.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

// Returns the text in pieces for `make`, with each match of the search marked
function highlighted(text, search) {
    if (!search) return [text];
    // Splitting on a group keeps the matches, at every second place
    return text.split(new RegExp(`(${escapeRegExp(search)})`, 'gi'))
        .map((piece, i) => i % 2 ? make('mark', {}, piece) : piece);
}

// The words for each type come from the server. The icons differ in shape, not only in colour.
const CALL_ICONS = {
    1: ['incoming', 'fa-arrow-down'],
    2: ['outgoing', 'fa-arrow-up'],
    3: ['missed', 'fa-phone-slash'],
    4: ['other', 'fa-voicemail'],
    5: ['missed', 'fa-xmark'],
    6: ['missed', 'fa-ban'],
    7: ['other', 'fa-mobile-screen'],
};

function renderCalls(calls, refresh = false) {
    if (calls.length === 0) {
        callsWindow.innerHTML = `
            <div class="empty-state">
                <i class="fas fa-phone d-block"></i>
                <p>No call history</p>
            </div>`;
        return;
    }
    const rows = calls.map(call => {
        const [kind, icon] = CALL_ICONS[call.type] || ['other', 'fa-question'];
        // Nobody answered here, but that isn't what happened with the other types
        const noAnswer = [1, 2, 3].includes(call.type) ? 'No answer' : '';
        const duration = call.duration > 0 ? formatDuration(call.duration) : noAnswer;

        return make('div', { className: 'call-item', id: `call-${call.id}` },
            make('div', { className: `call-icon ${kind}` }, make('i', { className: `fas ${icon}`, ariaHidden: 'true' })),
            make('div', { className: 'flex-grow-1' },
                make('div', { style: 'font-weight:500; font-size:0.85rem;' }, call.status),
                make('div', { style: 'font-size:0.75rem; color:var(--text-secondary);' }, call.readable_date || formatTimestamp(call.date_ms))),
            make('div', { style: 'font-size:0.8rem; color:var(--text-secondary);' }, duration));
    });
    if (refresh) {
        updateList(callsWindow, rows);
        return;
    }
    callsWindow.replaceChildren(...rows);
    openAt(callsWindow, 'start');
}

function updateSyncStatus(data) {
    if (!data) return;
    
    const progressContainer = document.getElementById('sync-progress-container');
    const progressBar = document.getElementById('sync-progress-bar');
    
    syncDot.className = 'sync-dot ' + (data.status || 'never');
    
    if (data.status === 'success') {
        syncText.textContent = `Last synced: ${new Date(data.timestamp).toLocaleString()}`;
        if (progressContainer && !progressContainer.classList.contains('d-none')) {
            progressBar.style.width = '100%';
            progressBar.classList.remove('progress-bar-animated');
            progressBar.classList.add('bg-success');
            syncText.textContent = 'Sync Complete!';
            setTimeout(() => {
                progressContainer.classList.add('d-none');
                syncText.textContent = `Last synced: ${new Date(data.timestamp).toLocaleString()}`;
            }, 3000);
        }
    } else if (data.status === 'running') {
        syncText.textContent = 'Syncing...';
        progressContainer.classList.remove('d-none');
        progressBar.classList.add('progress-bar-animated');
        progressBar.classList.remove('bg-success');
        
        let pct = 0;
        const which = data.stats?.backups ? `backup ${data.stats.backup} of ${data.stats.backups}, ` : '';
        if (data.stats && data.stats.processing) {
            pct = data.stats.processed ?? 0;
            syncText.textContent = `Processing ${data.stats.processing} (${which}${pct}%)...`;
        } else if (data.stats && typeof data.stats.uploading === 'number') {
            pct = data.stats.uploading;
            syncText.textContent = `Uploading (${pct}%)...`;
        } else if (data.stats && typeof data.stats.progress === 'number') {
            pct = data.stats.progress;
            const type = data.stats.progress_type || '';
            syncText.textContent = `Downloading ${type} (${which}${pct}%)...`;
        }
        progressBar.style.width = `${pct}%`;
    } else if (data.status === 'error') {
        syncText.textContent = `Sync error: ${data.error || 'Unknown'}`;
        progressContainer.classList.add('d-none');
    } else {
        syncText.textContent = 'No sync performed yet';
        progressContainer.classList.add('d-none');
    }
    
    if (data.stats && Object.keys(data.stats).length > 0 && data.status !== 'running') {
        const parts = [];
        if (data.stats.sms !== undefined) parts.push(`${data.stats.sms} SMS`);
        if (data.stats.mms !== undefined) parts.push(`${data.stats.mms} MMS`);
        if (data.stats.calls !== undefined) parts.push(`${data.stats.calls} calls`);
        if (data.stats.missing_attachments) parts.push(`${data.stats.missing_attachments} missing attachment(s) added`);
        if (data.stats.missing_senders) parts.push(`${data.stats.missing_senders} missing sender(s) added`);
        syncStats.textContent = parts.length > 0 ? `(${parts.join(', ')})` : '';
        if (data.stats.skipped) syncStats.append(` ${data.stats.skipped}`);
    } else if (data.status === 'running') {
        syncStats.textContent = '';
    }
}

// ---- Actions ----
// Opens the calls of someone who has no messages, and goes back to the messages for the next contact who has some.
// If someone opens a tab themselves, it stays open for every contact with messages.
function showTabFor(normalizedAddress) {
    const callsTab = document.getElementById('calls-tab');
    const contact = contactsData.find(c => c.normalized_address === normalizedAddress);
    if (contact?.message_count === 0) {
        if (callsTab.classList.contains('active')) return;
        callsTab.click();
        openedCalls = true;
    } else if (openedCalls) {
        document.getElementById('messages-tab').click();
        openedCalls = false;
    }
}

document.getElementById('content-tabs').addEventListener('show.bs.tab', () => { openedCalls = false; });

async function selectContact(normalizedAddress, targetMsgId = null) {
    // Reset the search bar now, so that anything typed while the messages load is kept
    conversationSearch.value = '';
    searchStartDate.value = '';
    searchEndDate.value = '';
    messageToShow = targetMsgId;
    const view = startView(normalizedAddress);
    for (const row of contactList.children) {
        row.classList.toggle('active', row.dataset.address === normalizedAddress);
    }
    // Mobile View specific
    document.getElementById('app-container').classList.add('mobile-chat-active');
    showTabFor(normalizedAddress);

    chatWindow.innerHTML = `
        <div class="d-flex justify-content-center align-items-center mt-5">
            <div class="spinner-border text-primary" role="status">
                <span class="visually-hidden">Loading...</span>
            </div>
            <span class="ms-3 text-muted">Loading messages...</span>
        </div>`;
        
    callsWindow.innerHTML = `
        <div class="d-flex justify-content-center align-items-center mt-5">
            <div class="spinner-border text-primary" role="status">
                <span class="visually-hidden">Loading...</span>
            </div>
            <span class="ms-3 text-muted">Loading calls...</span>
        </div>`;

    await loadConversation(normalizedAddress, view);
}

// Shows what an import has added. Until that arrives, or if it doesn't, everything on the page stays as it is.
function refreshPage() {
    loadContacts();
    if (currentContact !== null) loadConversation(currentContact, ++lastRequest);
}

function isUnchanged(before, now) {
    return JSON.stringify(before) === JSON.stringify(now);
}

// `view` is the number from startView, or a new one to load the open conversation again
async function loadConversation(normalizedAddress, view) {
    // Load conversation
    try {
        const messages = await fetchConversation(normalizedAddress);
        if (view < latestView) return;
        latestView = view;
        if (!conversationData) {
            conversationData = messages;
            applyFilters();
        } else if (!isUnchanged(conversationData, messages)) {
            conversationData = messages;
            updateMessages(messages);
        }
        
        const targetMsgId = messageToShow;
        messageToShow = null;
        if (targetMsgId) {
            const targetIndex = currentMessagesToRender.findIndex(m => `${m.source}-${m.id}` === targetMsgId);
            if (targetIndex !== -1) {
                // Ensure we render enough messages from the bottom to reach the target message
                // (e.g. target is index 500 out of 1000 messages)
                // We add a context buffer of 25 messages so it isn't at the very top.
                const neededCount = currentMessagesToRender.length - targetIndex + 25;
                renderedCount = Math.min(neededCount, currentMessagesToRender.length);
                
                // Clear the chat window first
                chatWindow.innerHTML = '';
                // Trick renderMessages by setting renderedCount back and calling it
                const actualRendered = renderedCount;
                renderedCount = 0; 
                renderMessages(currentMessagesToRender, true, actualRendered);
                
                // Scroll to target
                jump = new Promise(done => setTimeout(() => {
                    setTimeout(done, 3000); // if there is nothing to scroll, or the browser has no `scrollend`
                    const el = document.getElementById(`msg-${targetMsgId}`);
                    if (el) {
                        chatWindow.addEventListener('scrollend', done, { once: true });
                        el.scrollIntoView({ behavior: 'smooth', block: 'center' });
                        const bubble = el.querySelector('.message-bubble');
                        if (bubble) {
                            bubble.classList.add('highlight-pulse');
                            setTimeout(() => bubble.classList.remove('highlight-pulse'), 3000);
                        }
                    } else {
                        console.debug(`[GlobalSearch Jump] Element msg-${targetMsgId} not found in DOM!`);
                    }
                }, 100));
            }
        }
        
    } catch (e) {
        console.error(e);
        if (view !== latestView) return;
        chatWindow.innerHTML = '<div class="empty-state"><p>Failed to load messages</p></div>';
    }
    // Load calls
    try {
        const calls = await fetchCalls(normalizedAddress);
        if (view !== latestView || isUnchanged(callsData, calls)) return;
        const refresh = callsData?.length > 0;
        callsData = calls;
        if (refresh) await shown(callsWindow);
        if (calls === callsData) renderCalls(calls, refresh);
    } catch (e) {
        console.error(e);
        if (view === latestView && !callsData) callsWindow.innerHTML = '<div class="empty-state"><p>Failed to load calls</p></div>';
    }
}

// Manual Upload
manualUploadBtn.addEventListener('click', () => {
    xmlUploadInput.click();
});

xmlUploadInput.addEventListener('change', async (e) => {
    const file = e.target.files[0];
    if (!file) return;

    // The server checks this too, but could only answer after receiving a lot of data
    if (maxUploadGB && file.size > maxUploadGB * 1024 ** 3) {
        const sizeMB = (file.size / (1024 * 1024)).toFixed(1);
        alert(
            `❌ File too large\n\n` +
            `"${file.name}" is ${sizeMB} MB, which exceeds the maximum upload size of ${maxUploadGB} GB.\n\n` +
            `Please split the backup into smaller files and try again.`
        );
        xmlUploadInput.value = '';
        return;
    }
    
    // Simple heuristic to determine if calls or sms
    let fileType = "sms";
    if (file.name.toLowerCase().includes("calls")) {
        fileType = "calls";
    }
    
    const formData = new FormData();
    formData.append("file", file);
    formData.append("file_type", fileType);
    
    manualUploadBtn.disabled = true;
    manualUploadBtn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Uploading...';
    
    try {
        // The server refuses this too, but the browser only shows that once it has sent the whole file
        if (await isImporting()) {
            alert('Upload failed: Another import of your messages is still running. Try again when it has finished.');
            showRunningImport();
            return;
        }
        const answer = fetch(`${API_BASE}/upload`, {
            method: 'POST',
            body: formData
        });
        showUploadProgress(answer);
        const res = await answer.catch(err => ({ ok: false, reason: err.message }));
        // A proxy in front of the app can refuse a large file with a web page instead of JSON
        const data = res.json ? await res.json().catch(() => ({})) : {};
        
        if (res.ok) {
            alert(`Upload complete! ${data.message}`);
            refreshPage();
        } else if (data.detail || !await isImporting()) {
            const reason = res.reason || (res.status === 413 ? 'The file is too large.' : 'Unknown error');
            alert(`Upload failed: ${data.detail || reason}`);
            // The first part of a damaged file has been imported
            res.status === 409 ? showRunningImport() : refreshPage();
        } else { // for example because a proxy doesn't wait that long for an answer
            alert(
                'The connection ended early, but an import is still running. This page shows when it has finished.\n\n' +
                'If something is missing then, upload the file again. Nothing will be stored twice.'
            );
            showRunningImport();
        }
    } catch (err) {
        alert("Upload failed: " + err.message);
    } finally {
        manualUploadBtn.disabled = false;
        manualUploadBtn.innerHTML = '<i class="fas fa-upload"></i> Upload XML';
        xmlUploadInput.value = ''; // Reset input
    }
});

const nextStatus = () => new Promise(resolve => setTimeout(resolve, 2000));

async function isImporting() {
    const status = await fetchSyncStatus().catch(e => console.error(e));
    return status?.status === 'running';
}

// Shows the progress of an import until it has ended. Returns the status after that.
async function followImport() {
    // Ask again only after the last answer, which can take longer than the time in between
    let status = null;
    while (!status?.status || status.status === 'running') {
        await nextStatus();
        status = await fetchSyncStatus().catch(e => console.error(e));
        updateSyncStatus(status);
    }
    return status;
}

// For an import that didn't start here, such as a scheduled sync, or whose answer got lost
async function showRunningImport() {
    await followImport();
    refreshPage();
}

// Shows the progress of an upload until the server has answered, and then the last sync again
async function showUploadProgress(answer) {
    let answered = false;
    const end = answer.catch(() => {}).then(() => { answered = true; });
    while (true) {
        await Promise.race([nextStatus(), end]);
        if (answered) break;
        const status = await fetchSyncStatus().catch(e => console.error(e));
        // Another copy of the app doesn't always know about the upload
        if (!answered && status?.status === 'running') updateSyncStatus(status);
    }
    const progressContainer = document.getElementById('sync-progress-container');
    if (progressContainer.classList.contains('d-none')) return; // it was too quick to show any
    progressContainer.classList.add('d-none');
    let lastSync = null;
    while (!(lastSync = await fetchSyncStatus().catch(e => console.error(e)))) await nextStatus(); // the app may be restarting
    updateSyncStatus(lastSync);
}

async function triggerSync() {
    syncBtn.disabled = true;
    syncBtn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Syncing...';
    try {
        const res = await fetch(`${API_BASE}/sync`, { method: 'POST' });
        if (!res.ok) alert('Sync failed: ' + await readApiError(res));
        const status = res.ok || res.status === 409 ? await followImport() : null;
        syncBtn.disabled = false;
        syncBtn.innerHTML = '<i class="fas fa-sync-alt"></i> Sync Now';

        if (res.ok && status.status === 'error') alert('Sync failed: ' + status.error);
        if (status) refreshPage(); // also after an error, because the messages may have arrived before the calls failed
    } catch (e) {
        console.error(e);
        syncBtn.disabled = false;
        syncBtn.innerHTML = '<i class="fas fa-sync-alt"></i> Sync Now';
    }
}

syncBtn.addEventListener('click', triggerSync);

async function loadContacts() {
    const request = ++lastRequest;
    const search = contactSearch.value.trim();
    const filter = contactFilter.value;
    try {
        const contacts = await fetchContacts(search, filter);
        // Answers can arrive in any order, and after the text or filter has changed again
        if (request < latestContacts || search !== contactSearch.value.trim() || filter !== contactFilter.value) return;
        latestContacts = request;
        contactsData = contacts;
        rememberGroups(contacts);
        showGroupInfo(); // a sync may have added the name of a member
        renderContacts(contacts);
    } catch (e) {
        console.error('Failed to load contacts:', e);
    }
}

// ---- Event Listeners ----
let searchDebounce;
contactSearch.addEventListener('input', () => {
    clearTimeout(searchDebounce);
    searchDebounce = setTimeout(loadContacts, 300);
});

contactFilter.addEventListener('change', loadContacts);

document.getElementById('toggle-search').addEventListener('click', () => {
    const container = document.getElementById('search-bar-container');
    container.classList.toggle('search-bar-collapsed');
    container.classList.toggle('search-bar-expanded');
});

document.getElementById('btn-mobile-back')?.addEventListener('click', () => {
    document.getElementById('app-container').classList.remove('mobile-chat-active');
});

function applyFilters() {
    if (!conversationData) return; // they are applied when the messages arrive
    filterMessages();
    renderMessages(currentMessagesToRender);
}

function filterMessages() {
    const term = conversationSearch.value.toLowerCase();
    const startVal = searchStartDate.value;
    const endVal = searchEndDate.value;

    let startMs = null;
    let endMs = null;

    if (startVal) startMs = new Date(startVal + "T00:00:00").getTime();
    if (endVal) endMs = new Date(endVal + "T23:59:59").getTime();

    currentMessagesToRender = conversationData.filter(msg => {
        const texts = [msg.body, msg.sender && senderName(msg)];
        if (term && !texts.some(text => text?.toLowerCase().includes(term))) {
            return false;
        }
        if (startMs && msg.date_ms < startMs) return false;
        if (endMs && msg.date_ms > endMs) return false;
        return true;
    });
}

conversationSearch.addEventListener('input', applyFilters);
searchStartDate.addEventListener('change', applyFilters);
searchEndDate.addEventListener('change', applyFilters);

// Export Functions
// Calls aren't part of any export
function hasMessagesToExport() {
    if (currentContact !== null && conversationData?.length !== 0) return true;
    alert('Select a contact with messages first.');
    return false;
}

exportBtnCSV.addEventListener('click', (e) => {
    e.preventDefault();
    if (!hasMessagesToExport()) return;
    window.location.href = `${API_BASE}/export/csv/${encodeURIComponent(currentContact)}`;
});

exportBtnJSON.addEventListener('click', (e) => {
    e.preventDefault();
    if (!hasMessagesToExport()) return;
    window.location.href = `${API_BASE}/export/json/${encodeURIComponent(currentContact)}`;
});

exportBtnMedia.addEventListener('click', (e) => {
    e.preventDefault();
    if (!hasMessagesToExport()) return;
    window.location.href = `${API_BASE}/export/media/${encodeURIComponent(currentContact)}`;
});

document.getElementById('export-pdf').addEventListener('click', async (e) => {
    e.preventDefault();
    if (currentContact === null || !conversationData?.length) {
        alert('Select a contact with messages first.');
        return;
    }
    const { jsPDF } = window.jspdf;
    const doc = new jsPDF();
    // The PDF's font has the characters of Windows-1252. A single other one, such as an emoji, would garble its
    // whole line and push the end of it off the page. Tabs would too, because they are drawn as 8 spaces.
    const drawable = (text) => text.replaceAll('\t', ' '.repeat(8))
        .replace(/[^\S\r\n]/g, ' ')
        .replace(/[^\0-\xFFŒœŠšŸŽžƒˆ˜–—‘’‚“”„†‡•…‰‹›€™]+/g, '[?]');
    let name = threadName(conversationData[0].contact_name, currentContact) || 'Unknown';
    const members = groupMembers.get(currentContact);

    // Starts a new page unless this many lines still fit on this one, which is 297 mm high
    let y = 40;
    const makeRoom = (lines) => {
        if (y + (lines - 1) * 6 > 285) { doc.addPage(); y = 10; }
    };

    doc.setFontSize(18);
    doc.text('Message Conversation', 10, 10);
    doc.setFontSize(12);
    if (members) {
        const people = members.map(member => member.name ? `${member.name} (${member.address})` : member.address);
        y = 20;
        doc.splitTextToSize(`Group of ${members.length}: ${drawable(people.join(', '))}`, 190)
            .forEach(line => { makeRoom(1); doc.text(line, 10, y); y += 6; });
        y += 4;
        const first = groupName(members.slice(0, 2)).slice(0, 80);
        name = members.length > 2 ? `${first} and ${members.length - 2} more` : first;
    } else {
        doc.text(`Contact: ${drawable(name)}`, 10, 20);
        doc.text(`Number: ${drawable(currentContact)}`, 10, 30);
    }
    doc.setFontSize(10);

    conversationData.forEach((msg, i) => {
        const header = drawable(`${i + 1}. ${members ? statusInGroup(msg) : msg.status} (${msg.readable_date || ''})`);
        const body = drawable(msg.body || '');
        const lines = doc.splitTextToSize(body, 180);

        doc.setTextColor(100);
        // The last line of the header needs room for the first one of the message too
        doc.splitTextToSize(header, 190).forEach(line => { makeRoom(2); doc.text(line, 10, y); y += 6; });
        doc.setTextColor(50);
        lines.forEach(line => { makeRoom(1); doc.text(line, 10, y); y += 6; });
        y += 4;
    });

    doc.save(`Messages_${name !== 'Unknown' ? name : currentContact}.pdf`);
});

// Dark Mode
darkModeToggle.addEventListener('click', toggleDarkMode);

function toggleDarkMode() {
    const isDark = document.body.classList.toggle('dark-mode');
    if (isDark) {
        loadDarkModeCSS();
        darkModeToggle.innerHTML = '<i class="fas fa-sun"></i> Light Mode';
    } else {
        unloadDarkModeCSS();
        darkModeToggle.innerHTML = '<i class="fas fa-moon"></i> Dark Mode';
    }
    localStorage.setItem('darkMode', isDark);
}

function loadDarkModeCSS() {
    document.documentElement.dataset.bsTheme = 'dark'; // Bootstrap's own dark theme, for dialogs, cards and so on
    let link = document.getElementById('dark-mode-styles');
    if (!link || link.getAttribute('href') === '#') {
        if (link) link.remove();
        link = document.createElement('link');
        link.rel = 'stylesheet';
        link.href = 'dark-mode.css?v=1.1';
        link.id = 'dark-mode-styles';
        document.head.appendChild(link);
    }
}

function unloadDarkModeCSS() {
    delete document.documentElement.dataset.bsTheme;
    const link = document.getElementById('dark-mode-styles');
    if (link) link.remove();
}

// ---- Utility ----
// Builds an element with the given properties. Children that are text are always shown exactly as written
// and can't become HTML, so use this to show anything from a backup, an account or a server.
// Use innerHTML only for fixed markup. A child can also be a list of children.
function make(tag, props, ...children) {
    const node = Object.assign(document.createElement(tag), props);
    // One at a time, because a call can't have as many arguments as a long message can have search matches
    for (const child of children.flat()) {
        if (child != null) node.append(child);
    }
    return node;
}

function formatTimestamp(ms) {
    if (!ms) return '';
    return new Date(ms).toLocaleString();
}

function formatDuration(seconds) {
    const m = Math.floor(seconds / 60);
    const s = seconds % 60;
    return m > 0 ? `${m}m ${s}s` : `${s}s`;
}

// ---- Auth / Settings Actions ----
const settingsModalEl = document.getElementById('settingsModal');
const gdriveStatusEl = document.getElementById('gdrive-status');
const gdriveMessageEl = document.getElementById('gdrive-message');
const gdriveConnectContainer = document.getElementById('gdrive-connect-container');
const gdriveSettingsContainer = document.getElementById('gdrive-settings-container');

// How connecting Google Drive ended, by the word that the server puts in the address
const CONNECT_RESULTS = {
    declined: "Google Drive wasn't connected, because you didn't allow it at Google.",
    expired: "Google Drive wasn't connected. Each attempt works only once and for 10 minutes, and only in the browser "
        + 'and with the login that you started it with. Try again.',
    failed: "Google Drive couldn't be connected. Try again. If that doesn't help, the web app's log says what went wrong.",
    login: "Google Drive wasn't connected, because you aren't logged in at this address. Log in and try again.",
};

// Shows this in Settings until that is closed. Without any text, it hides the last message
function showDriveMessage(...text) {
    gdriveMessageEl.replaceChildren(...text);
    gdriveMessageEl.classList.toggle('d-none', !text.length);
}

settingsModalEl.addEventListener('hidden.bs.modal', () => showDriveMessage());

settingsModalEl.addEventListener('show.bs.modal', async () => {
    try {
        const res = await fetch(`${API_BASE}/auth/status`);
        if (res.ok) {
            const data = await res.json();

            if (data.connected) {
                gdriveStatusEl.innerHTML = '<span class="badge bg-success">Connected</span>';
                gdriveConnectContainer.classList.remove('d-none');
                document.getElementById('btn-connect-gdrive').innerHTML = '<i class="fab fa-google"></i> Re-authenticate';
                document.getElementById('btn-disconnect-gdrive').classList.remove('d-none');
                gdriveSettingsContainer.classList.remove('d-none');
                await loadDriveFolders(data.folder_id);
                const schedSelect = document.getElementById('sync-schedule-select');
                if (schedSelect) schedSelect.value = data.sync_schedule || "manual";
                
                const notifUrls = document.getElementById('notification-urls');
                if (notifUrls) notifUrls.value = data.notification_urls || '';
                
                const notifSuccess = document.getElementById('notify-success');
                if (notifSuccess) notifSuccess.checked = data.notify_on_success || false;
                
                const notifFailure = document.getElementById('notify-failure');
                if (notifFailure) notifFailure.checked = data.notify_on_failure !== undefined ? data.notify_on_failure : true;
            } else {
                gdriveStatusEl.innerHTML = '<span class="badge bg-warning text-dark">Not Connected</span>';
                gdriveConnectContainer.classList.remove('d-none');
                document.getElementById('btn-connect-gdrive').innerHTML = '<i class="fab fa-google"></i> Connect Google Drive';
                // A connection that can't be used can still be removed
                document.getElementById('btn-disconnect-gdrive').classList.toggle('d-none', !data.problem);
                gdriveSettingsContainer.classList.add('d-none');
                if (data.problem) gdriveStatusEl.append(make('div', { className: 'text-danger mt-2' }, data.problem));
            }
        }
    } catch (e) {
        console.error("Failed to check auth status", e);
        gdriveStatusEl.innerHTML = '<span class="badge bg-danger">Error</span>';
    }
    
    // Load Database Statistics
    const statsContainer = document.getElementById('db-stats-container');
    statsContainer.innerHTML = '<p class="text-muted">Loading stats...</p>';
    try {
        const res = await fetch(`${API_BASE}/stats`);
        if (res.ok) {
            const stats = await res.json();
            const row = (label, count) => make('li', { className: 'list-group-item d-flex justify-content-between align-items-center' },
                label, make('span', { className: 'badge bg-primary rounded-pill' }, count.toLocaleString()));
            statsContainer.replaceChildren(make('ul', { className: 'list-group' },
                row('Total Contacts', stats.total_contacts),
                row('Total Messages (SMS + MMS)', stats.total_sms + stats.total_mms),
                row('Total Calls', stats.total_calls)));
        } else {
            statsContainer.innerHTML = '<p class="text-danger">Failed to load statistics.</p>';
        }
    } catch (e) {
        console.error("Failed to load stats", e);
        statsContainer.innerHTML = '<p class="text-danger">Failed to load statistics.</p>';
    }
});

document.getElementById('btn-connect-gdrive')?.addEventListener('click', async () => {
    try {
        const res = await fetch(`${API_BASE}/auth/login`);
        if (!res.ok) return showDriveMessage(await readApiError(res));
        const { url } = await res.json();
        // Only this address gets the cookie that is needed to complete the connection
        const returnsTo = new URL(new URL(url).searchParams.get('redirect_uri'));
        if (returnsTo.hostname !== window.location.hostname && !confirm(
            `Google will send you back to ${returnsTo.origin}, but you have opened the app at ${window.location.origin}. `
            + 'Connecting only works if you open the app at the first address. Continue anyway?')) return;
        window.location.href = url;
    } catch (e) {
        alert('Failed to initiate login: ' + e.message);
    }
});

document.getElementById('btn-disconnect-gdrive')?.addEventListener('click', async () => {
    if (!confirm('Are you sure you want to disconnect Google Drive? Google also withdraws the access of this app, so other '
        + 'users who have connected the same Google account have to reconnect.')) return;
    try {
        const res = await fetch(`${API_BASE}/auth/disconnect`, { method: 'POST' });
        if (res.ok) {
            showDriveMessage();
            settingsModalEl.dispatchEvent(new Event('show.bs.modal'));
            if (!(await res.json()).access_withdrawn) {
                const link = { href: 'https://myaccount.google.com/connections', target: '_blank', rel: 'noopener' };
                showDriveMessage("Google Drive is disconnected, and your login is deleted here. But the app couldn't tell "
                    + 'Google to withdraw its access. You can do that yourself in your Google account: ',
                    make('a', link, 'myaccount.google.com/connections'));
            }
        } else {
            alert('Failed to disconnect Google Drive');
        }
    } catch (e) {
        alert('Error: ' + e.message);
    }
});

async function loadDriveFolders(selectedId) {
    const select = document.getElementById('gdrive-folder-select');
    select.innerHTML = '<option value="">Loading...</option>';
    try {
        const res = await fetch(`${API_BASE}/gdrive/folders`);
        const folders = await res.json();
        select.innerHTML = '<option value="">-- Select Folder --</option>';
        folders.forEach(f => {
            const option = document.createElement('option');
            option.value = f.id;
            option.textContent = f.name;
            if (f.id === selectedId) option.selected = true;
            select.appendChild(option);
        });
    } catch (e) {
        select.innerHTML = '<option value="">Error loading folders</option>';
    }
}

document.getElementById('gdrive-folder-search')?.addEventListener('input', (e) => {
    const term = e.target.value.toLowerCase();
    const options = document.querySelectorAll('#gdrive-folder-select option');
    options.forEach(opt => {
        if (!opt.value) return; // Always keep the placeholder
        const text = opt.textContent.toLowerCase();
        opt.style.display = text.includes(term) ? '' : 'none';
    });
});

document.getElementById('btn-save-gdrive-settings')?.addEventListener('click', async () => {
    const select = document.getElementById('gdrive-folder-select');
    const folder_id = select.value;
    const scheduleSelect = document.getElementById('sync-schedule-select');
    const sync_schedule = scheduleSelect ? scheduleSelect.value : "manual";
    
    const notification_urls = document.getElementById('notification-urls')?.value || '';
    const notify_on_success = document.getElementById('notify-success')?.checked || false;
    const notify_on_failure = document.getElementById('notify-failure')?.checked || false;
    
    if (!folder_id) return alert('Please select a folder');
    
    try {
        const res = await fetch(`${API_BASE}/gdrive/settings`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ 
                folder_id, 
                sync_schedule,
                notification_urls,
                notify_on_success,
                notify_on_failure
            })
        });
        if (res.ok) {
            alert('Settings saved!');
            const modal = bootstrap.Modal.getInstance(document.getElementById('settingsModal'));
            modal.hide();
        } else {
            const data = await res.json();
            alert('Error: ' + data.detail);
        }
    } catch (e) {
        alert('Failed to save settings: ' + e.message);
    }
});

document.getElementById('btn-test-notification')?.addEventListener('click', async () => {
    const urls = document.getElementById('notification-urls')?.value;
    const resultDiv = document.getElementById('notification-test-result');
    if (!urls) {
        resultDiv.innerHTML = '<span class="text-danger">Please enter at least one URL first.</span>';
        return;
    }
    
    const showProblem = (text) => {
        // One line for each address that failed
        resultDiv.replaceChildren(make('div', { className: 'text-danger', style: 'white-space: pre-line' }, text));
    };

    resultDiv.innerHTML = '<span class="text-muted">Sending test notification...</span>';
    try {
        const res = await fetch(`${API_BASE}/gdrive/test-notification`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ urls })
        });
        if (res.ok) {
            resultDiv.innerHTML = '<span class="text-success"><i class="fas fa-check"></i> Notification sent!</span>';
        } else {
            const data = await res.json();
            showProblem(data.detail || 'Failed to send');
        }
    } catch (e) {
        showProblem(e.message);
    }
});

// ---- Auth & Tokens ----
document.getElementById('login-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = e.target.querySelector('button[type="submit"]');
    const originalBtnText = btn.innerHTML;
    const errEl = document.getElementById('login-error');
    const u = document.getElementById('login-username').value;
    const p = document.getElementById('login-password').value;
    
    btn.disabled = true;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Signing In...';
    errEl.classList.add('d-none');
    
    const formData = new FormData();
    formData.append('username', u);
    formData.append('password', p);
    
    try {
        const res = await originalFetch(`${API_BASE}/user/login`, {
            method: 'POST',
            body: formData
        });
        if (res.ok) {
            window.location.reload();
        } else {
            const data = await res.json();
            errEl.textContent = data.detail || 'Login failed';
            errEl.classList.remove('d-none');
        }
    } catch (err) {
        errEl.textContent = 'Connection error';
        errEl.classList.remove('d-none');
    } finally {
        btn.disabled = false;
        btn.innerHTML = originalBtnText;
    }
});

document.getElementById('btn-oidc-login').addEventListener('click', () => {
    window.location.href = `${API_BASE}/user/oidc/login`;
});

document.getElementById('btn-logout')?.addEventListener('click', async (e) => {
    e.preventDefault();
    await originalFetch(`${API_BASE}/user/logout`, { method: 'POST' });
    window.location.reload();
});

document.getElementById('btn-logout-everywhere')?.addEventListener('click', async (e) => {
    e.preventDefault();
    if (!confirm('Log out on all your devices, including this one? Your API tokens keep working.')) return;
    try {
        const res = await originalFetch(`${API_BASE}/user/logout-everywhere`, { method: 'POST' });
        // If this login has already ended, the page asks for a new one
        if (!res.ok && res.status !== 401) throw new Error(await readApiError(res));
        window.location.reload();
    } catch (e) {
        alert('You are still logged in: ' + e.message);
    }
});

const tokensModalEl = document.getElementById('tokensModal');
if (tokensModalEl) {
    tokensModalEl.addEventListener('show.bs.modal', loadTokens);
    // A token is shown once, so don't keep it for the next time the dialog opens
    tokensModalEl.addEventListener('hidden.bs.modal', () => {
        document.getElementById('new-token-alert').classList.add('d-none');
        document.getElementById('new-token-value').textContent = '';
    });
}

async function loadTokens() {
    const list = document.getElementById('tokens-list');
    list.innerHTML = '<li class="list-group-item text-center text-muted small py-3">Loading tokens...</li>';
    try {
        const res = await fetch(`${API_BASE}/user/tokens`);
        if (res.ok) {
            const tokens = await res.json();
            if (tokens.length === 0) {
                list.innerHTML = '<li class="list-group-item text-center text-muted small py-3">No API tokens generated yet.</li>';
                return;
            }
            list.innerHTML = '';
            tokens.forEach(t => {
                const expiry = t.expires_at
                    ? `${t.expired ? 'Expired' : 'Expires'}: ${new Date(t.expires_at).toLocaleString()}` : 'Never expires';
                const revokeBtn = make('button', { className: 'btn btn-sm btn-outline-danger' }, 'Revoke');
                revokeBtn.setAttribute('aria-label', `Revoke ${t.description || t.id}`);
                revokeBtn.addEventListener('click', () => revokeToken(t.id));
                list.appendChild(make('li', { className: 'list-group-item d-flex justify-content-between align-items-center' },
                    make('div', {},
                        make('strong', {}, `Token ID: ${t.id}`), ' ',
                        t.is_global ? make('span', { className: 'badge bg-danger ms-2' }, 'Global') : null,
                        t.expired ? make('span', { className: 'badge bg-secondary ms-2' }, 'Expired') : null,
                        t.description ? make('div', { className: 'small text-muted mb-1' }, t.description) : null,
                        make('div', { className: 'small text-muted' }, `Created: ${new Date(t.created_at).toLocaleString()}`),
                        make('div', { className: 'small text-muted' }, expiry)),
                    revokeBtn));
            });
        }
    } catch (e) {
        list.innerHTML = '<li class="list-group-item text-danger small">Failed to load tokens</li>';
    }
}

async function revokeToken(id) {
    if (!confirm('Are you sure you want to revoke this token?')) return;
    try {
        const res = await fetch(`${API_BASE}/user/tokens/${id}`, { method: 'DELETE' });
        if (res.ok) {
            loadTokens();
            // The button that was clicked is gone, and Escape only works while something in the dialog has the focus
            tokensModalEl.focus();
        } else {
            alert('Failed to revoke token');
        }
    } catch (e) {
        alert('Error: ' + e.message);
    }
}

// FastAPI sends `detail` as text for its own errors and as a list for validation
// errors. A proxy in front of the app may answer with something that isn't JSON.
async function readApiError(res) {
    const data = await res.json().catch(() => null);
    const detail = data?.detail;
    if (typeof detail === 'string' && detail) return detail;
    if (Array.isArray(detail)) {
        const problems = detail.filter(d => typeof d?.msg === 'string').map(d => {
            const field = Array.isArray(d.loc) ? d.loc.slice(1).join('.') : '';
            return field ? `${field}: ${d.msg}` : d.msg;
        });
        if (problems.length) return problems.join('; ');
    }
    return `The server could not complete the request (status ${res.status}).`;
}

document.getElementById('token-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = document.getElementById('btn-generate-token');
    const isGlobal = document.getElementById('global-token-check')?.checked || false;
    const desc = document.getElementById('token-description-input')?.value.trim() || 'Generated API Token';
    const days = Number(document.getElementById('token-lifetime-select').value) || null; // null means it never expires
    btn.disabled = true;
    try {
        const res = await fetch(`${API_BASE}/user/tokens`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ description: desc, is_global: isGlobal, expires_in_days: days })
        });
        if (res.ok) {
            const data = await res.json();
            document.getElementById('new-token-value').textContent = data.token;
            document.getElementById('new-token-alert').classList.remove('d-none');
            e.target.reset(); // back to 90 days and not global
            document.getElementById('btn-copy-token').focus();
            loadTokens();
        } else {
            alert('Error: ' + await readApiError(res));
        }
    } catch (e) {
        alert('Failed to generate token');
    } finally {
        // A fast reply can land between the two clicks of a double-click, so stay
        // disabled long enough that the second click doesn't create another token
        setTimeout(() => { btn.disabled = false; }, 1000);
    }
});

document.getElementById('btn-copy-token')?.addEventListener('click', async () => {
    const tokenEl = document.getElementById('new-token-value');
    try {
        if (navigator.clipboard) {
            await navigator.clipboard.writeText(tokenEl.textContent);
        } else {
            // Browsers only offer navigator.clipboard over HTTPS or on localhost
            window.getSelection().selectAllChildren(tokenEl);
            if (!document.execCommand('copy')) throw new Error('Copy command refused');
        }
        const icon = document.querySelector('#btn-copy-token i');
        if (icon) {
            icon.className = 'fas fa-check text-success';
            setTimeout(() => {
                icon.className = 'fas fa-copy';
            }, 2000);
        }
    } catch (err) {
        console.error('Failed to copy', err);
    }
});

// ---- Init ----
(async function init() {
    // Restore dark mode
    if (localStorage.getItem('darkMode') === 'true') {
        document.body.classList.add('dark-mode');
        loadDarkModeCSS();
        darkModeToggle.innerHTML = '<i class="fas fa-sun"></i> Light Mode';
    }
    // Check for auth callback
    const urlParams = new URLSearchParams(window.location.search);
    const connectResult = urlParams.get('auth');
    if (connectResult === 'success' || Object.hasOwn(CONNECT_RESULTS, connectResult)) {
        window.history.replaceState({}, document.title, window.location.pathname);
        if (connectResult === 'login') {
            const errEl = document.getElementById('login-error');
            errEl.textContent = CONNECT_RESULTS.login;
            errEl.classList.remove('d-none');
        } else {
            if (connectResult !== 'success') showDriveMessage(CONNECT_RESULTS[connectResult]);
            setTimeout(() => {
                const modal = new bootstrap.Modal(document.getElementById('settingsModal'));
                modal.show();
            }, 500);
        }
    }

    // Check user auth state
    try {
        const meRes = await originalFetch(`${API_BASE}/user/me`);
        if (meRes.ok) {
            const me = await meRes.json();
            if (me.must_change_password) return requireNewPassword();
            document.getElementById('user-menu').style.display = 'block';
            document.getElementById('btn-show-login').style.display = 'none';
            document.getElementById('user-name-display').textContent = me.username;
            maxUploadGB = me.max_upload_gb;
            manualUploadBtn.title = `Upload an XML backup file. Maximum file size: ${maxUploadGB} GB.`;
            
            if (me.role === 'admin') {
                document.getElementById('global-token-container').classList.remove('d-none');
                document.getElementById('menu-user-management').classList.remove('d-none');
            }
            if (me.auth_mode === 'OIDC') {
                document.getElementById('oidc-login-section').classList.remove('d-none');
                document.getElementById('login-form').classList.add('d-none');
            }
            if (me.auth_mode === 'NONE') {
                document.getElementById('btn-logout').style.display = 'none';
                document.getElementById('btn-logout-everywhere').style.display = 'none';
                document.querySelector('[data-bs-target="#passwordModal"]').style.display = 'none';
            }
        } else {
            document.getElementById('user-menu').style.display = 'none';
            document.getElementById('btn-show-login').style.display = 'block';
        }
    } catch (e) {
        console.error('Failed to check auth state', e);
    }

    // Load sync status
    const status = await fetchSyncStatus();
    updateSyncStatus(status);
    // Load contacts
    await loadContacts();
    if (status.status === 'running') showRunningImport();
})();

// ---- User Management & Password Change ----
// The server refuses everything else until this account has a new password, so the dialog can't be closed
function requireNewPassword() {
    mustChangePassword = true;
    const dialog = document.getElementById('passwordModal');
    document.getElementById('password-required').classList.remove('d-none');
    dialog.querySelector('.btn-close').classList.add('d-none');
    new bootstrap.Modal(dialog, { backdrop: 'static', keyboard: false }).show();
}

document.getElementById('password-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = e.target.querySelector('button[type="submit"]');
    const originalBtnText = btn.innerHTML;
    const currentPass = document.getElementById('current-password').value;
    const newPass = document.getElementById('new-password').value;
    const errEl = document.getElementById('password-error');
    const succEl = document.getElementById('password-success');

    btn.disabled = true;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Updating...';
    errEl.classList.add('d-none');
    succEl.classList.add('d-none');
    
    try {
        const res = await fetch(`${API_BASE}/user/password`, {
            method: 'PUT',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                current_password: currentPass,
                new_password: newPass
            })
        });
        const data = await res.json();
        if (res.ok) {
            succEl.textContent = 'Password updated successfully!';
            succEl.classList.remove('d-none');
            e.target.reset();
            if (mustChangePassword) window.location.reload();
        } else {
            errEl.textContent = data.detail || 'Failed to update password';
            errEl.classList.remove('d-none');
        }
    } catch (err) {
        errEl.textContent = 'An error occurred';
        errEl.classList.remove('d-none');
    } finally {
        btn.disabled = false;
        btn.innerHTML = originalBtnText;
    }
});

const userManagementModalEl = document.getElementById('userManagementModal');
if (userManagementModalEl) {
    userManagementModalEl.addEventListener('show.bs.modal', loadUsers);
}

async function loadUsers() {
    const tbody = document.getElementById('users-table-body');
    const errEl = document.getElementById('um-error');
    errEl.classList.add('d-none');
    tbody.innerHTML = '<tr><td colspan="3" class="text-center text-muted">Loading...</td></tr>';
    
    try {
        const res = await fetch(`${API_BASE}/user/all`);
        if (!res.ok) {
            const data = await res.json();
            throw new Error(data.detail || 'Failed to load users');
        }
        const users = await res.json();
        
        if (users.length === 0) {
            tbody.innerHTML = '<tr><td colspan="3" class="text-center text-muted">No users found</td></tr>';
            return;
        }
        
        tbody.innerHTML = '';
        for (const u of users) {
            const deleteBtn = make('button', { className: 'btn btn-sm btn-outline-danger btn-delete-user', title: 'Delete user' },
                make('i', { className: 'fas fa-trash', ariaHidden: 'true' }));
            deleteBtn.dataset.id = u.id;
            deleteBtn.setAttribute('aria-label', `Delete user ${u.username}`);
            tbody.appendChild(make('tr', {},
                make('td', { className: 'user-name' }, u.username),
                make('td', {}, make('span', { className: `user-role badge ${u.role === 'admin' ? 'bg-danger' : 'bg-primary'}` }, u.role)),
                make('td', { className: 'text-end' }, deleteBtn)));
        }
        
        document.querySelectorAll('.btn-delete-user').forEach(btn => {
            btn.addEventListener('click', async (e) => {
                const id = e.currentTarget.getAttribute('data-id');
                if (!confirm('Are you sure you want to delete this user?')) return;
                
                const originalBtnText = btn.innerHTML;
                btn.disabled = true;
                btn.innerHTML = '<i class="fas fa-spinner fa-spin" aria-hidden="true"></i>';

                try {
                    const dRes = await fetch(`${API_BASE}/user/${id}`, { method: 'DELETE' });
                    if (dRes.ok) {
                        loadUsers();
                    } else {
                        const dData = await dRes.json();
                        errEl.textContent = dData.detail || 'Failed to delete user';
                        errEl.classList.remove('d-none');
                        btn.disabled = false;
                        btn.innerHTML = originalBtnText;
                    }
                } catch(err) {
                    errEl.textContent = 'Failed to delete user';
                    errEl.classList.remove('d-none');
                    btn.disabled = false;
                    btn.innerHTML = originalBtnText;
                }
            });
        });
        
    } catch (err) {
        errEl.textContent = err.message;
        errEl.classList.remove('d-none');
        tbody.innerHTML = '';
    }
}

document.getElementById('create-user-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = e.target.querySelector('button[type="submit"]');
    const originalBtnText = btn.innerHTML;
    const username = document.getElementById('cu-username').value;
    const password = document.getElementById('cu-password').value;
    const role = document.getElementById('cu-role').value;
    const errEl = document.getElementById('um-error');
    const succEl = document.getElementById('um-success');

    btn.disabled = true;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i>';
    errEl.classList.add('d-none');
    succEl.classList.add('d-none');
    
    try {
        const res = await fetch(`${API_BASE}/user/create`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ username, password, role })
        });
        
        if (res.ok) {
            succEl.textContent = 'User created successfully!';
            succEl.classList.remove('d-none');
            e.target.reset();
            loadUsers();
        } else {
            const data = await res.json();
            errEl.textContent = data.detail || 'Failed to create user';
            errEl.classList.remove('d-none');
        }
    } catch (err) {
        errEl.textContent = 'An error occurred';
        errEl.classList.remove('d-none');
    } finally {
        btn.disabled = false;
        btn.innerHTML = originalBtnText;
    }
});
