const API_URL = import.meta.env.VITE_API_URL || (window.location.origin === "null" ? "http://localhost:8000" : window.location.origin);

const urlInput = document.getElementById('video-url');
const qualitySelect = document.getElementById('quality');
const extractBtn = document.getElementById('extract-btn');
const extractBtnLabel = document.getElementById('extract-btn-label');
const progressContainer = document.getElementById('progress-container');
const progressFill = document.getElementById('progress-bar-fill');
const progressStatus = document.getElementById('progress-status');
const progressPercent = document.getElementById('progress-percentage');
const progressSpeed = document.getElementById('progress-speed');
const progressEta = document.getElementById('progress-eta');
const progressTrack = document.getElementById('progress-track');
const resultContainer = document.getElementById('result-container');
const resultTitle = document.getElementById('result-title');
const resultSummary = document.getElementById('result-summary');
const downloadLink = document.getElementById('download-link');
const errorBox = document.getElementById('error-message');
const cancelBtn = document.getElementById('cancel-btn');
const previewCard = document.getElementById('video-preview');
const previewThumb = document.getElementById('preview-thumb');
const previewTitle = document.getElementById('preview-title');
const previewUploader = document.getElementById('preview-uploader');
const previewBadge = document.getElementById('preview-badge');
const modeGroup = document.getElementById('mode-group');
const modeRadios = document.getElementsByName('mode');
const trackListBox = document.getElementById('track-list');
const trackListItems = document.getElementById('track-list-items');
const trackListTitle = document.getElementById('track-list-title');

let eventSource = null;
let currentTaskId = null;
let currentMeta = null;
let lastMetaUrl = null;

// --- Helpers ---------------------------------------------------------------

function formatDuration(seconds) {
    if (!seconds && seconds !== 0) return '';
    const m = Math.floor(seconds / 60);
    const s = Math.floor(seconds % 60);
    return `${m}:${String(s).padStart(2, '0')}`;
}

function selectedMode() {
    for (const radio of modeRadios) {
        if (radio.checked) return radio.value;
    }
    return 'single';
}

const STATUS_ICON = {
    completed: '✓',
    downloading: '●',
    converting: '●',
    failed: '✕',
    pending: '○',
};

function renderTracks(tracks, currentIndex) {
    if (!tracks || !tracks.length) {
        trackListBox.classList.add('hidden');
        return;
    }
    trackListBox.classList.remove('hidden');
    trackListItems.innerHTML = '';

    for (const track of tracks) {
        const li = document.createElement('li');
        li.className = `track-item track-${track.status || 'pending'}`;
        if (track.index === currentIndex) li.classList.add('track-current');

        const icon = document.createElement('span');
        icon.className = 'track-icon';
        icon.textContent = STATUS_ICON[track.status] || STATUS_ICON.pending;

        const num = document.createElement('span');
        num.className = 'track-num';
        num.textContent = String(track.index).padStart(2, '0');

        const name = document.createElement('span');
        name.className = 'track-name';
        name.textContent = track.title || `Track ${track.index}`;

        const meta = document.createElement('span');
        meta.className = 'track-meta';
        if (track.status === 'downloading') meta.textContent = `${track.progress || 0}%`;
        else if (track.status === 'converting') meta.textContent = 'MP3';
        else if (track.status === 'failed') meta.textContent = 'failed';
        else if (track.duration) meta.textContent = formatDuration(track.duration);

        li.append(icon, num, name, meta);
        trackListItems.appendChild(li);
    }
}

function renderResultTracks(tracks, taskId) {
    if (!tracks || !tracks.length) return;
    trackListBox.classList.remove('hidden');
    trackListItems.innerHTML = '';

    // Only completed tracks are downloadable, and the backend indexes them by
    // their position among the files that actually landed on disk.
    let fileIndex = 0;
    for (const track of tracks) {
        const li = document.createElement('li');
        li.className = `track-item track-${track.status || 'pending'}`;

        const icon = document.createElement('span');
        icon.className = 'track-icon';
        icon.textContent = STATUS_ICON[track.status] || STATUS_ICON.pending;

        const num = document.createElement('span');
        num.className = 'track-num';
        num.textContent = String(track.index).padStart(2, '0');

        const name = document.createElement('span');
        name.className = 'track-name';
        name.textContent = track.title || `Track ${track.index}`;

        li.append(icon, num, name);

        if (track.status === 'completed') {
            fileIndex += 1;
            const link = document.createElement('a');
            link.className = 'track-download';
            link.href = `${API_URL}/download/${taskId}/${fileIndex}`;
            link.textContent = 'MP3';
            link.setAttribute('download', '');
            li.appendChild(link);
        } else {
            const meta = document.createElement('span');
            meta.className = 'track-meta';
            meta.textContent = 'failed';
            li.appendChild(meta);
        }
        trackListItems.appendChild(li);
    }
}

