document.addEventListener('DOMContentLoaded', () => {
    // ---- Navbar Burger Logic ----
    const navbarBurgers = Array.prototype.slice.call(document.querySelectorAll('.navbar-burger'), 0);
    navbarBurgers.forEach(el => {
        el.addEventListener('click', () => {
            const target = el.dataset.target;
            const $target = document.getElementById(target);
            el.classList.toggle('is-active');
            if ($target) $target.classList.toggle('is-active');
        });
    });

    // ---- Drag & Drop + File Preview Logic for Index Page ----
    const uploadArea = document.querySelector('.upload-area');
    const fileInput = document.getElementById('file-upload');
    const fileListDiv = document.getElementById('file-list');
    const fileItemsDiv = document.getElementById('file-items');
    const errorDisplay = document.getElementById('upload-error');

    if (uploadArea && fileInput) {
        const maxFiles = parseInt(uploadArea.dataset.maxFiles || '10', 10) || 10;

        function updateFileList(files) {
            if (errorDisplay) errorDisplay.classList.add('is-hidden');
            if (fileItemsDiv) fileItemsDiv.textContent = '';

            if (!files || files.length === 0) {
                if (fileListDiv) fileListDiv.style.display = 'none';
                return;
            }

            if (files.length > maxFiles) {
                if (errorDisplay) {
                    errorDisplay.textContent = `Too many files! Max limit is ${maxFiles}.`;
                    errorDisplay.classList.remove('is-hidden');
                }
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
                    nameSpan.textContent = file.name;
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
                    // Fallback for browsers disallowing direct FileList assignment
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

            fieldDiv.innerHTML = `
                <div class="control">
                    <input class="input is-small tag-key" type="text" list="tag-suggestions" placeholder="Tag Name (e.g. Model)">
                </div>
                <div class="control is-expanded">
                    <input class="input is-small tag-value" type="text" placeholder="Value">
                </div>
                <div class="control">
                    <button class="button is-small is-danger is-outlined delete-row" type="button" aria-label="Remove field">
                        <i class="fas fa-times"></i>
                    </button>
                </div>
            `;

            container.appendChild(fieldDiv);

            const keyInput = fieldDiv.querySelector('.tag-key');
            const valueInput = fieldDiv.querySelector('.tag-value');
            const deleteBtn = fieldDiv.querySelector('.delete-row');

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
