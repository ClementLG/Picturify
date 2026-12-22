document.addEventListener('DOMContentLoaded', () => {
    // ---- Navbar Burger Logic ----
    const navbarBurgers = Array.prototype.slice.call(document.querySelectorAll('.navbar-burger'), 0);
    navbarBurgers.forEach(el => {
        el.addEventListener('click', () => {
            const target = el.dataset.target;
            const $target = document.getElementById(target);
            const isActive = el.classList.toggle('is-active');
            el.setAttribute('aria-expanded', isActive ? 'true' : 'false');
            if ($target) $target.classList.toggle('is-active');
        });
    });

    // ---- Drag & Drop + Chunked Resumable Upload Logic for Index Page ----
    const uploadForm = document.getElementById('upload-form');
    const uploadArea = document.querySelector('.upload-area');
    const fileInput = document.getElementById('file-upload');
    const fileListDiv = document.getElementById('file-list');
    const fileItemsDiv = document.getElementById('file-items');
    const errorDisplay = document.getElementById('upload-error');
    const progressBox = document.getElementById('upload-progress-box');
    const progressBar = document.getElementById('upload-progress-bar');
    const progressLabel = document.getElementById('upload-progress-label');
    const cancelBtn = document.getElementById('upload-cancel-btn');
    const submitBtn = document.getElementById('upload-submit-btn');

    function formatBytes(bytes) {
        if (bytes < 1024) return `${bytes} B`;
        if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
        return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    }

    function randomHex32() {
        const arr = new Uint8Array(16);
        crypto.getRandomValues(arr);
        return Array.from(arr, b => b.toString(16).padStart(2, '0')).join('');
    }

    function sleep(ms, signal) {
        return new Promise((resolve, reject) => {
            if (signal && signal.aborted) {
                reject(new DOMException('Aborted', 'AbortError'));
                return;
            }
            const timer = setTimeout(resolve, ms);
            if (signal) {
                signal.addEventListener('abort', () => {
                    clearTimeout(timer);
                    reject(new DOMException('Aborted', 'AbortError'));
                }, { once: true });
            }
        });
    }

    if (uploadArea && fileInput) {
        const maxFiles = parseInt(uploadArea.dataset.maxFiles || '10', 10) || 10;

        function showError(msg) {
            if (errorDisplay) {
                errorDisplay.textContent = msg;
                errorDisplay.classList.remove('is-hidden');
            }
        }

        function clearError() {
            if (errorDisplay) errorDisplay.classList.add('is-hidden');
        }

        function updateFileList(files) {
            clearError();
            if (fileItemsDiv) fileItemsDiv.textContent = '';

            if (!files || files.length === 0) {
                if (fileListDiv) fileListDiv.style.display = 'none';
                return;
            }

            if (files.length > maxFiles) {
                showError(`Too many files! Max limit is ${maxFiles}.`);
                fileInput.value = '';
                if (fileListDiv) fileListDiv.style.display = 'none';
                return;
            }

            if (fileListDiv && fileItemsDiv) {
                fileListDiv.style.display = 'block';
                Array.from(files).forEach(file => {
                    const row = document.createElement('p');
                    row.className = 'is-flex is-align-items-center mb-1';
                    row.style.fontSize = '0.9rem';

                    const iconSpan = document.createElement('span');
                    iconSpan.className = 'icon is-small has-text-info mr-2';
                    const icon = document.createElement('i');
                    icon.className = 'fas fa-image';
                    iconSpan.appendChild(icon);

                    const nameSpan = document.createElement('span');
                    nameSpan.textContent = `${file.name} (${formatBytes(file.size)})`;
                    nameSpan.style.whiteSpace = 'nowrap';
                    nameSpan.style.overflow = 'hidden';
                    nameSpan.style.textOverflow = 'ellipsis';

                    row.appendChild(iconSpan);
                    row.appendChild(nameSpan);
                    fileItemsDiv.appendChild(row);
                });
            }
        }

        function preventDefaults(e) {
            e.preventDefault();
            e.stopPropagation();
        }

        ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(eventName => {
            uploadArea.addEventListener(eventName, preventDefaults, false);
        });

        ['dragenter', 'dragover'].forEach(eventName => {
            uploadArea.addEventListener(eventName, () => uploadArea.classList.add('drag-over'), false);
        });

        ['dragleave', 'drop'].forEach(eventName => {
            uploadArea.addEventListener(eventName, () => uploadArea.classList.remove('drag-over'), false);
        });

        uploadArea.addEventListener('drop', (e) => {
            const files = e.dataTransfer ? e.dataTransfer.files : null;
            if (files && files.length > 0) {
                try {
                    fileInput.files = files;
                } catch (_err) {
                    const dt = new DataTransfer();
                    Array.from(files).forEach(f => dt.items.add(f));
                    fileInput.files = dt.files;
                }
                updateFileList(fileInput.files);
            }
        }, false);

        fileInput.addEventListener('change', () => {
            updateFileList(fileInput.files);
        });

        // ---- Chunked Upload with Auto-Retry & Progress Bar ----
        if (uploadForm && window.fetch && window.FormData) {
            let currentAbortController = null;
            let activeUploadToken = null;

            function setUploadingState(isUploading) {
                if (submitBtn) {
                    submitBtn.disabled = isUploading;
                    submitBtn.classList.toggle('is-loading', isUploading);
                }
                fileInput.disabled = isUploading;
                if (progressBox) {
                    progressBox.classList.toggle('is-hidden', !isUploading);
                }
            }

            async function sendChunkWithRetry(formData, csrfToken, signal, onRetry) {
                const maxAttempts = 4;
                let lastErr = null;

                for (let attempt = 1; attempt <= maxAttempts; attempt++) {
                    try {
                        const resp = await fetch('/upload/chunk', {
                            method: 'POST',
                            headers: { 'X-CSRFToken': csrfToken },
                            body: formData,
                            signal,
                        });

                        // Retry only on transient server/gateway errors
                        if (resp.status >= 500 && attempt < maxAttempts) {
                            throw new Error(`Server error (${resp.status})`);
                        }

                        const data = await resp.json().catch(() => ({}));
                        return { ok: resp.ok, status: resp.status, data };
                    } catch (err) {
                        if (err.name === 'AbortError') throw err;
                        lastErr = err;
                        if (attempt < maxAttempts) {
                            const delayMs = 1000 * Math.pow(2, attempt - 1);
                            if (onRetry) onRetry(attempt, maxAttempts - 1);
                            await sleep(delayMs, signal);
                        }
                    }
                }
                throw lastErr || new Error('Network error while uploading chunk.');
            }

            if (cancelBtn) {
                cancelBtn.addEventListener('click', () => {
                    if (currentAbortController) {
                        currentAbortController.abort();
                    }
                });
            }

            uploadForm.addEventListener('submit', async (e) => {
                const files = fileInput.files ? Array.from(fileInput.files) : [];
                if (files.length === 0) {
                    e.preventDefault();
                    showError('Please select at least one image.');
                    return;
                }
                if (files.length > maxFiles) {
                    e.preventDefault();
                    showError(`Too many files! Max limit is ${maxFiles}.`);
                    return;
                }

                e.preventDefault();
                clearError();

                const csrfInput = uploadForm.querySelector('input[name="csrf_token"]');
                const csrfToken = csrfInput ? csrfInput.value : '';
                const totalBytes = files.reduce((sum, f) => sum + f.size, 0);
                let uploadedBytes = 0;

                currentAbortController = new AbortController();
                const { signal } = currentAbortController;
                activeUploadToken = null;

                setUploadingState(true);
                if (progressBar) progressBar.value = 0;
                if (progressLabel) progressLabel.textContent = 'Initializing upload...';

                try {
                    // 1. Initialize upload session
                    const initResp = await fetch('/upload/init', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            'X-CSRFToken': csrfToken,
                        },
                        body: JSON.stringify({ file_count: files.length }),
                        signal,
                    });
                    const initData = await initResp.json().catch(() => ({}));
                    if (!initResp.ok) {
                        throw new Error(initData.error || 'Could not start upload.');
                    }

                    const uploadToken = initData.upload_token;
                    const chunkSize = initData.chunk_size || (2 * 1024 * 1024);
                    const maxFileSize = initData.max_file_size || (150 * 1024 * 1024);
                    activeUploadToken = uploadToken;

                    // 2. Upload each file in resilient chunks
                    for (let fileIdx = 0; fileIdx < files.length; fileIdx++) {
                        const file = files[fileIdx];
                        if (file.size > maxFileSize) {
                            throw new Error(`${file.name} exceeds the maximum file size (${formatBytes(maxFileSize)}).`);
                        }

                        const fileId = randomHex32();
                        const totalChunks = Math.max(1, Math.ceil(file.size / chunkSize));

                        for (let chunkIdx = 0; chunkIdx < totalChunks; chunkIdx++) {
                            const start = chunkIdx * chunkSize;
                            const end = Math.min(file.size, start + chunkSize);
                            const blob = file.slice(start, end);

                            const fd = new FormData();
                            fd.append('upload_token', uploadToken);
                            fd.append('file_id', fileId);
                            fd.append('filename', file.name);
                            fd.append('chunk_index', String(chunkIdx));
                            fd.append('total_chunks', String(totalChunks));
                            fd.append('chunk_size', String(chunkSize));
                            fd.append('chunk', blob, 'chunk.bin');

                            const pctBefore = totalBytes > 0 ? Math.round((uploadedBytes / totalBytes) * 100) : 0;
                            if (progressLabel) {
                                progressLabel.textContent =
                                    `Uploading ${file.name} (${fileIdx + 1}/${files.length}) — ${pctBefore}% (${formatBytes(uploadedBytes)} / ${formatBytes(totalBytes)})`;
                            }

                            const res = await sendChunkWithRetry(fd, csrfToken, signal, (attempt, maxRetries) => {
                                if (progressLabel) {
                                    progressLabel.textContent =
                                        `Slow/unstable connection — retrying ${file.name} (${attempt}/${maxRetries})...`;
                                }
                            });

                            if (!res.ok) {
                                // If a single file in a multi-file upload is invalid, continue with the others
                                if (res.data && res.data.status === 'file_skipped' && files.length > 1) {
                                    break;
                                }
                                throw new Error((res.data && res.data.error) || `Upload failed for ${file.name}.`);
                            }

                            uploadedBytes += (end - start);
                            const pct = totalBytes > 0 ? Math.min(99, Math.round((uploadedBytes / totalBytes) * 100)) : 99;
                            if (progressBar) progressBar.value = pct;
                            if (progressLabel) {
                                progressLabel.textContent =
                                    `Uploading ${file.name} (${fileIdx + 1}/${files.length}) — ${pct}% (${formatBytes(uploadedBytes)} / ${formatBytes(totalBytes)})`;
                            }
                        }
                    }

                    // 3. Complete upload and redirect
                    if (progressLabel) progressLabel.textContent = 'Finalizing...';
                    if (progressBar) progressBar.value = 100;

                    const doneResp = await fetch('/upload/complete', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            'X-CSRFToken': csrfToken,
                        },
                        body: JSON.stringify({ upload_token: uploadToken }),
                        signal,
                    });
                    const doneData = await doneResp.json().catch(() => ({}));
                    if (!doneResp.ok || !doneData.redirect) {
                        throw new Error(doneData.error || 'Could not complete upload.');
                    }

                    activeUploadToken = null;
                    window.location.href = doneData.redirect;
                } catch (err) {
                    if (activeUploadToken) {
                        fetch('/upload/abort', {
                            method: 'POST',
                            headers: {
                                'Content-Type': 'application/json',
                                'X-CSRFToken': csrfToken,
                            },
                            body: JSON.stringify({ upload_token: activeUploadToken }),
                        }).catch(() => {});
                        activeUploadToken = null;
                    }
                    setUploadingState(false);
                    if (err.name === 'AbortError') {
                        showError('Upload cancelled.');
                    } else {
                        showError(err.message || 'Upload failed. Please try again.');
                    }
                } finally {
                    currentAbortController = null;
                }
            });
        }
    }

    // ---- Notification Dismissal ----
    (document.querySelectorAll('.notification .delete') || []).forEach($delete => {
        const $notification = $delete.parentNode;
        $delete.addEventListener('click', () => {
            $notification.remove();
        });
    });

    // ---- Dynamic Custom EXIF Fields Logic ----
    const addBtn = document.getElementById('add-field-btn');
    const container = document.getElementById('custom-fields-container');
    const reservedFieldNames = new Set(['csrf_token', 'clear_gps']);

    if (addBtn && container) {
        addBtn.addEventListener('click', () => {
            const fieldDiv = document.createElement('div');
            fieldDiv.className = 'field has-addons mb-2';

            const keyCtrl = document.createElement('div');
            keyCtrl.className = 'control';
            const keyInput = document.createElement('input');
            keyInput.className = 'input is-small tag-key';
            keyInput.type = 'text';
            keyInput.setAttribute('list', 'tag-suggestions');
            keyInput.placeholder = 'Tag Name (e.g. Model)';
            keyInput.setAttribute('aria-label', 'EXIF tag name');
            keyCtrl.appendChild(keyInput);

            const valCtrl = document.createElement('div');
            valCtrl.className = 'control is-expanded';
            const valueInput = document.createElement('input');
            valueInput.className = 'input is-small tag-value';
            valueInput.type = 'text';
            valueInput.placeholder = 'Value';
            valueInput.setAttribute('aria-label', 'EXIF tag value');
            valCtrl.appendChild(valueInput);

            const delCtrl = document.createElement('div');
            delCtrl.className = 'control';
            const deleteBtn = document.createElement('button');
            deleteBtn.className = 'button is-small is-danger is-outlined delete-row';
            deleteBtn.type = 'button';
            deleteBtn.setAttribute('aria-label', 'Remove field');
            const delIcon = document.createElement('i');
            delIcon.className = 'fas fa-times';
            delIcon.setAttribute('aria-hidden', 'true');
            deleteBtn.appendChild(delIcon);
            delCtrl.appendChild(deleteBtn);

            fieldDiv.appendChild(keyCtrl);
            fieldDiv.appendChild(valCtrl);
            fieldDiv.appendChild(delCtrl);
            container.appendChild(fieldDiv);

            const updateName = () => {
                const key = keyInput.value.trim();
                if (key && !reservedFieldNames.has(key)) {
                    valueInput.name = key;
                } else {
                    valueInput.removeAttribute('name');
                }
            };

            keyInput.addEventListener('input', updateName);
            keyInput.addEventListener('change', updateName);

            deleteBtn.addEventListener('click', () => {
                fieldDiv.remove();
            });
        });
    }
});