// --- Extraction ------------------------------------------------------------

extractBtn.addEventListener('click', async () => {
    const url = urlInput.value.trim();
    if (!url) {
        showError("Please enter a valid YouTube URL");
        return;
    }

    const mode = selectedMode();

    try {
        resetProgressUI();
        extractBtn.disabled = true;
        progressContainer.classList.remove('hidden');
        progressContainer.classList.add('loading');

        const response = await fetch(`${API_URL}/extract`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url, quality: qualitySelect.value, mode })
        });

        if (!response.ok) {
            const err = await response.json();
            throw new Error(err.detail || "Failed to start extraction");
        }

        const { task_id } = await response.json();
        currentTaskId = task_id;

        // Show the known tracklist right away, before progress data arrives.
        if (mode === 'playlist' && currentMeta && currentMeta.tracks) {
            trackListTitle.textContent = 'Tracks';
            renderTracks(currentMeta.tracks.map(t => ({ ...t, status: 'pending' })), 1);
        }

        startProgressTracking(task_id);
    } catch (err) {
        showError(err.message);
        extractBtn.disabled = false;
    }
});

function startProgressTracking(taskId) {
    if (eventSource) eventSource.close();

    eventSource = new EventSource(`${API_URL}/progress/${taskId}`);

    eventSource.onmessage = (event) => {
        const data = JSON.parse(event.data);
        updateProgress(data, taskId);
    };

    eventSource.addEventListener('error', () => {
        // Fires on normal stream close too, so only surface it if unfinished.
        if (eventSource.readyState === EventSource.CLOSED && !resultContainer.classList.contains('hidden')) return;
        showError("Lost connection to server");
        eventSource.close();
        extractBtn.disabled = false;
    });
}

function updateProgress(data, taskId) {
    const isPlaylist = data.kind === 'playlist';

    if (data.status === 'downloading' || data.status === 'processing') {
        const p = data.progress || "0";
        progressFill.style.width = `${p}%`;
        progressPercent.textContent = `${Math.round(parseFloat(p))}%`;

        if (isPlaylist && data.total_tracks) {
            progressStatus.textContent = `Track ${data.current_track || 1} of ${data.total_tracks}`;
            progressTrack.textContent = data.track_title || '';
            progressTrack.classList.remove('hidden');
        } else {
            progressStatus.textContent = data.status === 'processing'
                ? (data.message || "Converting to MP3...")
                : "Downloading audio...";
            progressTrack.classList.add('hidden');
        }

        const metrics = document.getElementById('progress-metrics');
        if (data.status === 'processing' && !isPlaylist) {
            if (metrics) metrics.classList.add('hidden');
        } else {
            if (metrics) metrics.classList.remove('hidden');
            progressSpeed.textContent = `Speed: ${data.speed || '...'}`;
            progressEta.textContent = `ETA: ${data.eta && data.eta !== 'NA' ? data.eta : '...'}`;
        }

        if (isPlaylist) renderTracks(data.tracks, data.current_track);
    } else if (data.status === 'completed') {
        eventSource.close();
        // Leave the bar full: the panel is hidden now, but a later error or
        // cancel reveals it again and a stale percentage would be confusing.
        progressFill.style.width = '100%';
        progressPercent.textContent = '100%';
        progressContainer.classList.add('hidden');
        resultContainer.classList.remove('hidden');
        resultTitle.textContent = data.title;
        downloadLink.href = `${API_URL}/download/${taskId}`;

        if (isPlaylist) {
            const done = data.completed_tracks || 0;
            const total = data.total_tracks || done;
            downloadLink.textContent = 'Download ZIP';
            resultSummary.textContent = done === total
                ? `${done} tracks ready`
                : `${done} of ${total} tracks ready — ${total - done} unavailable`;
            resultSummary.classList.remove('hidden');
            trackListTitle.textContent = 'Tracks';
            renderResultTracks(data.tracks, taskId);
        } else {
            downloadLink.textContent = 'Download MP3';
            resultSummary.classList.add('hidden');
            trackListBox.classList.add('hidden');
        }
        extractBtn.disabled = false;
    } else if (data.status === 'error' || data.status === 'cancelled') {
        eventSource.close();
        showError(data.message || (data.status === 'cancelled' ? "Cancelled by user" : "An error occurred"));
        extractBtn.disabled = false;
        progressContainer.classList.add('hidden');
    }
}

