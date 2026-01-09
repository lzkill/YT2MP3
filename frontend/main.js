const API_URL = import.meta.env.VITE_API_URL || (window.location.origin === "null" ? "http://localhost:8000" : window.location.origin);

const urlInput = document.getElementById('video-url');
const qualitySelect = document.getElementById('quality');
const extractBtn = document.getElementById('extract-btn');
const progressContainer = document.getElementById('progress-container');
const progressFill = document.getElementById('progress-bar-fill');
const progressStatus = document.getElementById('progress-status');
const progressPercent = document.getElementById('progress-percentage');
const progressSpeed = document.getElementById('progress-speed');
const progressEta = document.getElementById('progress-eta');
const resultContainer = document.getElementById('result-container');
const resultTitle = document.getElementById('result-title');
const downloadLink = document.getElementById('download-link');
const errorBox = document.getElementById('error-message');
const cancelBtn = document.getElementById('cancel-btn');
const previewCard = document.getElementById('video-preview');
const previewThumb = document.getElementById('preview-thumb');
const previewTitle = document.getElementById('preview-title');
const previewUploader = document.getElementById('preview-uploader');

let eventSource = null;
let currentTaskId = null;

extractBtn.addEventListener('click', async () => {
    const url = urlInput.value.trim();
    if (!url) {
        showError("Please enter a valid YouTube URL");
        return;
    }

    try {
        resetUI();
        extractBtn.disabled = true;
        progressContainer.classList.remove('hidden');
        progressContainer.classList.add('loading');

        const response = await fetch(`${API_URL}/extract`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url, quality: qualitySelect.value })
        });

        if (!response.ok) {
            const err = await response.json();
            throw new Error(err.detail || "Failed to start extraction");
        }

        const { task_id } = await response.json();
        currentTaskId = task_id;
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

    eventSource.addEventListener('error', (event) => {
        console.error("SSE Error:", event);
        showError("Lost connection to server");
        eventSource.close();
        extractBtn.disabled = false;
    });
}

function updateProgress(data, taskId) {
    if (data.status === 'downloading') {
        progressStatus.textContent = "Downloading audio...";
        const p = data.progress || "0";
        progressFill.style.width = `${p}%`;
        progressPercent.textContent = `${p}%`;

        // Match metrics container
        const metrics = document.getElementById('progress-metrics');
        if (metrics) metrics.classList.remove('hidden');

        progressSpeed.textContent = `Speed: ${data.speed || '...'}`;
        progressEta.textContent = `ETA: ${data.eta || '...'}`;
    } else if (data.status === 'processing') {
        progressStatus.textContent = data.message || "Converting to MP3...";
        progressFill.style.width = `100%`;
        progressPercent.textContent = `100%`;

        const metrics = document.getElementById('progress-metrics');
        if (metrics) metrics.classList.add('hidden');
    } else if (data.status === 'completed') {
        eventSource.close();
        progressContainer.classList.add('hidden');
        resultContainer.classList.remove('hidden');
        resultTitle.textContent = data.title;
        downloadLink.href = `${API_URL}/download/${taskId}`;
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
        const response = await fetch(`${API_URL}/cancel/${currentTaskId}`, {
            method: 'POST'
        });
        if (!response.ok) throw new Error("Failed to cancel");
    } catch (err) {
        console.error(err);
    } finally {
        cancelBtn.disabled = false;
        cancelBtn.textContent = "Cancel";
    }
});

urlInput.addEventListener('blur', async () => {
    const url = urlInput.value.trim();
    if (!url || !url.includes('youtube.com') && !url.includes('youtu.be')) return;

    try {
        const response = await fetch(`${API_URL}/metadata`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url })
        });

        if (!response.ok) return;

        const data = await response.json();
        previewThumb.src = data.thumbnail;
        previewTitle.textContent = data.title;
        previewUploader.textContent = data.uploader;
        previewCard.classList.remove('hidden');
    } catch (err) {
        console.error("Failed to fetch metadata:", err);
    }
});

function showError(msg) {
    errorBox.textContent = msg;
    errorBox.classList.remove('hidden');
}

function resetUI() {
    errorBox.classList.add('hidden');
    resultContainer.classList.add('hidden');
    progressContainer.classList.add('hidden');
    previewCard.classList.add('hidden');
    progressFill.style.width = '0%';
    progressPercent.textContent = '0%';
    progressSpeed.textContent = '';
    progressEta.textContent = '';
}
