/* The author workspace edits saved documents. It never generates dialogue.
   Pending edits are cached by project/scene and are never replaced by polling. */
(() => {
    "use strict";
    const $ = id => document.getElementById(id);
    const root = $("writer");
    if (!root) return;
    const documents = new Map(), reviewViews = new Map(), knowledgeViews = new Map();
    let workspace = null, scene = null, sceneView = "draft", projectReview = null;
    let paper = false, inspector = true, focus = false, handlers = {}, pollTimer = null;
    const runtime = {enabled: null, message: "Checking Writer execution availability.", loading: false, listeners: new Set()};
    const copy = value => JSON.parse(JSON.stringify(value));
    const uid = () => window.crypto?.randomUUID?.() || "w-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
    const at = value => value ? new Date(value).toLocaleString() : "";
    const apiRoot = () => "/writer/projects/" + workspace.project.id;
    const scenePath = () => apiRoot() + "/scenes/" + scene.id;
    const activeKey = () => workspace && scene ? workspace.project.id + "/" + scene.id : null;
    const node = (tag, text, cls) => {
        const element = document.createElement(tag);
        if (text !== undefined) element.textContent = text;
        if (cls) element.className = cls;
        return element;
    };
    const row = (...children) => { const e = node("div", undefined, "writer-workspace-row"); e.append(...children); return e; };
    function button(label, work, cls = "", id = "") {
        const b = node("button", label, cls); b.type = "button"; if (id) b.id = id;
        b.addEventListener("click", event => {
            event.preventDefault();
            Promise.resolve().then(work).catch(error => notify(error.message, true));
        });
        return b;
    }
    function field(label, input) { const wrapper = node("label"); wrapper.append(node("span", label), input); return wrapper; }
    function area(value, rows = 5) { const e = node("textarea"); e.value = value || ""; e.rows = rows; e.maxLength = 100000; return e; }
    function details(label, ...children) { const d = node("details"); d.append(node("summary", label), ...children); return d; }
    function notify(message, error = false) {
        const target = (projectReview || sceneView === "review" ? $("writer-review-message") : sceneView === "draft" ? $("writer-workspace-message") : null) || $("writer-status");
        target.textContent = message; target.className = error ? "writer-assessment-error" : "writer-workspace-message";
        target.setAttribute("role", error ? "alert" : "status"); target.hidden = false;
    }
    async function request(url, method = "GET", body) {
        if (method === "POST" && /\/reviews$/.test(url) && runtime.enabled !== true) throw new Error(runtime.message);
        const options = {method, cache: "no-store"};
        if (body !== undefined) { options.headers = {"Content-Type": "application/json"}; options.body = JSON.stringify(body); }
        const response = await fetch(url, options);
        if (!response.ok) {
            const result = await response.json().catch(() => ({}));
            const detail = Array.isArray(result.detail) ? result.detail.map(item => item.msg || String(item)).join("; ") : result.detail;
            const error = new Error(typeof detail === "string" ? detail : "Request failed (" + response.status + ")");
            error.status = response.status; throw error;
        }
        return response.status === 204 ? null : response.json();
    }
    function renderRuntime() {
        const banner = $("writer-runtime-status"); if (!banner) return;
        banner.hidden = runtime.enabled === true; banner.dataset.state = runtime.enabled === true ? "enabled" : runtime.loading ? "loading" : "disabled";
        banner.replaceChildren(node("span", runtime.message + " Saved documents and author editing remain available."));
        const refresh = button(runtime.loading ? "Checking…" : "Check again", refreshRuntime, "writer-quiet"); refresh.disabled = runtime.loading; banner.append(refresh);
    }
    async function refreshRuntime() {
        if (runtime.loading) return;
        runtime.loading = true; renderRuntime();
        try { const result = await request("/writer/runtime"); runtime.enabled = result.execution_enabled === true; runtime.message = result.message || (runtime.enabled ? "Writer execution is enabled." : "Writer execution is paused."); }
        catch (error) { runtime.enabled = false; runtime.message = "Writer execution availability could not be checked: " + error.message; }
        finally {
            runtime.loading = false; renderRuntime();
            for (const listener of runtime.listeners) listener();
        }
    }
    window.WriterRuntime = {
        enabled: () => runtime.enabled === true,
        message: () => runtime.message,
        subscribe(listener) { runtime.listeners.add(listener); return () => runtime.listeners.delete(listener); },
        refresh: refreshRuntime
    };
    function entry() {
        const key = activeKey(); if (!key) return null;
        if (!documents.has(key)) documents.set(key, {key, endpoint: scenePath(), scene: copy(scene), document: null, source: null,
            loaded: false, loading: false, error: null, dirty: false, revision: 0, saving: false, pending: {}, selected: null,
            versions: [], lastRemoved: null, conflict: false, epoch: 0});
        return documents.get(key);
    }
    function pendingEdits(e) { return Object.values(e.pending).some(p => p.character || p.text || p.parenthetical || p.editingId); }
    function popupOpen(e) { return !!e?.revisionWindow && !e.revisionWindow.closed; }
    function dirty(e) { return !!e && (e.dirty || pendingEdits(e) || popupOpen(e)); }
    function editableBlocks(e) { return e.document?.blocks || []; }
    function dialogueAreas(e) { return editableBlocks(e).filter(block => block.type === "dialogue_area"); }
    function stage(e) {
        const areas = dialogueAreas(e), count = areas.filter(block => block.complete).length;
        if (!areas.length) return "Action draft";
        if (count === areas.length) return "Dialogue complete";
        return areas.some(block => block.speeches.length) ? "Dialogue in progress" : "Action draft";
    }
    function touch(e) { e.dirty = true; e.revision++; e.conflict = false; updateDocumentStatus(e); renderPage(e); }
    function current(e) { return activeKey() === e.key && sceneView === "draft"; }
    async function loadDocument(e, reload = false) {
        if (e.loading || e.saving) { if (current(e)) renderDocument(e); return; }
        if (dirty(e) && reload) { notify("Your pending edits are retained. Save them before refreshing the server document."); return; }
        if (e.loaded && !reload) { if (current(e)) renderDocument(e); return; }
        e.loading = true; e.error = null; const epoch = ++e.epoch, revision = e.revision;
        if (current(e)) renderDocument(e);
        const results = await Promise.allSettled([request(e.endpoint + "/document"), request(e.endpoint + "/document/source")]);
        if (epoch !== e.epoch) return;
        e.loading = false;
        if (results[0].status === "rejected") e.error = results[0].reason.message;
        else if (e.revision === revision && !dirty(e)) {
            e.document = results[0].value ? copy(results[0].value) : null; e.loaded = true;
        }
        if (results[1].status === "fulfilled") e.source = results[1].value;
        else if (!e.document) e.error = results[1].reason.message;
        if (current(e)) renderDocument(e);
    }
    function updateDocumentStatus(e) {
        if (!current(e)) return;
        const status = $("writer-document-status"); if (!status) return;
        status.dataset.version = String(e.document?.version || 0);
        status.dataset.state = e.error ? "error" : e.loading ? "loading" : e.document ? "ready" : e.source ? "legacy" : "empty";
        status.textContent = e.error ? e.error : e.loading ? "Loading saved screenplay…" : e.saving ? "Saving…" :
            e.conflict ? "Save conflict — your edits are retained" : dirty(e) ? "Unsaved changes — kept while you navigate" :
            e.document?.version ? "Saved version " + e.document.version + " · " + at(e.document.updated_at) : e.document ? "New document · not saved" :
            e.source ? "Saved generated draft · read only" : "No screenplay document yet";
        status.className = e.error || e.conflict ? "writer-assessment-error" : "muted";
        const save = $("writer-document-save"); if (save) save.disabled = e.saving || !e.document || !e.dirty || pendingEdits(e);
        const progress = $("writer-dialogue-progress");
        if (progress && e.document) {
            const areas = dialogueAreas(e); progress.textContent = stage(e) + " · " + areas.filter(b => b.complete).length + " of " + areas.length + " dialogue areas complete";
        }
    }
    async function saveDocument(e) {
        if (e.saving || !e.document || !e.dirty) return;
        if (pendingEdits(e)) { notify("Add or update your pending dialogue before saving the document."); return; }
        const revision = e.revision, snapshot = copy(e.document.blocks), version = e.document.version || 0;
        let message = "", failed = false;
        e.saving = true; e.conflict = false; updateDocumentStatus(e);
        try {
            const saved = await request(e.endpoint + "/document", "PUT", {expected_version: version, blocks: snapshot, label: "Author save"});
            if (e.revision === revision) { e.document = saved; e.dirty = false; }
            else { e.document = {...saved, blocks: e.document.blocks}; e.dirty = true; }
            e.versions = [];
            message = e.dirty ? "Earlier edits saved. You still have newer unsaved changes." : "Screenplay saved locally as version " + saved.version + ".";
        } catch (error) {
            failed = true; e.conflict = error.status === 409;
            message = error.status === 409 ? "Another save changed this document. Your edits are retained. Open History to inspect the saved version before resolving the conflict." : error.message;
        } finally {
            e.saving = false;
            if (current(e) && e.revision === revision && !e.conflict) renderDocument(e); else updateDocumentStatus(e);
            if (current(e) && message) notify(message, failed);
        }
    }
    async function importSource(e) {
        if (!e.source?.importable || e.document || e.saving) return;
        let message = "", failed = false;
        e.saving = true; if (current(e)) renderDocument(e);
        try {
            const saved = await request(e.endpoint + "/document/import", "POST", {job_id: e.source.job_id, draft_number: e.source.draft_number, expected_version: 0});
            e.document = saved; e.loaded = true; e.error = null; e.dirty = false;
            message = "Saved action draft opened for your dialogue. The generated source stays in history.";
        } catch (error) { message = error.message; failed = true; }
        finally { e.saving = false; if (current(e)) { renderDocument(e); if (message) notify(message, failed); } }
    }
    function startBlank(e) {
        if (e.document || e.saving) return;
        e.document = {version: 0, blocks: [], project_id: workspace.project.id, scene_id: scene.id};
        e.dirty = true; e.revision++; renderDocument(e);
        notify("New author document. Add a scene heading, action, or dialogue area. Your earlier generated drafts stay in history.");
    }
    function screenplayForClipboard(e) {
        // Match the server's plain-text rendering. Use the live editor blocks,
        // not a stale saved screenplay string or the interactive page's labels.
        if (!e.document) return e.source?.screenplay || "";
        const paragraphs = [];
        for (const block of e.document.blocks) {
            if (block.type !== "dialogue_area") { paragraphs.push(block.text); continue; }
            for (const speech of block.speeches) {
                const parts = [speech.character.toUpperCase()];
                if (speech.parenthetical) {
                    const p = speech.parenthetical.trim();
                    parts.push(p.startsWith("(") && p.endsWith(")") ? speech.parenthetical : "(" + speech.parenthetical + ")");
                }
                parts.push(speech.text);
                paragraphs.push(parts.join("\n"));
            }
            if (!block.complete) paragraphs.push("******\nINSERT DIALOGUE HERE\n******");
        }
        return paragraphs.join("\n\n");
    }
    async function copyScreenplay(e, control) {
        if (!current(e)) return;
        if (pendingEdits(e)) {
            notify("Add or update your pending dialogue before copying, so none of your words are omitted.", true);
            return;
        }
        const text = screenplayForClipboard(e);
        if (!text) return;
        function fallback() {
            const previous = document.activeElement;
            const field = node("textarea");
            field.value = text; field.readOnly = true;
            field.style.position = "fixed"; field.style.left = "-9999px";
            document.body.append(field);
            try {
                field.select();
                if (!document.execCommand("copy")) throw new Error("Clipboard unavailable");
            } finally { field.remove(); previous?.focus(); }
        }
        try {
            if (window.navigator?.clipboard?.writeText) {
                try { await window.navigator.clipboard.writeText(text); }
                catch (_) { fallback(); }
            } else { fallback(); }
            if (current(e)) {
                control.textContent = "Copied";
                notify("Screenplay copied. No document changes were made.");
                window.setTimeout(() => { control.textContent = "Copy screenplay"; }, 1800);
            }
        } catch (_) {
            if (current(e)) notify("Clipboard access failed. Retry or select and copy the screenplay text.", true);
        }
    }
    function renderDocument(e) {
        if (!current(e)) return;
        applyFocus();
        const panel = $("writer-draft-view"); panel.replaceChildren();
        const status = node("p", "", "muted"); status.id = "writer-document-status"; status.setAttribute("role", "status"); status.setAttribute("aria-live", "polite");
        const toolbar = node("div", undefined, "writer-document-toolbar");
        const progress = node("span", "", "writer-document-progress"); progress.id = "writer-dialogue-progress";
        const controls = row(button(paper ? "Dark writing view" : "Paper view", () => { paper = !paper; renderDocument(e); }, "writer-quiet"),
            button("Dialogue & notes", () => { inspector = !inspector; renderDocument(e); }, "writer-quiet"),
            button(focus ? "Exit focus" : "Focus", () => { focus = !focus; inspector = !focus; applyFocus(); renderDocument(e); }, "writer-quiet"),
            button("Refresh saved draft", () => loadDocument(e, true), "writer-quiet"));
        const copyControl = node("button", "Copy screenplay", "writer-quiet");
        copyControl.id = "writer-copy-screenplay"; copyControl.type = "button";
        copyControl.disabled = !e.document && !e.source?.screenplay;
        copyControl.addEventListener("click", () => copyScreenplay(e, copyControl));
        controls.append(copyControl);
        if(e.document?.version || (!e.document && e.source?.importable)){
            // window.open must run directly in the click event, not in a promise.
            const split=node("button",popupOpen(e)?"Return to writing window":"Open writing window","writer-primary");
            split.id="writer-open-revision";split.type="button";split.disabled=e.saving||e.loading;
            split.addEventListener("click",event=>{event.preventDefault();openRevisionWindow(e);});controls.append(split);
        }
        if(e.document?.version){
            controls.append(button("Proofread dialogue",()=>openReviewMode("proofread"),"writer-quiet"),
                button("Update story knowledge",()=>openReviewMode("story_intelligence"),"writer-quiet"));
        }
        toolbar.append(progress, controls); panel.append(toolbar, status);
        const message = node("p", undefined, "writer-workspace-message"); message.id = "writer-workspace-message"; message.hidden = true; message.setAttribute("aria-live", "polite"); panel.append(message);
        if (popupOpen(e)) {
            panel.append(node("p","Your dedicated writing window is open. Close it to resume editing or reviewing here.","writer-workspace-message"));
            updateDocumentStatus(e);
            status.textContent="Writing window open · main editor locked";
            return;
        }
        if (e.loading) { updateDocumentStatus(e); return; }
        if (e.error) { panel.append(button("Retry loading screenplay", () => loadDocument(e, true))); updateDocumentStatus(e); return; }
        if (!e.document) {
            const empty = node("div", undefined, "writer-document-empty");
            if (e.source) {
                empty.append(node("h3", e.source.importable ? "Action draft available" : "Earlier generated screenplay"),
                    node("p", "Source: " + e.source.model + " · draft " + e.source.draft_number + " · " + at(e.source.created_at), "muted"),
                    node("p", e.source.importable ? "Open this saved skeleton to write your dialogue. The original run is retained." : e.source.reason || "This older generated draft remains read only. It is not labeled as dialogue written by you.", "muted"));
                if (e.source.importable) { const open = button(e.saving ? "Opening saved action draft…" : "Open action draft for writing", () => importSource(e), "writer-primary", "writer-document-import"); open.disabled = e.saving; empty.append(open); }
                const source = node("pre", e.source.screenplay, "writer-legacy-source"); source.id = "writer-document-page"; source.classList.toggle("writer-paper", paper);
                panel.append(empty, source);
            } else {
                empty.append(node("h3", "Ready for the first action draft"), node("p", "Use Brief & direction to pre-screen the scene and generate its action and prose. The writing area will open the saved result here.", "muted"),
                    button("Open brief & direction", () => setSceneView("brief"), "writer-primary"));
                const source = node("div", "No saved draft is available yet.", "writer-document-page"); source.id = "writer-document-page"; panel.append(empty, source);
            }
            const blank = button("Start an empty author document", () => startBlank(e), "writer-quiet"); blank.disabled = e.saving;
            panel.append(row(blank, button("Open generated history", () => setSceneView("history"), "writer-quiet")));
            updateDocumentStatus(e); return;
        }
        const layout = node("div", undefined, "writer-document-layout"); layout.classList.toggle("writer-document-wide", !inspector);
        const page = node("article", undefined, "writer-document-page"); page.id = "writer-document-page"; page.classList.toggle("writer-paper", paper); page.setAttribute("aria-label", "Screenplay");
        const aside = node("aside", undefined, "writer-document-inspector"); aside.id = "writer-document-inspector"; aside.hidden = !inspector;
        layout.append(page, aside); panel.append(layout);
        const footer = node("div", undefined, "writer-writing-footer");
        footer.append(node("span", "Action revisions preserve your dialogue.", "muted"), row(
            button("Save draft", () => saveDocument(e), "writer-primary", "writer-document-save"),
            button("Review scene", () => setSceneView("review"), "", "writer-open-scene-review")));
        panel.append(footer); renderPage(e); renderInspector(e); updateDocumentStatus(e);
    }
    function openRevisionWindow(e) {
        if(popupOpen(e)){e.revisionWindow.focus();return;}
        if(e.loading||e.saving)return;
        if(e.dirty||pendingEdits(e)){
            notify("Save your draft and add any pending dialogue before opening the writing window.",true);return;
        }
        const project=e.document?.project_id||workspace.project.id;
        const sceneId=e.document?.scene_id||e.scene.id;
        const url="/static/writer-revision.html?project="+encodeURIComponent(project)+"&scene="+encodeURIComponent(sceneId);
        const child=window.open(url,"writer-revision-"+project+"-"+sceneId,"popup=yes,width=1500,height=900,resizable=yes,scrollbars=no");
        if(!child){notify("The writing window was blocked. Allow pop-ups for this local site, then click Open writing window again.",true);return;}
        e.revisionWindow=child;
        if(current(e))renderDocument(e);
        const watch=()=>{
            if(e.revisionWindow!==child)return;
            if(!child.closed){window.setTimeout(watch,700);return;}
            e.revisionWindow=null;e.loaded=false;e.versions=[];e.epoch++;
            if(activeKey()===e.key){
                // Never keep a stale main-editor version after the popup closes.
                loadDocument(e,true).then(()=>{
                    if(sceneView==="review"&&activeKey()===e.key)renderReviewHost("scene");
                    if(sceneView==="history"&&activeKey()===e.key)loadDocumentHistory(e);
                });
            }
        };
        window.setTimeout(watch,700);
    }
    function renderPage(e) {
        if (!current(e) || !e.document) return;
        const page = $("writer-document-page"); if (!page) return; page.replaceChildren();
        for (const block of e.document.blocks) {
            if (block.type !== "dialogue_area") {
                const item = button(block.text, () => selectBlock(e, block.id), "writer-script-block writer-script-" + block.type);
                item.dataset.blockId = block.id; item.setAttribute("aria-label", "Edit " + block.type.replaceAll("_", " ") + ": " + block.text.slice(0, 90));
                item.setAttribute("aria-pressed", String(e.selected === block.id)); page.append(item); continue;
            }
            for (const speech of block.speeches) {
                const text = node("div", undefined, "writer-script-dialogue"); text.dataset.speechId = speech.id;
                text.append(node("div", speech.character.toUpperCase(), "writer-character-cue"));
                if (speech.parenthetical) {
                    const check = speech.parenthetical.trim();
                    const display = check.startsWith("(") && check.endsWith(")") ? speech.parenthetical : "(" + speech.parenthetical + ")";
                    text.append(node("div", display, "writer-parenthetical"));
                }
                text.append(node("p", speech.text, "writer-spoken-text")); page.append(text);
            }
            const marker = button(block.complete ? "Edit completed dialogue area" : "", () => selectBlock(e, block.id), block.complete ? "writer-complete-area" : "writer-dialogue-slot");
            marker.dataset.blockId = block.id; marker.setAttribute("aria-pressed", String(e.selected === block.id));
            if (!block.complete) marker.append(node("pre", "******\nINSERT DIALOGUE HERE\n******"));
            page.append(marker);
        }
        if (!e.document.blocks.length) page.append(node("p", "Add a scene heading or an action block to begin.", "writer-empty-page"));
    }
    function selectBlock(e, id) { e.selected = id; inspector = true; renderDocument(e); }
    function insertBlock(e, type) {
        const block = type === "dialogue_area" ? {id: uid(), type, purpose: "", complete: false, speeches: []} : {id: uid(), type, text: ""};
        const index = e.document.blocks.findIndex(item => item.id === e.selected);
        e.document.blocks.splice(index < 0 ? e.document.blocks.length : index + 1, 0, block); e.selected = block.id;
        touch(e); renderDocument(e);
        if (type !== "dialogue_area") $("writer-action-text")?.focus();
    }
    function speechBuffer(e, block) {
        if (!e.pending[block.id]) e.pending[block.id] = {character: "", text: "", parenthetical: "", editingId: null};
        return e.pending[block.id];
    }
    function renderInspector(e) {
        const target = $("writer-document-inspector"); if (!target) return; target.replaceChildren();
        if (!e.selected || !e.document.blocks.some(b => b.id === e.selected)) e.selected = dialogueAreas(e)[0]?.id || e.document.blocks[0]?.id || null;
        const block = e.document.blocks.find(item => item.id === e.selected);
        const panel = node("section", undefined, "writer-inspector-panel");
        if (block?.type === "dialogue_area") {
            panel.append(node("div", "WRITTEN BY YOU", "writer-inspector-eyebrow"), node("h3", "Your dialogue"));
            const pickers = node("div", undefined, "writer-area-pickers");
            dialogueAreas(e).forEach((item, i) => {const b = button("Area " + (i + 1), () => selectBlock(e, item.id)); b.setAttribute("aria-pressed", String(item.id === block.id)); pickers.append(b);});
            panel.append(pickers);
            const purpose = area(block.purpose, 3); purpose.setAttribute("aria-label", "Conversation purpose");
            purpose.placeholder = "What should change in this exchange?";
            purpose.addEventListener("input", () => { block.purpose = purpose.value; touch(e); });
            panel.append(details("Conversation purpose", field("Notes kept outside the screenplay", purpose)));
            const buffer = speechBuffer(e, block);
            const character = node("input"); character.id = "writer-dialogue-character"; character.value = buffer.character; character.maxLength = 200; character.setAttribute("list", "writer-dialogue-cast");
            const cast = node("datalist"); cast.id = "writer-dialogue-cast";
            for (const person of workspace.characters || []) { const option = node("option"); option.value = person.name; cast.append(option); }
            const text = area(buffer.text, 5); text.id = "writer-dialogue-text"; text.placeholder = "Write your own dialogue here.";
            const parenthetical = node("input"); parenthetical.id = "writer-dialogue-parenthetical"; parenthetical.value = buffer.parenthetical; parenthetical.maxLength = 2000; parenthetical.placeholder = "Optional";
            const remember = () => { buffer.character = character.value; buffer.text = text.value; buffer.parenthetical = parenthetical.value; updateDocumentStatus(e); updateComplete(); };
            for (const input of [character, text, parenthetical]) input.addEventListener("input", remember);
            panel.append(field("Character", character), cast, field("Dialogue", text), details("Parenthetical", field("Without surrounding brackets", parenthetical)));
            panel.append(button(buffer.editingId ? "Update your dialogue" : "Add to screenplay", () => {
                if (!buffer.character.trim() || !buffer.text.trim()) { notify("Enter a character and your dialogue. Your exact words will be kept.", true); return; }
                const speech = {id: buffer.editingId || uid(), character: buffer.character, text: buffer.text, parenthetical: buffer.parenthetical};
                if (buffer.editingId) {
                    const index = block.speeches.findIndex(s => s.id === buffer.editingId);
                    if (index < 0) throw new Error("The speech being edited is no longer in this area. Your pending text has been kept.");
                    block.speeches[index] = speech;
                } else block.speeches.push(speech);
                e.pending[block.id] = {character: "", text: "", parenthetical: "", editingId: null}; block.complete = false;
                touch(e); renderDocument(e); $("writer-dialogue-character")?.focus();
            }, "writer-primary", "writer-dialogue-add"));
            if (buffer.editingId) panel.append(button("Cancel dialogue edit", () => { e.pending[block.id] = {character: "", text: "", parenthetical: "", editingId: null}; renderDocument(e); }, "writer-quiet"));
            for (const speech of block.speeches) {
                const item = node("div", undefined, "writer-speech-item"); item.append(node("strong", speech.character), node("p", speech.text));
                item.append(row(button("Edit", () => {
                    const currentBuffer = speechBuffer(e, block);
                    if ((currentBuffer.text || currentBuffer.editingId) && currentBuffer.editingId !== speech.id) { notify("Finish or cancel the pending dialogue edit first."); return; }
                    e.pending[block.id] = {...copy(speech), editingId: speech.id}; renderInspector(e); updateDocumentStatus(e);
                }, "writer-small-button"), button("Remove", () => {
                    if (speechBuffer(e, block).editingId === speech.id) { notify("Finish or cancel this dialogue edit before removing it."); return; }
                    e.lastRemoved = {blockId: block.id, speech: copy(speech), index: block.speeches.findIndex(s => s.id === speech.id)};
                    block.speeches = block.speeches.filter(s => s.id !== speech.id); block.complete = false; touch(e); renderDocument(e);
                }, "writer-quiet writer-small-button")));
                panel.append(item);
            }
            const complete = button(block.complete ? "Reopen this dialogue area" : "Mark area complete", () => { block.complete = !block.complete; touch(e); renderDocument(e); }, "writer-quiet", "writer-dialogue-complete");
            function updateComplete() { complete.disabled = !block.speeches.length || !!buffer.character || !!buffer.text || !!buffer.parenthetical || !!buffer.editingId; }
            updateComplete(); panel.append(complete);
        } else if (block) {
            panel.append(node("div", "ACTION & PROSE", "writer-inspector-eyebrow"), node("h3", "Edit screenplay block"));
            const type = node("select"); type.id = "writer-block-type";
            for (const [value, label] of [["scene_heading", "Scene heading"], ["action", "Action"], ["transition", "Transition"]]) { const option = node("option", label); option.value = value; type.append(option); }
            type.value = block.type; type.addEventListener("change", () => { block.type = type.value; touch(e); });
            const text = area(block.text, 10); text.id = "writer-action-text"; text.addEventListener("input", () => { block.text = text.value; touch(e); });
            panel.append(field("Element", type), field("Text", text), node("p", "Changes are kept while you navigate. Save draft to store a new version.", "muted"));
        } else panel.append(node("h3", "Build the screenplay"), node("p", "Add a block below. Select it on the page to edit.", "muted"));
        target.append(panel);
        const add = node("div", undefined, "writer-inspector-panel"); add.append(node("h3", "Insert after selection"), row(
            button("Heading", () => insertBlock(e, "scene_heading"), "writer-small-button"), button("Action", () => insertBlock(e, "action"), "writer-small-button"),
            button("Dialogue area", () => insertBlock(e, "dialogue_area"), "writer-small-button")));
        target.append(add);
        if (e.lastRemoved) target.append(button("Undo speech removal", () => {
            const removed = e.lastRemoved, owner = e.document.blocks.find(b => b.id === removed.blockId && b.type === "dialogue_area");
            if (!owner) throw new Error("The original dialogue area is no longer present.");
            owner.speeches.splice(removed.index, 0, removed.speech); e.lastRemoved = null; touch(e); renderDocument(e);
        }, "writer-quiet"));
        const notes = node("div"); notes.append(node("p", scene.goal || "No scene purpose provided.", "muted"));
        if (scene.character_knowledge) notes.append(node("p", scene.character_knowledge, "muted"));
        if (scene.audience_knowledge) notes.append(node("p", scene.audience_knowledge, "muted"));
        notes.append(button("Open full direction", () => setSceneView("brief"), "writer-small-button"));
        target.append(details("Scene notes", notes), details("Research & payload", node("p", "Inspect the exact saved source passages and writer inputs in History.", "muted"), button("Open history", () => setSceneView("history"), "writer-small-button")));
    }
    function applyFocus() {
        const host=$("writer-workspace");
        host.classList.toggle("writer-focus",focus&&sceneView==="draft"&&!!scene);

    }
    function setSceneView(view) {
        if (!scene) view = "brief";
        sceneView = view; projectReview = null; stopPoll();
        for (const name of ["brief", "draft", "knowledge", "review", "history"]) { const panel=$("writer-" + name + "-view"); if(panel)panel.hidden=view!==name; }
        $("writer-scene-tabs").querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.sceneView === view)));
        applyFocus();
        const e = entry();
        if (view === "draft" && e) loadDocument(e, !dirty(e));
        if (view === "review" && e) renderReviewHost("scene");
        if (view === "history" && e) loadDocumentHistory(e);
        if (view === "knowledge" && e) loadKnowledge(e);
    }
    const knowledgeStates={knows:"Knows",partial:"Partial knowledge",suspects:"Suspects",false_belief:"False belief",unaware:"Unaware",unknown:"Untracked / unknown"};
    function knowledgeEntry(e) {
        if(!knowledgeViews.has(e.key)) knowledgeViews.set(e.key,{revision:0,reviewed:false,entries:[],observations:[],removedObservations:[],history:[],loaded:false,loading:false,dirty:false,saving:false,error:""});
        return knowledgeViews.get(e.key);
    }
    function knowledgeVisible(e) {return activeKey()===e.key && sceneView==="knowledge";}
    async function loadKnowledge(e,refresh=false) {
        const k=knowledgeEntry(e);
        if(k.loading||k.saving)return;
        if(k.dirty&&refresh){k.error="Save or discard the unsaved knowledge edits before reloading.";renderKnowledge(e,k);return;}
        if(k.loaded&&!refresh){renderKnowledge(e,k);return;}
        k.loading=true;renderKnowledge(e,k);
        try{
            const [history,project]=await Promise.all([request(e.endpoint+"/knowledge"),request("/writer/projects/"+workspace.project.id)]);
            if(k.dirty)return;
            const latest=history[0];
            k.history=history;k.prior=(project.knowledge_ledger||[]).filter(s=>s.scene_position<e.scene.position);
            k.revision=latest?.revision||0;k.reviewed=!!latest?.reviewed;k.entries=copy(latest?.entries||[]);k.observations=copy(latest?.observations||[]);k.removedObservations=[];k.loaded=true;k.error="";
        }catch(error){k.error=error.message;}
        finally{k.loading=false;if(knowledgeVisible(e))renderKnowledge(e,k);}
    }
    function renderKnowledge(e,k) {
        if(!knowledgeVisible(e))return;
        const host=$("writer-knowledge-view");if(!host)return;
        host.replaceChildren(node("h2","Scene knowledge ledger"),
            node("p","Record only information that matters to this scene. Blank means untracked. Audience perception of another person's knowledge is independent of that person's actual knowledge. Before / after follows the scene; character chronology may differ across flashbacks.", "muted"));
        if(k.error)host.append(node("p",k.error,"writer-assessment-error"));
        if(k.loading){host.append(node("p","Loading knowledge…","muted"));return;}
        if(!k.loaded){host.append(button("Retry knowledge load",()=>loadKnowledge(e,true)));return;}
        const status=node("p",k.reviewed?"Reviewed by you":"Not yet reviewed","muted");
        status.id="writer-knowledge-status";host.append(status);
        const name=id=>workspace.characters.find(c=>c.id===id)?.name||"Unknown character";
        const describe=item=>(item.holder==="audience"?"Audience":name(item.character_id))+
            (item.about_character_id?" · perception of "+name(item.about_character_id)+": "+(knowledgeStates[item.perceived_state]||"legacy / unspecified"):"")+
            " · "+knowledgeStates[item.state]+" · "+item.phase;
        const prior=node("details");prior.append(node("summary","Earlier scenes — recorded states (not automatic character chronology)"));
        for(const snapshot of k.prior||[]){
            const sceneTitle=workspace.scenes.find(s=>s.id===snapshot.scene_id)?.title||"Scene "+snapshot.scene_position;
            prior.append(node("h4",sceneTitle+" · "+(snapshot.reviewed?"reviewed":"not reviewed")));
            for(const item of snapshot.entries)prior.append(node("p",describe(item)+" — "+item.fact+(item.detail?" — "+item.detail:""),"muted"));
        }
        if(!(k.prior||[]).length)prior.append(node("p","No earlier knowledge entries.","muted"));
        host.append(prior);
        host.append(button("Propose knowledge and character observations",()=>openReviewMode("story_intelligence"),"writer-primary"));
        if(k.observations.length){
            host.append(node("h3","Approved character and continuity observations"));
            for(const item of k.observations){
                const card=node("article",undefined,"writer-live-finding");
                card.append(node("strong",item.category==="character"?name(item.character_id):"Continuity"),node("p",item.text),node("blockquote",item.quote),
                    node("p","Approved from document v"+item.document_version,"muted"));
                if(e.document?.version && item.document_version!==e.document.version)card.append(node("p","Source version differs from current draft; verify this observation still holds.","muted"));
                const remove=button("Remove observation",()=>{k.removedObservations.push(item.id);k.observations=k.observations.filter(o=>o.id!==item.id);mark();renderKnowledge(e,k);},"writer-quiet");remove.disabled=k.saving;card.append(remove);host.append(card);
            }
        }
        function mark(){k.dirty=true;k.reviewed=false;reviewed.checked=false;status.textContent="Unsaved knowledge edits";save.disabled=k.saving;}
        const reviewed=node("input");reviewed.type="checkbox";reviewed.checked=k.reviewed;reviewed.disabled=k.saving;
        const reviewLabel=node("label");reviewLabel.append(reviewed,node("span"," I have reviewed this scene's knowledge (even if no tracked facts change)."));host.append(reviewLabel);
        reviewed.addEventListener("change",()=>{k.reviewed=reviewed.checked;k.dirty=true;status.textContent="Unsaved review status";save.disabled=k.saving;});
        const option=(value,label)=>{const o=node("option",label);o.value=value;return o;};
        const select=(items,value,change)=>{const field=node("select");for(const [v,label] of items)field.append(option(v,label));field.value=value;field.disabled=k.saving;field.addEventListener("change",()=>{change(field.value);mark();});return field;};
        const chars=workspace.characters.map(c=>[c.id,c.name]);
        const knownFacts=[...new Set([...(k.prior||[]).flatMap(x=>x.entries.map(item=>item.fact)),...k.entries.map(item=>item.fact)].filter(Boolean))];
        for(const [index,item] of k.entries.entries()){
            const card=node("section",undefined,"writer-knowledge-entry");
            const fact=area(item.fact,2);fact.maxLength=2000;fact.setAttribute("aria-label","Fact "+(index+1));fact.disabled=k.saving;
            fact.addEventListener("input",()=>{item.fact=fact.value;mark();});
            card.append(node("h3","Fact "+(index+1)),field("Story fact or proposition",fact));
            if(knownFacts.length){const reuse=select([["","Choose an existing fact"],...knownFacts.map(x=>[x,x])],"",v=>{if(v){item.fact=v;fact.value=v;}});card.append(field("Reuse fact",reuse));}
            const holder=select([["audience","Audience"],...chars],item.holder==="audience"?"audience":item.character_id,v=>{
                item.holder=v==="audience"?"audience":"character";item.character_id=v==="audience"?null:v;
                if(item.character_id&&item.character_id===item.about_character_id){item.about_character_id=null;item.perceived_state=null;about.value="";perceived.value="";perceived.disabled=true;}
            });
            const about=select([["","Direct knowledge"],...chars.map(([id,n])=>[id,"Perception of "+n+"'s knowledge"])],item.about_character_id||"",v=>{item.about_character_id=v===item.character_id?null:v||null;about.value=item.about_character_id||"";
                if(!item.about_character_id)item.perceived_state=null;
                perceived.value=item.perceived_state||"";perceived.disabled=!item.about_character_id||k.saving;});
            const perceived=select([["","Unspecified"],...Object.entries(knowledgeStates)],item.perceived_state||"",v=>item.perceived_state=v||null);
            perceived.disabled=!item.about_character_id||k.saving;
            const phase=select([["before","Before scene"],["after","After scene"]],item.phase,v=>item.phase=v);
            const state=select(Object.entries(knowledgeStates),item.state,v=>item.state=v);
            const detail=area(item.detail,3);detail.disabled=k.saving;detail.addEventListener("input",()=>{item.detail=detail.value;mark();});
            const remove=button("Remove entry",()=>{k.entries.splice(index,1);mark();renderKnowledge(e,k);},"writer-quiet");remove.disabled=k.saving;
            card.append(field("Whose perspective?",holder),field("Knowledge of fact, or awareness of another character?",about),
                field("Other character’s perceived state (if applicable)",perceived),field("When",phase),field("Holder’s knowledge / certainty",state),field("Details / actual belief / evidence",detail),remove);host.append(card);
        }
        const add=button("Add knowledge entry",()=>{k.entries.push({fact:"",holder:"audience",character_id:null,about_character_id:null,phase:"after",state:"unknown",perceived_state:null,detail:""});mark();renderKnowledge(e,k);},"writer-quiet");add.disabled=k.saving||k.entries.length>=200;
        const save=button("Save knowledge",async()=>{
            if(k.saving||!k.dirty)return;
            k.saving=true;k.error="";renderKnowledge(e,k);
            try{
                const saved=await request(e.endpoint+"/knowledge","PUT",{expected_revision:k.revision,reviewed:k.reviewed,entries:copy(k.entries),remove_observation_ids:copy(k.removedObservations)});
                k.revision=saved.revision;k.entries=copy(saved.entries);k.observations=copy(saved.observations||[]);k.removedObservations=[];k.history=[saved,...k.history.filter(x=>x.revision!==saved.revision)];k.dirty=false;
                if (workspace && e.key.startsWith(workspace.project.id+"/")) workspace.knowledge_ledger=[...(workspace.knowledge_ledger||[]).filter(x=>x.scene_id!==saved.scene_id),saved];
            }catch(error){k.error=error.message;}
            finally{k.saving=false;if(knowledgeVisible(e))renderKnowledge(e,k);}
        },"writer-primary");save.disabled=k.saving||!k.dirty;
        const reload=button("Reload saved knowledge",()=>{if(k.dirty&&!window.confirm("Discard unsaved knowledge edits?"))return;k.dirty=false;return loadKnowledge(e,true);},"writer-quiet");reload.disabled=k.saving;
        host.append(row(add,save,reload));
        const history=node("details");history.append(node("summary","Saved knowledge history ("+k.history.length+")"));
        for(const snapshot of k.history){
            const item=node("details");item.append(node("summary","Revision "+snapshot.revision+" · "+at(snapshot.updated_at)));
            for(const entry of snapshot.entries)item.append(node("p",describe(entry)+" — "+entry.fact+(entry.detail?" — "+entry.detail:"")));
            for(const observation of snapshot.observations||[])item.append(node("p","Observation: "+observation.text));
            history.append(item);
        }
        host.append(history);
    }

    async function loadDocumentHistory(e) {
        const panel = $("writer-document-history"); panel.replaceChildren(node("h3", "Author document history"), node("p", "Loading saved document versions…", "muted"));
        try {
            const versions = await request(e.endpoint + "/document/versions");
            if (activeKey() !== e.key || sceneView !== "history") return;
            e.versions = versions; panel.replaceChildren(node("h3", "Author document history"));
            if (!versions.length) panel.append(node("p", "No author document has been saved. Generated drafts remain available below.", "muted"));
            for (const version of versions) {
                const d = details("Version " + version.version + " · " + (version.label || "Saved document") + " · " + at(version.created_at || version.updated_at));
                let loaded = false;
                d.addEventListener("toggle", async () => {
                    if (!d.open || loaded) return;
                    const saved = node("pre", "Loading…", "writer-history-screenplay"); d.append(saved);
                    try { const record = await request(e.endpoint + "/document/versions/" + version.version); saved.textContent = record.screenplay; loaded = true; }
                    catch (error) { saved.textContent = error.message; }
                }); panel.append(d);
            }
            if (e.conflict) panel.append(node("p", "Your local edits are still retained. Copy any text you want to keep before reloading the saved version.", "writer-assessment-error"),
                button("Discard pending edits and reload saved document", () => {
                    if (!window.confirm("Discard this browser's unsaved document changes and load the saved version?")) return;
                    e.pending = {}; e.dirty = false; e.conflict = false; e.loaded = false; e.revision++; setSceneView("draft");
                }, "writer-quiet"));
        } catch (error) { if (activeKey() === e.key && sceneView === "history") panel.replaceChildren(node("h3", "Author document history"), node("p", error.message, "writer-assessment-error")); }
    }
    function openReviewMode(kind){
        const r=reviewState("scene");r.kind=kind;r.provider="frontier";r.model="";r.effort="low";r.selected=null;setSceneView("review");
    }
    function reviewKey(scope) { return workspace.project.id + (scope === "scene" ? "/" + scene.id : "/" + scope); }
    function reviewState(scope) {
        const key = reviewKey(scope);
        if (!reviewViews.has(key)) reviewViews.set(key, {key, scope, endpoint: scope === "scene" ? scenePath() + "/reviews" : apiRoot() + "/reviews", projectPath: apiRoot(), kind: scope === "scene" ? "action" : scope === "readers" ? "blind" : "overview", provider: scope === "readers" ? "local" : "frontier", model: "", effort: scope === "overview" ? "high" : "low", jobs: [], selected: null, loading: false, busy: false, error: null, catalog: [], decisions: {}, epoch: 0});
        return reviewViews.get(key);
    }
    function reviewVisible(r) { return !!workspace && (r.scope !== "scene" || !!scene) && reviewKey(r.scope) === r.key && (r.scope === "scene" ? sceneView === "review" : projectReview === r.scope) && !root.hidden && !document.hidden; }
    function reviewEndpoint(r) { return r.endpoint; }
    function stopPoll() { if (pollTimer !== null) window.clearTimeout(pollTimer); pollTimer = null; }
    function scheduleReviewPoll(r) {
        if (!reviewVisible(r)) return;
        stopPoll();
        if (r.jobs.some(job => ["queued", "running"].includes(job.status))) pollTimer = window.setTimeout(() => { pollTimer = null; loadReviews(r, false); }, 4000);
    }
    async function loadReviews(r, initial = true) {
        if (r.loading || !reviewVisible(r)) return;
        r.loading = true; const epoch = ++r.epoch, url = reviewEndpoint(r);
        renderReviewResults(r);
        try {
            const jobs = await request(url);
            if (epoch !== r.epoch) return;
            r.jobs = jobs.filter(job => r.scope === "scene" || job.kind === r.kind); r.error = null;
            if (!r.selected || !r.jobs.some(job => job.id === r.selected)) r.selected = r.jobs.find(job=>job.kind===r.kind)?.id || r.jobs[0]?.id || null;
        } catch (error) { r.error = error.message; }
        finally { r.loading = false; if (reviewVisible(r)) renderReviewResults(r); scheduleReviewPoll(r); }
    }
    function renderReviewHost(scope) {
        stopPoll(); const r = reviewState(scope), panel = $(scope === "scene" ? "writer-review-view" : "writer-project-review-view");
        // Review selections live in reviewViews. Release the inactive DOM so
        // shared controls and result IDs always resolve to the active review.
        $(scope === "scene" ? "writer-project-review-view" : "writer-review-view").replaceChildren();
        panel.replaceChildren();
        const heading = scope === "scene" ? "Scene review" : scope === "readers" ? "Blind readers" : "Overview review";
        panel.append(node("h2", heading));
        const message = node("p", r.notice || "", r.notice ? "writer-assessment-error" : "writer-workspace-message"); message.id = "writer-review-message"; message.hidden = !r.notice; message.setAttribute("aria-live", "polite"); panel.append(message);
        panel.append(node("p", scope === "readers" ? "Fresh local reader · screenplay only. Each run starts an independent read of the saved screenplay. Choose another local model to compare reactions." : scope === "overview" ? "Review your saved scene documents and earlier generated drafts with the outline, characters, continuity, and retrieved writing references." : "Review the saved scene with the project context and retrieved writing references.", "muted"));
        if (scope === "readers") panel.append(details("What these readers receive", node("p", "Included: the compiled saved screenplay and a neutral review request.", "muted"), node("p", "Excluded: outline, character notes, continuity notes, Director assignments, research examples, and earlier reader reports.", "muted")));
        if (scope === "scene") {
            const modes = node("div", undefined, "writer-review-modes");
            for (const [kind, label] of [["action", "Action & structure"], ["dialogue", "Your dialogue"], ["complete", "Complete scene"], ["proofread","Proofread dialogue"], ["story_intelligence","Story knowledge"]]) {
                const b = button(label, () => { r.kind = kind; r.selected=null; renderReviewHost(scope); }); b.setAttribute("aria-pressed", String(r.kind === kind)); modes.append(b);
            } panel.append(modes);
            const e = entry();
            if (!e.loaded && !e.error) loadDocument(e).then(() => { if (reviewVisible(r)) renderReviewHost(scope); });
            if (e.error) panel.append(node("p", e.error, "writer-assessment-error"));
            panel.append(node("p", !e.document?.version ? "Save an author document before requesting a scene review. Earlier generated drafts remain in History." : dirty(e) ? "You have unsaved edits. Save the draft to review those changes." : "Review input: saved document version " + e.document.version + ".", "muted"));
            if(r.kind==="proofread")panel.append(node("p","Correct only clear grammar, spelling and punctuation errors. Your original dialogue remains unchanged until you approve selected corrections. No RAG or project notes are sent.","muted"));
            if(r.kind==="story_intelligence")panel.append(node("p","Extract proposed character and continuity observations, audience/character knowledge, and possible information leaks from the saved scene. No changes become canon until you approve them.","muted"));
            if (r.kind === "action") panel.append(node("p", "Unwritten dialogue is treated as unfinished. This review assesses action, progression, behavior, and the planned conversation functions.", "muted"));
            if (r.kind === "dialogue") panel.append(node("p", dialogueAreas(e).some(b => b.speeches.length) ? "The reviewer comments on your words and character consistency. You write any changes." : "Write and save your dialogue before requesting its review.", "muted"));
        }
        const settings = node("div", undefined, "writer-review-settings");
        const provider = node("select"); provider.setAttribute("aria-label", "Reviewer provider");
        for (const [value, label] of scope === "readers" ? [["local", "Fresh local reader"]] : [["frontier", "Frontier model"], ["local", "Local / open model"]]) { const o = node("option", label); o.value = value; provider.append(o); } provider.value = r.provider; provider.disabled = scope === "readers";
        const model = node("select"); model.setAttribute("aria-label", "Reviewer model"); const configured = node("option", "Configured model"); configured.value = ""; model.append(configured);
        const effort = node("select"); effort.setAttribute("aria-label", "Reviewer reasoning");
        for (const value of ["high", "medium", "low"]) { const o = node("option", value[0].toUpperCase() + value.slice(1)); o.value = value; effort.append(o); } effort.value = r.effort; effort.disabled = r.provider === "local";
        provider.addEventListener("change", () => { r.provider = provider.value; r.model = ""; renderReviewHost(scope); }); model.addEventListener("change", () => { r.model = model.value; }); effort.addEventListener("change", () => { r.effort = effort.value; });
        settings.append(field("Reviewer", provider), field("Model", model), field("Reasoning", effort)); panel.append(settings);
        request("/writer/projects/" + (r.provider === "frontier" ? "frontier-models" : "local-models")).then(models => {
            if (!model.isConnected || !reviewVisible(r)) return;
            for (const item of models) { const o = node("option", item.model); o.value = item.model; model.append(o); } model.value = r.model;
        }).catch(() => { if (model.isConnected) model.options[0].textContent = "Configured model (discovery unavailable)"; });
        const start = button(r.busy ? "Submitting…" : scope === "readers" ? "Start independent read" : scope === "overview" ? "Review drafted scenes" : r.kind==="proofread" ? "Find proofreading corrections" : r.kind==="story_intelligence" ? "Analyze story knowledge" : "Review saved scene", () => submitReview(r), "writer-primary", "writer-review-start");
        start.dataset.writerInference = "true";
        const e = scope === "scene" ? entry() : null;
        start.disabled = runtime.enabled !== true || r.busy || !!e && (!e.document?.version || !e.document.blocks.length || dirty(e) || r.kind === "complete" && dialogueAreas(e).some(b => !b.complete) || ["dialogue","proofread"].includes(r.kind) && !dialogueAreas(e).some(b => b.speeches.length));
        panel.append(row(start, button("Refresh reviews", () => loadReviews(r), "writer-quiet")));
        const result = node("section"); result.id = "writer-review-results"; result.setAttribute("aria-live", "polite"); panel.append(result);
        renderReviewResults(r); loadReviews(r);
    }
    async function submitReview(r) {
        if (r.busy) return;
        if (runtime.enabled !== true) { notify(runtime.message, true); return; }
        const e = r.scope === "scene" ? entry() : null;
        if (e && (dirty(e) || !e.document?.version)) { notify("Save your document before starting its review.", true); return; }
        const body = {kind: r.kind, provider: r.provider, effort: r.effort}; if (r.model) body.model = r.model; if (e) body.document_version = e.document.version;
        r.busy = true; r.notice = ""; renderReviewHost(r.scope);
        try {
            const job = await request(reviewEndpoint(r), "POST", body); r.jobs.unshift(job); r.selected = job.id; r.error = null;
        } catch (error) { r.notice = error.message; }
        finally { r.busy = false; if (reviewVisible(r)) renderReviewHost(r.scope); }
    }
    function renderReviewResults(r) {
        if (!reviewVisible(r)) return;
        const target = $("writer-review-results"); if (!target) return; target.replaceChildren();
        target.dataset.state = r.error ? "error" : r.loading ? "loading" : "ready";
        if (r.error) { target.append(node("p", r.error, "writer-assessment-error")); if (!r.jobs.length) return; }
        if (!r.jobs.length) { target.append(node("p", r.loading ? "Loading saved reviews…" : "No saved reviews yet. A review runs only when you start it.", "muted")); return; }
        const select = node("select"); select.setAttribute("aria-label", "Saved review");
        for (const job of r.jobs) { const o = node("option", at(job.created_at) + " · " + job.kind + " · " + job.status + " · " + (job.model || job.provider)); o.value = job.id; select.append(o); } select.value = r.selected;
        select.addEventListener("change", () => { r.selected = select.value; renderReviewResults(r); }); target.append(field("Saved review", select));
        const job = r.jobs.find(item => item.id === r.selected); if (!job) return;
        target.append(node("p", "Status: " + job.status + " · " + (job.model || job.provider) + " · " + job.effort + " reasoning", "muted"));
        const snapshots = (job.document_versions || []).map(v => (v.title || v.scene_id) + (v.source === "generated_draft" ? " · generated draft " + v.source_draft_number : " · document v" + v.version)).join("; ");
        if (snapshots) target.append(node("p", "Input versions: " + snapshots, "muted"));
        if (job.stale) target.append(node("p", "This review describes an earlier saved version. Your screenplay or project context has changed.", "writer-review-stale"));
        if (job.error) target.append(node("p", job.error, "writer-assessment-error"));
        if (["queued", "running"].includes(job.status)) target.append(node("p", job.status === "queued" ? "Queued — waiting for the Writer worker." : "Review in progress. The screenplay remains unchanged.", "muted"));
        if(job.intelligence)renderStoryProposal(r,job,target);
        if(job.proofreading)renderProofreadingProposal(r,job,target);
        if (job.result) {
            target.append(node("h3", "Review"), node("p", job.result.summary, "writer-review-summary"));
            for (const limit of job.result.scope_limits || []) target.append(node("p", limit, "writer-review-limit"));
            for (const finding of job.result.findings || []) {
                const card = node("article", undefined, "writer-live-finding " + (finding.severity === "strength" ? "writer-live-strength" : ""));
                card.append(node("div", finding.category + " · " + finding.severity, "muted"), node("h3", finding.title), node("p", finding.observation));
                for (const evidence of finding.evidence || []) {
                    card.append(node("blockquote", evidence.quote));
                    card.append(button("Open scene · version " + evidence.document_version, () => navigateEvidence(evidence), "writer-small-button"));
                }
                if (finding.suggested_next_step) card.append(node("p", finding.suggested_next_step));
                const decision = (job.decisions || []).find(item => item.finding_id === finding.id);
                if (decision) card.append(node("p", "Your decision: " + decision.decision + (decision.note ? " · " + decision.note : ""), "writer-author-decision"));
                card.append(row(...[["keep", "Keep as written"], ["address", "Address this"], ["dismiss", "Dismiss"]].map(([value, label]) => button(label, () => decideFinding(r, job, finding.id, value), "writer-quiet writer-small-button"))));
                if (r.scope === "scene" && job.status === "ready" && ["action", "complete"].includes(job.kind) && finding.severity !== "strength") { const revise = button("Request action revision", () => showRevisionRequest(r, job, finding, card), "writer-small-button"); revise.dataset.writerInference = "true"; revise.disabled = runtime.enabled !== true; card.append(revise); }
                target.append(card);
            }
            if (job.result.action_changes?.length) renderActionProposal(r, job, target);
        }
        const input = details("Inspect this review's saved inputs"); let loaded = false;
        input.addEventListener("toggle", async () => {
            if (!input.open || loaded) return; const data = node("pre", "Loading…", "writer-assignment-json"); input.append(data);
            try { const value = await request(r.projectPath + "/reviews/" + job.id + "/inputs"); data.textContent = JSON.stringify(value, null, 2); loaded = true; }
            catch (error) { data.textContent = error.message; }
        }); target.append(input);
    }
    function renderStoryProposal(r,job,target){
        const e=entry();if(!e)return;
        const result=job.intelligence,section=node("section",undefined,"writer-action-proposal"),choices=[];
        section.append(node("h3","Proposed story knowledge"),node("p",result.summary),node("p","Select only claims you agree with. Accepting a knowledge state replaces a matching fact/holder/phase entry. Warnings are advisory and cannot be accepted as facts.","muted"));
        const name=id=>workspace.characters.find(c=>c.id===id)?.name||"Unknown character";
        const add=(item,title,description)=>{
            const card=node("article",undefined,"writer-live-finding"),check=node("input");check.type="checkbox";check.checked=false;
            const label=node("label",undefined,"writer-action-target");label.append(check,node("span",title));card.append(label,node("p",description),node("blockquote",item.evidence.quote));section.append(card);
            choices.push({id:item.id,check});
        };
        for(const item of result.knowledge||[]){
            const x=item.entry;
            const holder=x.holder==="audience"?"Audience":name(x.character_id);
            const subject=x.about_character_id?" perceives "+name(x.about_character_id)+" as "+(knowledgeStates[x.perceived_state]||"unspecified"):"";
            add(item,holder+" · "+knowledgeStates[x.state]+subject+" · "+x.phase,x.fact+(x.detail?" — "+x.detail:"")+"\n"+item.rationale);
        }
        for(const item of result.observations||[])add(item,item.category==="character"?"Character: "+name(item.character_id):"Continuity",item.text);
        for(const warning of result.warnings||[]){
            const card=node("article",undefined,"writer-live-finding");
            card.append(node("h3","Possible issue — "+warning.title),node("p",warning.explanation),node("p","Related: "+warning.related_fact,"muted"),node("blockquote",warning.evidence.quote));section.append(card);
        }
        if(!choices.length)section.append(node("p","No new knowledge or observation proposals.","muted"));
        const expected=job.document_versions[0]?.version;
        const accept=button("Accept selected story proposals",async()=>{
            if(!e.document||dirty(e)||e.saving||job.stale||expected!==e.document.version){notify("Save your current scene and analyze the current version before accepting.",true);return;}
            const k=knowledgeEntry(e);
            if(k.dirty||k.saving){notify("Save your pending knowledge changes before accepting proposals.",true);return;}
            const ids=choices.filter(x=>x.check.checked).map(x=>x.id);
            if(!ids.length){notify("Select the proposals you want to accept.");return;}
            accept.disabled=true;k.saving=true;
            try{
                const saved=await request(r.projectPath+"/reviews/"+job.id+"/accept-story","POST",{expected_version:expected,expected_knowledge_revision:job.knowledge_revision,proposal_ids:ids});
                k.loaded=false;k.dirty=false;
                if(workspace&&e.key.startsWith(workspace.project.id+"/"))workspace.knowledge_ledger=[...(workspace.knowledge_ledger||[]).filter(x=>x.scene_id!==saved.scene_id),saved];
                if(reviewVisible(r)){r.notice="Selected proposals saved to knowledge revision "+saved.revision+". Review them in Knowledge.";await loadReviews(r);}
            }catch(error){if(reviewVisible(r))notify(error.message,true);}
            finally{k.saving=false;accept.disabled=false;}
        },"writer-primary");
        accept.disabled=!choices.length||job.stale||job.status!=="ready"||expected!==e.document?.version||dirty(e)||e.saving;
        section.append(accept);target.append(section);
    }

    function renderProofreadingProposal(r,job,target){
        const e=entry();if(!e)return;
        const result=job.proofreading,section=node("section",undefined,"writer-action-proposal"),choices=[];
        section.append(node("h3","Proposed proofreading corrections"),node("p",result.summary),node("p","Only selected speech text is changed. Character cues, parentheticals, action, block order, and all other dialogue remain unchanged.","muted"));
        for(const edit of result.edits||[]){
            const card=node("article",undefined,"writer-live-finding"),check=node("input");check.type="checkbox";check.checked=false;
            const label=node("label",undefined,"writer-action-target");label.append(check,node("span","Include correction"));
            card.append(label,node("p","Original","muted"),node("pre",edit.before,"writer-screenplay"),node("p","Proposed","muted"),node("pre",edit.after,"writer-screenplay"),node("p",edit.reason));section.append(card);
            choices.push({id:edit.speech_id,check});
        }
        if(!choices.length)section.append(node("p","No corrections proposed.","muted"));
        const expected=job.document_versions[0]?.version;
        const accept=button("Accept selected corrections",async()=>{
            if(!e.document||dirty(e)||e.saving||job.stale||expected!==e.document.version){notify("Save your current scene and proofread the current version before accepting.",true);return;}
            const ids=choices.filter(x=>x.check.checked).map(x=>x.id);
            if(!ids.length){notify("Select the corrections you want to accept.");return;}
            const revision=e.revision,baseline=new Map(e.document.blocks.map(b=>[b.id,JSON.stringify(b)]));
            e.saving=true;accept.disabled=true;
            try{
                const saved=await request(r.projectPath+"/reviews/"+job.id+"/accept-proofreading","POST",{expected_version:expected,proposal_ids:ids});
                if(e.revision===revision){e.document=saved;e.dirty=false;}
                else{
                    const next=new Map(saved.blocks.map(b=>[b.id,b]));
                    const blocks=e.document.blocks.map(b=>baseline.get(b.id)===JSON.stringify(b)?next.get(b.id)||b:b);
                    e.document={...saved,blocks};e.dirty=true;
                }
                e.versions=[];e.loaded=true;e.revision++;
                if(reviewVisible(r)){setSceneView("draft");notify(e.dirty?"Corrections saved. Newer unsaved edits are preserved.":"Selected corrections saved as document version "+saved.version+".");}
                else if(current(e))renderDocument(e);
            }catch(error){if(reviewVisible(r)||current(e))notify(error.message,true);}
            finally{e.saving=false;accept.disabled=false;updateDocumentStatus(e);}
        },"writer-primary");
        accept.disabled=!choices.length||job.stale||job.status!=="ready"||expected!==e.document?.version||dirty(e)||e.saving;
        section.append(accept);target.append(section);
    }

    async function decideFinding(r, job, findingId, decision) {
        const saved = await request(r.projectPath + "/reviews/" + job.id + "/decisions", "POST", {finding_id: findingId, decision, note: ""});
        if (saved?.id) r.jobs = r.jobs.map(item => item.id === saved.id ? saved : item); else await loadReviews(r);
        renderReviewResults(r);
    }
    function showRevisionRequest(r, job, finding, target) {
        if (runtime.enabled !== true) { notify(runtime.message, true); return; }
        const e = entry();
        if (!e?.document?.version || dirty(e)) { notify("Save your document before requesting an action revision.", true); return; }
        if (job.stale) { notify("This review is out of date. Review the current saved scene before requesting its revision.", true); return; }
        const existing = target.querySelector(".writer-action-request"); if (existing) { existing.remove(); return; }
        const form = node("section", undefined, "writer-action-request");
        form.append(node("h4", "Choose the action to revise"), node("p", "The selected writer can propose changes only to the selected action blocks. Your dialogue areas and exact words stay in place.", "muted"));
        const referenced = new Set((finding.evidence || []).map(item => item.block_id));
        const choices = [];
        for (const block of e.document.blocks.filter(item => item.type !== "dialogue_area")) {
            const input = node("input"); input.type = "checkbox"; input.checked = referenced.has(block.id); input.value = block.id;
            const label = node("label", undefined, "writer-action-target"); label.append(input, node("span", block.type.replaceAll("_", " ") + ": " + block.text.slice(0, 160))); form.append(label); choices.push(input);
        }
        if (!choices.length) { form.append(node("p", "This document has no action blocks to revise.", "muted")); target.append(form); return; }
        const local = node("select"); local.setAttribute("aria-label", "Action revision writer");
        const frontierOption=node("option","GPT-6.2 Astra — Low"); frontierOption.value="frontier:gpt-6.2-astra";local.append(frontierOption);
        local.value=frontierOption.value; form.append(field("Action writer", local));
        const submit = button("Revise selected action", async () => {
            const ids = choices.filter(input => input.checked).map(input => input.value);
            if (!ids.length) { notify("Select at least one action block to revise.", true); return; }
            if (!local.value) { notify("Choose an available writer.", true); return; }
            if (dirty(e)) { notify("Save the current document before requesting its revision.", true); return; }
            submit.disabled = true;
            try {
                const result = await request(r.endpoint, "POST", {kind: "action_revision", provider: local.value.startsWith("frontier:") ? "frontier" : "local", model: local.value.slice(local.value.indexOf(":")+1), effort: "low", document_version: e.document.version,
                    review_id: job.id, finding_ids: [finding.id], block_ids: ids});
                r.jobs.unshift(result); r.selected = result.id;
                if (reviewVisible(r)) { renderReviewResults(r); scheduleReviewPoll(r); }
            } catch (error) { if (reviewVisible(r)) notify(error.message, true); }
            finally { submit.disabled = false; }
        }, "writer-primary"); submit.dataset.writerInference = "true"; submit.disabled = runtime.enabled !== true; form.append(submit); target.append(form);
        request("/writer/projects/local-models").then(models => {
            if (!form.isConnected) return;
            for (const model of models) { const o = node("option", model.model+" — Local"); o.value = "local:"+model.model; local.append(o); }
        }).catch(() => { if (form.isConnected) form.append(node("p", "Local action writers unavailable.", "muted")); });
    }
    function renderActionProposal(r, job, target) {
        const e = r.scope === "scene" ? entry() : null;
        const expected = (job.document_versions || []).find(v => v.scene_id === scene?.id)?.version;
        const choices = [], section = node("section", undefined, "writer-action-proposal");
        section.append(node("h3", "Proposed action changes"), node("p", "Review the complete comparison before applying any change. Dialogue remains unchanged.", "muted"));
        for (const change of job.result.action_changes) {
            const item = node("article", undefined, "writer-live-finding");
            const check = node("input"); check.type = "checkbox"; check.checked = true;
            const label = node("label", undefined, "writer-action-target"); label.append(check, node("span", "Include this action change")); item.append(label);
            const columns = node("div", undefined, "writer-revision-compare"), before = node("div"), after = node("div");
            before.append(node("h4", "Saved current action"), node("pre", change.before)); after.append(node("h4", "Proposed action"), node("pre", change.after)); columns.append(before, after); item.append(columns);
            if (change.reason) item.append(node("p", change.reason)); section.append(item); choices.push({check, change});
        }
        const accept = button("Apply selected action changes", async () => {
            if (e?.saving) return;
            if (!e || dirty(e)) { notify("Save your pending edits before applying an action proposal.", true); return; }
            if (expected !== e.document?.version) { notify("This proposal targets an earlier saved version. Refresh the review before applying changes.", true); return; }
            const edits = choices.filter(item => item.check.checked).map(item => ({block_id: item.change.block_id, text: item.change.after}));
            if (!edits.length) { notify("Select at least one proposed action change."); return; }
            const revision = e.revision, baseline = new Map(e.document.blocks.map(block => [block.id, JSON.stringify(block)]));
            accept.disabled = true; e.saving = true;
            try {
                const saved = await request(e.endpoint + "/document/action-edits", "POST", {expected_version: expected, edits, label: "Author accepted action revision"});
                if (e.revision === revision) { e.document = saved; e.dirty = false; }
                else {
                    const savedBlocks = new Map(saved.blocks.map(block => [block.id, block]));
                    const blocks = e.document.blocks.map(block => baseline.get(block.id) === JSON.stringify(block) ? savedBlocks.get(block.id) || block : block);
                    e.document = {...saved, blocks}; e.dirty = true;
                }
                e.loaded = true; e.revision++; e.versions = [];
                if (reviewVisible(r)) setSceneView("draft");
                if (current(e)) { renderDocument(e); notify(e.dirty ? "Action changes saved. Your newer edits are still unsaved and have been retained." : "Selected action changes saved. Your dialogue was preserved."); }
            } catch (error) { if (reviewVisible(r) || current(e)) notify(error.message + " Your local document has been retained.", true); }
            finally { e.saving = false; accept.disabled = false; updateDocumentStatus(e); }
        }, "writer-primary");
        accept.disabled = !e?.document?.version || e.saving || dirty(e) || expected !== e.document.version || job.stale;
        section.append(accept);
        if (accept.disabled) section.append(node("p", "Apply requires the unchanged saved input version and no pending author edits.", "muted"));
        target.append(section);
    }
    function navigateEvidence(evidence) {
        const personScene = workspace?.scenes.find(item => item.id === evidence.scene_id); if (!personScene) return;
        if (handlers.openSceneById?.(personScene.id) === false) return;
        const e = entry(); if (e) { e.selected = evidence.block_id; loadDocument(e).then(() => { if (current(e)) renderDocument(e); }); }
        notify("Opened the current scene. The review evidence refers to saved version " + evidence.document_version + ".");
    }
    $("writer-scene-tabs").querySelectorAll("button").forEach(b => b.addEventListener("click", () => setSceneView(b.dataset.sceneView)));
    window.addEventListener("beforeunload", event => { if ([...documents.values()].some(e=>e.dirty||pendingEdits(e)) || [...knowledgeViews.values()].some(k=>k.dirty)) { event.preventDefault(); event.returnValue = ""; } });
    const visibility = () => {
        stopPoll(); if (root.hidden || document.hidden || !workspace) return;
        if (projectReview) loadReviews(reviewState(projectReview)); else if (scene && sceneView === "review") loadReviews(reviewState("scene"));
    };
    document.addEventListener("visibilitychange", visibility); document.addEventListener("workspace:page", visibility);
    window.addEventListener("pagehide", stopPoll);
    window.WriterWorkspace = {
        configure(value) { handlers = value || {}; },
        setProject(value) { if (workspace?.project.id !== value?.project.id) { scene = null; projectReview = null; stopPoll(); } workspace = value; },
        openScene(value) { scene = value; projectReview = null; focus = false; inspector = true; $("writer-scene-tabs").hidden = !value; setSceneView(value ? "draft" : "brief"); },
        closeScene() { scene = null; projectReview = null; stopPoll(); focus = false; applyFocus(); },
        attachLegacyHistory(element) { $("writer-run-history").replaceChildren(element); },
        canGenerateScene(sceneId) {
            if (!scene || scene.id !== sceneId) return true;
            const e = entry();
            return !dirty(e) && !e.saving;
        },
        generatedReady(sceneId, jobId) {
            if (!scene || scene.id !== sceneId) return;
            const e = entry();
            if (!e || e.document?.source_job_id === jobId || e.saving || dirty(e)) return;
            e.loaded = false;
            loadDocument(e, true);
        },
        openProjectReview(scope) { projectReview = scope; scene = null; focus = false; applyFocus(); renderReviewHost(scope); },
        hasPendingEdits() { return [...documents.values()].some(e=>e.dirty||pendingEdits(e)) || [...knowledgeViews.values()].some(k=>k.dirty); }
    };
    runtime.listeners.add(() => {
        if (!workspace) return;
        if (projectReview) renderReviewHost(projectReview); else if (scene && sceneView === "review") renderReviewHost("scene");
    });
    refreshRuntime();
})();
