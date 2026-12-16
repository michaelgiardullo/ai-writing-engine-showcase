/* Writer workspace: no model calls; all changes go through the local API. */
(() => {
    "use strict";
    const $ = id => document.getElementById(id);
    const base = "/writer/projects";
    const state = {workspace: null, scope: "project", character: null, editing: null, busy: false, sceneId: null, sceneOpen: false, sceneDirty: false, assessment: null, assessmentDirty: false, assessmentEpoch: 0};
    // Retain only human text between scene views, never screenplay or research
    // payloads. Unsaved annotations must survive polling and scene switches.
    const newRunAnnotations = new Map(), editedRunAnnotations = new Map();
    const scopeLabels = {project: "Project notes", character: "Character notes", continuity: "Continuity notes"};
    const scopeHelp = {
        project: "Story premise, treatment, world rules, themes, creative direction and anything else you want to carry forward.",
        character: "Personality, history, goals, relationships, secrets and how this character speaks or behaves.",
        continuity: "Your continuity constraints and planned facts stay separate from observations established in saved scenes."
    };

    async function request(path, method = "GET", body, signal) {
        if (method === "POST" && /\/(?:writing|research|assessment(?:\/answers)?)$/.test(path) && !window.WriterRuntime?.enabled()) {
            throw new Error(window.WriterRuntime?.message() || "Writer execution availability has not been confirmed.");
        }
        const options = {method, signal, cache: "no-store"};
        if (body !== undefined) {
            options.headers = {"Content-Type": "application/json"};
            options.body = JSON.stringify(body);
        }
        const response = await fetch(path, options);
        if (!response.ok) {
            const result = await response.json().catch(() => ({}));
            const detail = typeof result.detail === "string" ? result.detail : "Request failed (" + response.status + ")";
            throw new Error(detail);
        }
        return response.json();
    }

    // Every scene view owns its timers and in-flight reads. A pause aborts work
    // while retaining the small selection state; disposal releases the view.
    function createViewScope() {
        let stopped = false, paused = false, generation = 0;
        const requests = new Set(), polls = new Set(), disposers = new Set();
        const active = () => !stopped && !paused;
        const aborted = () => new DOMException("View changed", "AbortError");
        function schedule(poll, delay = poll.delay) {
            if (!active() || poll.timer !== null || poll.running) return;
            poll.timer = window.setTimeout(async () => {
                poll.timer = null;
                if (!active()) return;
                poll.running = true;
                try { await poll.work(); }
                catch (error) { if (error.name !== "AbortError") console.error(error); }
                finally { poll.running = false; schedule(poll); }
            }, delay);
        }
        function pause() {
            paused = true; generation++;
            for (const poll of polls) { window.clearTimeout(poll.timer); poll.timer = null; }
            for (const controller of requests) controller.abort();
            requests.clear();
        }
        return {
            active,
            async request(url, method = "GET", body, signal) {
                if (!active()) throw aborted();
                const controller = new AbortController(), epoch = generation;
                const cancel = () => controller.abort();
                if (signal?.aborted) cancel();
                else signal?.addEventListener("abort", cancel, {once: true});
                requests.add(controller);
                try {
                    const value = await request(url, method, body, controller.signal);
                    if (!active() || epoch !== generation) throw aborted();
                    return value;
                } finally {
                    requests.delete(controller);
                    signal?.removeEventListener("abort", cancel);
                }
            },
            poll(work, delay) { const poll = {work, delay, timer: null, running: false}; polls.add(poll); schedule(poll); },
            cleanup(work) { disposers.add(work); },
            pause,
            resume() { if (stopped) return; paused = false; for (const poll of polls) schedule(poll, 0); },
            dispose() {
                if (stopped) return;
                pause(); stopped = true;
                for (const dispose of disposers) dispose();
                disposers.clear(); polls.clear();
            }
        };
    }

    function status(message) { $("writer-status").textContent = message; }
    function path() { return base + "/" + state.workspace.project.id; }
    function timestamp(value) { return new Date(value).toLocaleString(); }

    // Serialize workspace requests and prevent switching context mid-save.
    async function run(operation) {
        if (state.busy) return;
        state.busy = true;
        const controls = [...$("writer").querySelectorAll("button, input, textarea, select")];
        const previous = controls.map(control => control.disabled);
        controls.forEach(control => { control.disabled = true; });
        status("");
        try { await operation(); }
        catch (error) { status(error.message || "Writer operation failed."); }
        finally {
            state.busy = false;
            controls.forEach((control, i) => { control.disabled = previous[i] || control.dataset.writerInference === "true" && !window.WriterRuntime?.enabled(); });
        }
    }

    // A switch must not silently discard a note currently being composed.
    function confirmDiscard() {
        return (!$("writer-note-text").value.trim() && !state.sceneDirty && !state.assessmentDirty) || window.confirm("Discard unsaved changes?");
    }

    function resetEditor() {
        state.editing = null;
        $("writer-note-text").value = "";
        $("writer-save-note").textContent = "Save note";
        $("writer-cancel-edit").hidden = true;
    }

    function node(tag, text, className) {
        const element = document.createElement(tag);
        if (text !== undefined) element.textContent = text;
        if (className) element.className = className;
        return element;
    }

    // Copy the exact stored record, without requiring the details to be expanded.
    function copyButton(label, value) {
        const button = node("button", label, "writer-copy-button");
        button.type = "button";
        button.addEventListener("click", async event => {
            event.preventDefault();
            event.stopPropagation();
            const text = typeof value === "string" ? value : JSON.stringify(value, null, 2);
            try {
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    try { await navigator.clipboard.writeText(text); }
                    catch { fallbackCopy(text); }
                } else {
                    fallbackCopy(text);
                }
                button.textContent = "Copied";
                button.setAttribute("aria-label", label + " — copied");
            } catch {
                button.textContent = "Copy failed — retry";
                button.setAttribute("aria-label", label + " — copy failed");
                status("Clipboard access failed. Retry or select and copy the expanded content.");
            }
            window.setTimeout(() => {
                button.textContent = label;
                button.setAttribute("aria-label", label);
            }, 1800);
        });
        return button;
    }

    function fallbackCopy(text) {
        const active = document.activeElement;
        const field = node("textarea", undefined, "writer-copy-fallback");
        field.value = text;
        field.readOnly = true;
        document.body.append(field);
        try {
            field.select();
            if (!document.execCommand("copy")) throw new Error("Clipboard unavailable");
        } finally {
            field.remove();
            if (active && typeof active.focus === "function") active.focus();
        }
    }

    function copyableDetails(details, label, value) {
        const row = node("div", undefined, "writer-copy-row");
        row.append(details, copyButton(label, value));
        return row;
    }

    async function showProjects() {
        const projects = await request(base);
        const list = $("writer-projects");
        list.replaceChildren();
        if (!projects.length) list.append(node("p", "No projects yet. Create your first screenplay.", "muted"));
        for (const project of projects) {
            const button = node("button", project.title, "writer-project-row");
            button.type = "button";
            button.dataset.projectId = project.id;
            button.append(node("div", "Updated " + timestamp(project.updated_at), "muted"));
            button.addEventListener("click", () => run(() => openProject(project.id)));
            list.append(button);
        }
        state.workspace = null;
        window.WriterWorkspace?.setProject(null);
        $("writer-page-heading").hidden = false;
        $("writer-page-description").hidden = false;
        resetEditor();
        closeScene();
        $("writer-project-list").hidden = false;
        $("writer-workspace").hidden = true;
    }

    async function openProject(id) {
        state.workspace = await request(base + "/" + id);
        state.scope = "project";
        state.character = null;
        resetEditor();
        closeScene();
        renderWorkspace();
    }

    function renderNoteList(id, notes, editable) {
        const list = $(id);
        list.replaceChildren();
        if (!notes.length) list.append(node("p", editable ? "No notes yet." : "No generated notes yet.", "muted"));
        for (const note of notes) {
            const card = node("article", undefined, "writer-note-card");
            card.append(node("div", timestamp(note.updated_at), "muted"));
            card.append(node("p", note.text));
            if (note.source_scene_id) card.append(node("div", "Source scene: " + note.source_scene_id, "muted"));
            const actions = node("div", undefined, "writer-note-actions");
            if (editable) {
                const edit = node("button", "Edit");
                edit.type = "button";
                edit.addEventListener("click", () => {
                    if (state.busy || !confirmDiscard()) return;
                    state.editing = note.id;
                    $("writer-note-text").value = note.text;
                    $("writer-save-note").textContent = "Save changes";
                    $("writer-cancel-edit").hidden = false;
                    $("writer-note-text").focus();
                });
                actions.append(edit);
            }
            const remove = node("button", "Delete", "writer-delete-note");
            remove.type = "button";
            remove.addEventListener("click", () => {
                if (state.busy) return;
                const warning = note.author === "gemma"
                    ? "Permanently delete this Gemma note from the project?"
                    : "Permanently delete this note?";
                if (!window.confirm(warning)) return;
                run(async () => {
                    await request(path() + "/notes/" + note.id, "DELETE");
                    if (state.editing === note.id) resetEditor();
                    // Remove from the current view even if the next read fails.
                    state.workspace.notes = state.workspace.notes.filter(n => n.id !== note.id);
                    renderWorkspace();
                    await reloadWorkspace();
                    status("Note deleted.");
                });
            });
            actions.append(remove);
            card.append(actions);
            list.append(card);
        }
    }

    function renderWorkspace() {
        const {project, characters, notes} = state.workspace;
        window.WriterWorkspace?.setProject(state.workspace);
        $("writer-page-heading").hidden = true;
        $("writer-page-description").hidden = true;
        $("writer-project-list").hidden = true;
        $("writer-workspace").hidden = false;
        $("writer-open-title").textContent = project.title;
        $("writer-updated").textContent = "Updated " + timestamp(project.updated_at);
        document.querySelectorAll("[data-writer-scope]").forEach(button => {
            button.setAttribute("aria-pressed", String(button.dataset.writerScope === state.scope));
        });
        $("writer-characters").hidden = state.scope !== "character";
        $("writer-scenes").hidden = state.scope !== "scenes";
        $("writer-project-review-view").hidden = !["overview", "readers"].includes(state.scope);
        if (["overview", "readers"].includes(state.scope)) {
            $("writer-note-panel").hidden = true;
            window.WriterWorkspace?.openProjectReview(state.scope);
            return;
        }
        if (state.scope === "scenes") {
            $("writer-note-panel").hidden = true;
            renderScenes();
            return;
        }
        const select = $("writer-character-select");
        select.replaceChildren();
        for (const character of characters) {
            const option = node("option", character.name);
            option.value = character.id;
            select.append(option);
        }
        if (!characters.some(character => character.id === state.character)) {
            state.character = characters.length ? characters[0].id : null;
        }
        if (state.character) select.value = state.character;
        $("writer-note-panel").hidden = state.scope === "character" && !state.character;
        $("writer-note-heading").textContent = scopeLabels[state.scope];
        $("writer-note-help").textContent = scopeHelp[state.scope];
        const visible = notes.filter(note => note.scope === state.scope &&
            (state.scope !== "character" || note.character_id === state.character));
        const continuity = state.scope === "continuity";
        $("writer-author-note-section").hidden = false;
        $("writer-note-columns").classList.toggle("writer-continuity-only", false);
        renderNoteList("writer-user-notes", visible.filter(note => note.author === "user"), true);
        renderNoteList("writer-gemma-notes", visible.filter(note => note.author === "gemma"), false);
        const approved=$("writer-approved-observations");
        if(approved){
            approved.replaceChildren();
            const observations=(state.workspace.knowledge_ledger||[]).flatMap(k=>(k.observations||[]).map(o=>({o,k})))
                .filter(({o})=>o.category===state.scope && (state.scope!=="character"||o.character_id===state.character));
            for(const {o,k} of observations){
                const card=node("article",undefined,"writer-note-card");
                const title=state.workspace.scenes.find(s=>s.id===k.scene_id)?.title||"Scene "+k.scene_position;
                card.append(node("div",title+" · approved from document v"+o.document_version,"muted"),node("p",o.text),
                    node("blockquote",o.quote));
                const open=node("button","Open scene knowledge");open.type="button";
                open.addEventListener("click",()=>{
                    if(state.busy||!confirmDiscard())return;
                    const selected=state.workspace.scenes.find(s=>s.id===k.scene_id);
                    if(!selected)return;
                    state.scope="scenes";resetEditor();renderWorkspace();openScene(selected);
                    document.querySelector('[data-scene-view="knowledge"]')?.click();
                });card.append(open);approved.append(card);
            }
            if(!observations.length)approved.append(node("p","No approved observations in this section yet.","muted"));
        }
        const archived = $("writer-legacy-continuity");
        const legacy = visible.filter(note => note.author === "user");
        archived.hidden = true;
    }

    async function reloadWorkspace() {
        state.workspace = await request(path());
        renderWorkspace();
    }

    document.querySelector('[data-page="writer"]').addEventListener("click", () => {
        if (!state.workspace) run(showProjects);
    });
    $("writer-back").addEventListener("click", () => {
        if (confirmDiscard()) run(showProjects);
    });
    $("writer-new-project").addEventListener("submit", event => {
        event.preventDefault();
        run(async () => {
            const project = await request(base, "POST", {title: $("writer-project-title").value});
            $("writer-project-title").value = "";
            await openProject(project.id);
            status("Project created.");
        });
    });
    document.querySelectorAll("[data-writer-scope]").forEach(button => {
        button.addEventListener("click", () => {
            if (state.busy || state.scope === button.dataset.writerScope || !confirmDiscard()) return;
            state.scope = button.dataset.writerScope;
            resetEditor();
            closeScene();
            renderWorkspace();
            status("");
        });
    });
    $("writer-new-character").addEventListener("submit", event => {
        event.preventDefault();
        if (!confirmDiscard()) return;
        run(async () => {
            const character = await request(path() + "/characters", "POST", {name: $("writer-character-name").value});
            $("writer-character-name").value = "";
            state.character = character.id;
            resetEditor();
            await reloadWorkspace();
            status("Character added.");
        });
    });
    $("writer-character-select").addEventListener("change", event => {
        if (state.busy || !confirmDiscard()) {
            event.target.value = state.character;
            return;
        }
        state.character = event.target.value;
        resetEditor();
        renderWorkspace();
        status("");
    });
    $("writer-note-form").addEventListener("submit", event => {
        event.preventDefault();
        run(async () => {
            const text = $("writer-note-text").value;
            if (state.editing) {
                await request(path() + "/notes/" + state.editing, "PATCH", {text});
            } else {
                await request(path() + "/notes", "POST", {
                    scope: state.scope, character_id: state.scope === "character" ? state.character : null, text
                });
            }
            // Clear once the write succeeds, even if the subsequent refresh fails.
            resetEditor();
            await reloadWorkspace();
            status("Note saved locally.");
        });
    });
    $("writer-cancel-edit").addEventListener("click", () => {
        if (confirmDiscard()) resetEditor();
    });
    const sceneFields = {
        title: "writer-scene-title", outline: "writer-scene-outline", target_words: "writer-scene-words",
        setting: "writer-scene-setting", goal: "writer-scene-goal", conflict: "writer-scene-conflict", outcome: "writer-scene-outcome", restrictions: "writer-scene-restrictions",
        creative_instructions: "writer-scene-instructions",
        character_knowledge: "writer-character-knowledge", audience_knowledge: "writer-audience-knowledge"
    };

    // Convert older structured author inputs into editable prose.
    const characterDirectionLabels = {
        objective: "Objective", knowledge: "Knowledge", must_not_know: "Must not know",
        discoveries: "Discoveries", additional_direction: "Additional direction"
    };
    const audienceDirectionLabels = {
        prior_knowledge: "Prior knowledge", beliefs_or_suspicions: "Beliefs or suspicions",
        revelations: "Revelations", withheld_information: "Withheld information",
        emotional_progression: "Emotional progression"
    };
    function directionText(values, labels) {
        return Object.entries(labels).filter(([key]) => values?.[key])
            .map(([key,label]) => label + ": " + values[key]).join("\n");
    }
    function closeScene() {
        window.WriterWorkspace?.closeScene();
        state.sceneId = null;
        state.sceneOpen = false;
        state.sceneDirty = false;
        $("writer-scene-editor").hidden = true;
        $("writer-scene-list-panel").hidden = false;
        $("writer-scene-form").reset();
        clearAssessment();
    }

    function renderScenes() {
        const list = $("writer-scene-list");
        list.replaceChildren();
        if (!state.workspace.scenes.length) list.append(node("p", "No scenes yet.", "muted"));
        for (const scene of state.workspace.scenes) {
            const button = node("button", String(scene.position).padStart(3, "0") + " — " + scene.title, "writer-project-row");
            button.type = "button";
            button.dataset.sceneId = scene.id;
            button.append(node("div", scene.target_words + " target words · brief saved", "muted"));
            button.addEventListener("click", () => {
                if (!state.busy && confirmDiscard()) openScene(scene);
            });
            list.append(button);
        }
        $("writer-scene-editor").hidden = !state.sceneOpen;
    }

    function openScene(scene = null) {
        state.sceneId = scene ? scene.id : null;
        state.sceneOpen = true;
        state.sceneDirty = false;
        $("writer-scene-heading").textContent = scene ? String(scene.position).padStart(2, "0") + " / " + scene.title : "New scene";
        for (const [field, id] of Object.entries(sceneFields)) {
            $(id).value = scene ? (scene[field] ?? "") : (field === "target_words" ? 500 : "");
        }
        // Convert older structured author inputs into editable prose on first open.
        // Once saved, prose becomes authoritative; no hidden legacy instructions.
        if (scene) {
            const names = new Map(state.workspace.characters.map(c => [c.id,c.name]));
            if (!scene.character_knowledge) {
                $("writer-character-knowledge").value = (scene.character_directions || [])
                    .map(d => (names.get(d.character_id) || d.character_id) + ":\n" + directionText(d, characterDirectionLabels)).join("\n\n");
            }
            if (!scene.audience_knowledge) {
                $("writer-audience-knowledge").value = directionText(scene.audience_direction, audienceDirectionLabels);
            }

        }
        const cast = $("writer-scene-cast");
        cast.replaceChildren();
        for (const character of state.workspace.characters) {
            const label = node("label");
            const checkbox = node("input");
            checkbox.type = "checkbox";
            checkbox.value = character.id;
            checkbox.checked = !!scene && scene.character_ids.includes(character.id);
            label.append(checkbox, document.createTextNode(character.name));
            cast.append(label);
        }
        if (!state.workspace.characters.length) {
            cast.append(node("p", "No registered characters. Add characters in Character notes, or save a scene without a cast.", "muted"));
        }
        $("writer-scene-editor").hidden = false;
        $("writer-scene-list-panel").hidden = true;
        window.WriterWorkspace?.openScene(scene);
        clearAssessment();
        if (scene) loadAssessment();
    }

    // One reusable Director panel. Returned questions are rendered as text,
    // never HTML or executable instructions.
    let assessmentView = null, assessmentRequest = null, modelCatalog = null, modelCatalogAt = 0;
    function assessmentPath() {
        return path() + "/scenes/" + state.sceneId + "/assessment";
    }

    function clearAssessment() {
        assessmentView?.dispose();
        assessmentView = null;
        assessmentRequest?.abort();
        assessmentRequest = null;
        state.assessmentEpoch++;
        state.assessment = null;
        state.assessmentDirty = false;
        state.writingView = null;
        $("writer-assessment").replaceChildren();
        $("writer-assessment").hidden = true;
    }

    function renderWritingPipeline(panel, view) {
        const section = node("section", undefined, "writer-generation");
        const sceneId = state.sceneId;
        const endpoint = path() + "/scenes/" + sceneId;
        const current = () => view.active() && section.isConnected && state.sceneId === sceneId;
        const localGroup = node("fieldset", undefined, "writer-local-models");
        localGroup.append(node("legend", "Local LLM for RAG research"));
        const localRows = node("div"); localGroup.append(localRows);
        const writerLabel = node("label", "Scene writing model");
        const writerSelect = node("select"); writerSelect.setAttribute("aria-label","Scene writing model"); writerLabel.append(writerSelect);
        const evidenceLabel=node("label","Frontier research payload");
        const evidenceSelect=node("select");evidenceSelect.setAttribute("aria-label","Frontier research payload");evidenceLabel.append(evidenceSelect);
        for(const [value,label] of [["prepared","Local summary + skeleton + all selected original passages"],["full","All selected original passages (baseline)"]]){
            const option=node("option",label);option.value=value;evidenceSelect.append(option);
        }
        const writerEffortLabel = node("label","Writer reasoning");
        const writerEffortSelect = node("select"); writerEffortSelect.setAttribute("aria-label","Writer reasoning"); writerEffortLabel.append(writerEffortSelect);
        const temperatureLabel = node("label", "Writing temperature", "writer-temperature");
        const temperature = node("select"); temperature.setAttribute("aria-label", "Writing temperature");
        for (const value of [0.5, 0.75, 1.0, 1.25]) {
            const choice = node("option", value.toFixed(2)); choice.value = String(value); temperature.append(choice);
        }
        temperature.value = "0.5"; temperatureLabel.append(temperature);
        const form = node("div", undefined, "writer-generation-options");
        const assignmentLabel = node("label", "Director research assignment reasoning");
        const assignmentSelect = node("select"); assignmentSelect.setAttribute("aria-label","Director research assignment reasoning"); assignmentSelect.title="Applies to new or unfinished assignments. Approved assignments are reused." ; assignmentLabel.append(assignmentSelect);
        form.append(assignmentLabel);
        const availability = node("p", "Loading available frontier models…", "muted");
        const resumeNotice = node("p", undefined, "writer-resume-notice");
        resumeNotice.hidden = true;
        const button = node("button", "Pre-screen & Generate Scene Skeleton", "writer-prescreen-primary");
        button.type = "button"; button.disabled = true; button.dataset.writerInference = "true";
        const jobStatus = node("p", "Checking saved writing job…", "muted");
        jobStatus.setAttribute("role", "status");
        const runMetadata = node("div", undefined, "writer-run-metadata");
        const newLabelCaption = node("label", "Run label (optional)"), newLabel = node("input");
        newLabel.type = "text"; newLabel.maxLength = 120; newLabel.setAttribute("aria-label", "New run label");
        newLabel.placeholder = "e.g. Run 3 — Director research audit"; newLabelCaption.append(newLabel);
        const newNotesCaption = node("label", "Run notes (optional)"), newNotes = node("textarea");
        newNotes.rows = 3; newNotes.maxLength = 4000; newNotes.setAttribute("aria-label", "New run notes");
        newNotes.placeholder = "What are you testing or comparing in this run?"; newNotesCaption.append(newNotes);
        const pendingAnnotation = newRunAnnotations.get(endpoint);
        newLabel.value = pendingAnnotation?.run_label || ""; newNotes.value = pendingAnnotation?.run_notes || "";
        const rememberNewAnnotation = () => {
            if (newLabel.value || newNotes.value) newRunAnnotations.set(endpoint, {run_label: newLabel.value, run_notes: newNotes.value});
            else newRunAnnotations.delete(endpoint);
        };
        newLabel.addEventListener("input", rememberNewAnnotation); newNotes.addEventListener("input", rememberNewAnnotation);
        runMetadata.append(newLabelCaption, newNotesCaption,
            node("p", "Label and describe this run so you can compare it with earlier runs. These notes stay in history; creative instructions belong in the scene brief or character notes.", "muted"));
        const history = node("section", undefined, "writer-draft-results");
        history.append(node("h3", "Saved drafts and Director notes"));
        const historyStatus = node("p", "Loading saved history…", "muted");
        const historyControls = node("div", undefined, "writer-history-controls");
        const runLabel = node("label", "Writing run"), runSelect = node("select");
        runSelect.setAttribute("aria-label", "Writing run"); runSelect.disabled = true; runLabel.append(runSelect);
        const versionLabel = node("label", "Draft and its Director review"), versionSelect = node("select");
        versionSelect.setAttribute("aria-label", "Draft and its Director review"); versionSelect.disabled = true; versionLabel.append(versionSelect);
        historyControls.append(runLabel, versionLabel);
        const pagination = node("div", undefined, "writer-copy-toolbar");
        const newer = node("button", "Newer runs"), older = node("button", "Older runs");
        newer.type = older.type = "button"; newer.hidden = older.hidden = true;
        pagination.append(newer, older);
        const annotation = node("section", undefined, "writer-saved-run-annotation");
        annotation.hidden = true;
        const savedLabelCaption = node("label", "Run label"), savedLabel = node("input");
        savedLabel.type = "text"; savedLabel.maxLength = 120; savedLabel.setAttribute("aria-label", "Saved run label"); savedLabelCaption.append(savedLabel);
        const savedNotesCaption = node("label", "Run notes"), savedNotes = node("textarea");
        savedNotes.rows = 3; savedNotes.maxLength = 4000; savedNotes.setAttribute("aria-label", "Saved run notes"); savedNotesCaption.append(savedNotes);
        const annotationTools = node("div", undefined, "writer-copy-toolbar");
        const saveAnnotation = node("button", "Save run notes"); saveAnnotation.type = "button";
        const annotationStatus = node("span", undefined, "muted"); annotationStatus.setAttribute("role", "status");
        annotationTools.append(saveAnnotation, annotationStatus);
        const researchStatus = node("p", undefined, "muted writer-run-research-status");
        const inputs = node("details", undefined, "writer-run-inputs");
        inputs.append(node("summary", "Inspect this run’s saved inputs"));
        const inputContent = node("div"); inputs.append(inputContent);
        const researchInspector = node("details", undefined, "writer-run-research-history");
        researchInspector.append(node("summary", "Inspect this run’s research history"));
        const researchInspectionStatus = node("p", undefined, "muted");
        const researchSelection = node("label", "Research step"), researchSelect = node("select");
        researchSelect.setAttribute("aria-label", "Research step"); researchSelect.disabled = true; researchSelection.hidden = true;
        researchSelection.append(researchSelect);
        const researchContent = node("div");
        researchInspector.append(researchInspectionStatus, researchSelection, researchContent);
        annotation.append(savedLabelCaption, savedNotesCaption, annotationTools, researchStatus, inputs, researchInspector);
        const versionContent = node("div", undefined, "writer-selected-version");
        history.append(historyStatus, historyControls, pagination, annotation, versionContent);
        section.append(node("h3", "Scene writing"), localGroup, writerLabel, writerEffortLabel, evidenceLabel, temperatureLabel, form, availability,
            node("p", "Context and output limits are checked. If a scene is too large, you’ll see how to shorten or split it; saved drafts are retained.", "muted"),
            resumeNotice, runMetadata, button, jobStatus, history);
        panel.append(section);
        window.WriterWorkspace?.attachLegacyHistory(history);

        const saved = state.writingView?.sceneId === sceneId ? state.writingView : null;
        let assignmentEffort=saved?.assignmentEffort || "low";
        let writerChoice=saved?.writerChoice || "frontier:gpt-6.2-astra", writerEffort=saved?.writerEffort || "low";
        evidenceSelect.value=saved?.evidenceMode || "prepared";
        evidenceSelect.addEventListener("change",()=>updateControls());
        let models = [], job = null;
        let localModels = [], localModel = saved?.localModel || null, localDiscoveryDone = false, discoveringLocal = false;
        if (saved) temperature.value = saved.writingTemperature || "0.5";
        const preferredLocal = () => localModels.find(m => m.model === "gemma4:12b")?.model || localModels.find(m => m.model === "qwen3:14b")?.model || localModels[0]?.model || null;
        const writerProvider = () => writerChoice.startsWith("frontier:") ? "frontier" : "local";
        const writerModel = () => writerChoice.slice(writerChoice.indexOf(":")+1);
        const savedWriter = () => job?.options?.writer_provider === "frontier" ? "frontier:"+(job.options.writer_model || "gpt-6.2-astra") : "local:"+(job?.options?.writer_model || savedLocal() || "");
        function renderWriterModels() {
            writerSelect.replaceChildren();
            const choices = [{value:"frontier:gpt-6.2-astra",label:"GPT-6.2 Astra (frontier)",available:models.some(m=>m.model==="gpt-6.2-astra")},
                ...localModels.map(m=>({value:"local:"+m.model,label:m.model+" (local)",available:true}))];
            if (!choices.some(x=>x.value===writerChoice)) choices.push({value:writerChoice,label:writerModel()+" (unavailable)",available:false});
            for (const item of choices) {
                const o=node("option",item.label+(item.available?"":" — unavailable"));o.value=item.value;o.disabled=!item.available;writerSelect.append(o);
            }
            writerSelect.value=writerChoice;
            if (writerProvider()==="frontier" && models.length) fillEfforts(writerEffortSelect,"gpt-6.2-astra",writerEffort);
        }
        writerSelect.addEventListener("change",()=>{writerChoice=writerSelect.value;if(writerProvider()==="frontier") fillEfforts(writerEffortSelect,"gpt-6.2-astra",writerEffort);updateControls();});
        writerEffortSelect.addEventListener("change",()=>{writerEffort=writerEffortSelect.value;updateControls();});
        const savedLocal = () => job?.options?.local_model || preferredLocal();
        const localMatches = () => localModel === savedLocal() && writerChoice===savedWriter() &&
            (writerProvider()==="frontier" ? writerEffort===(job?.options?.writer_effort || "low") && evidenceSelect.value===(job?.options?.evidence_mode || "full") :
            Number(temperature.value) === (job?.options?.writing_temperature ?? 0.5));
        function renderLocalModels() {
            localRows.replaceChildren();
            if (localModel === null && localDiscoveryDone) localModel = savedLocal();
            const available = [...localModels];
            if (localModel && !available.some(m => m.model === localModel)) available.push({model:localModel, unavailable:true});
            for (const item of available) {
                const label = node("label");
                const radio = node("input"); radio.type = "radio"; radio.name = "writer-local-model"; radio.value = item.model;
                radio.checked = item.model === localModel;
                radio.disabled = !!item.unavailable;
                radio.setAttribute("aria-label", item.model);
                const names = {"gemma4:12b":"Gemma 12B","qwen3:14b":"Qwen3 14B","qwen3:4b":"Qwen3 4B"};
                const size = Number.isFinite(item.size_bytes) ? " — " + (item.size_bytes / 1e9).toFixed(1) + " GB" : "";
                label.append(radio, document.createTextNode((names[item.model] || item.model) + size + (item.unavailable ? " (unavailable)" : "")));
                radio.addEventListener("change", () => { if (radio.checked) { localModel = radio.value; renderLocalModels(); updateControls(); } });
                localRows.append(label);
            }
        }
        async function discoverLocalModels() {
            if (discoveringLocal || localDiscoveryDone || !current()) return;
            discoveringLocal = true;
            try {
                const available = await view.request(base + "/local-models");
                if (!current()) return;
                localModels = available;
            } catch (error) {
                if (!current() || error.name === "AbortError") return;
                localModels = [];
            } finally {
                discoveringLocal = false;
                if (current()) { localDiscoveryDone = true; renderLocalModels(); renderWriterModels(); updateControls(); }
            }
        }
        temperature.addEventListener("change", () => updateControls());
        let polling = false, submitting = false, initialized = false, discoveryDone = false, discovering = false;
        let selectedRunId = saved?.selectedRunId || null, selectedNumber = saved?.selectedNumber ?? null;
        let followRun = saved?.followRun ?? true, followVersion = saved?.followVersion ?? true;
        let runs = [], manifest = null, historyCursor = saved?.historyCursor || null;
        const cursorStack = [...(saved?.cursorStack || [])];
        let historyEpoch = 0, manifestEpoch = 0, detailEpoch = 0;
        let detailController = null, historyController = null, manifestController = null;
        let inputController = null, inputEpoch = 0, inputRunId = null, inputVersionKey = null, annotationJob = null;
        let researchHistoryController = null, researchDetailController = null, researchEpoch = 0, researchDetailEpoch = 0;
        let researchHistoryKey = null, researchDetailKey = null, researchSummaries = [], researchNumber = null, followResearch = true;
        const annotationsSaving = new Set();
        let lastJobVersion = null, lastDetailKey = null;
        view.cleanup(() => {
            detailController?.abort();
            historyController?.abort(); manifestController?.abort();
            inputController?.abort(); inputContent.replaceChildren();
            researchHistoryController?.abort(); researchDetailController?.abort(); researchContent.replaceChildren(); researchSelect.replaceChildren();
            state.writingView = {sceneId,
                localModel, writingTemperature: temperature.value, assignmentEffort, writerChoice, writerEffort, evidenceMode:evidenceSelect.value,
                selectedRunId, selectedNumber, followRun, followVersion, historyCursor, cursorStack: [...cursorStack]};
            versionContent.replaceChildren();
        });
        const effortNames = {low: "Low", medium: "Medium", high: "High", xhigh: "Extra High", max: "Max", ultra: "Ultra"};
        const option = (value, label) => { const o = node("option", label); o.value = String(value); return o; };
        const annotationKey = id => endpoint + "/writing/" + id;
        const annotationValue = run => ({run_label: run?.run_label || "", run_notes: run?.run_notes || ""});
        const runCaption = run => (run.run_label?.trim() || timestamp(run.created_at)) +
            (run.run_label?.trim() ? " · " + timestamp(run.created_at) : "") + " — " + run.status.replaceAll("_", " ") +
            " · " + run.revisions_done + "/" + run.options.revisions.length + " revisions";
        function renderRunChoices() {
            runSelect.replaceChildren();
            for (const run of runs) runSelect.append(option(run.id, runCaption(run)));
            if (selectedRunId) runSelect.value = selectedRunId;
        }
        function closeInputs() {
            inputEpoch++; inputController?.abort(); inputController = null;
            inputRunId = inputVersionKey = null; inputs.open = false; inputContent.replaceChildren();
        }
        function closeResearchHistory() {
            researchEpoch++; researchDetailEpoch++;
            researchHistoryController?.abort(); researchDetailController?.abort();
            researchHistoryKey = researchDetailKey = null; researchSummaries = []; researchNumber = null; followResearch = true;
            researchInspector.open = false; researchInspectionStatus.textContent = "";
            researchSelect.replaceChildren(); researchSelect.disabled = true; researchSelection.hidden = true; researchContent.replaceChildren();
        }
        function describeResearch(run) {
            const count = run.reference_count;
            const recent = run.last_research_outcome === "no_useful_results" ? " The latest requested research found no useful additions." :
                run.last_research_outcome === "selected_not_admitted" ? " The latest requested research found passages, but none entered the writing context. The research history records why." : "";
            if (["used", "reused", "complete", "supplemented"].includes(run.research_status)) {
                if (count > 0) return "Research used · " + count + " selected " + (count === 1 ? "passage" : "passages") + ". Inspect this run’s research history for sources." + recent;
                if (count === 0) return "Research report saved, but no research passages were selected for writing." + recent;
                return "A research report was saved; the selected passage count is not available for this run." + recent;
            }
            if (["unavailable", "not_used", "none", "disabled"].includes(run.research_status)) return "This run’s saved inputs record no research passages." + recent;
            if (run.research_status === "pending") return "Research has not completed for this run yet.";
            if (run.audit_version > 0 && !run.research_status) return "Research has not completed for this run yet.";
            return "Research use was not recorded for this older run. A missing research job link does not establish whether research was used.";
        }
        function renderAnnotation(run) {
            if (annotationJob?.id !== run?.id) { closeInputs(); closeResearchHistory(); }
            annotationJob = run; annotation.hidden = !run;
            if (!run) return;
            const pending = editedRunAnnotations.get(annotationKey(run.id));
            const value = pending || annotationValue(run);
            savedLabel.value = value.run_label; savedNotes.value = value.run_notes;
            saveAnnotation.disabled = !pending || annotationsSaving.has(run.id);
            saveAnnotation.textContent = annotationsSaving.has(run.id) ? "Saving…" : "Save run notes";
            annotationStatus.textContent = annotationsSaving.has(run.id) ? "Saving run notes…" : pending ? "Unsaved changes — kept while you browse other runs or scenes." : "";
            annotationStatus.className = "muted";
            researchStatus.textContent = describeResearch(run);
            if (inputs.open) showInputs();
            if (researchInspector.open) showResearchHistory();
        }
        function editAnnotation() {
            if (!annotationJob) return;
            const key = annotationKey(annotationJob.id), saved = annotationValue(annotationJob);
            const value = {run_label: savedLabel.value, run_notes: savedNotes.value};
            if (saved.run_label === value.run_label && saved.run_notes === value.run_notes) editedRunAnnotations.delete(key);
            else editedRunAnnotations.set(key, value);
            saveAnnotation.disabled = !editedRunAnnotations.has(key) || annotationsSaving.has(annotationJob.id);
            annotationStatus.textContent = annotationsSaving.has(annotationJob.id) ? "Saving run notes…" : editedRunAnnotations.has(key) ? "Unsaved changes — kept while you browse other runs or scenes." : "";
            annotationStatus.className = "muted";
        }
        savedLabel.addEventListener("input", editAnnotation); savedNotes.addEventListener("input", editAnnotation);
        saveAnnotation.addEventListener("click", async () => {
            const runId = annotationJob?.id, key = annotationKey(runId), pending = editedRunAnnotations.get(key);
            if (!runId || !pending || annotationsSaving.has(runId)) return;
            annotationsSaving.add(runId); renderAnnotation(annotationJob);
            let message = "", failed = false;
            try {
                const result = await view.request(endpoint + "/writing/" + runId + "/annotation", "PATCH", pending);
                if (editedRunAnnotations.get(key) === pending) editedRunAnnotations.delete(key);
                runs = runs.map(run => run.id === runId ? result : run);
                if (job?.id === runId) job = result;
                if (manifest?.job.id === runId) manifest.job = result;
                renderRunChoices();
                if (annotationJob?.id === runId) annotationJob = result;
                message = editedRunAnnotations.has(key) ? "Saved earlier changes. You have unsaved edits." : "Run notes saved.";
            } catch (error) {
                if (error.name !== "AbortError") { message = error.message; failed = true; }
            } finally {
                annotationsSaving.delete(runId);
                if (current() && annotationJob?.id === runId) {
                    renderAnnotation(annotationJob);
                    if (message) annotationStatus.textContent = message;
                    if (failed) annotationStatus.className = "writer-assessment-error";
                }
            }
        });
        async function showInputs() {
            if (!inputs.open) { closeInputs(); return; }
            if (!selectedRunId || annotationJob?.id !== selectedRunId || !current()) return;
            // The original input is immutable once draft 0 has been saved.
            // Before then, a retry or writing-stage transition may capture it.
            const version = annotationJob.draft_count > 0 ? selectedRunId + ":initial_saved" :
                [selectedRunId, annotationJob.status, annotationJob.stage, annotationJob.phase_attempt].join(":");
            if (inputRunId === selectedRunId && inputVersionKey === version) return;
            inputController?.abort(); inputController = new AbortController();
            const epoch = ++inputEpoch, runId = selectedRunId; inputRunId = runId; inputVersionKey = version;
            inputContent.replaceChildren(node("p", "Loading the inputs saved for this run…", "muted"));
            try {
                const snapshot = await view.request(endpoint + "/writing/" + runId + "/inputs", "GET", undefined, inputController.signal);
                if (!current() || !inputs.open || epoch !== inputEpoch || selectedRunId !== runId) return;
                const provenance = snapshot.source_status === "legacy_not_captured" ? "The exact initial local model prompt was not captured for this older run. Available saved author context and assignment are shown below." :
                    snapshot.source_status === "not_yet_captured" ? "The local model’s exact initial input has not been captured yet." :
                    snapshot.source_status === "captured_before_inference" ? "These inputs were saved before the local model began the original draft." : "Available saved input data for this run.";
                inputContent.replaceChildren(node("p", provenance, "muted"), copyButton("Copy saved run inputs", snapshot),
                    node("pre", JSON.stringify(snapshot, null, 2), "writer-assignment-json"));
            } catch (error) {
                if (epoch === inputEpoch && error.name === "AbortError") inputRunId = null;
                if (current() && inputs.open && epoch === inputEpoch && error.name !== "AbortError") {
                    inputContent.replaceChildren(node("p", error.message + " Close and reopen to retry.", "writer-assessment-error"));
                }
            }
        }
        inputs.addEventListener("toggle", showInputs);
        const researchStepName = item => item.kind === "initial" ? "Initial research" : "Research before revision " + item.number;
        async function showResearchStep() {
            const item = researchSummaries.find(summary => summary.number === researchNumber), runId = selectedRunId;
            if (!item || !researchInspector.open || !current()) return;
            const key = [runId, item.number, item.trace_id, item.status, item.effective_reference_count].join(":");
            if (key === researchDetailKey) return;
            researchDetailController?.abort(); researchDetailController = new AbortController();
            const epoch = ++researchDetailEpoch; researchDetailKey = key;
            researchContent.replaceChildren(node("p", "Loading this saved research step…", "muted"));
            try {
                const detail = await view.request(endpoint + "/writing/" + runId + "/research/" + item.number, "GET", undefined, researchDetailController.signal);
                if (!current() || !researchInspector.open || epoch !== researchDetailEpoch || selectedRunId !== runId || researchNumber !== item.number) return;
                researchContent.replaceChildren(node("h4", researchStepName(item)),
                    node("p", "Selected " + item.reference_count + " passages (" + item.selected_words + " words). " +
                        "Writing context after this step: " + item.effective_reference_count + " passages (" + item.effective_words + " words)." +
                        (item.added_reference_count != null ? " Newly admitted passages: " + item.added_reference_count + "." : ""), "muted"),
                    copyButton("Copy research step", detail), node("pre", JSON.stringify(detail, null, 2), "writer-assignment-json"));
            } catch (error) {
                if (epoch === researchDetailEpoch && error.name === "AbortError") researchDetailKey = null;
                if (current() && researchInspector.open && epoch === researchDetailEpoch && error.name !== "AbortError")
                    researchContent.replaceChildren(node("p", error.message + " Close and reopen to retry.", "writer-assessment-error"));
            }
        }
        async function showResearchHistory() {
            if (!researchInspector.open) { closeResearchHistory(); return; }
            if (!annotationJob || !current()) return;
            const runId = annotationJob.id;
            const key = [runId, annotationJob.status, annotationJob.stage, annotationJob.reviews_done, annotationJob.revisions_done,
                annotationJob.reference_count, annotationJob.last_research_outcome].join(":");
            if (key === researchHistoryKey) { if (!researchDetailKey) await showResearchStep(); return; }
            researchHistoryController?.abort(); researchHistoryController = new AbortController();
            const epoch = ++researchEpoch; researchHistoryKey = key;
            researchInspectionStatus.textContent = "Loading saved research steps…";
            try {
                const summaries = await view.request(endpoint + "/writing/" + runId + "/research-history", "GET", undefined, researchHistoryController.signal);
                if (!current() || !researchInspector.open || epoch !== researchEpoch || selectedRunId !== runId) return;
                researchSummaries = summaries;
                if (followResearch || !summaries.some(item => item.number === researchNumber)) researchNumber = summaries[summaries.length - 1]?.number ?? null;
                researchSelect.replaceChildren();
                for (const item of summaries) researchSelect.append(option(item.number, researchStepName(item) + " · " + item.reference_count + " selected passages"));
                researchSelect.disabled = !summaries.length; researchSelection.hidden = !summaries.length;
                if (researchNumber !== null) researchSelect.value = String(researchNumber);
                researchInspectionStatus.textContent = summaries.length ? summaries.length + " saved research " + (summaries.length === 1 ? "step" : "steps") + ". Select a step to inspect its request, search trace, sources and resulting context." :
                    annotationJob.audit_version ? "No research snapshot has been saved for this run yet." : "This older run has no saved research snapshots. See the recorded research status above.";
                if (summaries.length) await showResearchStep();
                else { researchContent.replaceChildren(); researchDetailKey = null; }
            } catch (error) {
                if (epoch === researchEpoch && error.name === "AbortError") researchHistoryKey = null;
                if (current() && researchInspector.open && epoch === researchEpoch && error.name !== "AbortError")
                    researchInspectionStatus.textContent = error.message + " Close and reopen to retry.";
            }
        }
        researchInspector.addEventListener("toggle", showResearchHistory);
        researchSelect.addEventListener("change", () => { researchNumber = Number(researchSelect.value); followResearch = false; showResearchStep(); });
        function fillEfforts(select, model, preferred) {
            select.replaceChildren();
            const efforts = models.find(m => m.model === model)?.efforts || [];
            for (const e of efforts) select.append(option(e, effortNames[e] || e));
            select.value = efforts.includes(preferred) ? preferred : efforts.includes("low") ? "low" : efforts[0] || "";
        }
        const canResume = () => job && ["failed", "paused"].includes(job.status) &&
            !(job.options.revisions || []).length && localMatches();
        function updateControls() {
            const active = job && ["queued", "running"].includes(job.status);
            const retry = job && ["failed", "paused"].includes(job.status);
            const frontier = writerProvider()==="frontier";
            const valid = localModels.some(m => m.model === localModel) &&
                (frontier ? models.some(m=>m.model===writerModel() && m.efforts.includes(writerEffort)) : localModels.some(m=>m.model===writerModel()));
            const resume = canResume();
            const directorBlocked = state.assessment && ["needs_revision", "clarification_required"].includes(state.assessment.status);
            button.disabled = !window.WriterRuntime?.enabled() || !initialized || submitting || !!active || !!directorBlocked || (!valid && !resume);
            button.textContent = active ? "Writing pipeline running…" : retry ? (resume ? "Resume writing pipeline" : "Pre-screen & Start New Run") :
                job?.status === "ready" ? "Pre-screen & Generate Again" : "Pre-screen & Generate Scene Skeleton";
            resumeNotice.hidden = !retry;
            resumeNotice.textContent = !retry ? "" : resume ?
                "Resume continues from the last saved step." :
                "Starting a new run creates a new first draft. The previous run and its saved drafts and reviews stay in history.";
            for (const control of localRows.querySelectorAll("input")) control.disabled = !!active || submitting || !localModels.some(m => m.model === control.value);
            writerSelect.disabled=!!active || submitting;
            writerEffortLabel.hidden=!frontier; writerEffortSelect.disabled=!!active || submitting || !frontier;
            evidenceLabel.hidden=!frontier;evidenceSelect.disabled=!!active||submitting||!frontier;
            temperatureLabel.hidden=frontier; temperature.disabled=!!active || submitting || frontier;
            newLabel.disabled = newNotes.disabled = !!active || submitting || !!resume;
            assignmentSelect.disabled=!!active || submitting || !models.some(m=>m.model==='gpt-6.2-astra');
        }
        const stopRuntimeUpdates = window.WriterRuntime?.subscribe(updateControls);
        if (stopRuntimeUpdates) view.cleanup(stopRuntimeUpdates);
        assignmentSelect.addEventListener("change",()=>{assignmentEffort=assignmentSelect.value;updateControls();});

        function usageDetails(usage) {
            if (!usage) return null;
            const detail = node("details", undefined, "writer-context-usage");
            detail.append(node("summary", "Context use"));
            if (usage.actual_input_tokens != null) detail.append(node("p", "Provider-reported input: " + usage.actual_input_tokens.toLocaleString() + " tokens.", "muted"));
            if (usage.actual_output_tokens != null) detail.append(node("p", "Provider-reported output: " + usage.actual_output_tokens.toLocaleString() + " tokens.", "muted"));
            if (usage.estimated_input_tokens != null) detail.append(node("p", "Estimated input: " + usage.estimated_input_tokens.toLocaleString() + " tokens. This is an estimate, not an exact tokenizer count.", "muted"));
            if (usage.context_limit_tokens != null) detail.append(node("p", "Application context cap: " + usage.context_limit_tokens.toLocaleString() +
                "; output reserve: " + (usage.output_reserve_tokens || 0).toLocaleString() + "; reasoning reserve: " + (usage.reasoning_reserve_tokens || 0).toLocaleString() + " tokens.", "muted"));
            return detail;
        }
        function renderReview(review, target) {
            target.replaceChildren(node("h4", "Director review " + review.number));
            const input = review.input_draft_number === 0 ? "The local model’s original draft" : "revision " + review.input_draft_number;
            target.append(node("p", "Assesses " + input + " and gives instructions for revision " + review.number + ".", "muted"),
                node("p", review.model + (review.effort ? " / " + (effortNames[review.effort] || review.effort) : "") + " · " + timestamp(review.created_at), "muted"),
                copyButton("Copy Director review", review), node("p", review.summary, "writer-review-summary"));
            if (review.strengths?.length) {
                target.append(node("h4", "Keep what works"));
                const list = node("ul");
                for (const strength of review.strengths) list.append(node("li", strength));
                target.append(list);
            }
            const names = {unresolved: "Still needs work", partial: "Partly addressed", resolved: "Addressed", regressed: "Returned after being fixed"};
            if (review.issues?.length) target.append(node("h4", "Corrections and progress"));
            for (const issue of review.issues || []) {
                const detail = node("details", undefined, "writer-review-issue writer-issue-" + issue.status);
                detail.open = issue.status !== "resolved";
                detail.append(node("summary", (names[issue.status] || issue.status) + " — " + issue.description));
                detail.append(node("p", "Requested " + issue.times_requested + (issue.times_requested === 1 ? " time" : " times") + " · first noted in review " + issue.first_seen, "muted"));
                if (issue.evidence) detail.append(node("blockquote", issue.evidence));
                if (issue.instruction) detail.append(node("p", issue.instruction));
                if (issue.original_instruction && issue.original_instruction !== issue.instruction) detail.append(node("p", "Original request: " + issue.original_instruction, "muted"));
                target.append(detail);
            }
            if (!review.issues?.length) target.append(node("p", "No specific correction requested in this review. Preserve the useful material.", "muted"));
            for (const warning of review.audit_warnings || []) target.append(node("p",warning,"muted"));
            if (review.research_audit) {
                const audit = node("section", undefined, "writer-research-audit");
                audit.append(node("h4", "Director audit of local model inputs"));
                if (review.research_audit.summary) audit.append(node("p", review.research_audit.summary));
                const areaNames = {author_context: "Author context", assignment: "Director assignment", retrieval: "Retrieved sources",
                    selection: "Selected passages", interpretation: "Interpretation of research", application: "Use in the screenplay"};
                for (const finding of review.research_audit.findings || []) {
                    const detail = node("details", undefined, "writer-audit-finding");
                    detail.append(node("summary", areaNames[finding.area] || finding.area?.replaceAll("_", " ") || "Research finding"));
                    if (finding.evidence) detail.append(node("blockquote", finding.evidence));
                    if (finding.recommendation) detail.append(node("p", finding.recommendation));
                    if (finding.reference_ids?.length) detail.append(node("p", "Sources: " + finding.reference_ids.join(", "), "muted"));
                    audit.append(detail);
                }
                target.append(audit);
            }
            if (review.next_action) {
                const action = review.next_action === "research_then_rewrite" ? "New research assignment before rewriting" : "Rewrite using the existing context";
                target.append(node("p", "Director’s next step: " + action, "writer-review-next-action"));
            }
            if (review.research_request) {
                const request = review.research_request, detail = node("details", undefined, "writer-review-research-request");
                detail.append(node("summary", "New research assignment"));
                for (const [key, caption] of [["objective", "Objective"], ["reason", "Why new research is needed"], ["expected_improvement", "Expected improvement"]]) {
                    if (request[key]) detail.append(node("p", caption + ": " + request[key]));
                }
                for (const [key, caption] of [["collections", "Collections"], ["related_issue_ids", "Related corrections"], ["drop_reference_ids", "Sources to replace"]]) {
                    if (request[key]?.length) detail.append(node("p", caption + ": " + request[key].join(", "), "muted"));
                }
                target.append(detail);
            }
            const usage = usageDetails(review.context_usage); if (usage) target.append(usage);
        }
        async function showVersion() {
            if (!manifest || selectedNumber === null || !current()) return;
            const number = selectedNumber, runId = selectedRunId;
            const draftMeta = manifest.drafts.find(d => d.number === number);
            const reviewMeta = manifest.reviews.find(r => r.number === number);
            const key = runId + ":" + number + ":" + !!draftMeta + ":" + !!reviewMeta;
            if (key === lastDetailKey) return;
            const epoch = ++detailEpoch;
            detailController?.abort(); detailController = new AbortController();
            const signal = detailController.signal;
            versionContent.replaceChildren();
            const draftPanel = node("section", undefined, "writer-version-draft");
            const reviewPanel = node("section", undefined, "writer-director-review");
            if (number > 0) { reviewPanel.append(node("p", reviewMeta ? "Loading saved Director review…" : "This version has no saved Director review.", "muted")); versionContent.append(reviewPanel); }
            draftPanel.append(node("h4", number === 0 ? "Original local draft" : "Revision " + number));
            draftPanel.append(node("p", draftMeta ? "Loading saved screenplay…" : "The Director review is saved. This rewrite has not been saved yet.", "muted"));
            versionContent.append(draftPanel);
            lastDetailKey = key;
            const valid = () => current() && epoch === detailEpoch && selectedRunId === runId && selectedNumber === number;
            const tasks = [];
            if (draftMeta) tasks.push((async () => {
                try {
                    const draft = await view.request(endpoint + "/writing/" + runId + "/drafts/" + number, "GET", undefined, signal);
                    if (!valid()) return;
                    draftPanel.replaceChildren(node("h4", number === 0 ? "Original local draft" : "Revision " + number),
                        node("p", draft.model + (draft.effort ? " / " + (effortNames[draft.effort] || draft.effort) : "") +
                            " · " + draftMeta.word_count.toLocaleString() + " words · " + timestamp(draft.created_at), "muted"),
                        copyButton("Copy screenplay", draft.screenplay), node("pre", draft.screenplay, "writer-screenplay"));
                    const usage = usageDetails(draft.context_usage); if (usage) draftPanel.append(usage);
                } catch (error) {
                    if (epoch === detailEpoch) lastDetailKey = null;
                    if (valid() && error.name !== "AbortError") { draftPanel.replaceChildren(node("p", error.message, "writer-assessment-error")); lastDetailKey = null; }
                }
            })());
            if (reviewMeta) tasks.push((async () => {
                try {
                    const review = await view.request(endpoint + "/writing/" + runId + "/reviews/" + number, "GET", undefined, signal);
                    if (valid()) renderReview(review, reviewPanel);
                } catch (error) {
                    if (epoch === detailEpoch) lastDetailKey = null;
                    if (valid() && error.name !== "AbortError") { reviewPanel.replaceChildren(node("p", error.message, "writer-assessment-error")); lastDetailKey = null; }
                }
            })());
            await Promise.allSettled(tasks);
            // No screenplay/review cache: replacing this view releases the old text.
        }
        async function loadVersions() {
            if (!selectedRunId || !current()) return;
            const epoch = ++manifestEpoch, runId = selectedRunId;
            manifestController?.abort(); manifestController = new AbortController();
            versionSelect.disabled = true;
            try {
                const result = await view.request(endpoint + "/writing/" + runId + "/versions", "GET", undefined, manifestController.signal);
                if (!current() || epoch !== manifestEpoch || runId !== selectedRunId) return;
                manifest = result;
                renderAnnotation(result.job);
                const numbers = [...new Set([...result.drafts.map(d => d.number), ...result.reviews.map(r => r.number)])].sort((a, b) => b - a);
                if (followVersion || !numbers.includes(selectedNumber)) selectedNumber = numbers[0] ?? null;
                versionSelect.replaceChildren();
                for (const number of numbers) {
                    const hasDraft = result.drafts.some(d => d.number === number), hasReview = result.reviews.some(r => r.number === number);
                    versionSelect.append(option(number, number === 0 ? "Original local draft" : "Revision " + number +
                        (hasDraft ? "" : " — rewrite pending") + (hasReview ? " · Director review saved" : " · no saved review")));
                }
                versionSelect.disabled = !numbers.length;
                if (selectedNumber !== null) versionSelect.value = String(selectedNumber);
                const target = result.job.options.revisions.length;
                historyStatus.textContent = result.drafts.length + " screenplay " + (result.drafts.length === 1 ? "version" : "versions") + " and " +
                    result.reviews.length + " Director " + (result.reviews.length === 1 ? "review" : "reviews") + " saved. Planned: original + " + target + " revisions.";
                if (!numbers.length) { versionContent.replaceChildren(node("p", "No draft or review has been saved for this run yet.", "muted")); lastDetailKey = null; }
                else await showVersion();
            } catch (error) { if (epoch === manifestEpoch) lastJobVersion = null; if (current() && epoch === manifestEpoch && error.name !== "AbortError") historyStatus.textContent = error.message; }
        }
        async function loadRuns() {
            const epoch = ++historyEpoch;
            historyController?.abort(); historyController = new AbortController();
            manifestController?.abort(); manifestEpoch++;
            const query = "?limit=20" + (historyCursor ? "&before=" + encodeURIComponent(historyCursor) : "");
            try {
                const result = await view.request(endpoint + "/writing-runs" + query, "GET", undefined, historyController.signal);
                if (!current() || epoch !== historyEpoch) return;
                runs = result;
                if (followRun && !historyCursor && job) selectedRunId = job.id;
                if (!runs.some(r => r.id === selectedRunId)) { selectedRunId = runs[0]?.id || null; followVersion = true; selectedNumber = null; lastDetailKey = null; }
                renderRunChoices();
                runSelect.disabled = !runs.length;
                newer.hidden = !cursorStack.length; older.hidden = runs.length < 20;
                if (selectedRunId) { runSelect.value = selectedRunId; await loadVersions(); }
                else {
                    manifest = null; versionSelect.replaceChildren(); versionSelect.disabled = true;
                    renderAnnotation(null);
                    historyStatus.textContent = historyCursor ? "No older runs on this page. Choose Newer runs to return." : "No saved writing runs yet.";
                    versionContent.replaceChildren();
                }
            } catch (error) { if (epoch === historyEpoch) lastJobVersion = null; if (current() && epoch === historyEpoch && error.name !== "AbortError") historyStatus.textContent = error.message; }
        }
        runSelect.addEventListener("change", () => {
            detailController?.abort(); manifestEpoch++;
            selectedRunId = runSelect.value; selectedNumber = null; followRun = !historyCursor && selectedRunId === job?.id;
            renderAnnotation(runs.find(run => run.id === selectedRunId) || null);
            followVersion = true; lastDetailKey = null; manifest = null; versionContent.replaceChildren(); loadVersions();
        });
        versionSelect.addEventListener("change", () => { selectedNumber = Number(versionSelect.value); followVersion = false; showVersion(); });
        older.addEventListener("click", () => {
            if (!runs.length) return;
            cursorStack.push(historyCursor); historyCursor = runs[runs.length - 1].id; followRun = false;
            renderAnnotation(null);
            selectedRunId = null; selectedNumber = null; lastDetailKey = null; loadRuns();
        });
        newer.addEventListener("click", () => {
            if (!cursorStack.length) return;
            historyCursor = cursorStack.pop(); followRun = !historyCursor;
            renderAnnotation(null);
            selectedRunId = null; selectedNumber = null; lastDetailKey = null; loadRuns();
        });
        function describe(next) {
            if (!next) return "Pre-screen, local structural research and a dialogue-free scene skeleton. Existing approval is reused. No automatic reviews or rewrites.";
            if (next.status === "ready") return "Complete. Generated screenplay saved. Open the screenplay workspace or inspect run history.";
            if (["failed", "paused", "stale", "needs_revision", "clarification_required"].includes(next.status)) return next.status.replaceAll("_", " ") + (next.error ? ": " + next.error : "");
            const stages = {assessment: "Pre-screen / Director assignment", research: "Researching", preparation:"Local model is preparing the scene skeleton and research summary", writing: (next.options?.writer_provider === "frontier" ? "Frontier model is writing" : "Local model is writing"), reviewing: "Director is reviewing the latest draft and its inputs", revision_research: "Local model is researching the Director’s new assignment", revising: "Local model is revising from the saved Director review", complete: "Complete"};
            return stages[next.stage] || next.stage;
        }
        async function sync() {
            if (!current() || polling || submitting) return;
            polling = true;
            if (!discoveryDone) discoverModels();
            if (!localDiscoveryDone) discoverLocalModels();
            try {
                const next = await view.request(endpoint + "/writing");
                if (!current()) return;
                const initial = !initialized;
                job = next; initialized = true;
                if (job?.stage === "assessment" && !["queued", "running"].includes(state.assessment?.status)) loadAssessment();
                if (initial && job && (["queued", "running", "paused", "failed"].includes(job.status))) {
                    localModel = job.options.local_model || preferredLocal(); temperature.value = String(job.options.writing_temperature ?? 0.5);
                    writerChoice=savedWriter(); writerEffort=job.options.writer_effort || "low"; evidenceSelect.value=job.options.evidence_mode||"full";
                    renderLocalModels(); renderWriterModels();
                    if (!saved && ["queued","running","paused","failed"].includes(job.status) && job.stage==="assessment") assignmentEffort=job.options.assignment_effort || "high";
                    if (models.length) fillEfforts(assignmentSelect,"gpt-6.2-astra",assignmentEffort);
                    updateControls();
                }
                jobStatus.textContent = describe(job);
                const version = job ? [job.id, job.draft_count, job.reviews_done || 0, job.status, job.stage,
                    job.run_label || "", job.run_notes || "", job.research_status || "", job.reference_count ?? "", job.last_research_outcome || "",
                    job.phase_attempt ?? "", job.audit_version ?? ""].join(":") : "none";
                if (version !== lastJobVersion) {
                    lastJobVersion = version;
                    if (job?.status === "ready") window.WriterWorkspace?.generatedReady?.(sceneId, job.id);
                    if (initial || !historyCursor) await loadRuns();
                    else if (selectedRunId === job?.id) await loadVersions();
                } else if (manifest && !lastDetailKey) await showVersion();
                if (inputs.open) await showInputs();
                if (researchInspector.open) await showResearchHistory();
                if (annotationJob && saveAnnotation.textContent === "Saving…" && !annotationsSaving.has(annotationJob.id)) renderAnnotation(annotationJob);
                updateControls();
            } catch (error) { if (current() && error.name !== "AbortError") { jobStatus.textContent = error.message; button.disabled = true; } }
            finally { polling = false; }
        }
        button.addEventListener("click", async () => {
            if (!window.WriterRuntime?.enabled()) { status(window.WriterRuntime?.message() || "Writer execution availability has not been confirmed."); return; }
            if (state.sceneDirty) { status("Save your changed scene brief before writing."); return; }
            if (window.WriterWorkspace?.canGenerateScene?.(sceneId) === false) {
                status("Save your screenplay edits and close the writing window before generating a replacement. Saved versions remain in history.");
                return;
            }
            if (submitting || button.disabled) return;
            submitting = true; updateControls();
            try {
                const resume = canResume();
                const metadata = resume ? annotationValue(job) : {run_label: newLabel.value.trim(), run_notes: newNotes.value.trim()};
                job = await view.request(endpoint + "/writing", "POST", {revisions:[], local_model: resume ? (job.options.local_model ?? null) : localModel,
                    writer_provider: writerProvider(), writer_model: resume ? (job.options.writer_model ?? null) : writerModel(),
                    writer_effort: writerProvider()==="frontier" ? writerEffort : "low",
                    evidence_mode: writerProvider()==="frontier" ? evidenceSelect.value : "full",
                    writing_temperature: writerProvider()==="frontier" ? 0.5 : Number(temperature.value), assignment_effort:assignmentEffort, ...metadata});
                if (!resume) { newRunAnnotations.delete(endpoint); newLabel.value = ""; newNotes.value = ""; }
                jobStatus.textContent = describe(job);
                followRun = followVersion = true; historyCursor = null; cursorStack.length = 0;
                await loadAssessment();
            } catch (error) { if (current() && error.name !== "AbortError") jobStatus.textContent = error.message; }
            finally { submitting = false; if (current()) { updateControls(); sync(); } }
        });
        async function discoverModels() {
            if (discovering || discoveryDone || !current()) return;
            discovering = true;
            try {
                const available = modelCatalog && Date.now() - modelCatalogAt < 60000 ? modelCatalog : await view.request(base + "/frontier-models");
                if (!current()) return;
                models = available; modelCatalog = available; modelCatalogAt = Date.now(); discoveryDone = true;
                fillEfforts(assignmentSelect,"gpt-6.2-astra",assignmentEffort);
                renderWriterModels();
                availability.textContent = models.length ? "" : "No frontier choices available. Saved approvals can still be reused.";
                updateControls();
            } catch (error) {
                if (!current() || error.name === "AbortError") return;
                discoveryDone = true;
                availability.textContent = "Frontier models unavailable. Saved approvals can still be reused.";
                updateControls();
            } finally { discovering = false; }
        }
        renderWriterModels(); updateControls(); sync();
        view.poll(sync, 2000);
    }

    function showAssessment(record) {
        assessmentView?.dispose();
        const view = createViewScope();
        assessmentView = view;
        state.assessment = record;
        state.assessmentDirty = false;
        const panel = $("writer-assessment");
        panel.hidden = false;
        panel.replaceChildren(node("h3", "Director pre-screen"));
        const labels = {
            queued: record?.phase === "prescreen" ? "Pre-screen queued — waiting for Writer worker" : "Pre-screen passed — building Director assignment",
            running: record?.phase === "prescreen" ? "Pre-screening your creative brief" : "Building the Director assignment",
            needs_revision: "Needs improvement — edit the indicated sections",
            clarification_required: "Creative clarification required",
            ready: "Assignment ready for inspection",
            paused: "Paused",
            failed: "Assessment failed",
            stale: "Outdated — scene or project context changed"
        };
        panel.append(node("p", record ? labels[record.status] : "Not assessed yet.", "muted"));
        renderWritingPipeline(panel, view);
        view.poll(async () => {
            if (!state.busy && !state.assessmentDirty && ["queued", "running"].includes(state.assessment?.status)) await loadAssessment();
        }, 2000);
        if (record?.prescreen_result?.passed && record.status !== "stale") {
            panel.append(node("p", "Pre-screen approved — saved approval reused.", "state-complete"));
        }
        if (record?.error) panel.append(node("p", record.error, "writer-assessment-error"));
        if (record?.prescreen_result || record?.status === "needs_revision") {
            const result = record.prescreen_result;
            const revisions = result?.revisions || [];
            const laterQuestions = record.status === "needs_revision" ? record.response?.questions || [] : [];
            const fieldNames = {
                title:"Scene title", outline:"Scene outline", target_words:"Target word count",
                setting:"Location / time", character_ids:"Participating characters",
                goal:"Scene purpose", conflict:"Conflict / tension override", outcome:"Story progression",
                character_knowledge:"Character knowledge and intentions",
                audience_knowledge:"Audience knowledge and revelations",
                creative_instructions:"Creative instructions", project_notes:"Project notes",
                character_notes:"Character notes", continuity_notes:"Continuity notes"
            };
            const feedback = node("textarea");
            feedback.readOnly = true;
            feedback.rows = Math.min(12, Math.max(3, 3 + revisions.length * 2 + laterQuestions.length * 2));
            feedback.setAttribute("aria-label", "Director feedback");
            feedback.value = [result?.notes || "", ...revisions.map(r => fieldNames[r.field] + ": " + r.instruction),
                ...laterQuestions.map(q => "Creative instructions: " + q.question + " (" + q.reason + ")")].filter(Boolean).join("\n\n");
            panel.append(node("label", "Director notes"), feedback);
            if (record.status === "needs_revision") {
                for (const revision of revisions) {
                    const field = $(sceneFields[revision.field] || (revision.field === "character_ids" ? "writer-scene-cast" : ""));
                    if (!field) continue;
                    const jump = node("button", "Edit " + fieldNames[revision.field], "writer-feedback-link");
                    jump.type = "button";
                    jump.addEventListener("click", () => {
                        if (["conflict","character_knowledge"].includes(revision.field)) $("writer-advanced-direction").open=true;
                        field.scrollIntoView({behavior:"smooth",block:"center"});
                        (revision.field === "character_ids" ? field.querySelector("input") : field)?.focus();
                    });
                    panel.append(jump);
                }
                panel.append(node("p", "Edit the original brief or relevant project notes, save, then reopen the scene and run the pre-screen again.", "muted"));
            }
        }
        if (record?.rounds?.length) {
            const history = node("details");
            history.append(node("summary", "Previous clarifications (" + record.rounds.length + ")"));
            for (const round of record.rounds) {
                for (const question of round.questions) {
                    const answer = round.answers.find(a => a.question_id === question.id);
                    history.append(node("p", question.question), node("p", answer?.delegate ? "Delegated to Director" : answer?.answer || "", "muted"));
                }
            }
            panel.append(history);
        }

        if (record?.status === "clarification_required") {
            const form = node("form");
            const inputs = [];
            for (const [index, question] of record.response.questions.entries()) {
                const card = node("div", undefined, "writer-clarification");
                const id = "writer-clarification-" + index;
                const label = node("label", question.question);
                label.htmlFor = id;
                const field = node("textarea");
                field.id = id;
                field.rows = 3;
                field.maxLength = 50000;
                field.required = true;
                field.addEventListener("input", () => { state.assessmentDirty = true; });
                card.append(label, node("p", question.reason, "muted"), field);
                let delegate = null;
                if (question.delegatable) {
                    const option = node("label", undefined, "writer-delegate");
                    delegate = node("input");
                    delegate.type = "checkbox";
                    delegate.addEventListener("change", () => {
                        state.assessmentDirty = true;
                        field.disabled = delegate.checked;
                        field.required = !delegate.checked;
                    });
                    option.append(delegate, document.createTextNode("Let the Director decide"));
                    card.append(option);
                }
                inputs.push({question, field, delegate});
                form.append(card);
            }
            const submit = node("button", "Submit clarifications");
            submit.type = "submit";
            submit.dataset.writerInference = "true";
            submit.disabled = !window.WriterRuntime?.enabled();
            const stopRuntimeUpdates = window.WriterRuntime?.subscribe(() => { submit.disabled = !window.WriterRuntime?.enabled(); });
            if (stopRuntimeUpdates) view.cleanup(stopRuntimeUpdates);
            form.append(submit);
            form.addEventListener("submit", event => {
                event.preventDefault();
                if (!window.WriterRuntime?.enabled()) { status(window.WriterRuntime?.message() || "Writer execution availability has not been confirmed."); return; }
                if (state.sceneDirty) {
                    status("Save your changed scene brief before submitting clarifications.");
                    return;
                }
                const payload = {
                    assessment_id: record.id,
                    round_number: record.rounds.length,
                    answers: inputs.map(({question,field,delegate}) => ({
                        question_id: question.id,
                        answer: delegate?.checked ? "" : field.value,
                        delegate: !!delegate?.checked
                    }))
                };
                run(async () => {
                    const result = await request(assessmentPath() + "/answers", "POST", payload);
                    showAssessment(result);
                });
            });
            panel.append(form);
        } else if (record?.status === "ready") {
            const details = node("details");
            details.open = false;
            details.append(node("summary", "Inspect complete Director assignment"));
            details.append(node("pre", JSON.stringify(record.response.assignment, null, 2), "writer-assignment-json"));
            panel.append(copyableDetails(details, "Copy Director assignment", record.response.assignment));
            const research = node("details",undefined,"writer-research-collapsed");
            research.append(node("summary","Local research (optional inspection)"));
            const results = node("div");
            research.append(results);
            const scenePath = path() + "/scenes/" + state.sceneId + "/research";
            let loadingResearch=false, lastResearchVersion=null, researchController=null;
            const load = async () => {
                if(loadingResearch || !research.open || !view.active())return;
                loadingResearch=true;
                researchController = new AbortController();
                const epoch = state.assessmentEpoch;
                results.replaceChildren(node("p", "Loading saved research…", "muted"));
                try {
                    const report = await view.request(scenePath, "GET", undefined, researchController.signal);
                    if (epoch !== state.assessmentEpoch || state.assessment?.id !== record.id || !research.open) return;
                    results.replaceChildren();
                    if (!report) {
                        results.append(node("p", "No completed research report. The writing pipeline handles research automatically.", "muted"));
                        return;
                    }
                    results.append(node("p", report.model + " — research policy v" + (report.research_policy_version || 1) + " — " + report.plan.queries.length + " searches, " +
                        report.candidates.length + " unique candidates, " + report.decision.selections.length +
                        " selected references (" + report.selected_words + " passage words)."));
                    if (report.brief) {
                        const brief = node("details");
                        brief.append(node("summary","Inspect abstract dramatic research challenges"));
                        for (const challenge of report.brief.challenges) brief.append(node("p",challenge));
                        results.append(copyableDetails(brief,"Copy research challenges",report.brief));
                    }
                    const selected = report.decision.selections.map(selection => ({...selection, candidate: report.candidates.find(c => c.candidate_id === selection.candidate_id)}));
                    const toolbar = node("div", undefined, "writer-copy-toolbar");
                    toolbar.append(copyButton("Copy all local research", report),
                        copyButton("Copy selected research", {assessment_id:report.assessment_id, model:report.model, brief:report.brief, plan:report.plan, selected_words:report.selected_words, references:selected, gaps:report.decision.gaps}));
                    results.append(toolbar);
                    const plan = node("details");
                    plan.append(node("summary", "Inspect independent search plan"));
                    for (const [i,q] of report.plan.queries.entries()) {
                        const queryRecord = node("section", undefined, "writer-copy-record");
                        queryRecord.append(node("h4", (i+1) + ". " + q.collection + " / " + q.mode),
                            node("p",q.query),node("p",q.reason,"muted"),
                            node("p","Taxonomy: " + (q.subcategory_ids.join(", ") || "Unfiltered"),"muted"),
                            copyButton("Copy search record", {query_number:i+1, query:q, candidates:report.candidates.filter(c => c.query_numbers.includes(i+1))}));
                        plan.append(queryRecord);
                    }
                    results.append(copyableDetails(plan, "Copy search plan", report.plan));
                    const candidates = new Map(report.candidates.map(c => [c.candidate_id,c]));
                    for (const selection of report.decision.selections) {
                        const c = candidates.get(selection.candidate_id);
                        if (!c) continue;
                        const ref = node("details");
                        const h = c.hit;
                        ref.append(node("summary", h.filename + " — " + h.collection),
                            node("p",selection.application),
                            ...(selection.evidence ? [node("p", "Evidence: " + selection.evidence, "muted")] : []),
                            node("p","Source lines " + h.start_line + "–" + (h.end_exclusive-1) + " • " + c.words + " words","muted"),
                            node("p",h.passage_explanation));
                        for (const label of h.labels) ref.append(node("p",label.subcategory_name + ": " + label.explanation,"muted"));
                        ref.append(node("pre",h.original_text,"writer-assignment-json"));
                        results.append(copyableDetails(ref, "Copy reference", {selection, candidate:c}));
                    }
                    const all = node("details");
                    all.append(node("summary","Inspect complete research report JSON"),
                        node("pre",JSON.stringify(report,null,2),"writer-assignment-json"));
                    results.append(copyableDetails(all, "Copy report JSON", report));
                } catch (error) {
                    lastResearchVersion=null;
                    if (epoch === state.assessmentEpoch && view.active() && research.open && error.name !== "AbortError") results.replaceChildren(node("p",error.message,"writer-assessment-error"));
                } finally { loadingResearch=false; }
            };
            research.addEventListener("toggle",()=>{
                if(research.open)load();
                else { researchController?.abort(); results.replaceChildren(); lastResearchVersion=null; }
            });
            panel.append(research);
            view.cleanup(() => {researchController?.abort(); results.replaceChildren();});
            view.poll(async()=>{
                if(!research.open||loadingResearch||$("writer").hidden)return;
                try {
                    const job=await view.request(scenePath+"/job");
                    const version=job?job.id+":"+job.status:"none";
                    if(version!==lastResearchVersion){lastResearchVersion=version;await load();}
                } catch {}
            },3000);
        }
    }


    async function loadAssessment() {
        if (!state.sceneId || !state.sceneOpen || assessmentRequest || $("writer").hidden || document.hidden) return;
        const epoch = state.assessmentEpoch;
        const endpoint = assessmentPath();
        const controller = new AbortController();
        assessmentRequest = controller;
        try {
            const record = await request(endpoint, "GET", undefined, controller.signal);
            if (controller.signal.aborted || epoch !== state.assessmentEpoch) return;
            if (state.assessment?.id === record?.id &&
                state.assessment?.updated_at === record?.updated_at &&
                !$("writer-assessment").hidden) return;
            showAssessment(record);
        } catch (error) {
            if (controller.signal.aborted || epoch !== state.assessmentEpoch || error.name === "AbortError") return;
            const panel = $("writer-assessment");
            if (panel.hidden) {
                panel.hidden = false;
                panel.append(node("h3", "Director assessment"), node("p", error.message, "writer-assessment-error"));
                const retry = node("button", "Retry");
                retry.type = "button";
                retry.addEventListener("click", loadAssessment);
                panel.append(retry);
            }
        } finally { if (assessmentRequest === controller) assessmentRequest = null; }
    }

    function updateVisibility() {
        if ($("writer").hidden || document.hidden) {
            assessmentView?.pause();
            assessmentRequest?.abort();
            assessmentRequest = null;
        } else {
            assessmentView?.resume();
            if (state.sceneId && state.sceneOpen) loadAssessment();
        }
    }
    document.addEventListener("workspace:page", updateVisibility);
    document.addEventListener("visibilitychange", updateVisibility);
    window.addEventListener("pagehide", () => { assessmentView?.pause(); assessmentRequest?.abort(); assessmentRequest = null; });
    window.addEventListener("pageshow", updateVisibility);

    $("writer-new-scene").addEventListener("click", () => {
        if (!state.busy && confirmDiscard()) openScene();
    });
    $("writer-close-scene").addEventListener("click", () => {
        if (!state.busy && confirmDiscard()) closeScene();
    });
    $("writer-return-scenes").addEventListener("click", () => {
        if (!state.busy && confirmDiscard()) closeScene();
    });
    $("writer-scene-form").addEventListener("input", () => { state.sceneDirty = true; });
    $("writer-scene-form").addEventListener("change", () => { state.sceneDirty = true; });
    $("writer-scene-form").addEventListener("submit", event => {
        event.preventDefault();
        if (state.assessmentDirty && !window.confirm("Discard unsent clarification answers and save the brief?")) return;
        run(async () => {
            const payload = {};
            for (const [field, id] of Object.entries(sceneFields)) {
                payload[field] = field === "target_words" ? Number($(id).value) : $(id).value;
            }
            payload.character_ids = [...$("writer-scene-cast").querySelectorAll("input:checked")].map(box => box.value);
            const original=state.workspace.scenes.find(s=>s.id===state.sceneId);
            if(original) {
                // Preserve structured legacy instructions even when the author
                // does not use those controls. Do not silently remove a direction.
                payload.character_directions=(original.character_directions||[]).filter(d=>payload.character_ids.includes(d.character_id));
                payload.audience_direction=original.audience_direction||{};
            }
            const saved = await request(path() + "/scenes" + (state.sceneId ? "/" + state.sceneId : ""),
                state.sceneId ? "PUT" : "POST", payload);
            // A successful write finishes the edit session. Show the saved
            // record immediately and prepare a clean form for the next scene.
            const scenes = state.workspace.scenes.filter(scene => scene.id !== saved.id);
            state.workspace.scenes = [...scenes, saved].sort((a,b) => a.position - b.position);
            closeScene();
            openScene();
            renderScenes();
            try {
                await reloadWorkspace();
            } catch (error) {
                status("Scene saved locally. List refresh failed; reopen the project to refresh.");
                return;
            }
            status("Scene brief saved. Ready for a new scene.");
        });
    });

    window.addEventListener("beforeunload", event => {
        if ($("writer-note-text").value.trim() || state.sceneDirty || state.assessmentDirty || newRunAnnotations.size || editedRunAnnotations.size) {
            event.preventDefault();
            event.returnValue = "";
        }
    });
    window.WriterWorkspace?.configure({openSceneById(id) {
        const scene = state.workspace?.scenes.find(item => item.id === id);
        if (!scene || state.busy || !confirmDiscard()) return false;
        state.scope = "scenes";
        resetEditor();
        renderWorkspace();
        openScene(scene);
        return true;
    }});
})();