cancelBtn.addEventListener('click', async () => {
    if (!currentTaskId) return;

    try {
        cancelBtn.disabled = true;
        cancelBtn.textContent = "Cancelling...";
        const response = await fetch(`${API_URL}/cancel/${currentTaskId}`, { method: 'POST' });
        if (!response.ok) throw new Error("Failed to cancel");
    } catch (err) {
        console.error(err);
    } finally {
        cancelBtn.disabled = false;
        cancelBtn.textContent = "Cancel";
    }
});

// --- Metadata preview ------------------------------------------------------

async function loadMetadata() {
    const url = urlInput.value.trim();
    if (!url || (!url.includes('youtube.com') && !url.includes('youtu.be'))) return;
    if (url === lastMetaUrl) return;
    lastMetaUrl = url;

    previewTitle.textContent = 'Reading…';
    previewUploader.textContent = '';
    previewBadge.classList.add('hidden');
    previewCard.classList.remove('hidden');

    try {
        const response = await fetch(`${API_URL}/metadata`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url })
        });

        if (!response.ok) {
            previewCard.classList.add('hidden');
            lastMetaUrl = null;
            return;
        }

        const data = await response.json();
        currentMeta = data;

        previewThumb.src = data.thumbnail || '';
        previewTitle.textContent = data.title || '';
        previewUploader.textContent = data.uploader || '';

        if (data.kind === 'playlist') {
            const shown = Math.min(data.track_count, data.max_items);
            previewBadge.textContent = data.truncated
                ? `Playlist · ${data.track_count} tracks (first ${shown})`
                : `Playlist · ${data.track_count} tracks`;
            previewBadge.classList.remove('hidden');

            // A watch?v=..&list=.. URL is ambiguous: ask instead of guessing.
            modeGroup.classList.remove('hidden');
            document.getElementById('mode-single-label').classList.toggle('hidden', !data.single_available);
            document.querySelector('input[name="mode"][value="playlist"]').checked = true;
            updateExtractLabel();

            trackListTitle.textContent = 'Tracks in this playlist';
            renderTracks((data.tracks || []).map(t => ({ ...t, status: 'pending' })), null);
        } else {
            previewBadge.classList.add('hidden');
            modeGroup.classList.add('hidden');
            document.querySelector('input[name="mode"][value="single"]').checked = true;
            trackListBox.classList.add('hidden');
            updateExtractLabel();
        }
    } catch (err) {
        console.error("Failed to fetch metadata:", err);
        previewCard.classList.add('hidden');
        lastMetaUrl = null;
    }
}

function updateExtractLabel() {
    const mode = selectedMode();
    if (mode === 'playlist' && currentMeta && currentMeta.kind === 'playlist') {
        const count = Math.min(currentMeta.track_count, currentMeta.max_items);
        extractBtnLabel.textContent = `Extract ${count} Tracks`;
    } else {
        extractBtnLabel.textContent = 'Extract Audio';
    }
}

for (const radio of modeRadios) {
    radio.addEventListener('change', () => {
        updateExtractLabel();
        trackListBox.classList.toggle('hidden', selectedMode() !== 'playlist');
    });
}

urlInput.addEventListener('blur', loadMetadata);
urlInput.addEventListener('paste', () => setTimeout(loadMetadata, 50));

// --- UI state --------------------------------------------------------------

function showError(msg) {
    errorBox.textContent = msg;
    errorBox.classList.remove('hidden');
}

function resetProgressUI() {
    errorBox.classList.add('hidden');
    resultContainer.classList.add('hidden');
    resultSummary.classList.add('hidden');
    progressContainer.classList.add('hidden');
    progressFill.style.width = '0%';
    progressPercent.textContent = '0%';
    progressSpeed.textContent = '';
    progressEta.textContent = '';
    progressTrack.textContent = '';
    progressTrack.classList.add('hidden');
}
