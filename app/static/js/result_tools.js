/**
 * Picturify Result & Batch interactive tools:
 * - Real-time HTML5 Canvas Watermark preview (text, PNG logo, color, scale, opacity, diagonal tile)
 * - Custom Metadata Templates manager (localStorage persistence + JSON import/export)
 * - GPS Fuzz radius circle preview on Leaflet map
 */
(function () {
    const STORAGE_KEY = 'picturify_custom_templates_v1';
    const FORBIDDEN_KEYS = new Set(['__proto__', 'constructor', 'prototype']);
    const MAX_CUSTOM_TEMPLATES = 50;
    const MAX_IMPORT_JSON_BYTES = 256 * 1024;

    function isSafeTemplateName(name) {
        return typeof name === 'string' && name.trim().length > 0 && !FORBIDDEN_KEYS.has(name.trim());
    }

    function loadCustomTemplates() {
        try {
            const raw = localStorage.getItem(STORAGE_KEY);
            if (!raw) return Object.create(null);
            const parsed = JSON.parse(raw);
            if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return Object.create(null);
            const clean = Object.create(null);
            let count = 0;
            for (const [name, tags] of Object.entries(parsed)) {
                if (count >= MAX_CUSTOM_TEMPLATES) break;
                const trimmed = typeof name === 'string' ? name.trim().slice(0, 40) : '';
                if (isSafeTemplateName(trimmed) && Array.isArray(tags)) {
                    const validTags = tags
                        .filter(t => typeof t === 'string' && /^[A-Za-z0-9_]{1,64}$/.test(t.trim()))
                        .map(t => t.trim());
                    if (validTags.length > 0) {
                        clean[trimmed] = Array.from(new Set(validTags)).slice(0, 200);
                        count++;
                    }
                }
            }
            return clean;
        } catch (_e) {
            return Object.create(null);
        }
    }

    function saveCustomTemplates(map) {
        try {
            localStorage.setItem(STORAGE_KEY, JSON.stringify(map));
        } catch (_e) {
            // Ignore storage quota errors
        }
    }

    // ---- Custom Templates UI (Result Page & Batch Page) ----
    function initCustomTemplatesUI() {
        const select = document.getElementById('template-select');
        const customTagsInput = document.getElementById('custom-tags-input');
        const customNameInput = document.getElementById('custom-template-name-input');
        const batchCustomContainer = document.getElementById('batch-custom-templates');

        function renderSelectOptions() {
            const templates = loadCustomTemplates();
            const names = Object.keys(templates);

            if (select) {
                // Remove previous dynamic custom optgroup
                const oldGroup = select.querySelector('optgroup[data-custom="1"]');
                if (oldGroup) oldGroup.remove();

                if (names.length > 0) {
                    const group = document.createElement('optgroup');
                    group.label = 'Custom Templates';
                    group.dataset.custom = '1';
                    names.forEach(name => {
                        const opt = document.createElement('option');
                        opt.value = `__custom__:${name}`;
                        opt.textContent = `${name} (${templates[name].length} tags)`;
                        group.appendChild(opt);
                    });
                    select.appendChild(group);
                }
            }

            // Populate saved custom templates list inside modal
            const savedList = document.getElementById('saved-templates-list');
            if (savedList) {
                savedList.textContent = '';
                if (names.length === 0) {
                    const empty = document.createElement('p');
                    empty.className = 'is-size-7 has-text-grey';
                    empty.textContent = 'No custom templates saved yet.';
                    savedList.appendChild(empty);
                } else {
                    names.forEach(name => {
                        const row = document.createElement('div');
                        row.className = 'is-flex is-justify-content-space-between is-align-items-center mb-2 p-2';
                        row.style.border = '1px solid var(--input-border)';
                        row.style.borderRadius = '0.4rem';

                        const info = document.createElement('div');
                        const title = document.createElement('strong');
                        title.className = 'is-size-7';
                        title.textContent = name;
                        const meta = document.createElement('p');
                        meta.className = 'is-size-7 has-text-grey';
                        meta.textContent = `${templates[name].length} tag(s): ${templates[name].slice(0, 5).join(', ')}${templates[name].length > 5 ? '...' : ''}`;
                        info.appendChild(title);
                        info.appendChild(meta);

                        const delBtn = document.createElement('button');
                        delBtn.type = 'button';
                        delBtn.className = 'button is-small is-danger is-outlined';
                        delBtn.textContent = 'Delete';
                        delBtn.addEventListener('click', () => {
                            const updated = loadCustomTemplates();
                            delete updated[name];
                            saveCustomTemplates(updated);
                            renderSelectOptions();
                        });

                        row.appendChild(info);
                        row.appendChild(delBtn);
                        savedList.appendChild(row);
                    });
                }
            }

            // Also render buttons in Batch Results page if present
            if (batchCustomContainer) {
                batchCustomContainer.textContent = '';
                const csrfInput = document.querySelector('input[name="csrf_token"]');
                const csrfToken = csrfInput ? csrfInput.value : '';
                const batchQuality = document.getElementById('batch-quality');

                names.forEach(name => {
                    const form = document.createElement('form');
                    form.action = '/batch_action';
                    form.method = 'POST';

                    const fields = [
                        ['csrf_token', csrfToken],
                        ['action', 'custom_template'],
                        ['custom_template_name', name],
                        ['custom_tags', JSON.stringify(templates[name])],
                    ];
                    fields.forEach(([k, v]) => {
                        const inp = document.createElement('input');
                        inp.type = 'hidden';
                        inp.name = k;
                        inp.value = v;
                        form.appendChild(inp);
                    });

                    const qInp = document.createElement('input');
                    qInp.type = 'hidden';
                    qInp.name = 'quality';
                    qInp.className = 'batch-quality-input';
                    qInp.value = batchQuality ? batchQuality.value : '100';
                    form.appendChild(qInp);

                    const btn = document.createElement('button');
                    btn.type = 'submit';
                    btn.className = 'button is-primary is-light is-small';
                    btn.textContent = name;
                    form.appendChild(btn);

                    batchCustomContainer.appendChild(form);
                });
            }
        }

        // Wire template form submission on Result page
        const templateForm = document.getElementById('template-form');
        if (templateForm && select) {
            templateForm.addEventListener('submit', () => {
                const val = select.value || '';
                if (val.startsWith('__custom__:')) {
                    const name = val.slice('__custom__:'.length);
                    const templates = loadCustomTemplates();
                    const tags = templates[name] || [];
                    if (customTagsInput) customTagsInput.value = JSON.stringify(tags);
                    if (customNameInput) customNameInput.value = name;
                } else {
                    if (customTagsInput) customTagsInput.value = '';
                    if (customNameInput) customNameInput.value = '';
                }
            });
        }

        // Modal open/close & template creation + JSON import/export
        const modal = document.getElementById('custom-template-modal');
        const openBtn = document.getElementById('open-custom-templates-btn');
        if (modal && openBtn) {
            const closeModal = () => modal.classList.remove('is-active');
            openBtn.addEventListener('click', () => {
                renderSelectOptions();
                modal.classList.add('is-active');
            });
            modal.querySelectorAll('.close-template-modal').forEach(el => {
                el.addEventListener('click', closeModal);
            });

            // Group toggle checkboxes
            modal.querySelectorAll('.group-toggle').forEach(groupCb => {
                groupCb.addEventListener('change', () => {
                    const groupName = groupCb.dataset.group;
                    modal.querySelectorAll('.tpl-tag-cb').forEach(cb => {
                        if (cb.dataset.group === groupName) {
                            cb.checked = groupCb.checked;
                        }
                    });
                });
            });

            const saveBtn = document.getElementById('save-custom-template-btn');
            const nameField = document.getElementById('new-template-name');
            const extraField = document.getElementById('new-template-extra-tags');
            const feedback = document.getElementById('template-modal-feedback');

            function showFeedback(msg, isError) {
                if (!feedback) return;
                feedback.textContent = msg;
                feedback.className = `help mt-2 ${isError ? 'is-danger' : 'is-success'}`;
            }

            if (saveBtn && nameField) {
                saveBtn.addEventListener('click', () => {
                    const name = nameField.value.trim().slice(0, 40);
                    if (!isSafeTemplateName(name)) {
                        showFeedback('Please enter a valid template name.', true);
                        return;
                    }
                    const selected = [];
                    modal.querySelectorAll('.tpl-tag-cb:checked').forEach(cb => {
                        selected.push(cb.value);
                    });
                    if (extraField && extraField.value.trim()) {
                        extraField.value.split(/[,\s]+/).forEach(raw => {
                            const t = raw.trim();
                            if (/^[A-Za-z0-9_]{1,64}$/.test(t)) selected.push(t);
                        });
                    }
                    const unique = Array.from(new Set(selected));
                    if (unique.length === 0) {
                        showFeedback('Select at least one tag to keep.', true);
                        return;
                    }
                    const templates = loadCustomTemplates();
                    templates[name] = unique;
                    saveCustomTemplates(templates);
                    nameField.value = '';
                    if (extraField) extraField.value = '';
                    renderSelectOptions();
                    if (select) select.value = `__custom__:${name}`;
                    showFeedback(`Saved template "${name}" (${unique.length} tags).`, false);
                });
            }

            // Export JSON
            const exportBtn = document.getElementById('export-templates-btn');
            if (exportBtn) {
                exportBtn.addEventListener('click', () => {
                    const templates = loadCustomTemplates();
                    const blob = new Blob(
                        [JSON.stringify({ version: 1, templates }, null, 2)],
                        { type: 'application/json' }
                    );
                    const url = URL.createObjectURL(blob);
                    const a = document.createElement('a');
                    a.href = url;
                    a.download = 'picturify_templates.json';
                    document.body.appendChild(a);
                    a.click();
                    document.body.removeChild(a);
                    URL.revokeObjectURL(url);
                    showFeedback('Exported templates to JSON.', false);
                });
            }

            // Import JSON
            const importInput = document.getElementById('import-templates-input');
            const importBtn = document.getElementById('import-templates-btn');
            if (importBtn && importInput) {
                importBtn.addEventListener('click', () => importInput.click());
                importInput.addEventListener('change', async () => {
                    const file = importInput.files && importInput.files[0];
                    if (!file) return;
                    if (file.size > MAX_IMPORT_JSON_BYTES) {
                        showFeedback('Import failed: JSON file exceeds 256 KB limit.', true);
                        importInput.value = '';
                        return;
                    }
                    try {
                        const text = await file.text();
                        const parsed = JSON.parse(text);
                        const source = (parsed && parsed.templates && typeof parsed.templates === 'object')
                            ? parsed.templates
                            : parsed;
                        if (!source || typeof source !== 'object' || Array.isArray(source)) {
                            throw new Error('Invalid JSON template structure.');
                        }
                        const existing = loadCustomTemplates();
                        let importedCount = 0;
                        for (const [k, v] of Object.entries(source)) {
                            if (Object.keys(existing).length >= MAX_CUSTOM_TEMPLATES) break;
                            const cleanName = typeof k === 'string' ? k.trim().slice(0, 40) : '';
                            if (isSafeTemplateName(cleanName) && Array.isArray(v)) {
                                const validTags = v
                                    .filter(t => typeof t === 'string' && /^[A-Za-z0-9_]{1,64}$/.test(t.trim()))
                                    .map(t => t.trim());
                                if (validTags.length > 0) {
                                    existing[cleanName] = Array.from(new Set(validTags)).slice(0, 200);
                                    importedCount++;
                                }
                            }
                        }
                        if (importedCount === 0) {
                            throw new Error('No valid templates found in JSON file.');
                        }
                        saveCustomTemplates(existing);
                        renderSelectOptions();
                        showFeedback(`Imported ${importedCount} template(s) successfully.`, false);
                    } catch (err) {
                        showFeedback(`Import failed: ${err.message}`, true);
                    } finally {
                        importInput.value = '';
                    }
                });
            }
        }

        renderSelectOptions();
    }

    // ---- Real-Time Canvas Watermark Preview ----
    function initWatermarkPreview() {
        const previewImg = document.getElementById('result-preview-img');
        const canvas = document.getElementById('wm-preview-canvas');
        const textInput = document.getElementById('wm-text');
        const posSelect = document.getElementById('wm-position');
        const opacitySelect = document.getElementById('wm-opacity');
        const colorInput = document.getElementById('wm-color');
        const scaleSelect = document.getElementById('wm-scale');
        const logoInput = document.getElementById('wm-logo');
        const clearLogoBtn = document.getElementById('wm-clear-logo');
        const logoLabel = document.getElementById('wm-logo-name');
        const toggleCb = document.getElementById('wm-live-toggle');

        if (!previewImg || !canvas || !textInput) return;

        let loadedLogo = null;
        const scaleMap = { small: 0.03, medium: 0.048, large: 0.075 };

        function hexToRgb(hex) {
            const m = /^#([0-9a-f]{6})$/i.exec(hex || '');
            if (!m) return [255, 255, 255];
            return [
                parseInt(m[1].slice(0, 2), 16),
                parseInt(m[1].slice(2, 4), 16),
                parseInt(m[1].slice(4, 6), 16),
            ];
        }

        function drawPreview() {
            const enabled = toggleCb ? toggleCb.checked : true;
            const text = (textInput.value || '').trim();
            if (!enabled || (!text && !loadedLogo)) {
                canvas.style.display = 'none';
                return;
            }

            const rect = previewImg.getBoundingClientRect();
            const natW = previewImg.naturalWidth || rect.width;
            const natH = previewImg.naturalHeight || rect.height;
            if (!rect.width || !rect.height || !natW || !natH) return;

            // Compute actual letterboxed image rect inside object-fit: contain container
            const imgAspect = natW / natH;
            const boxAspect = rect.width / rect.height;
            let drawW, drawH, offsetX, offsetY;
            if (imgAspect > boxAspect) {
                drawW = rect.width;
                drawH = rect.width / imgAspect;
                offsetX = 0;
                offsetY = (rect.height - drawH) / 2;
            } else {
                drawH = rect.height;
                drawW = rect.height * imgAspect;
                offsetX = (rect.width - drawW) / 2;
                offsetY = 0;
            }

            const dpr = Math.min(window.devicePixelRatio || 1, 2);
            const cw = Math.max(1, Math.round(drawW));
            const ch = Math.max(1, Math.round(drawH));
            canvas.width = Math.round(cw * dpr);
            canvas.height = Math.round(ch * dpr);
            canvas.style.left = `${offsetX}px`;
            canvas.style.top = `${offsetY}px`;
            canvas.style.width = `${drawW}px`;
            canvas.style.height = `${drawH}px`;
            canvas.style.display = 'block';

            const ctx = canvas.getContext('2d');
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            ctx.clearRect(0, 0, cw, ch);

            const opacity = parseFloat(opacitySelect ? opacitySelect.value : '0.5') || 0.5;
            const position = posSelect ? posSelect.value : 'bottom-right';
            const scaleRatio = scaleMap[scaleSelect ? scaleSelect.value : 'medium'] || 0.048;
            const [r, g, b] = hexToRgb(colorInput ? colorInput.value : '#ffffff');
            const lum = 0.299 * r + 0.587 * g + 0.114 * b;
            const shadowColor = lum >= 128 ? `rgba(0,0,0,${opacity * 0.55})` : `rgba(255,255,255,${opacity * 0.55})`;

            const minDim = Math.min(cw, ch);
            let fontSize = Math.max(10, Math.round(minDim * scaleRatio));
            ctx.font = `700 ${fontSize}px Inter, sans-serif`;

            let textW = text ? ctx.measureText(text).width : 0;
            if (text && textW > cw * 0.88) {
                fontSize = Math.max(9, Math.floor(fontSize * ((cw * 0.88) / textW)));
                ctx.font = `700 ${fontSize}px Inter, sans-serif`;
                textW = ctx.measureText(text).width;
            }
            const textH = text ? fontSize : 0;

            let logoW = 0, logoH = 0;
            if (loadedLogo) {
                const targetH = Math.max(16, Math.round(minDim * scaleRatio * 2.4));
                const ratio = Math.min(targetH / loadedLogo.height, (cw * 0.4) / loadedLogo.width);
                logoW = Math.max(1, Math.round(loadedLogo.width * ratio));
                logoH = Math.max(1, Math.round(loadedLogo.height * ratio));
            }

            const gap = (loadedLogo && text) ? Math.max(4, Math.round(Math.min(logoH, textH) * 0.25)) : 0;
            const stampW = logoW + gap + textW;
            const stampH = Math.max(logoH, textH);

            function renderStampAt(x, y) {
                if (loadedLogo) {
                    ctx.save();
                    ctx.globalAlpha = opacity;
                    ctx.drawImage(loadedLogo, x, y + (stampH - logoH) / 2, logoW, logoH);
                    ctx.restore();
                }
                if (text) {
                    const tx = x + logoW + gap;
                    const ty = y + (stampH + textH * 0.72) / 2;
                    const sh = Math.max(1, Math.round(fontSize / 20));
                    ctx.fillStyle = shadowColor;
                    ctx.fillText(text, tx + sh, ty + sh);
                    ctx.fillStyle = `rgba(${r},${g},${b},${opacity})`;
                    ctx.fillText(text, tx, ty);
                }
            }

            if (position === 'tile') {
                const stepX = Math.max(stampW + cw * 0.1, stampW * 1.5, cw / 8);
                const stepY = Math.max(stampH + ch * 0.12, stampH * 2.5, ch / 8);
                ctx.save();
                ctx.translate(cw / 2, ch / 2);
                ctx.rotate(-Math.PI / 6);
                const diag = Math.hypot(cw, ch);
                let row = 0;
                for (let y = -diag / 2; y < diag / 2; y += stepY) {
                    const shift = (row % 2 === 1) ? stepX / 2 : 0;
                    for (let x = -diag / 2 - shift; x < diag / 2; x += stepX) {
                        renderStampAt(x, y);
                    }
                    row++;
                }
                ctx.restore();
                return;
            }

            const pad = Math.max(6, Math.round(minDim * 0.025));
            let x = pad, y = pad;
            if (position === 'center') {
                x = (cw - stampW) / 2;
                y = (ch - stampH) / 2;
            } else if (position === 'bottom-right') {
                x = cw - stampW - pad;
                y = ch - stampH - pad;
            } else if (position === 'bottom-left') {
                x = pad;
                y = ch - stampH - pad;
            } else if (position === 'top-right') {
                x = cw - stampW - pad;
                y = pad;
            }
            renderStampAt(x, y);
        }

        [textInput, posSelect, opacitySelect, colorInput, scaleSelect, toggleCb].forEach(el => {
            if (!el) return;
            el.addEventListener('input', drawPreview);
            el.addEventListener('change', drawPreview);
        });

        if (logoInput) {
            logoInput.addEventListener('change', () => {
                const file = logoInput.files && logoInput.files[0];
                if (!file) {
                    loadedLogo = null;
                    if (logoLabel) logoLabel.textContent = 'Optional logo...';
                    if (clearLogoBtn) clearLogoBtn.classList.add('is-hidden');
                    drawPreview();
                    return;
                }
                if (file.size > 5 * 1024 * 1024) {
                    logoInput.value = '';
                    loadedLogo = null;
                    if (logoLabel) logoLabel.textContent = 'Max logo size is 5 MB';
                    if (clearLogoBtn) clearLogoBtn.classList.add('is-hidden');
                    drawPreview();
                    return;
                }
                if (logoLabel) logoLabel.textContent = file.name;
                if (clearLogoBtn) clearLogoBtn.classList.remove('is-hidden');
                const reader = new FileReader();
                reader.onload = (ev) => {
                    const img = new Image();
                    img.onload = () => {
                        loadedLogo = img;
                        drawPreview();
                    };
                    img.src = ev.target.result;
                };
                reader.readAsDataURL(file);
            });
        }

        if (clearLogoBtn && logoInput) {
            clearLogoBtn.addEventListener('click', () => {
                logoInput.value = '';
                loadedLogo = null;
                if (logoLabel) logoLabel.textContent = 'Optional logo...';
                clearLogoBtn.classList.add('is-hidden');
                drawPreview();
            });
        }

        const wmDetails = textInput.closest('details');
        if (wmDetails) {
            wmDetails.addEventListener('toggle', () => {
                if (wmDetails.open) drawPreview();
            });
        }

        previewImg.addEventListener('load', drawPreview);
        window.addEventListener('resize', drawPreview);
        if (previewImg.complete) drawPreview();
    }

    // ---- Instant Metadata Table Filter ----
    function initTagFilter() {
        const filterInput = document.getElementById('metadata-filter-input');
        const tbody = document.getElementById('metadata-table-body');
        if (!filterInput || !tbody) return;

        filterInput.addEventListener('input', () => {
            const q = filterInput.value.trim().toLowerCase();
            tbody.querySelectorAll('tr').forEach(row => {
                const text = row.textContent.toLowerCase();
                row.style.display = (!q || text.includes(q)) ? '' : 'none';
            });
        });
    }

    document.addEventListener('DOMContentLoaded', () => {
        initCustomTemplatesUI();
        initWatermarkPreview();
        initTagFilter();
    });
})();
