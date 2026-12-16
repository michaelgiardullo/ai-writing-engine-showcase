/* The screenplay workspace. Human speech is saved verbatim; generation never edits it. */
(function () {
  "use strict";
  const API = "/writer/projects";
  const MARKER = "******\nINSERT DIALOGUE HERE\n******";
  const ACTIVE = new Set(["queued", "running"]);
  const uid = () => globalThis.crypto.randomUUID();
  const copy = value => JSON.parse(JSON.stringify(value));
  const escapeHTML = value => String(value ?? "").replace(/[&<>"']/g, character => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[character]));

  function scenePayload(scene) {
    const keys = ["title", "outline", "notes", "character_ids", "target_words", "goal", "conflict", "outcome", "setting", "creative_instructions", "character_knowledge", "audience_knowledge", "character_directions", "audience_direction", "restrictions"];
    const result = Object.fromEntries(keys.filter(key => scene[key] !== undefined).map(key => [key, copy(scene[key])]));
    result.title = result.title?.trim() || "Untitled scene";
    result.outline = result.outline || "";
    result.character_ids = result.character_ids || [];
    return result;
  }

  function renderScreenplay(blocks) {
    return blocks.flatMap(block => {
      if (block.type !== "dialogue_area") return [block.text];
      const paragraphs = block.speeches.map(speech => {
        const parts = [speech.character.toUpperCase()];
        if (speech.parenthetical) parts.push(speech.parenthetical.trim().startsWith("(") ? speech.parenthetical : "(" + speech.parenthetical + ")");
        parts.push(speech.text);
        return parts.join("\n");
      });
      if (!block.complete) paragraphs.push((block.character ? block.character.toUpperCase() + "\n" : "") + MARKER);
      return paragraphs;
    }).join("\n\n");
  }

  async function copyScreenplayText(blocks, clipboard, document) {
    const text = renderScreenplay(blocks);
    if (!text) throw new Error("There is no screenplay to copy.");
    if (clipboard?.writeText) {
      try { await clipboard.writeText(text); return; }
      catch (_) { /* A browser may deny the modern clipboard API. */ }
    }
    const previous = document.activeElement;
    const field = document.createElement("textarea");
    field.value = text;
    field.setAttribute("readonly", "");
    field.setAttribute("aria-hidden", "true");
    field.style.cssText = "position:fixed;left:0;top:0;opacity:0;pointer-events:none";
    document.body.append(field);
    try {
      field.focus();
      field.select();
      if (!document.execCommand("copy")) throw new Error("Clipboard access denied. Use Export to save the screenplay as text.");
    } finally {
      field.remove();
      previous?.focus();
    }
  }

  function updatePlaceholder(block, text, character, speechId) {
    const next = copy(block);
    next.character = character;
    next.speeches = text.trim() ? [{id:speechId, character, text, parenthetical:""}] : [];
    next.complete = next.speeches.length > 0;
    return next;
  }

  function validateDocument(blocks) {
    for (const block of blocks) {
      if (block.type !== "dialogue_area") {
        if (!block.text?.trim()) throw new Error("An action or heading is empty. Write something, or remove that block.");
        continue;
      }
      for (const speech of block.speeches || []) {
        if (!speech.character?.trim()) throw new Error("Add a character name above the dialogue before saving.");
        if (!speech.text?.trim()) throw new Error("An existing dialogue block is empty. Remove it, or write its dialogue.");
      }
    }
  }

  function grow(textarea, computedStyle) {
    // Native sizing follows wrapping even during tab switches and sidebar layout.
    if (globalThis.CSS?.supports("field-sizing", "content")) {
      textarea.style.removeProperty("height");
      return;
    }
    // In older browsers measure from zero so a previous tall box cannot set the floor.
    textarea.style.height = "0px";
    const style = computedStyle || globalThis.getComputedStyle?.(textarea);
    const padding = (parseFloat(style?.paddingTop) || 0) + (parseFloat(style?.paddingBottom) || 0);
    const borders = (parseFloat(style?.borderTopWidth) || 0) + (parseFloat(style?.borderBottomWidth) || 0);
    // scrollHeight includes padding but not borders. Action text uses content-box;
    // empty dialogue fields use border-box, so each needs a different CSS height.
    const height = style?.boxSizing === "border-box" ? textarea.scrollHeight + borders : textarea.scrollHeight - padding;
    textarea.style.height = Math.ceil(Math.max(height, parseFloat(style?.lineHeight) || 0)) + "px";
  }

  function watchScreenplayLayout(container, environment) {
    let frame = null;
    let width = null;
    const schedule = () => {
      if (frame !== null) return;
      frame = environment.requestAnimationFrame(() => {
        frame = null;
        for (const textarea of container.querySelectorAll("textarea")) grow(textarea);
      });
    };
    // Viewport changes can alter both wrapping and responsive font sizes.
    environment.addEventListener("resize", schedule);
    // The notes sidebar changes the paper's width without resizing the window.
    // Ignore height-only notifications so growing the fields cannot create a loop.
    const observer = environment.ResizeObserver ? new environment.ResizeObserver(entries => {
      const entry = entries.find(item => item.target === container);
      if (entry && entry.contentRect.width !== width) {
        width = entry.contentRect.width;
        if (width > 0) schedule();
      }
    }) : null;
    observer?.observe(container);
    return () => {
      environment.removeEventListener("resize", schedule);
      observer?.disconnect();
      if (frame !== null) environment.cancelAnimationFrame(frame);
    };
  }

  function formatDate(value) {
    if (!value) return "Not recorded";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "Not recorded";
    const parts = Object.fromEntries(new Intl.DateTimeFormat("en-CA", {
      timeZone:"UTC",year:"numeric",month:"2-digit",day:"2-digit",
      hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"
    }).formatToParts(date).map(part=>[part.type,part.value]));
    return parts.year+"-"+parts.month+"-"+parts.day+" "+parts.hour+":"+parts.minute+":"+parts.second+" UTC";
  }

  function timingRows(job, version) {
    const rows = [];
    if (job) {
      rows.push(["Submitted",formatDate(job.created_at)]);
      rows.push(["Started",job.started_at ? formatDate(job.started_at) : job.status==="queued" && job.stage==="planning" ? "Not yet recorded" : "Not recorded"]);
      rows.push(["Generated",job.completed_at ? formatDate(job.completed_at) : job.status==="awaiting_apply" ? formatDate(job.updated_at) : job.status==="completed" ? "Not recorded" : job.status==="failed" ? "Not completed" : "Not finished"]);
      if (!job.completed_at && ["completed","failed"].includes(job.status)) rows.push(["Last run update",formatDate(job.updated_at)]);
    } else if (version?.source_job_id) {
      rows.push(["Started","Not recorded"],["Generated","Not recorded"]);
    }
    if (version) rows.push(["Version saved",formatDate(version.updated_at)]);
    return rows;
  }

  function sourceRun(version, runs, latest) {
    if (!version?.source_job_id) return null;
    return latest?.id === version.source_job_id ? latest : runs.find(run=>run.id === version.source_job_id) || null;
  }

  // The current document is a sequence of whole screenplay blocks. All
  // structural operations address stable IDs, never wrapped visual lines.
  function insertScreenplayBlock(blocks, type, anchorId = null, position = "after", id = uid()) {
    if (!["action", "dialogue_area", "scene_heading"].includes(type)) throw new Error("Unknown screenplay block type.");
    if (!["before", "after"].includes(position)) throw new Error("Unknown insertion position.");
    const anchor = anchorId === null ? blocks.length : blocks.findIndex(block => block.id === anchorId);
    if (anchor < 0) throw new Error("The selected screenplay block no longer exists.");
    const index = anchorId === null ? anchor : anchor + (position === "after" ? 1 : 0);
    const block = type === "dialogue_area"
      ? {id, type, character:"", purpose:"", complete:false, speeches:[]}
      : {id, type, text:type === "scene_heading" ? "INT. LOCATION - DAY" : ""};
    const next = blocks.slice();
    next.splice(index, 0, block);
    return {blocks:next, block};
  }

  function moveScreenplayBlock(blocks, id, direction) {
    const index = blocks.findIndex(block => block.id === id);
    const target = index + direction;
    if (index < 0 || ![-1, 1].includes(direction) || target < 0 || target >= blocks.length) return blocks;
    const next = blocks.slice();
    [next[index], next[target]] = [next[target], next[index]];
    return next;
  }

  function removeScreenplayBlock(blocks, id) {
    const index = blocks.findIndex(block => block.id === id);
    if (index < 0) return null;
    const next = blocks.slice();
    const [block] = next.splice(index, 1);
    return {blocks:next, removed:{block,index}, selectedId:next[Math.min(index,next.length-1)]?.id || null};
  }

  function restoreScreenplayBlock(blocks, removed) {
    if (!removed || blocks.some(block => block.id === removed.block.id)) return blocks;
    const next = blocks.slice();
    next.splice(removed.index, 0, removed.block);
    return next;
  }

  function matchesEvidence(block,evidence) {
    return !!block && block.id===evidence.block_id && !!evidence.quote.trim() &&
      renderScreenplay([block]).includes(evidence.quote);
  }

  function matchesEdit(block,edit,blocks=[]) {
    if(edit.passage){
      const expected=edit.applied?edit.passage.proposed:[edit.passage.original];
      const start=blocks.findIndex(b=>b.id===edit.block_id);
      return start>=0 && expected.every((b,i)=>JSON.stringify(blocks[start+i])===JSON.stringify(b));
    }
    if(edit.cut && edit.applied && edit.after===""){
      return !block || (edit.speech_id && block.type==="dialogue_area" &&
        !block.speeches.some(s=>s.id===edit.speech_id));
    }
    if(!block || block.id!==edit.block_id || block.type!==edit.block_type)return false;
    const field=edit.speech_id ? block.speeches.find(s=>s.id===edit.speech_id &&
      s.character===edit.character && s.parenthetical===edit.parenthetical) : block;
    return field?.text===(edit.applied ? edit.after : edit.before);
  }

  function previewWording(edit) {
    if(edit.passage){
      return '<b>Original</b><p>'+escapeHTML(edit.before)+'</p>'+
        '<b>Suggested replacement</b><p class="proposed-text">'+escapeHTML(edit.after)+'</p>';
    }
    if(!edit.cut)return '<b>Original</b><p>'+escapeHTML(edit.before)+'</p>'+
      '<b>Suggested wording</b><p class="proposed-text">'+escapeHTML(edit.after)+'</p>';
    const start=edit.before.indexOf(edit.cut);
    const original=escapeHTML(edit.before.slice(0,start))+'<del>'+escapeHTML(edit.cut)+'</del>'+
      escapeHTML(edit.before.slice(start+edit.cut.length));
    const removed=edit.speech_id?"This speech and its character cue will be removed.":"This "+edit.block_type.replace("_"," ")+" will be removed.";
    const source=edit.from_quotes?'<small>Cut preview based on the quoted text. Check the highlighted range before applying.</small>':"";
    const cue=edit.speech_id?'<span class="cut-cue">'+escapeHTML(edit.character)+(edit.parenthetical?" "+escapeHTML(edit.parenthetical):"")+'</span>':"";
    return '<b>Original</b><p>'+cue+original+'</p><b>After cut</b><p class="proposed-text">'+
      (edit.after?cue+escapeHTML(edit.after):'<em>'+removed+'</em>')+'</p>'+source;
  }

  const helpers = {previewWording, matchesEdit, matchesEvidence, scenePayload, renderScreenplay, updatePlaceholder, validateDocument, escapeHTML, grow, watchScreenplayLayout, formatDate, timingRows, sourceRun, copyScreenplayText, insertScreenplayBlock, moveScreenplayBlock, removeScreenplayBlock, restoreScreenplayBlock};
  if (typeof module !== "undefined" && module.exports) module.exports = helpers;
  if (typeof document === "undefined") return;

  const writer = document.getElementById("writer");
  if (!writer) return;
  const $ = id => document.getElementById(id);
  const state = {
    projects: [], workspace: null, projectId: null, sceneId: null, scene: null,
    document: null, blocks: [], job: null, runs: [], evidence: null, sceneDirty: false,
    documentDirty: false, notesDirty: false, notesText: "", notesRevision: 0,
    view: "screenplay", panel: null, loading: false, saving: false, submitting: false,
    epoch: 0, poll: null, toast: null, dialogAction: null, jobInputChanged: false,
    selectedBlockId: null, insertionSide: "after", lastRemoved: null,
    reviews: [], review: null, reviewPoll: null, reviewSubmitting: false,
  };
  window.WriterStudio = {state, helpers};

  async function request(path, method = "GET", body) {
    const response = await fetch(path, {method, headers: body === undefined ? {} : {"Content-Type":"application/json"}, body: body === undefined ? undefined : JSON.stringify(body), cache:"no-store"});
    let result;
    try { result = await response.json(); } catch (_) { result = null; }
    if (!response.ok) {
      const detail = result?.detail;
      const message = typeof detail === "string" ? detail : Array.isArray(detail) ? detail.map(item => item.msg).join("; ") : "The request could not be completed (" + response.status + ").";
      const error = new Error(response.status === 409 ? message + " Your unsaved text is still here. Reload only after keeping a copy." : message);
      error.status = response.status;
      throw error;
    }
    return result;
  }
  const projectURL = () => API + "/" + state.projectId;
  const sceneURL = () => projectURL() + "/scenes/" + state.sceneId;
  const busy = () => state.loading || state.saving || state.submitting;
  const active = () => ACTIVE.has(state.job?.status);
  const reviewing = () => state.reviewSubmitting || state.reviews.some(review=>ACTIVE.has(review.status));
  const dirty = () => state.sceneDirty || state.documentDirty || state.notesDirty;

  function showError(error) {
    $("workspace-error").textContent = error?.message || String(error);
    $("workspace-error").hidden = false;
    refreshControls();
  }
  function clearError() { $("workspace-error").hidden = true; $("workspace-error").textContent = ""; }
  function toast(message) {
    clearTimeout(state.toast);
    $("toast").textContent = message; $("toast").hidden = false;
    state.toast = setTimeout(() => { $("toast").hidden = true; }, 4000);
  }
  function setDirty(kind) {
    state[kind + "Dirty"] = true;
    if(kind==="document" && state.panel==="review")markLines();
    if((kind === "scene" || kind === "notes") && state.job?.status === "needs_information")state.jobInputChanged=true;
    refreshControls();
  }
  function refreshControls() {
    const hasScene = !!state.scene;
    $("save-button").disabled = busy() || !dirty();
    const waiting=state.job?.status === "needs_information";
    $("generate-button").disabled = busy() || active() || reviewing() || (waiting && !state.jobInputChanged) || !state.projectId || !hasScene;
    $("generate-button").innerHTML = active() ? "Writing…" : waiting ? (state.jobInputChanged ? "Generate from updated outline" : "Answer below to continue") : '<span aria-hidden="true">✦</span> ' + (state.document ? "Generate new draft" : "Generate scene");
    $("export-button").disabled = !state.blocks.length;
    $("copy-screenplay-button").disabled = !state.blocks.length;
    $("new-scene-button").disabled = busy() || !state.projectId;
    $("project-select").disabled = busy();
    $("new-project-button").disabled = busy();
    for(const button of $("scene-list").querySelectorAll("button"))button.disabled=busy();
    $("project-notes-button").disabled = !state.projectId;
    $("scene-title").disabled = !hasScene || busy();
    $("scene-outline").disabled = !hasScene || busy();
    $("scene-notes").disabled = !hasScene || busy();
    $("character-name").disabled = !hasScene || busy();
    $("character-form").querySelector("button").disabled = !hasScene || busy();
    $("history-button").disabled = !state.sceneId;
    $("research-button").disabled = !state.sceneId;
    $("review-settings-button").disabled = state.reviewSubmitting;
    $("review-scene-button").disabled = busy() || active() || reviewing() || !hasScene || !state.blocks.length;
    $("review-scene-button").textContent = reviewing() ? "Reviewing…" : "Review scene";
    $("reviews-button").disabled = !state.sceneId || state.loading;
    if($("review-version-warning"))$("review-version-warning").hidden=!reviewIsOlder(state.review);
    if($("project-notes"))$("project-notes").disabled=busy();
    if($("save-notes-button"))$("save-notes-button").disabled=busy() || !state.notesDirty;
    const editLocked = busy() || active() || !hasScene;
    for (const element of $("screenplay").querySelectorAll("input,textarea,button,select")) element.disabled = editLocked;
    for (const [index, wrapper] of [...$("screenplay").children].entries()) {
      const up = wrapper.querySelector('[data-block-operation="up"]');
      const down = wrapper.querySelector('[data-block-operation="down"]');
      if (up) up.disabled = editLocked || index === 0;
      if (down) down.disabled = editLocked || index === state.blocks.length - 1;
    }
    for (const element of $("add-block-controls").querySelectorAll("button")) element.disabled = editLocked;
    if(state.panel==="review"){
      const select=$("review-version-select");
      if(select)select.disabled=busy();
      syncReviewEdits(editLocked);
    }
    $("undo-block-delete").hidden = !state.lastRemoved;
    $("undo-block-delete").disabled = editLocked || !state.lastRemoved;
    $("save-status").classList.toggle("unsaved", dirty());
    $("save-status").textContent = state.saving ? "Saving…" : dirty() ? "Unsaved changes" : state.sceneId ? "Saved" : "";
  }

  function renderNavigation() {
    $("project-select").innerHTML = state.projects.length ? state.projects.map(project => '<option value="' + escapeHTML(project.id) + '">' + escapeHTML(project.title) + '</option>').join("") : '<option value="">Create a project</option>';
    $("project-select").value = state.projectId || "";
    $("project-name").textContent = state.workspace?.project.title || "YOUR SCREENPLAY";
    const scenes = state.workspace?.scenes || [];
    $("scene-count").textContent = scenes.length || "";
    $("scene-list").innerHTML = scenes.map((scene, index) => '<button class="scene-button' + (scene.id === state.sceneId ? " active" : "") + '" data-scene-id="' + escapeHTML(scene.id) + '" aria-current="' + (scene.id === state.sceneId ? "page" : "false") + '"><span class="scene-number">' + String(index + 1).padStart(2,"0") + '</span><span class="scene-button-title">' + escapeHTML(scene.title) + '</span></button>').join("");
    for (const button of $("scene-list").querySelectorAll("button")) button.addEventListener("click", () => safely(async () => { await saveBeforeLeaving(); await loadScene(button.dataset.sceneId); }));
  }

  function renderSceneFields() {
    $("scene-name").textContent = state.scene?.title || "Your next scene";
    $("scene-title").value = state.scene?.title || "";
    $("scene-outline").value = state.scene?.outline || "";
    $("scene-notes").value = state.scene?.notes || "";
    $("scene-notes").closest("details").open = !!state.scene?.notes;
    renderCharacters();
    refreshControls();
  }

  function renderCharacters() {
    const selected = new Set(state.scene?.character_ids || []);
    $("character-list").innerHTML = (state.workspace?.characters || []).map(character => '<button type="button" class="character-chip' + (selected.has(character.id) ? " selected" : "") + '" aria-pressed="' + selected.has(character.id) + '" data-character-id="' + escapeHTML(character.id) + '"><span class="chip-check" aria-hidden="true">' + (selected.has(character.id) ? "✓" : "+") + '</span>' + escapeHTML(character.name) + '</button>').join("");
    for (const button of $("character-list").querySelectorAll("button")) button.addEventListener("click", () => {
      if (!state.scene) return;
      const ids = new Set(state.scene.character_ids || []);
      ids.has(button.dataset.characterId) ? ids.delete(button.dataset.characterId) : ids.add(button.dataset.characterId);
      state.scene.character_ids = [...ids];
      // Legacy per-character directions for unselected cast cannot pass schema validation.
      state.scene.character_directions = (state.scene.character_directions || []).filter(item => ids.has(item.character_id));
      setDirty("scene"); renderCharacters();
    });
  }

  function timingMarkup(rows) {
    return rows.map(([name,value])=>'<span><strong>'+escapeHTML(name)+':</strong> '+escapeHTML(value)+'</span>').join("");
  }

  function renderTimings() {
    const run = $("run-timing");
    run.hidden = !state.job;
    run.innerHTML = state.job ? '<strong class="timing-title">Latest generation attempt</strong>'+timingMarkup(timingRows(state.job,null)) : "";
    const draft = $("draft-timing");
    draft.hidden = !state.document;
    draft.innerHTML = state.document ? timingMarkup(timingRows(sourceRun(state.document,state.runs,state.job),state.document)) : "";
  }

  const editBlocked = () => busy() || active() || !state.scene;
  const blockElement = id => [...$("screenplay").children].find(wrapper => wrapper.dataset.blockId === id);

  function syncBlockSelection() {
    for (const wrapper of $("screenplay").children) {
      const selected = wrapper.dataset.blockId === state.selectedBlockId;
      wrapper.classList.toggle("is-selected", selected);
      wrapper.querySelector(".block-tools").hidden = !selected;
      if (selected) wrapper.querySelector(".insert-position").value = state.insertionSide;
    }
  }

  function selectBlock(id) {
    if (!state.blocks.some(block => block.id === id) || state.selectedBlockId === id) return;
    state.selectedBlockId = id;
    state.insertionSide = "after";
    syncBlockSelection();
  }

  function focusBlock(id, operation = null) {
    const wrapper = blockElement(id);
    if (!wrapper) return;
    const control = operation && wrapper.querySelector('[data-block-operation="'+operation+'"]:not(:disabled)');
    const fallback = operation && wrapper.querySelector('[data-block-operation="down"]:not(:disabled),[data-block-operation="up"]:not(:disabled)');
    const field = control || fallback || wrapper.querySelector(".character-cue,textarea");
    field?.focus();
  }

  function editBlockToolbar(block) {
    const controls = document.createElement("div");
    controls.className = "block-tools";
    controls.setAttribute("role", "group");
    controls.setAttribute("aria-label", "Edit selected screenplay block");
    controls.hidden = true;
    const insert = document.createElement("div");
    insert.className = "block-insert-tools";
    const label = document.createElement("label");
    label.className = "insert-position-label";
    label.append("Insert");
    const position = document.createElement("select");
    position.className = "insert-position";
    position.setAttribute("aria-label", "Insert position");
    for (const [value,text] of [["after","After"],["before","Before"]]) {
      const option = document.createElement("option");
      option.value = value; option.textContent = text; position.append(option);
    }
    position.addEventListener("change",()=>{state.insertionSide=position.value;});
    label.append(position);
    insert.append(label);
    for (const [type,text] of [["action","+ Action"],["dialogue_area","+ Dialogue"],["scene_heading","+ Scene heading"]]) {
      const button = document.createElement("button");
      button.type = "button"; button.className = "block-tool insert-block-tool";
      button.dataset.insertType = type; button.textContent = text;
      button.addEventListener("click",()=>addBlock(type,block.id,position.value));
      insert.append(button);
    }
    const operations = document.createElement("div");
    operations.className = "block-order-tools";
    for (const [operation,text,label,direction] of [["up","↑ Move up","Move block up",-1],["down","↓ Move down","Move block down",1],["delete","Delete","Delete block",0]]) {
      const button = document.createElement("button");
      button.type="button"; button.className="block-tool"+(operation==="delete"?" delete-block-tool":"");
      button.dataset.blockOperation=operation; button.textContent=text; button.title=label; button.setAttribute("aria-label",label);
      button.addEventListener("click",()=>{
        if (editBlocked()) return;
        if (direction) {
          const next=moveScreenplayBlock(state.blocks,block.id,direction);
          if (next===state.blocks) return;
          state.blocks=next; state.selectedBlockId=block.id; state.lastRemoved=null;
          setDirty("document"); renderDocument(); focusBlock(block.id,operation);
        } else {
          const result=removeScreenplayBlock(state.blocks,block.id);
          if (!result) return;
          state.blocks=result.blocks; state.lastRemoved=result.removed;
          state.selectedBlockId=result.selectedId; state.insertionSide="after";
          setDirty("document"); renderDocument();
          // Focus a non-editing control, so Cmd+Z restores the deleted block.
          const undo=$("undo-block-delete");
          undo.focus({preventScroll:true});
          toast("Block deleted. Use Undo delete to restore it before saving.");
        }
      });
      operations.append(button);
    }
    controls.append(insert,operations);
    return controls;
  }

  function undoBlockDelete() {
    if (!state.lastRemoved || editBlocked()) return;
    const restored=state.lastRemoved.block.id;
    state.blocks=restoreScreenplayBlock(state.blocks,state.lastRemoved);
    state.lastRemoved=null; state.selectedBlockId=restored; state.insertionSide="after";
    setDirty("document"); renderDocument(); focusBlock(restored);
    toast("Block restored.");
  }

  function renderDocument() {
    renderTimings();
    // An intentionally emptied draft still needs its append and undo controls.
    const hasEditor = !!state.blocks.length || !!state.document || state.documentDirty;
    $("screenplay-paper").hidden = !hasEditor;
    $("empty-screenplay").hidden = hasEditor;
    if (!state.blocks.some(block=>block.id===state.selectedBlockId)) state.selectedBlockId=null;
    $("document-version").textContent = state.document ? "VERSION " + state.document.version : "";
    $("paper-title").textContent = state.scene?.title || "SCREENPLAY";
    const container = $("screenplay"); container.replaceChildren();
    state.blocks.forEach(block => {
      const wrapper = document.createElement("div");
      wrapper.className = "screenplay-block type-" + block.type;
      wrapper.dataset.blockId = block.id; wrapper.dataset.type = block.type;
      wrapper.addEventListener("focusin",()=>selectBlock(block.id));
      wrapper.addEventListener("click",event=>{
        if (wrapper.isConnected && !event.target.closest(".block-tools")) selectBlock(block.id);
      });
      if (block.type !== "dialogue_area") {
        const textarea = document.createElement("textarea");
        textarea.value = block.text; textarea.rows = 1;
        if(block.type==="action") textarea.placeholder="Write action here…";
        textarea.setAttribute("aria-label", block.type === "scene_heading" ? "Scene heading" : block.type === "transition" ? "Transition" : "Action prose");
        textarea.dataset.textBlockId = block.id;
        textarea.addEventListener("input", () => { block.text = textarea.value; setDirty("document"); grow(textarea); });
        wrapper.append(textarea);
      } else {
        const area = document.createElement("div"); area.className = "dialogue-area";
        if (!block.speeches.length) area.append(speechEditor(block, null));
        else for (const speech of block.speeches) area.append(speechEditor(block, speech));
        wrapper.append(area);
      }
      wrapper.append(editBlockToolbar(block));container.append(wrapper);
    });
    syncBlockSelection();
    if(state.panel==="review")markLines();
    for (const textarea of container.querySelectorAll("textarea")) grow(textarea);
    refreshControls();
  }

  function speechEditor(block, speech) {
    const element=document.createElement("div");element.className="speech"+(speech ? "" : " dialogue-empty");
    const cue=document.createElement("input");cue.className="character-cue";cue.value=speech?.character || block.character || "";cue.placeholder="CHARACTER";cue.maxLength=200;cue.setAttribute("aria-label","Character name for dialogue");cue.dataset.cueId=speech?.id || block.id;
    const textarea=document.createElement("textarea");textarea.className="dialogue-text";textarea.rows=1;textarea.placeholder="Write your dialogue here…";textarea.value=speech?.text || "";
    textarea.setAttribute("aria-label","Dialogue for "+(cue.value || "character"));
    if(speech)textarea.dataset.speechId=speech.id;else textarea.dataset.placeholderId=block.id;
    const createdSpeechId=uid();
    const update=()=>{
      if(speech){speech.character=cue.value;speech.text=textarea.value;}
      else {const next=updatePlaceholder(block,textarea.value,cue.value,createdSpeechId);Object.assign(block,next);}
      textarea.setAttribute("aria-label","Dialogue for "+(cue.value || "character"));
      element.classList.toggle("dialogue-empty",!textarea.value.trim());setDirty("document");
    };
    cue.addEventListener("input",update);textarea.addEventListener("input",()=>{update();grow(textarea);});
    element.append(cue);
    if(speech?.parenthetical){const parenthetical=document.createElement("input");parenthetical.className="parenthetical";parenthetical.value=speech.parenthetical;parenthetical.setAttribute("aria-label","Parenthetical");parenthetical.addEventListener("input",()=>{speech.parenthetical=parenthetical.value;setDirty("document");});element.append(parenthetical);}
    element.append(textarea);return element;
  }

  function addBlock(type, anchorId=null, position="after") {
    if (editBlocked()) return;
    const result=insertScreenplayBlock(state.blocks,type,anchorId,position);
    state.blocks=result.blocks;state.selectedBlockId=result.block.id;state.insertionSide="after";state.lastRemoved=null;
    setDirty("document");renderDocument();setView("screenplay");focusBlock(result.block.id);
    if(type==="scene_heading")blockElement(result.block.id)?.querySelector("textarea")?.select();
  }
  function setView(view) {
    state.view=view;
    for(const name of ["screenplay","outline"]){const tab=$(name==="outline"?"scene-outline-tab":"screenplay-tab");tab.classList.toggle("active",name===view);tab.setAttribute("aria-selected",String(name===view));$(name+"-view").hidden=name!==view;}
    if(view==="screenplay")for(const textarea of $("screenplay").querySelectorAll("textarea"))grow(textarea);
  }

  async function loadProjects(preferred) {
    state.projects=await request(API);
    const remembered=preferred || localStorage.getItem("writer-studio-project");
    const project=state.projects.find(item=>item.id===remembered)||state.projects[0];
    if(project)await loadProject(project.id);else{renderNavigation();renderSceneFields();renderDocument();}
  }
  async function loadProject(id) {
    clearTimeout(state.reviewPoll);state.reviews=[];state.review=null;
    const epoch=++state.epoch;clearTimeout(state.poll);state.loading=true;clearError();refreshControls();
    try {
      const [workspace,notes]=await Promise.all([request(API+"/"+id),request(API+"/"+id+"/studio-notes")]);
      if(epoch!==state.epoch)return;
      state.workspace=workspace;state.projectId=id;state.notesText=notes.text;state.notesRevision=notes.revision;state.notesDirty=false;state.sceneDirty=false;state.documentDirty=false;
      localStorage.setItem("writer-studio-project",id);closeInspector();renderNavigation();
      const remembered=localStorage.getItem("writer-studio-scene-"+id);
      const scene=workspace.scenes.find(item=>item.id===remembered)||workspace.scenes[0];
      state.loading=false;
      if(scene)await loadScene(scene.id);else startNewScene();
    }finally{state.loading=false;refreshControls();}
  }
  async function loadScene(id) {
    const scene=state.workspace.scenes.find(item=>item.id===id);if(!scene)return;
    clearTimeout(state.reviewPoll);state.reviews=[];state.review=null;
    const epoch=++state.epoch;clearTimeout(state.poll);state.loading=true;state.sceneId=id;state.scene=copy(scene);state.sceneDirty=false;state.documentDirty=false;state.evidence=null;state.document=null;state.blocks=[];state.job=null;state.runs=[];state.lastRemoved=null;state.selectedBlockId=null;state.insertionSide="after";state.jobInputChanged=false;
    clearError();closeInspector();$("draft-preview").hidden=true;$("clarification").hidden=true;renderNavigation();renderSceneFields();renderDocument();refreshControls();
    try{
      const [doc,job,runs]=await Promise.all([request(sceneURL()+"/document"),request(sceneURL()+"/compose"),request(sceneURL()+"/compose/runs")]);
      if(epoch!==state.epoch)return;
      state.document=doc;state.blocks=copy(doc?.blocks||[]);state.job=job;state.runs=runs;state.loading=false;
      localStorage.setItem("writer-studio-scene-"+state.projectId,id);
      renderDocument();await renderJob();setView(doc?"screenplay":"outline");schedulePoll();
      // Review history must not prevent the manuscript from opening.
      loadReviews().catch(error=>console.warn("Review history unavailable",error.status||""));
    }finally{state.loading=false;refreshControls();}
  }
  function startNewScene() {
    clearTimeout(state.reviewPoll);state.reviews=[];state.review=null;
    ++state.epoch;clearTimeout(state.poll);state.sceneId=null;state.scene={title:"Untitled scene",outline:"",notes:"",character_ids:[]};state.document=null;state.blocks=[];state.job=null;state.runs=[];state.evidence=null;state.sceneDirty=false;state.documentDirty=false;state.lastRemoved=null;state.selectedBlockId=null;state.insertionSide="after";state.jobInputChanged=false;
    clearError();closeInspector();$("draft-preview").hidden=true;$("clarification").hidden=true;$("writer-studio-status").hidden=true;renderNavigation();renderSceneFields();renderDocument();setView("outline");$("scene-outline").focus();
  }

  async function saveNotes() {
    if(!state.notesDirty)return;
    const saved=await request(projectURL()+"/studio-notes","PUT",{text:state.notesText,expected_revision:state.notesRevision});
    state.notesRevision=saved.revision;state.notesText=saved.text;state.notesDirty=false;
    if($("note-save-status"))$("note-save-status").textContent="Saved";
  }
  async function saveScene() {
    if(!state.scene || (!state.sceneDirty && state.sceneId))return;
    if(!state.scene.outline.trim()) {setView("outline");$("scene-outline").focus();throw new Error("Write the scene outline before saving or generating this scene.");}
    const saved=await request(state.sceneId?sceneURL():projectURL()+"/scenes",state.sceneId?"PUT":"POST",scenePayload(state.scene));
    const index=state.workspace.scenes.findIndex(item=>item.id===saved.id);
    if(index<0)state.workspace.scenes.push(saved);else state.workspace.scenes[index]=saved;
    state.sceneId=saved.id;state.scene=copy(saved);state.sceneDirty=false;
    localStorage.setItem("writer-studio-scene-"+state.projectId,saved.id);renderNavigation();renderSceneFields();
  }
  async function saveDocument() {
    if(!state.documentDirty)return;
    validateDocument(state.blocks);
    const result=await request(sceneURL()+"/document","PUT",{expected_version:state.document?.version||0,blocks:state.blocks,label:"Author save"});
    state.document=result;state.blocks=copy(result.blocks);state.documentDirty=false;state.lastRemoved=null;renderDocument();
  }
  async function saveAll() {
    if(state.saving)return;
    state.saving=true;clearError();refreshControls();
    try{await saveNotes();if(state.sceneDirty || (!state.sceneId && state.scene?.outline.trim()))await saveScene();if(state.documentDirty){if(!state.sceneId)await saveScene();await saveDocument();}}
    finally{state.saving=false;refreshControls();}
  }
  async function saveBeforeLeaving() {
    if(!state.sceneId && !state.scene?.outline.trim() && !state.documentDirty)state.sceneDirty=false;
    if(dirty())await saveAll();
  }

  async function generate() {
    await saveAll();
    if(!state.sceneId)await saveScene();
    state.submitting=true;clearError();refreshControls();
    try{
      state.job=await request(sceneURL()+"/compose","POST",{expected_document_version:state.document?.version||0});
      state.evidence=null;state.jobInputChanged=false;await renderJob();setView("screenplay");schedulePoll();
    }finally{state.submitting=false;refreshControls();}
  }
  const stageText={planning:"Reading your outline and choosing what to research…",research:"Searching the craft and screenplay databases…",writing:"Writing the scene’s action and placing your dialogue blocks…"};
  async function renderJob() {
    const job=state.job;const container=$("writer-studio-status");
    if(job)state.runs=[job,...state.runs.filter(run=>run.id!==job.id)];
    renderTimings();
    container.hidden=!job;container.classList.remove("error");container.dataset.status=job?.status||"";container.dataset.stage=job?.stage||"";container.dataset.jobId=job?.id||"";
    if(!job){$("clarification").hidden=true;return;}
    if(ACTIVE.has(job.status))container.innerHTML='<span class="spinner" aria-hidden="true"></span><span>'+escapeHTML(stageText[job.stage]||"Your scene is queued for ChatGPT…")+'</span>';
    else if(job.status==="completed"){container.textContent="Scene ready. The dialogue blocks are yours to fill.";}
    else if(job.status==="failed"){container.classList.add("error");container.textContent=job.error||"This scene could not be generated. Your saved work is intact.";}
    else if(job.status==="needs_information"){
      container.hidden=true;
      const snapshot=await evidence();
      if(state.job?.id!==job.id)return;
      const context=snapshot?.context;
      if(context)state.jobInputChanged=state.jobInputChanged || context.scene?.outline!==state.scene?.outline || context.scene?.notes!==state.scene?.notes || context.scene?.title!==state.scene?.title || context.project?.notes!==state.notesText;
      renderQuestions(job);
    }
    else if(job.status==="awaiting_apply"){container.textContent="A new draft is ready to review. Your current screenplay is still open below.";await renderDraftPreview(job);}
    if(job.status!=="needs_information")$("clarification").hidden=true;
    if(job.status!=="awaiting_apply")$("draft-preview").hidden=true;
    refreshControls();
  }
  function renderQuestions(job) {
    $("clarification").hidden=false;const form=$("clarification-form");form.replaceChildren();
    $("clarification").querySelector("h2").textContent=job.questions.length===1?"One detail to settle":"A few details to settle";
    for(const question of job.questions){const label=document.createElement("label");label.className="question-label";label.htmlFor="question-"+question.id;label.textContent=question.question;const textarea=document.createElement("textarea");textarea.id=label.htmlFor;textarea.dataset.questionId=question.id;textarea.required=true;if(question.why)textarea.setAttribute("title",question.why);form.append(label,textarea);}
    const button=document.createElement("button");button.id="answer-button";button.className="button primary";button.type="submit";button.textContent="Continue with these answers";form.append(button);
  }
  async function answerQuestions(event) {
    event.preventDefault();const answers=[...$("clarification-form").querySelectorAll("textarea")].map(input=>({question_id:input.dataset.questionId,text:input.value}));
    await saveAll();
    state.submitting=true;refreshControls();$("answer-button").disabled=true;
    try{state.job=await request(sceneURL()+"/compose/"+state.job.id+"/answers","POST",{answers});state.evidence=null;state.jobInputChanged=false;await renderJob();schedulePoll();}
    finally{state.submitting=false;if($("answer-button"))$("answer-button").disabled=false;refreshControls();}
  }
  function schedulePoll() {clearTimeout(state.poll);if(active())state.poll=setTimeout(()=>safely(pollJob),2500);}
  async function pollJob() {
    if(!state.sceneId)return;const epoch=state.epoch;const previous=state.job?.status;
    try {
      const job=await request(sceneURL()+"/compose");if(epoch!==state.epoch)return;
      if(job?.updated_at!==state.job?.updated_at || job?.status!==state.job?.status || job?.stage!==state.job?.stage)state.evidence=null;
      state.job=job;
      if(job?.status==="completed" && previous!=="completed"){
        if(!state.documentDirty){const doc=await request(sceneURL()+"/document");if(epoch!==state.epoch)return;state.document=doc;state.blocks=copy(doc?.blocks||[]);state.lastRemoved=null;state.selectedBlockId=null;renderDocument();}
        else toast("A new version is ready. Your unsaved text is still in the editor.");
      }
      await renderJob();
    } finally {if(epoch===state.epoch)schedulePoll();}
  }
  async function evidence() {
    if(!state.job)return null;if(state.evidence)return state.evidence;
    const epoch=state.epoch;const value=await request(sceneURL()+"/compose/"+state.job.id+"/evidence");if(epoch===state.epoch)state.evidence=value;return value;
  }
  async function renderDraftPreview(job) {
    const epoch=state.epoch;const result=await evidence();if(epoch!==state.epoch || state.job?.id!==job.id)return;
    const text=result?.result?.screenplay || (result?.result?.blocks ? renderScreenplay(result.result.blocks) : "");
    $("draft-preview").innerHTML='<div class="eyebrow">NEW ACTION DRAFT</div><h2>Review the new scene</h2><p>Your current version and dialogue are preserved in History. Applying this draft opens a new version with empty dialogue blocks.</p><details><summary>Read generated screenplay</summary><pre>'+escapeHTML(text)+'</pre></details><button id="apply-draft-button" class="button primary">Use as new draft</button>';
    $("draft-preview").hidden=false;$("apply-draft-button").addEventListener("click",()=>safely(applyDraft));
  }
  async function applyDraft() {
    await saveAll();state.submitting=true;refreshControls();$("apply-draft-button").disabled=true;
    try{state.job=await request(sceneURL()+"/compose/"+state.job.id+"/apply","POST",{expected_document_version:state.document?.version||0});state.document=await request(sceneURL()+"/document");state.blocks=copy(state.document.blocks);state.documentDirty=false;state.lastRemoved=null;state.selectedBlockId=null;renderDocument();await renderJob();setView("screenplay");toast("New draft opened. Previous versions remain in History.");}
    finally{state.submitting=false;if($("apply-draft-button"))$("apply-draft-button").disabled=false;refreshControls();}
  }

  function openInspector(name,title){
    clearAnchors();
    document.querySelector(".studio-shell").classList.toggle("review-mode",name==="review");
    if(name==="review")setView("screenplay");
    $("inspector").scrollTop=0;
    state.panel=name;$("inspector").hidden=false;$("inspector-title").textContent=title;document.querySelector(".studio-shell").classList.add("with-inspector");$("inspector-content").replaceChildren();}
  function closeInspector(){clearAnchors();document.querySelector(".studio-shell").classList.remove("review-mode");state.panel=null;$("inspector").hidden=true;document.querySelector(".studio-shell").classList.remove("with-inspector");}
  function showProjectNotes(){
    if(!state.projectId)return;if(state.panel==="notes"){closeInspector();return;}
    openInspector("notes","Project notes");$("inspector-content").innerHTML='<p>Shared context for the whole screenplay. Keep it in your own words; only the scene outline is required.</p><label class="field-label" for="project-notes">Notes for this project</label><textarea id="project-notes" placeholder="The story, world, continuity, or anything you want ChatGPT to remember."></textarea><button id="save-notes-button" class="button primary">Save notes</button><span id="note-save-status" class="note-save-status"></span>';
    $("project-notes").value=state.notesText;$("project-notes").addEventListener("input",()=>{state.notesText=$("project-notes").value;setDirty("notes");$("note-save-status").textContent="Unsaved";});
    $("save-notes-button").addEventListener("click",()=>safely(async()=>{await saveAll();toast("Project notes saved.");}));
  }
  async function showHistory(){
    if(!state.sceneId)return;if(state.panel==="history"){closeInspector();return;}
    openInspector("history","Scene history");$("inspector-content").innerHTML='<p>Loading saved versions…</p>';const epoch=state.epoch;
    const [versions,runs]=await Promise.all([request(sceneURL()+"/document/versions"),request(sceneURL()+"/compose/runs")]);if(epoch!==state.epoch || state.panel!=="history")return;
    state.runs=runs;
    renderTimings();
    $("inspector-content").innerHTML='<p>Every saved version remains available. Viewing a version leaves your current work in place.</p><div id="history-list" class="history-list"></div><div id="history-detail"></div>';
    $("history-list").innerHTML=versions.length?versions.slice().sort((a,b)=>b.version-a.version).map(item=>'<button class="history-item" data-version="'+item.version+'"><strong>Version '+item.version+' · '+escapeHTML(item.label)+'</strong><div class="draft-timing">'+timingMarkup(timingRows(sourceRun(item,runs,state.job),item))+'</div></button>').join(""):'<p>No saved versions yet.</p>';
    for(const button of $("history-list").querySelectorAll("button"))button.addEventListener("click",()=>safely(async()=>{const version=await request(sceneURL()+"/document/versions/"+button.dataset.version);if(epoch!==state.epoch || state.panel!=="history")return;$("history-detail").innerHTML='<h3>Version '+version.version+'</h3><pre class="history-preview">'+escapeHTML(version.screenplay)+'</pre><button id="restore-version-button" class="button secondary">Use this version</button>';$("restore-version-button").addEventListener("click",()=>safely(async()=>{await saveAll();state.blocks=copy(version.blocks);state.documentDirty=true;await saveAll();toast("Version restored as a new save.");closeInspector();}));}));
  }
  function reviewIsOlder(review) {
    return !!review && (review.stale || state.documentDirty || state.sceneDirty || review.document_versions?.[0]?.version!==state.document?.version);
  }

  function scheduleReviewPoll() {
    clearTimeout(state.reviewPoll);
    if(state.sceneId && state.reviews.some(review=>ACTIVE.has(review.status))) {
      state.reviewPoll=setTimeout(()=>loadReviews().catch(error=>{showError(error);scheduleReviewPoll();}),2000);
    }
  }

  async function loadReviews(preferredId) {
    if(!state.sceneId)return;
    const epoch=state.epoch;
    const rows=await request(sceneURL()+"/reviews");
    if(epoch!==state.epoch)return;
    const previous=state.review?.status;
    const preferred=preferredId || state.review?.id;
    state.reviews=rows.filter(review=>review.kind==="studio");
    state.review=state.reviews.find(review=>review.id===preferred) || state.reviews[0] || null;
    if(ACTIVE.has(previous) && state.review?.status==="ready")toast("Scene review ready.");
    if(state.panel==="review")renderReviews();
    refreshControls();scheduleReviewPoll();
  }

  const preferenceKey="studio-review-preferences-v1";
  const preferenceForm=$("review-preferences");
  const preferences={scope:"auto",depth:"lean",model:"gpt-6.3-astra",effort:"low",reserve:"0.1"};
  let refreshNext=false;
  try{
    const saved=JSON.parse(localStorage.getItem(preferenceKey)||"{}");
    for(const key of Object.keys(preferences)){
      if([...preferenceForm.elements.namedItem(key).options].some(o=>o.value===saved[key]))preferences[key]=saved[key];
    }
  }catch(_){ /* Keep the economical defaults if storage is unavailable. */ }

  function showPreferenceLabel(){
    $("review-settings-button").textContent=refreshNext?"Fresh review next":"Review settings";
    $("review-settings-button").title=[preferences.model,preferences.effort,preferences.scope,preferences.depth].join(" · ");
  }
  showPreferenceLabel();
  $("review-settings-button").onclick=()=>{
    for(const key of Object.keys(preferences))preferenceForm.elements.namedItem(key).value=preferences[key];
    preferenceForm.elements.namedItem("refresh").checked=refreshNext;
    $("review-settings").showModal();
  };
  $("cancel-review-settings").onclick=()=>$("review-settings").close();
  preferenceForm.onsubmit=event=>{
    event.preventDefault();
    for(const key of Object.keys(preferences))preferences[key]=preferenceForm.elements.namedItem(key).value;
    refreshNext=preferenceForm.elements.namedItem("refresh").checked;
    try{localStorage.setItem(preferenceKey,JSON.stringify(preferences));}
    catch(_){toast("Settings will only last for this session.");}
    $("review-settings").close();showPreferenceLabel();
  };

  function usageMarkup(review){
    const usage=review.context_usage;
    if(!usage?.stages)return "";
    const steps=Object.entries(usage.stages).map(([stage,metrics])=>{
      const numeric=n=>n.toLocaleString("en-US");
      const input=Number.isFinite(metrics.actual_input_tokens)?numeric(metrics.actual_input_tokens)+" input":
        Number.isFinite(metrics.estimated_input_tokens)?"~"+numeric(metrics.estimated_input_tokens)+" estimated input":"Input unavailable";
      const output=Number.isFinite(metrics.actual_output_tokens)?' · '+numeric(metrics.actual_output_tokens)+' output':'';
      return '<p>'+(stage==="planning"?"Planning":"Review")+' · '+input+output+'</p>';
    }).join("");
    const remaining=Number.isFinite(usage.weekly_after)?'<p>Weekly allowance at review time · '+escapeHTML(usage.weekly_before)+'% → '+escapeHTML(usage.weekly_after)+'% remaining. Shared account readings can include other activity and rounding.</p>':"";
    return '<details class="review-usage"><summary>'+escapeHTML(review.model)+' · '+escapeHTML(review.effort)+' · '+escapeHTML(usage.calls)+' original call'+(usage.calls===1?'':'s')+'</summary>'+steps+remaining+'</details>';
  }

  async function submitSceneReview() {
    if(reviewing()||busy()||active()||!state.blocks.length)return;
    state.reviewSubmitting=true;clearError();refreshControls();
    try {
      // Save first: consultation must concern the exact human-edited version.
      await saveAll();
      if(!state.document?.version)throw new Error("Save your screenplay before requesting a review.");
      state.submitting=true;refreshControls();
      const {scope,depth,model,effort,reserve}=preferences;
      const review=await request(sceneURL()+"/reviews","POST",{kind:"studio",document_version:state.document.version,
        model,effort,refresh:refreshNext,options:{scope,depth,weekly_reserve:Number(reserve)}});
      refreshNext=false;showPreferenceLabel();
      if(review.status==="ready")toast("Saved review reopened · 0 new calls");
      state.reviews=[review,...state.reviews.filter(item=>item.id!==review.id)];
      state.review=review;
      openInspector("review","Scene review");renderReviews();
      scheduleReviewPoll();
    }finally{state.submitting=false;state.reviewSubmitting=false;refreshControls();}
  }

  async function showReviews() {
    if(!state.sceneId)return;
    if(state.panel==="review"){closeInspector();return;}
    openInspector("review","Scene review");
    renderReviews();
    await loadReviews();
  }

  function clearAnchors() {
    for (const pin of $("screenplay").querySelectorAll(".review-pins")) pin.remove();
    for (const node of $("screenplay").querySelectorAll("[data-note]")) delete node.dataset.note;
  }

  function showLine(evidence) {
    const block=state.blocks.find(item=>item.id===evidence.block_id);
    if(!matchesEvidence(block,evidence))return;
    setView("screenplay");
    const wrapper=blockElement(block.id);
    selectBlock(block.id);
    const fields=[...wrapper.querySelectorAll("textarea,.character-cue,.parenthetical")];
    const quote=evidence.quote.replace(/\r\n?/g,"\n");
    const field=fields.find(item=>item.value.includes(quote));
    if(field){
      const start=field.value.indexOf(quote);
      field.focus({preventScroll:true});
      field.setSelectionRange(start,start+quote.length);
    }
    wrapper.scrollIntoView({block:"center"});
  }

  function markLines() {
    clearAnchors();
    if(state.panel!=="review" || !state.review?.result)return;
    const cards=$("inspector-content").querySelectorAll(".review-finding");
    const blocks=new Map(state.blocks.map(block=>[block.id,block]));
    const nodes=new Map([...$("screenplay").children].map(node=>[node.dataset.blockId,node]));
    cards.forEach((card,index)=>{
      const finding=state.review.result.findings[Number(card.dataset.index)];
      card.querySelectorAll(".review-quote").forEach((button,i)=>{
        const evidence=finding.evidence[i];
        const block=blocks.get(evidence.block_id);
        button.disabled=!matchesEvidence(block,evidence);
        button.title=button.disabled?"This quote has changed or was removed":"Show in screenplay";
        if(button.disabled || card.closest(".dismissed-notes"))return;
        const node=nodes.get(block.id);
        if(!node)return;
        node.dataset.note ||= finding.severity;
        let pins=node.querySelector(".review-pins");
        if(!pins){
          pins=document.createElement("div");pins.className="review-pins";node.append(pins);
        }
        if(pins.querySelector('[data-number="'+index+'"]'))return;
        const pin=document.createElement("button");
        pin.type="button";pin.className="review-pin";pin.dataset.number=index;
        pin.dataset.severity=finding.severity;pin.textContent=index+1;
        pin.title=finding.title;
        pin.setAttribute("aria-label","Show note "+(index+1)+" — "+finding.title);
        pin.onclick=event=>{
          event.stopPropagation();
          card.scrollIntoView({block:"center"});
          card.focus({preventScroll:true});
        };
        pins.append(pin);
      });
    });
  }

  const checkLabels={
    formatting:"Formatting and character references",
    visual_action:"Action and visual storytelling",
    dialogue:"Dialogue and subtext",
    construction:"Scene construction and pacing"
  };

  function sourceMarkup(ref) {
    if(!ref)return "";
    const kind=ref.collection==="craft"?"Craft":"Screenplay";
    const lines=ref.start_line!=null && ref.end_exclusive!=null?" · lines "+ref.start_line+"–"+(ref.end_exclusive-1):"";
    return '<details class="research-passage"><summary>'+kind+' · '+escapeHTML(ref.source||ref.filename||ref.reference_id)+escapeHTML(lines)+'</summary><pre>'+escapeHTML(ref.passage)+'</pre></details>';
  }

  async function loadSources(review,content) {
    const target=content.querySelector(".review-sources");
    if(!target)return;
    try {
      const snapshot=await request(projectURL()+"/reviews/"+review.id+"/inputs");
      if(!target.isConnected || state.review?.id!==review.id)return;
      const sources=snapshot.research||[];
      const byId=new Map(sources.map(r=>[r.reference_id,r]));
      const craft=sources.filter(r=>r.collection==="craft").length;
      const method=snapshot.research_from?"Reused research":["scene-coaching-v2","scene-coaching-v3","scene-coaching-v4"].includes(snapshot.protocol)?"New scene research":"Archived research";
      target.innerHTML='<details><summary>'+method+' · '+craft+' craft · '+(sources.length-craft)+' screenplay</summary>'+
        (snapshot.searches||[]).filter(s=>!s.topic || s.collection==="craft").map(s=>
          '<p><b>'+escapeHTML(checkLabels[s.topic]||s.collection)+'</b> · '+escapeHTML(s.purpose)+'</p>').join("")+
        sources.map(sourceMarkup).join("")+'</details>';
      if(["scene-coaching-v2","scene-coaching-v3"].includes(snapshot.protocol)){
        target.insertAdjacentHTML("beforeend","<p>This saved review predates the full craft checks. Review scene will start a fresh search.</p>");
      }
      for(const card of content.querySelectorAll(".review-finding")){
        const ids=review.result.findings[Number(card.dataset.index)].research_ids||[];
        card.querySelector(".note-sources").innerHTML=ids.map(id=>sourceMarkup(byId.get(id))).join("");
      }
    }catch(error){
      if(target.isConnected)target.textContent="Cannot load saved sources. "+error.message;
    }
  }

  function editMarkup(review,finding) {
    const edit=Object.hasOwn(review.edits||{},finding.id) && review.edits[finding.id];
    if(!edit){
      const anchor=finding.evidence[0];
      const block=state.blocks.find(b=>b.id===anchor.block_id);
      if(finding.severity==="strength" || !block ||
        !(block.type==="action" || (block.type==="dialogue_area" && block.complete)) ||
        (review.changed_block_ids?.length && !review.changed_block_ids.includes(block.id)))return "";
      return '<div class="request-wording"><button type="button" class="button secondary suggest-wording">Suggest replacement</button>'+
        '<small>One ChatGPT call · Preview only</small></div>';
    }
    return '<div class="review-edit" tabindex="-1">'+previewWording(edit)+
      '<div class="review-actions"><button type="button" class="button primary" data-edit="update" disabled>UPDATE</button>'+
      '<button type="button" class="button secondary" data-edit="undo" disabled>UNDO</button></div>'+
      '<small role="status"></small></div>';
  }

  function syncReviewEdits(locked) {
    const review=state.review;
    if(!review?.result)return;
    for(const button of $("inspector-content").querySelectorAll(".suggest-wording")){
      const finding=review.result.findings[Number(button.closest("article").dataset.index)];
      const evidence=finding.evidence[0];
      const block=state.blocks.find(b=>b.id===evidence.block_id);
      const same=matchesEvidence(block,evidence) &&
        JSON.stringify(block)===JSON.stringify(state.document?.blocks.find(b=>b.id===block.id));
      button.disabled=locked || !same || reviewing();
      button.nextElementSibling.textContent=same?"One ChatGPT call · Preview only":"This line changed. Review the new wording first.";
    }
    for(const panel of $("inspector-content").querySelectorAll(".review-edit")){
      const finding=review.result.findings[Number(panel.closest("article").dataset.index)];
      const edit=review.edits[finding.id];
      const matches=matchesEdit(state.blocks.find(b=>b.id===edit.block_id),edit,state.blocks);
      panel.querySelector('[data-edit="update"]').disabled=locked || !matches || edit.applied;
      panel.querySelector('[data-edit="undo"]').disabled=locked || !matches || !edit.applied;
      panel.querySelector('[role="status"]').textContent=!matches ? "Line changed. Your current wording is protected." :
        edit.applied ? "Applied and saved. Undo restores the original." : "Update saves this change as a new version.";
    }
  }

  async function suggestWording(review,finding,button) {
    if(busy() || active() || reviewing() || state.review!==review)return;
    state.submitting=true;clearError();refreshControls();
    button.textContent="Preparing replacement…";
    try{
      const saved=await request(projectURL()+"/reviews/"+review.id+"/suggestions/"+encodeURIComponent(finding.id),"POST");
      state.reviews=state.reviews.map(r=>r.id===saved.id?saved:r);
      if(state.review?.id!==saved.id)return;
      state.review=saved;
      if(state.panel==="review"){
        const index=button.closest("article").dataset.index;
        renderReviews();
        const panel=$("inspector-content").querySelector('[data-index="'+index+'"] .review-edit');
        panel?.scrollIntoView({block:"center"});
      }
      toast("Replacement saved for comparison. Your screenplay is unchanged.");
    }finally{
      button.textContent="Suggest replacement";
      state.submitting=false;refreshControls();
    }
  }

  async function changeLine(review,finding,operation) {
    if(busy() || active() || state.review!==review)return;
    const edit=review.edits[finding.id];
    state.submitting=true;
    try {
      await saveAll();
      const saved=await request(projectURL()+"/reviews/"+review.id+"/edits","POST",{
        finding_id:finding.id,operation,expected_version:state.document.version
      });
      edit.applied=operation==="update";
      state.document=saved;state.blocks=copy(saved.blocks);state.documentDirty=false;state.lastRemoved=null;
      state.selectedBlockId=edit.block_id;
      renderDocument();
      setView("screenplay");
      blockElement(edit.block_id)?.scrollIntoView({block:"center"});
      toast(edit.applied?"Suggestion applied and saved.":"Original wording restored and saved.");
    } finally {
      state.submitting=false;refreshControls();
    }
  }

  function reviewBody(review) {
    const report=review.result, overview=report.assessment;
    const focused=!!review.changed_block_ids?.length;
    const heading=focused?"Edited lines":"Overall scene";
    const dismissed=new Set(review.decisions.filter(d=>d.decision==="dismiss").map(d=>d.finding_id));
    const notes=report.findings.map((finding,index)=>({finding,index}));
    const open=notes.filter(({finding})=>!dismissed.has(finding.id));
    const hidden=notes.filter(({finding})=>dismissed.has(finding.id));
    const editCount=open.filter(({finding})=>Object.hasOwn(review.edits||{},finding.id)).length;
    const editLink=editCount?'<button type="button" class="text-button jump-edit" title="Jump to the next replacement">Edits · '+editCount+'</button>':"";
    const editHint=editCount?"":'<p class="edit-hint">'+(hidden.some(({finding})=>Object.hasOwn(review.edits||{},finding.id))?
      "All suggested replacements are in dismissed notes. Restore a note to see it.":
      "No replacements saved yet. Choose Suggest replacement on an eligible note to preview new wording.")+'</p>';
    const paragraph=(heading,text)=>'<p><b>'+heading+'</b>'+escapeHTML(text)+'</p>';
    const checks=!focused && overview?.checks?'<div class="scene-checks">'+
      Object.entries(checkLabels).map(([key,label])=>paragraph(label,overview.checks[key])).join("")+'</div>':"";
    function note({finding:f,index},number) {
      const lessons=(overview?.lessons||[]).filter(l=>l.finding_id===f.id);
      return '<article class="review-finding" tabindex="-1" data-index="'+index+'" data-severity="'+f.severity+'">'+
        '<span class="review-severity">'+number+' · '+f.severity+' · '+escapeHTML(f.category)+'</span><strong>'+escapeHTML(f.title)+'</strong>'+
        f.evidence.map(e=>'<button type="button" class="review-quote">'+escapeHTML(e.quote)+'</button>').join("")+
        '<p>'+escapeHTML(f.observation)+'</p>'+
        lessons.map(l=>'<section class="craft-lesson">'+paragraph("Craft principle",l.principle)+paragraph("In the screenplay",l.example)+paragraph("Try it yourself",l.exercise)+'</section>').join("")+
        (!lessons.length && f.suggested_next_step?paragraph("Try this",f.suggested_next_step):"")+
        editMarkup(review,f)+
        '<div class="note-sources"></div><button type="button" class="text-button note-toggle">'+(dismissed.has(f.id)?"Restore note":"Dismiss note")+'</button></article>';
    }
    return usageMarkup(review)+'<div class="review-sources">Loading saved sources…</div>'+
      '<div class="review-links"><button type="button" class="text-button" data-jump="notes">Line notes · '+open.length+'</button>'+editLink+'<button type="button" class="text-button" data-jump="overall">'+heading+'</button></div>'+editHint+
      '<section id="notes">'+open.map((item,i)=>note(item,i+1)).join("")+'</section>'+
      (hidden.length?'<details class="dismissed-notes"><summary>Dismissed · '+hidden.length+'</summary>'+hidden.map((item,i)=>note(item,open.length+i+1)).join("")+'</details>':"")+
      '<section id="overall"><h3>'+heading+'</h3><p class="review-summary">'+escapeHTML(report.summary)+'</p>'+checks+
      (overview?paragraph("What works",overview.works)+paragraph(focused?"What weakens the edit":"What weakens the scene",overview.weaknesses)+paragraph("Revise first",overview.first_revision)+
        (overview.evidence_gap?paragraph("Source limitation",overview.evidence_gap):""):"")+
      '<details><summary>Scope and formatting</summary><p>Formatting checks cover text and elements only. Page layout is outside this review.</p>'+
      report.scope_limits.map(limit=>'<p>'+escapeHTML(limit)+'</p>').join("")+'</details></section>';
  }

  function wireNotes(review,content) {
    const nextEdit=content.querySelector(".jump-edit");
    if(nextEdit){
      const panels=content.querySelectorAll("#notes .review-edit");
      let next=0;
      nextEdit.onclick=()=>{
        const panel=panels[next];
        next=(next+1)%panels.length;
        const target=panel.querySelector("button:enabled")||panel;
        target.focus({preventScroll:true});
        target.scrollIntoView({block:"center"});
      };
    }
    for(const jump of content.querySelectorAll("[data-jump]")){
      jump.onclick=()=>content.querySelector("#"+jump.dataset.jump).scrollIntoView({block:"start"});
    }
    for(const card of content.querySelectorAll(".review-finding")){
      const finding=review.result.findings[Number(card.dataset.index)];
      card.querySelectorAll(".review-quote").forEach((button,i)=>{
        button.onclick=()=>showLine(finding.evidence[i]);
      });
      const suggest=card.querySelector(".suggest-wording");
      if(suggest)suggest.onclick=()=>safely(()=>suggestWording(review,finding,suggest));
      for(const button of card.querySelectorAll("[data-edit]")){
        button.onclick=()=>safely(()=>changeLine(review,finding,button.dataset.edit));
      }
      const toggle=card.querySelector(".note-toggle");
      toggle.onclick=()=>safely(async()=>{
        const previous=review.decisions.find(d=>d.finding_id===finding.id);
        toggle.disabled=true;
        try{
          const saved=await request(projectURL()+"/reviews/"+review.id+"/decisions","POST",
            {finding_id:finding.id,decision:previous?.decision==="dismiss"?"keep":"dismiss",note:previous?.note||""});
          if(review.id!==state.review?.id || state.panel!=="review")return;
          state.review=saved;state.reviews=state.reviews.map(r=>r.id===saved.id?saved:r);
          renderReviews();
        }finally{toggle.disabled=false;}
      });
    }
    markLines();
    syncReviewEdits(busy() || active());
    loadSources(review,content);
  }

  function renderReviews() {
    clearAnchors();
    if(state.panel!=="review")return;
    const content=$("inspector-content");
    const review=state.review;
    if(!review){
      content.innerHTML='<p>Click <strong>Review scene</strong> to save and consult ChatGPT on your current screenplay. Feedback will appear here without changing your words.</p>';
      return;
    }
    const version=review.document_versions?.[0]?.version;
    const statuses={queued:"Queued",running:"Reviewing…",ready:"Ready",failed:"Failed",paused:"Paused"};
    const history='<label class="field-label" for="review-version-select">Saved reviews</label><select id="review-version-select">'+state.reviews.map(item=>'<option value="'+escapeHTML(item.id)+'"'+(item.id===review.id?' selected':'')+'>Version '+escapeHTML(item.document_versions?.[0]?.version)+' · '+escapeHTML(statuses[item.status]||item.status)+' · '+escapeHTML(formatDate(item.created_at))+'</option>').join("")+'</select>';
    let body='<p class="review-meta">Version '+escapeHTML(version)+' · '+escapeHTML(statuses[review.status]||review.status)+'<br>Requested: '+escapeHTML(formatDate(review.created_at))+(review.status==="ready"?'<br>Completed: '+escapeHTML(formatDate(review.updated_at)):'')+'</p>';
    body+='<p id="review-version-warning" class="review-version-warning"'+(reviewIsOlder(review)?'':' hidden')+'>Earlier review. Only quotes still in this scene are linked.</p>';
    if(review.changed_block_ids?.length)body+='<p class="review-focus">Focused review · Changed lines with adjacent context only. Choose Whole scene for a complete assessment.</p>';
    if(ACTIVE.has(review.status) && review.research_from)body+='<p role="status">Reusing saved sources · one review call.</p>';
    else if(ACTIVE.has(review.status))body+='<p role="status">ChatGPT is researching this scene and preparing line notes. You can keep writing.</p>';
    else if(review.status!=="ready")body+='<p role="alert">'+escapeHTML(review.error||"The review did not finish.")+'</p><p>Click Review scene to make a new request when ready.</p>';
    else if(review.result)body+=reviewBody(review);
    content.innerHTML=history+body;
    if(review.result)wireNotes(review,content);
    $("review-version-select").addEventListener("change",event=>{
      state.review=state.reviews.find(item=>item.id===event.target.value)||state.review;
      renderReviews();refreshControls();
    });
  }

  async function showResearch(){
    if(!state.sceneId)return;if(state.panel==="research"){closeInspector();return;}
    openInspector("research","Scene research");$("inspector-content").innerHTML='<p>Loading research…</p>';const epoch=state.epoch;const data=await evidence();if(epoch!==state.epoch || state.panel!=="research")return;
    if(!data){$("inspector-content").innerHTML='<p>Generate a scene to see the passages ChatGPT used.</p>';return;}
    const searches=data.research?.searches||data.plan?.searches||[];
    let passages=Array.isArray(data.research)?data.research:(data.research?.passages||data.research?.references||[]);
    $("inspector-content").innerHTML='<p>The original passages supplied to ChatGPT for this scene.</p><h3>Searches</h3>'+searches.map(query=>'<div class="research-query">'+escapeHTML((query.channel==="dual_vector"?"Semantic · ":query.channel==="full_text"?"Text · ":"")+(query.query||query.text||query.search||""))+'</div>').join("")+'<h3>Original passages <span class="small-muted">'+passages.length+'</span></h3>'+passages.map(reference=>'<details class="research-passage"><summary>'+escapeHTML(reference.source||reference.filename||reference.title||reference.reference_id||"Source passage")+'<span class="source-tag">'+escapeHTML(reference.collection||"")+'</span></summary><pre>'+escapeHTML(reference.passage||reference.original_text||reference.text||"")+'</pre></details>').join("");
  }
  function openNameDialog(action){state.dialogAction=action;$("name-dialog-title").textContent="New project";$("name-input").value="";$("name-dialog").showModal();$("name-input").focus();}
  async function createProject(event){event.preventDefault();const title=$("name-input").value.trim();if(!title)return;await saveBeforeLeaving();const project=await request(API,"POST",{title});$("name-dialog").close();await loadProjects(project.id);}
  async function addCharacter(event){event.preventDefault();if(!state.scene)return;const name=$("character-name").value.trim();if(!name)return;let character=state.workspace.characters.find(item=>item.name.toLowerCase()===name.toLowerCase());if(!character){character=await request(projectURL()+"/characters","POST",{name});state.workspace.characters.push(character);}state.scene.character_ids=[...new Set([...(state.scene.character_ids||[]),character.id])];$("character-name").value="";setDirty("scene");renderCharacters();}
  function exportText(){const blob=new Blob([renderScreenplay(state.blocks)],{type:"text/plain;charset=utf-8"});const url=URL.createObjectURL(blob);const a=document.createElement("a");a.href=url;a.download=(state.scene?.title||"screenplay").replace(/[^a-zA-Z0-9_-]+/g,"-")+".txt";a.click();URL.revokeObjectURL(url);}
  async function safely(operation){try{await operation();}catch(error){showError(error);}}

  $("new-project-button").addEventListener("click",()=>openNameDialog("project"));
  $("name-form").addEventListener("submit",event=>safely(()=>createProject(event)));
  $("cancel-name-button").addEventListener("click",()=>$("name-dialog").close());
  $("new-scene-button").addEventListener("click",()=>safely(async()=>{await saveBeforeLeaving();startNewScene();}));
  $("project-select").addEventListener("change",event=>safely(async()=>{const id=event.target.value;try{await saveBeforeLeaving();await loadProject(id);}catch(error){event.target.value=state.projectId;throw error;}}));
  $("screenplay-tab").addEventListener("click",()=>setView("screenplay"));
  $("scene-outline-tab").addEventListener("click",()=>setView("outline"));
  $("start-outline-button").addEventListener("click",()=>{if(!state.projectId)openNameDialog("project");else{if(!state.scene)startNewScene();setView("outline");$("scene-outline").focus();}});
  $("scene-title").addEventListener("input",()=>{state.scene.title=$("scene-title").value;$("scene-name").textContent=state.scene.title||"Untitled scene";setDirty("scene");});
  $("scene-outline").addEventListener("input",()=>{state.scene.outline=$("scene-outline").value;setDirty("scene");});
  $("scene-notes").addEventListener("input",()=>{state.scene.notes=$("scene-notes").value;setDirty("scene");});
  $("save-button").addEventListener("click",()=>safely(async()=>{await saveAll();toast("Saved.");}));
  $("generate-button").addEventListener("click",()=>safely(generate));
  $("character-form").addEventListener("submit",event=>safely(()=>addCharacter(event)));
  $("clarification-form").addEventListener("submit",event=>safely(()=>answerQuestions(event)));
  $("project-notes-button").addEventListener("click",showProjectNotes);
  $("close-inspector").addEventListener("click",closeInspector);
  $("history-button").addEventListener("click",()=>safely(showHistory));
  $("review-scene-button").addEventListener("click",()=>safely(submitSceneReview));
  $("reviews-button").addEventListener("click",()=>safely(showReviews));
  $("research-button").addEventListener("click",()=>safely(showResearch));
  $("copy-screenplay-button").addEventListener("click",()=>safely(async()=>{
    await copyScreenplayText(state.blocks, navigator.clipboard, document);
    toast("Screenplay copied. Paste it wherever you need.");
  }));
  $("export-button").addEventListener("click",exportText);
  $("add-action-button").addEventListener("click",()=>addBlock("action"));
  $("add-dialogue-button").addEventListener("click",()=>addBlock("dialogue_area"));
  $("add-heading-button").addEventListener("click",()=>addBlock("scene_heading"));
  $("undo-block-delete").addEventListener("click",undoBlockDelete);
  watchScreenplayLayout($("screenplay"),window);
  window.addEventListener("beforeunload",event=>{if(dirty()){event.preventDefault();event.returnValue="";}});
  window.addEventListener("keydown",event=>{
    if(writer.hidden || $("review-settings").open) return;
    if((event.ctrlKey||event.metaKey)&&event.key.toLowerCase()==="s"){event.preventDefault();safely(saveAll);}
    if((event.ctrlKey||event.metaKey)&&!event.shiftKey&&event.key.toLowerCase()==="z"&&state.lastRemoved&&!editBlocked()&&state.view==="screenplay"&&!/^(TEXTAREA|INPUT|SELECT)$/.test(document.activeElement?.tagName||"")){event.preventDefault();undoBlockDelete();}
  });
  // Builder and Writer share one document. Load the editor only on its first
  // activation; keep its state and polling alive when another tab is selected.
  let initialized = false;
  const activate = () => {
    if(writer.hidden) return;
    if(!initialized){initialized=true;safely(loadProjects);}
    window.requestAnimationFrame(()=>{for(const textarea of $("screenplay").querySelectorAll("textarea"))grow(textarea);});
  };
  document.addEventListener("workspace:page",event=>{if(event.detail?.page==="writer")activate();});
  activate();
}());
