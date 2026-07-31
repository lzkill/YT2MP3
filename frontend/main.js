const API_URL = import.meta.env.VITE_API_URL || (window.location.origin === "null" ? "http://localhost:8000" : window.location.origin);

// --- Download queue --------------------------------------------------------

const queueUrlInput = document.getElementById('queue-url');
const queueAddBtn = document.getElementById('queue-add-btn');
const qualitySelect = document.getElementById('quality');
const queueList = document.getElementById('queue-items');
const queueEmpty = document.getElementById('queue-empty');
const queueError = document.getElementById('queue-error');
const queueCounter = document.getElementById('queue-counter');
const destName = document.getElementById('dest-name');
const destBtn = document.getElementById('dest-btn');
const destUnsupported = document.getElementById('dest-unsupported');

// Items already written to disk. The stream keeps reporting them as completed,
// and without this every tick would save them again.
const autoSaved = new Set();
// How far along the write of each item is, so the row can show it. The server
// knows nothing about this half of the job.
const saveState = new Map();
// Rendered rows, reused across ticks so a 1s refresh does not wipe the DOM
// (which would kill hover states and any in-flight click).
const queueRows = new Map();
// The latest snapshot, so a row can be redrawn between ticks.
const lastItems = new Map();

const QUEUE_LABEL = {
    queued: 'Queued',
    processing: 'Processing',
    completed: 'Saved',
    error: 'Failed',
    cancelled: 'Cancelled',
};

// --- Destination folder ----------------------------------------------------

const supportsFS = typeof window.showDirectoryPicker === 'function';
let destHandle = null;
// A remembered handle whose permission the browser will only re-grant under a
// user gesture, so it cannot be used until the user clicks once.
let destNeedsPermission = false;

// The handle is structured-cloneable but not serialisable, so IndexedDB is the
// only place it survives a reload.
function withStore(mode, fn) {
    return new Promise((resolve, reject) => {
        const open = indexedDB.open('yt2mp3', 1);
        open.onupgradeneeded = () => open.result.createObjectStore('handles');
        open.onerror = () => reject(open.error);
        open.onsuccess = () => {
            const db = open.result;
            const request = fn(db.transaction('handles', mode).objectStore('handles'));
            request.onsuccess = () => { resolve(request.result); db.close(); };
            request.onerror = () => { reject(request.error); db.close(); };
        };
    });
}

const loadHandle = () => withStore('readonly', (store) => store.get('dest'));
const storeHandle = (handle) => withStore('readwrite', (store) => store.put(handle, 'dest'));

function renderDest() {
    if (!supportsFS) {
        destUnsupported.classList.remove('hidden');
        destBtn.disabled = true;
        destName.textContent = 'Not available';
        return;
    }
    if (destNeedsPermission) {
        destName.textContent = `${destHandle.name} (reconnect)`;
        destBtn.textContent = 'Reconnect';
    } else if (destHandle) {
        destName.textContent = destHandle.name;
        destBtn.textContent = 'Change';
    } else {
        destName.textContent = 'No folder chosen';
        destBtn.textContent = 'Choose folder';
    }
}

async function restoreDest() {
    if (!supportsFS) return renderDest();
    let handle;
    try {
        handle = await loadHandle();
    } catch (err) {
        return renderDest();
    }
    if (handle) {
        destHandle = handle;
        // "prompt" means the grant needs a click; keep the folder visible
        // rather than silently forgetting the user's choice.
        destNeedsPermission = (await handle.queryPermission({ mode: 'readwrite' })) !== 'granted';
    }
    renderDest();
    if (destHandle && !destNeedsPermission) refreshQueue();
}

async function chooseDest() {
    try {
        if (destNeedsPermission) {
            // This click is the gesture the grant needs.
            if ((await destHandle.requestPermission({ mode: 'readwrite' })) === 'granted') {
                destNeedsPermission = false;
            }
        } else {
            destHandle = await window.showDirectoryPicker({ mode: 'readwrite', startIn: 'music' });
            destNeedsPermission = false;
            await storeHandle(destHandle).catch(() => { /* works for this session anyway */ });
        }
    } catch (err) {
        return; // the user dismissed the picker
    }
    renderDest();
    // Anything that finished while there was nowhere to put it goes now.
    refreshQueue();
}

