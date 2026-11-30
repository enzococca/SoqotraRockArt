/* Soqotra Rock Art – Tracing editor
 *
 * Built on Fabric.js v5. Loads a record image as canvas background, lets the
 * user draw with pencil / line / rectangle / polygon, set per-region tags
 * and global tags, calibrate a pixel→cm scale, then ships everything to the
 * Flask save endpoint as a single JSON payload (composite PNG + overlay PNG
 * + fabric JSON + tags + regions).
 */
(function () {
    const cfgEl = document.getElementById('bgImageUrl');
    const BG_URL = cfgEl.dataset.url;
    const SAVE_URL = cfgEl.dataset.saveUrl;
    const TAGS_API = cfgEl.dataset.tagsApi;
    const EXISTING_JSON = cfgEl.dataset.existingJson ? JSON.parse(cfgEl.dataset.existingJson) : null;
    const EXISTING_TAGS = JSON.parse(cfgEl.dataset.existingTags || '[]');
    const EXISTING_REGIONS = JSON.parse(cfgEl.dataset.existingRegions || '[]');
    const EXISTING_SCALE = parseFloat(cfgEl.dataset.existingScale) || null;

    // ---------- canvas init ----------
    const canvas = new fabric.Canvas('traceCanvas', {
        isDrawingMode: true,
        selection: true,
    });
    const brush = canvas.freeDrawingBrush;
    brush.color = '#ff0000';
    brush.width = 3;

    // History (undo/redo) — snapshot-based
    const history = { stack: [], pos: -1, max: 80, suspended: false };
    function snapshot() {
        if (history.suspended) return;
        const json = JSON.stringify(canvas.toJSON(['regionTag', 'regionType', 'isMeasureLine']));
        history.stack = history.stack.slice(0, history.pos + 1);
        history.stack.push(json);
        if (history.stack.length > history.max) history.stack.shift();
        history.pos = history.stack.length - 1;
    }
    function loadSnapshot(json) {
        history.suspended = true;
        canvas.loadFromJSON(json, () => {
            canvas.renderAll();
            history.suspended = false;
        });
    }
    canvas.on('object:added', snapshot);
    canvas.on('object:modified', snapshot);
    canvas.on('object:removed', snapshot);

    document.getElementById('undoBtn').onclick = () => {
        if (history.pos > 0) { history.pos--; loadSnapshot(history.stack[history.pos]); }
    };
    document.getElementById('redoBtn').onclick = () => {
        if (history.pos < history.stack.length - 1) { history.pos++; loadSnapshot(history.stack[history.pos]); }
    };
    document.getElementById('deleteBtn').onclick = () => {
        const objs = canvas.getActiveObjects();
        objs.forEach(o => canvas.remove(o));
        canvas.discardActiveObject();
        canvas.requestRenderAll();
    };
    document.getElementById('clearBtn').onclick = () => {
        if (!confirm('Remove all drawing? (background image kept)')) return;
        canvas.getObjects().slice().forEach(o => canvas.remove(o));
        canvas.requestRenderAll();
    };

    // ---------- background image ----------
    fabric.Image.fromURL(BG_URL, (img) => {
        const maxW = Math.min(window.innerWidth - 360, 1600);
        const maxH = window.innerHeight - 200;
        const scale = Math.min(maxW / img.width, maxH / img.height, 1);
        const dispW = Math.round(img.width * scale);
        const dispH = Math.round(img.height * scale);
        canvas.setWidth(dispW);
        canvas.setHeight(dispH);
        img.set({
            scaleX: scale, scaleY: scale,
            originX: 'left', originY: 'top',
            selectable: false, evented: false,
        });
        canvas.setBackgroundImage(img, () => {
            canvas.renderAll();
            // Restore previous tracing if editing
            if (EXISTING_JSON) {
                history.suspended = true;
                canvas.loadFromJSON(EXISTING_JSON, () => {
                    // Make sure background isn't replaced
                    canvas.setBackgroundImage(img, canvas.renderAll.bind(canvas));
                    history.suspended = false;
                    snapshot();
                });
            } else {
                snapshot();
            }
        });
    }, { crossOrigin: 'anonymous' });

    // ---------- tools ----------
    const toolBtns = ['toolPencil', 'toolLine', 'toolRect', 'toolPolygon', 'toolSelect'];
    function setActive(id) {
        toolBtns.forEach(b => document.getElementById(b).classList.toggle('active', b === id));
    }

    let currentTool = 'pencil';
    function setTool(name) {
        currentTool = name;
        canvas.isDrawingMode = (name === 'pencil');
        canvas.selection = (name === 'select');
        canvas.defaultCursor = (name === 'select') ? 'default' : 'crosshair';
        canvas.discardActiveObject();
        canvas.requestRenderAll();
    }
    document.getElementById('toolPencil').onclick   = () => { setActive('toolPencil');   setTool('pencil'); };
    document.getElementById('toolLine').onclick     = () => { setActive('toolLine');     setTool('line'); };
    document.getElementById('toolRect').onclick     = () => { setActive('toolRect');     setTool('rect'); };
    document.getElementById('toolPolygon').onclick  = () => { setActive('toolPolygon');  setTool('polygon'); polygonReset(); };
    document.getElementById('toolSelect').onclick   = () => { setActive('toolSelect');   setTool('select'); };

    // Color & thickness
    const colorPicker = document.getElementById('colorPicker');
    const thicknessRange = document.getElementById('thicknessRange');
    const thicknessValue = document.getElementById('thicknessValue');
    colorPicker.addEventListener('input', () => {
        brush.color = colorPicker.value;
    });
    thicknessRange.addEventListener('input', () => {
        thicknessValue.textContent = thicknessRange.value;
        brush.width = parseInt(thicknessRange.value, 10);
    });

    // ---------- shape drawing (line / rect) ----------
    let drawing = null;
    let startX = 0, startY = 0;

    canvas.on('mouse:down', (opt) => {
        if (!['line', 'rect'].includes(currentTool)) return;
        const p = canvas.getPointer(opt.e);
        startX = p.x; startY = p.y;
        if (currentTool === 'line') {
            drawing = new fabric.Line([startX, startY, startX, startY], {
                stroke: colorPicker.value,
                strokeWidth: parseInt(thicknessRange.value, 10),
                selectable: true,
            });
        } else {
            drawing = new fabric.Rect({
                left: startX, top: startY,
                width: 0, height: 0,
                fill: 'transparent',
                stroke: colorPicker.value,
                strokeWidth: parseInt(thicknessRange.value, 10),
                selectable: true,
            });
        }
        canvas.add(drawing);
    });
    canvas.on('mouse:move', (opt) => {
        if (!drawing) return;
        const p = canvas.getPointer(opt.e);
        if (currentTool === 'line') {
            drawing.set({ x2: p.x, y2: p.y });
        } else {
            drawing.set({
                width: Math.abs(p.x - startX),
                height: Math.abs(p.y - startY),
                left: Math.min(startX, p.x),
                top: Math.min(startY, p.y),
            });
        }
        canvas.requestRenderAll();
    });
    canvas.on('mouse:up', () => {
        if (drawing) {
            // If line is too short, drop it
            if (currentTool === 'line') {
                const dx = drawing.x2 - drawing.x1, dy = drawing.y2 - drawing.y1;
                if (Math.hypot(dx, dy) < 4) { canvas.remove(drawing); }
                else if (pendingScaleLine) {
                    capturePendingScaleLine(drawing);
                } else {
                    annotateLineLength(drawing);
                }
            } else if (drawing.width < 4 || drawing.height < 4) {
                canvas.remove(drawing);
            }
            drawing = null;
            canvas.requestRenderAll();
        }
    });

    // ---------- polygon ----------
    let polygonPoints = [];
    let polygonGuide = null;
    function polygonReset() {
        polygonPoints = [];
        if (polygonGuide) { canvas.remove(polygonGuide); polygonGuide = null; }
    }
    canvas.on('mouse:down', (opt) => {
        if (currentTool !== 'polygon') return;
        const p = canvas.getPointer(opt.e);
        polygonPoints.push({ x: p.x, y: p.y });
        if (polygonGuide) canvas.remove(polygonGuide);
        polygonGuide = new fabric.Polyline(polygonPoints.slice(), {
            stroke: colorPicker.value,
            strokeWidth: parseInt(thicknessRange.value, 10),
            fill: '',
            selectable: false, evented: false,
        });
        canvas.add(polygonGuide);
        canvas.requestRenderAll();
    });
    canvas.on('mouse:dblclick', () => {
        if (currentTool !== 'polygon' || polygonPoints.length < 3) return;
        const pts = polygonPoints.slice();
        const poly = new fabric.Polygon(pts, {
            fill: 'rgba(255,0,0,0.05)',
            stroke: colorPicker.value,
            strokeWidth: parseInt(thicknessRange.value, 10),
            selectable: true,
        });
        canvas.remove(polygonGuide);
        polygonGuide = null;
        polygonPoints = [];
        canvas.add(poly);
    });

    // ---------- measurement annotation ----------
    let scalePxPerCm = EXISTING_SCALE;
    function refreshScaleStatus() {
        const el = document.getElementById('scaleStatus');
        el.textContent = scalePxPerCm
            ? `scale: ${scalePxPerCm.toFixed(2)} px/cm`
            : 'scale: not set';
    }
    refreshScaleStatus();

    function annotateLineLength(line) {
        const dx = line.x2 - line.x1, dy = line.y2 - line.y1;
        const lenPx = Math.hypot(dx, dy);
        let txt = `${lenPx.toFixed(0)} px`;
        if (scalePxPerCm) txt += `  •  ${(lenPx / scalePxPerCm).toFixed(2)} cm`;
        const label = new fabric.Text(txt, {
            left: (line.x1 + line.x2) / 2,
            top: (line.y1 + line.y2) / 2 - 14,
            fontSize: 14,
            fill: line.stroke,
            backgroundColor: 'rgba(255,255,255,0.7)',
            selectable: true,
            isMeasureLine: true,
        });
        canvas.add(label);
    }

    // Set-scale flow
    let pendingScaleLine = false;
    document.getElementById('setScaleBtn').onclick = () => {
        alert('Switch to the Line tool, draw a line of known length, then enter the real distance in cm in the next prompt.');
        setActive('toolLine'); setTool('line');
        pendingScaleLine = true;
    };
    function capturePendingScaleLine(line) {
        const dx = line.x2 - line.x1, dy = line.y2 - line.y1;
        const lenPx = Math.hypot(dx, dy);
        const cm = parseFloat(prompt(`Drawn line is ${lenPx.toFixed(1)} px. Enter the real-world length in cm:`));
        pendingScaleLine = false;
        if (!isFinite(cm) || cm <= 0) {
            alert('Invalid value, scale unchanged.');
            return;
        }
        scalePxPerCm = lenPx / cm;
        refreshScaleStatus();
        annotateLineLength(line);
    }

    // ---------- region tagging ----------
    function refreshRegionList() {
        const list = document.getElementById('regionList');
        const regions = canvas.getObjects().filter(o => o.regionTag);
        document.getElementById('regionsCount').textContent = regions.length;
        if (!regions.length) {
            list.innerHTML = '<p class="text-muted small mb-0">Draw a rectangle/polygon then click <em>Tag region</em>.</p>';
            return;
        }
        list.innerHTML = '';
        regions.forEach((r, idx) => {
            const div = document.createElement('div');
            div.className = 'd-flex justify-content-between align-items-center mb-1';
            const pill = document.createElement('span');
            pill.className = 'tag-pill';
            pill.textContent = r.regionTag;
            pill.onclick = () => { canvas.setActiveObject(r); canvas.requestRenderAll(); };
            const remove = document.createElement('button');
            remove.className = 'btn btn-sm btn-link text-danger p-0';
            remove.innerHTML = '<i class="bi bi-x"></i>';
            remove.onclick = () => { canvas.remove(r); refreshRegionList(); };
            div.appendChild(pill);
            div.appendChild(remove);
            list.appendChild(div);
        });
    }
    canvas.on('object:added', refreshRegionList);
    canvas.on('object:removed', refreshRegionList);
    canvas.on('object:modified', refreshRegionList);

    document.getElementById('tagRegionBtn').onclick = () => {
        const obj = canvas.getActiveObject();
        if (!obj) {
            alert('Select a shape first.');
            return;
        }
        const tag = prompt('Tag for this region:', obj.regionTag || '');
        if (tag === null) return;
        if (tag.trim() === '') {
            delete obj.regionTag;
            delete obj.regionType;
        } else {
            obj.regionTag = tag.trim();
            obj.regionType = obj.type;
        }
        refreshRegionList();
    };

    // ---------- global tags (chip input) ----------
    const globalTags = new Set(EXISTING_TAGS);
    function renderGlobalTags() {
        const c = document.getElementById('globalTagsContainer');
        c.innerHTML = '';
        globalTags.forEach(t => {
            const pill = document.createElement('span');
            pill.className = 'tag-pill';
            pill.textContent = t;
            const x = document.createElement('span');
            x.className = 'remove'; x.textContent = '×';
            x.onclick = () => { globalTags.delete(t); renderGlobalTags(); };
            pill.appendChild(x);
            c.appendChild(pill);
        });
    }
    renderGlobalTags();

    document.getElementById('globalTagInput').addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            const v = e.target.value.trim();
            if (v) { globalTags.add(v); e.target.value = ''; renderGlobalTags(); }
        }
    });

    // Autocomplete suggestions (datalist)
    fetch(TAGS_API).then(r => r.json()).then(tags => {
        const dl = document.getElementById('tagSuggestions');
        tags.forEach(t => {
            const opt = document.createElement('option');
            opt.value = t;
            dl.appendChild(opt);
        });
    }).catch(() => {});

    // ---------- save ----------
    function gatherRegions() {
        return canvas.getObjects()
            .filter(o => o.regionTag)
            .map(o => {
                const r = o.getBoundingRect(true);
                return {
                    tag: o.regionTag,
                    type: o.regionType || o.type,
                    color: o.stroke || o.fill || '',
                    bbox: { left: r.left, top: r.top, width: r.width, height: r.height },
                };
            });
    }

    async function buildPNGs() {
        // Composite = background + drawings
        const composite_png = canvas.toDataURL({ format: 'png', multiplier: 1 });
        // Overlay only = clone canvas without background, render to dataURL
        const bg = canvas.backgroundImage;
        canvas.setBackgroundImage(null, () => {});
        canvas.renderAll();
        const overlay_png = canvas.toDataURL({
            format: 'png', multiplier: 1, enableRetinaScaling: false,
        });
        canvas.setBackgroundImage(bg, canvas.renderAll.bind(canvas));
        return { composite_png, overlay_png };
    }

    document.getElementById('saveBtn').addEventListener('click', async () => {
        const btn = document.getElementById('saveBtn');
        btn.disabled = true; btn.textContent = 'Saving…';
        try {
            const { composite_png, overlay_png } = await buildPNGs();
            const body = {
                composite_png, overlay_png,
                fabric_json: canvas.toJSON(['regionTag', 'regionType', 'isMeasureLine']),
                global_tags: [...globalTags],
                regions: gatherRegions(),
                scale_pixels_per_cm: scalePxPerCm,
            };
            const r = await fetch(SAVE_URL, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            const data = await r.json();
            if (!r.ok || !data.ok) {
                alert('Save failed: ' + (data.error || r.statusText));
                btn.disabled = false; btn.innerHTML = '<i class="bi bi-save"></i> Save';
                return;
            }
            window.location.href = data.redirect;
        } catch (err) {
            console.error(err);
            alert('Save failed: ' + err.message);
            btn.disabled = false; btn.innerHTML = '<i class="bi bi-save"></i> Save';
        }
    });
})();