const destReady = () => Boolean(destHandle) && !destNeedsPermission;

// --- Writing to disk -------------------------------------------------------

async function saveQueueItem(item) {
    const manifest = await fetch(`${API_URL}/queue/${item.id}/files`).then((r) => {
        if (!r.ok) throw new Error('Could not list the files');
        return r.json();
    });

    // An album gets its own folder; a lone video sits in the destination root.
    const dir = manifest.folder
        ? await destHandle.getDirectoryHandle(manifest.folder, { create: true })
        : destHandle;

    const total = manifest.files.length;
    for (const [done, file] of manifest.files.entries()) {
        saveState.set(item.id, { done, total });
        refreshRow(item.id);
        const response = await fetch(`${API_URL}/queue/${item.id}/files/${file.index}`);
        if (!response.ok) throw new Error(`Could not fetch ${file.name}`);
        const handle = await dir.getFileHandle(file.name, { create: true });
        // Streamed, so a 200 MB album never sits in memory. pipeTo closes the
        // writable itself, and one track at a time keeps the connections sane.
        await response.body.pipeTo(await handle.createWritable());
    }
    saveState.delete(item.id);
}

async function trySaveQueueItem(item) {
    // Marked before the first await: the 1s stream tick would otherwise start
    // a second write over the top of this one.
    autoSaved.add(item.id);
    try {
        await saveQueueItem(item);
    } catch (err) {
        autoSaved.delete(item.id);
        saveState.set(item.id, { failed: err.message });
    }
    refreshRow(item.id);
}

function queueDetail(item) {
    if (item.status === 'processing') {
        const pct = Math.round(parseFloat(item.progress || '0'));
        if (item.kind === 'playlist' && item.total_tracks) {
            const speed = item.speed ? ` · ${item.speed}` : '';
            return `Track ${item.current_track || 1} of ${item.total_tracks} · ${pct}%${speed}`;
        }
        return `Downloading · ${pct}%`;
    }
    if (item.status === 'completed') {
        const write = saveState.get(item.id);
        if (write && write.failed) return `Could not save · ${write.failed}`;
        if (write) return `Saving ${write.done + 1} of ${write.total}`;
        if (!destReady()) return 'Extracted · waiting for a destination folder';

        const done = item.completed_tracks || 0;
        const total = item.total_tracks || done;
        if (item.kind === 'playlist') {
            return total && done < total
                ? `Saved · ${done} of ${total} tracks (${total - done} unavailable)`
                : `Saved · ${done} tracks`;
        }
        return 'Saved to your folder';
    }
    if (item.status === 'error' || item.status === 'cancelled') return item.message || QUEUE_LABEL[item.status];
    return 'Waiting to start';
}

// Re-render one row from the last snapshot. The write happens entirely in the
// browser, so nothing on the server side would trigger a redraw for it.
function refreshRow(id) {
    const row = queueRows.get(id);
    const item = lastItems.get(id);
    if (row && item) row.detail.textContent = queueDetail(item);
}

function buildRow(item) {
    const li = document.createElement('li');
    li.className = 'queue-item';

    const main = document.createElement('div');
    main.className = 'queue-item-main';

    const title = document.createElement('p');
    title.className = 'queue-item-title';

    const detail = document.createElement('p');
    detail.className = 'queue-item-detail';

    const bar = document.createElement('div');
    bar.className = 'queue-bar';
    const fill = document.createElement('div');
    fill.className = 'queue-bar-fill';
    bar.appendChild(fill);

    main.append(title, detail, bar);

    const side = document.createElement('div');
    side.className = 'queue-item-side';

    const badge = document.createElement('span');
    badge.className = 'queue-status';

    const save = document.createElement('button');
    save.className = 'queue-save';
    save.textContent = 'Save again';
    save.addEventListener('click', () => trySaveQueueItem(item));

    const remove = document.createElement('button');
    remove.className = 'queue-remove';
    remove.textContent = '✕';
    remove.title = 'Remove from queue';
    remove.addEventListener('click', () => removeQueueItem(item.id, remove));

    side.append(badge, save, remove);
    li.append(main, side);

    const refs = { li, title, detail, bar, fill, badge, save, remove };
    queueRows.set(item.id, refs);
    return refs;
}

function renderQueue(snapshot) {
    const items = snapshot.items || [];
    const seen = new Set();

    for (const item of items) {
        seen.add(item.id);
        lastItems.set(item.id, item);
        const row = queueRows.get(item.id) || buildRow(item);

        row.li.className = `queue-item queue-${item.status}`;
        row.title.textContent = item.title || item.url;
        row.title.title = item.url;
        row.detail.textContent = queueDetail(item);
        row.badge.textContent = QUEUE_LABEL[item.status] || item.status;

        const showBar = item.status === 'processing';
        row.bar.classList.toggle('hidden', !showBar);
        if (showBar) row.fill.style.width = `${parseFloat(item.progress || '0')}%`;

        // "Save again" only makes sense once there is somewhere to save to,
        // and never while a write is already running.
        row.save.classList.toggle('hidden', !(item.downloadable && destReady()));
        row.save.disabled = saveState.has(item.id) && !saveState.get(item.id).failed;

        // The whole point of the queue: save the moment it is ready, once.
        // Without a folder the files simply wait on the server until one is
        // picked — choosing it calls refreshQueue(), which lands back here.
        if (item.downloadable && destReady() && !autoSaved.has(item.id)) {
            trySaveQueueItem(item);
        }

        queueList.appendChild(row.li);
    }

    for (const [id, row] of queueRows) {
        if (!seen.has(id)) {
            row.li.remove();
            queueRows.delete(id);
            lastItems.delete(id);
            autoSaved.delete(id);
            saveState.delete(id);
        }
    }

    queueEmpty.classList.toggle('hidden', items.length > 0);

    const active = snapshot.active || 0;
    const pending = snapshot.pending || 0;
    if (active || pending) {
        queueCounter.textContent = pending
            ? `${active} running · ${pending} waiting`
            : `${active} running`;
        queueCounter.classList.remove('hidden');
    } else {
        queueCounter.classList.add('hidden');
    }
}

async function addQueueItem() {
    const url = queueUrlInput.value.trim();
    if (!url) return;

    queueError.classList.add('hidden');
    queueAddBtn.disabled = true;
    try {
        const response = await fetch(`${API_URL}/queue`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url, quality: qualitySelect.value })
        });
        if (!response.ok) {
            const err = await response.json().catch(() => ({}));
            throw new Error(err.detail || 'Could not add this URL');
        }
        queueUrlInput.value = '';
        refreshQueue();
    } catch (err) {
        queueError.textContent = err.message;
        queueError.classList.remove('hidden');
    } finally {
        queueAddBtn.disabled = false;
    }
}

async function removeQueueItem(id, button) {
    button.disabled = true;
    try {
        await fetch(`${API_URL}/queue/${id}`, { method: 'DELETE' });
        refreshQueue();
    } catch (err) {
        button.disabled = false;
    }
}

async function refreshQueue() {
    try {
        const response = await fetch(`${API_URL}/queue`);
        if (response.ok) renderQueue(await response.json());
    } catch (err) {
        /* the stream will catch up */
    }
}

queueAddBtn.addEventListener('click', addQueueItem);
queueUrlInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') addQueueItem();
});
destBtn.addEventListener('click', chooseDest);

function startQueueStream() {
    const stream = new EventSource(`${API_URL}/queue/stream`);
    stream.onmessage = (event) => renderQueue(JSON.parse(event.data));
    stream.addEventListener('error', () => {
        // EventSource reconnects on its own; closing here would stop the queue
        // display for good after one blip.
        console.warn('Queue stream interrupted, retrying…');
    });
}

restoreDest();
refreshQueue();
startQueueStream();
