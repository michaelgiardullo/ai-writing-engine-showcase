const selectedFiles = [];
const selectedSources = new Set();
const sourceCache = new Map();
const uploadButton = document.getElementById('upload-button');
const processButton = document.getElementById('process-button');
const sourceList = document.getElementById('saved-documents');
const collectionSelect = document.getElementById('collection');
const filmMetadata = document.getElementById('film-metadata');
const genres = ["Action","Adventure","Biography","Comedy","Crime","Drama","Family","Fantasy","History","Horror","Musical","Mystery","Romance","Science Fiction","Sport","Thriller","War","Western"];
let uploading = false;
let registering = false;
let sources = [];
let loadGeneration = 0;
let inventoryError = '';
let runtimeLoading = false;
let builderRuntime = {ready:false, worker_running:false, message:"Checking Builder availability…"};

function errorMessage(data, fallback) {
    return typeof data?.detail === 'string' ? data.detail : fallback;
}

async function loadDocumentCounts() {
    try {
        const response = await fetch('/documents');
        if (!response.ok) throw new Error('Document API unavailable');
        const data = await response.json();
        document.getElementById('craft-count').textContent = data.craft_books;
        document.getElementById('screenplay-count').textContent = data.screenplays;
        document.getElementById('server-status').textContent = 'Server online';
    } catch (error) {
        document.getElementById('server-status').textContent = 'Document API unavailable';
    }
}

function updateSelection() {
    const screenplays = collectionSelect.value === 'screenplays';
    const busy = uploading || registering;
    const storedSelection = selectedSources.size > 0 && selectedFiles.length === 0;
    filmMetadata.hidden = !screenplays;
    processButton.hidden = !screenplays || !storedSelection;
    processButton.disabled = busy || !builderRuntime.ready || !storedSelection;
    uploadButton.hidden = screenplays && storedSelection;
    uploadButton.disabled = busy || !builderRuntime.ready || selectedFiles.length === 0 || (screenplays && selectedFiles.length !== 1);
    collectionSelect.disabled = busy;
    document.getElementById('browse-button').disabled = busy;
    document.getElementById('file-input').disabled = busy;
    document.getElementById('file-input').multiple = !screenplays;
    document.getElementById('file-selection-help').textContent = screenplays ? 'Select one screenplay and enter its details below' : 'Select one or more craft books';
    for (const input of filmMetadata.querySelectorAll('input')) input.disabled = busy;
    if (selectedFiles.length && screenplays) document.getElementById('film-selected').textContent = selectedFiles.map(file => file.name).join(', ');
    if (!screenplays) document.getElementById('film-selected').textContent = '';
}

async function loadBuilderRuntime({refresh = false} = {}) {
    if (runtimeLoading) return;
    runtimeLoading = true;
    const button = document.getElementById('builder-runtime-check');
    button.disabled = true;
    try {
        const response = await fetch('/builder/runtime' + (refresh ? '?refresh=true' : ''), {cache:'no-store'});
        const data = await response.json();
        if (!response.ok) throw new Error(errorMessage(data, 'Builder availability could not be checked.'));
        builderRuntime = {...data, ready:data.ready === true, worker_running:data.worker_running === true};
    } catch (error) {
        builderRuntime = {ready:false, worker_running:false, message:error.message || 'Builder availability could not be checked.'};
    } finally {
        runtimeLoading = false;
        button.disabled = false;
        const status = document.getElementById('builder-runtime-status');
        status.dataset.state = builderRuntime.ready ? 'ready' : 'unavailable';
        document.getElementById('builder-runtime-message').textContent = builderRuntime.message || (builderRuntime.ready ? 'Builder is ready.' : 'Builder is unavailable.');
        const checks = document.getElementById('builder-runtime-checks');
        checks.replaceChildren();
        for (const check of Array.isArray(builderRuntime.checks) ? builderRuntime.checks : []) {
            if (check.ok) continue;
            const item = document.createElement('li');
            item.textContent = check.message || check.name || 'A processing requirement is unavailable.';
            checks.append(item);
        }
        checks.hidden = !checks.children.length;
        renderFiles();
        renderSources();
        renderBuilderJobs();
    }
}

function renderFiles() {
    const list = document.getElementById('file-list');
    list.replaceChildren();
    if (!selectedFiles.length) list.textContent = 'No files selected.';
    selectedFiles.forEach((file, index) => {
        const row = document.createElement('div');
        row.className = 'file-row';
        const name = document.createElement('span');
        name.textContent = file.name;
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.textContent = 'Remove';
        remove.disabled = uploading || registering;
        remove.addEventListener('click', () => {
            selectedFiles.splice(index, 1);
            if (collectionSelect.value === 'screenplays') resetFilmDetails();
            renderFiles();
        });
        row.append(name, remove);
        list.append(row);
    });
    updateSelection();
}

function addFiles(files) {
    if (uploading || registering) return;
    const messages = [];
    const valid = [];
    for (const file of files) {
        if (!file.name.toLowerCase().endsWith('.pdf') || file.size === 0) {
            messages.push(file.name + ': choose a nonempty PDF file.');
        } else if (!selectedFiles.some(old => old.name === file.name && old.size === file.size && old.lastModified === file.lastModified)
                && !valid.some(old => old.name === file.name && old.size === file.size && old.lastModified === file.lastModified)) {
            valid.push(file);
        }
    }
    if (collectionSelect.value === 'screenplays' && selectedFiles.length + valid.length > 1) {
        messages.push('Add one screenplay at a time so its title, release year and genres stay with the correct source.');
    } else {
        selectedFiles.push(...valid);
        if (valid.length) selectedSources.clear();
    }
    document.getElementById('upload-status').textContent = messages.join('\n') || 'Ready to build. Processing starts when you click Build knowledge.';
    renderFiles();
}

for (const genre of genres) {
    const label = document.createElement('label');
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.value = genre;
    label.append(checkbox, document.createTextNode(' ' + genre));
    document.getElementById('film-genres').append(label);
}

function readFilm() {
    const title = document.getElementById('film-title').value.trim();
    const release_year = Number(document.getElementById('film-year').value);
    const genre = [...document.querySelectorAll('#film-genres input:checked')].map(c => c.value);
    if (!title || title.length > 200 || !Number.isInteger(release_year) || release_year < 1888 || release_year > 2100 || !genre.length)
        throw new Error('Enter a film title (up to 200 characters), a release year and at least one genre.');
    return {title, release_year, genre};
}

function resetFilmDetails() {
    document.getElementById('film-title').value = '';
    document.getElementById('film-year').value = '';
    document.querySelectorAll('#film-genres input').forEach(input => input.checked = false);
    document.getElementById('film-selected').textContent = '';
}

function requireBuilder(status) {
    if (builderRuntime.ready) return true;
    status.textContent = builderRuntime.message || 'Builder is unavailable. Check availability above before starting processing.';
    return false;
}

async function uploadSelectedFiles() {
    if (uploading || registering || !selectedFiles.length) return;
    const status = document.getElementById('upload-status');
    if (!requireBuilder(status)) return;
    const target = collectionSelect.value;
    let film = null;
    try {
        if (target === 'screenplays') {
            if (selectedFiles.length !== 1) throw new Error('Choose one screenplay per build.');
            film = readFilm();
        }
    } catch (error) {
        status.textContent = error.message;
        return;
    }
    uploading = true;
    renderFiles();
    renderSources();
    const results = [];
    try {
        for (const file of [...selectedFiles]) {
            status.textContent = 'Starting ' + file.name + '…';
            const form = new FormData();
            form.append('file', file);
            form.append('collection', target);
            if (film) form.append('film', JSON.stringify(film));
            try {
                const response = await fetch('/builder/documents', {method:'POST', body:form});
                const data = await response.json();
                if (response.ok && data.job && data.document) {
                    const state = data.job.status || 'queued';
                    results.push(file.name + ': ' + (data.reused ? 'existing job, ' : '') + state + ' (' + data.document.page_count + ' PDF pages).');
                    selectedFiles.splice(selectedFiles.indexOf(file), 1);
                    if (target === 'screenplays') resetFilmDetails();
                    rememberJob(data.job);
                } else {
                    results.push(file.name + ': ' + errorMessage(data, 'The build could not be started.') + ' (HTTP ' + response.status + ')');
                }
            } catch (error) {
                results.push(file.name + ': the build could not be confirmed. Check progress below before retrying; the same document will not create a second job.');
            }
        }
    } finally {
        uploading = false;
        renderFiles();
        status.textContent = results.join('\n');
        await Promise.all([loadDocumentCounts(), loadSources(), refreshJobs(), loadBuilderRuntime()]);
    }
}

function renderSources() {
    sourceList.replaceChildren();
    if (inventoryError) {
        sourceList.textContent = inventoryError;
        updateSelection();
        return;
    }
    const groups = [
        ['Ready to process', ['unprocessed']],
        ['Processing jobs', ['queued','running','paused','failed']],
        ['Existing knowledge', ['classified','complete']],
        ['Needs attention', ['classification_incomplete','review_required']]
    ];
    const statusText = {
        classified:'Previously classified', complete:'Complete', unprocessed:'Not processed',
        classification_incomplete:'Classification incomplete', review_required:'Review required',
        queued:'Queued', running:'Running', paused:'Paused', failed:'Failed'
    };
    const summary = document.createElement('p');
    summary.className = 'inventory-summary';
    summary.textContent = sources.length + ' source PDFs';
    sourceList.append(summary);
    for (const [heading, statuses] of groups) {
        const items = sources.filter(s => statuses.includes(s.status));
        if (!items.length) continue;
        const section = document.createElement('section');
        section.className = 'inventory-section';
        const title = document.createElement('h3');
        title.textContent = heading + ' (' + items.length + ')';
        section.append(title);
        const header = document.createElement('div');
        header.className = 'inventory-row inventory-header';
        for (const label of ['Filename','Status','Action']) {
            const cell = document.createElement('span');
            cell.textContent = label;
            header.append(cell);
        }
        section.append(header);
        for (const source of items) {
            const row = document.createElement('div');
            row.className = 'inventory-row';
            const name = document.createElement('span');
            name.className = 'inventory-filename';
            name.textContent = source.document.filename;
            name.title = source.document.filename;
            const state = document.createElement('span');
            state.className = 'inventory-state state-' + source.status;
            const interrupted = lastJobs.some(job => job.job_id === source.job_id && job.interrupted);
            state.textContent = interrupted ? 'Interrupted' : statusText[source.status] || source.status;
            if (source.detail) state.title = source.detail;
            const action = document.createElement('div');
            action.className = 'inventory-action';
            if (source.status === 'unprocessed') {
                const button = document.createElement('button');
                button.type = 'button';
                button.textContent = 'Build';
                button.disabled = uploading || registering || !builderRuntime.ready;
                button.setAttribute('aria-label', 'Build ' + source.document.filename);
                button.addEventListener('click', () => {
                    if (uploading || registering || !builderRuntime.ready) return;
                    selectedFiles.splice(0);
                    selectedSources.clear();
                    selectedSources.add(source.document.sha256);
                    renderFiles();
                    if (collectionSelect.value === 'screenplays') {
                        resetFilmDetails();
                        document.getElementById('film-selected').textContent = source.document.filename;
                        updateSelection();
                        filmMetadata.scrollIntoView({block:'nearest', behavior:'smooth'});
                        document.getElementById('film-title').focus();
                    } else {
                        registerJobs();
                    }
                });
                action.append(button);
            } else if (source.job_id && source.status !== 'complete') {
                const button = document.createElement('button');
                button.type = 'button';
                button.textContent = 'View progress';
                button.addEventListener('click', () => {
                    document.getElementById('builder-progress').scrollIntoView({block:'start', behavior:'smooth'});
                    refreshJobs();
                });
                action.append(button);
            } else {
                action.textContent = '—';
            }
            const registered = lastJobs.find(job => job.document.collection === source.document.collection && job.document.sha256 === source.document.sha256);
            if (!['running','queued'].includes(registered?.status || source.status)) {
                if (action.textContent === '—') action.textContent = '';
                action.append(managementButton('Delete document', () => manageSource('delete', source.document, registered), source.document));
            }
            row.append(name, state, action);
            section.append(row);
        }
        sourceList.append(section);
    }
    updateSelection();
}

async function loadSources({quiet = false} = {}) {
    if (registering || uploading) return;
    const generation = ++loadGeneration;
    const target = collectionSelect.value;
    if (!quiet) sourceList.textContent = 'Checking source files and processing evidence…';
    try {
        const response = await fetch('/documents/inventory?collection=' + encodeURIComponent(target), {cache:'no-store'});
        const data = await response.json();
        if (generation !== loadGeneration) return;
        if (!response.ok) throw new Error(errorMessage(data, 'Unable to reconcile inventory.'));
        inventoryError = '';
        sources = data;
        sourceCache.set(target, data);
        for (const hash of selectedSources) {
            if (!sources.some(item => item.document.sha256 === hash && item.status === 'unprocessed')) selectedSources.delete(hash);
        }
        renderSources();
        if (document.getElementById('builder-search-collection').value === target) renderSearchSources(data);
    } catch (error) {
        if (generation !== loadGeneration) return;
        inventoryError = error.message;
        sourceList.textContent = inventoryError;
    }
}

const processingStages = [
    ["extraction", "PDF extraction and OCR"],
    ["validation", "Extraction validation"],
    ["classification", "Classification and audit"],
    ["embedding", "Embeddings and database ingestion"],
    ["indexing", "Database verification and backup"]
];
let refreshingJobs = false;
let lastJobs = [];
let jobStateSignature = null;
const resumingJobs = new Set();
const jobActionErrors = new Map();
const managingSources = new Set();
const sourceKey = doc => doc.collection + ':' + doc.sha256;

function managementButton(label, click, doc, disabled=false) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = label;
    button.setAttribute('aria-label', label + ' ' + doc.filename);
    button.disabled = disabled || managingSources.has(sourceKey(doc)) || uploading || registering;
    if (label !== 'Pause') button.className = 'danger-action';
    button.addEventListener('click', click);
    return button;
}

async function manageSource(action, doc, job) {
    const key = sourceKey(doc);
    if (managingSources.has(key)) return;
    if (action !== 'pause' && !window.confirm((action === 'cancel' ? 'Cancel processing and remove ' : 'Delete ') + doc.filename +
        '? All indexed passages and vectors for this source will be removed. The PDF and checkpoints will be kept in local recovery storage.')) return;
    managingSources.add(key);
    if (job) jobActionErrors.delete(job.job_id);
    renderSources();
    renderBuilderJobs();
    const status = document.getElementById('upload-status');
    status.textContent = action === 'pause' ? 'Requesting pause…' : 'Removing selected source…';
    try {
        const url = action === 'delete' ? '/builder/documents/delete' : '/builder/jobs/' + job.job_id + '/' + action;
        const options = {method:'POST',headers:{'Content-Type':'application/json'}};
        if (action !== 'pause') options.body = JSON.stringify({document:doc,confirmation:doc.filename});
        const response = await fetch(url, options);
        const result = await response.json();
        if (!response.ok) throw new Error(errorMessage(result, 'The requested action could not finish.'));
        if (action === 'pause' || result.pending) {
            rememberJob(result.job || result);
            status.textContent = action === 'pause' ? 'Pause requested. Processing stops at a safe checkpoint.' : 'Cancellation requested. The worker will stop at a safe checkpoint and remove the source.';
        } else {
            lastJobs = lastJobs.filter(j => sourceKey(j.document) !== key);
            selectedSources.delete(doc.sha256);
            status.textContent = 'Removed ' + doc.filename + ' from active knowledge. Recovery copy kept locally.';
        }
        if (action !== 'pause') clearSearchResults();
        sourceCache.clear();
        await Promise.all([loadDocumentCounts(),loadSources({quiet:true}),refreshJobs(),loadBuilderRuntime()]);
        await loadSearchSources();
    } catch(error) {
        status.textContent = error.message;
        if (job) jobActionErrors.set(job.job_id, error.message);
        sourceCache.clear();
        await Promise.all([loadSources({quiet:true}),refreshJobs()]);
    } finally {
        managingSources.delete(key);
        renderSources();
        renderBuilderJobs();
        renderJobList(document.getElementById('jobs-list'),lastJobs);
    }
}

async function showJobReview(job) {
    const dialog = document.createElement("dialog");
    dialog.style.cssText = "width:min(760px,92vw);max-height:85vh;overflow:auto;padding:24px;background:#18202a;color:#eef2f7;border:1px solid #465264;border-radius:12px";
    const title = document.createElement("h2");
    title.textContent = "Classification review";
    const filename = document.createElement("p");
    filename.textContent = job.document.filename;
    filename.style.overflowWrap = "anywhere";
    const close = document.createElement("button");
    close.textContent = "Close";
    close.addEventListener("click", () => dialog.close());
    const body = document.createElement("div");
    body.textContent = "Loading saved review evidence…";
    dialog.append(title, filename, close, body);
    document.body.append(dialog);
    dialog.addEventListener("close", () => dialog.remove(), {once:true});
    dialog.showModal();
    try {
        const response = await fetch("/jobs/"+job.job_id+"/review", {cache:"no-store"});
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Review evidence unavailable");
        body.replaceChildren();
        const intro = document.createElement("p");
        const s = data.summary;
        intro.textContent = data.flags.length+" flagged sections — "+s.flagged_lines.toLocaleString()+" / "+s.total_lines.toLocaleString()+" lines ("+(100*s.flagged_lines/s.total_lines).toFixed(2)+"%). Valid passages are eligible for ingestion. Flagged text remains available for optional review.";
        body.append(intro);
        for (const flag of data.flags) {
            const section = document.createElement("section");
            section.style.cssText = "border-top:1px solid #465264;margin-top:18px;padding-top:12px";
            const heading = document.createElement("h3");
            heading.textContent = "PDF page "+flag.start_page_line[0]+" · lines "+flag.start+"–"+(flag.end_exclusive-1);
            const reason = document.createElement("p");
            reason.textContent = flag.reason;
            const original = document.createElement("a");
            original.href = "/jobs/"+job.job_id+"/source#page="+flag.start_page_line[0];
            original.target = "_blank";
            original.rel = "noopener noreferrer";
            original.textContent = "Open original PDF page";
            original.style.color = "#a7c7ff";
            const text = document.createElement("pre");
            text.textContent = flag.text;
            text.style.cssText = "white-space:pre-wrap;overflow-wrap:anywhere;background:#10161e;padding:12px;border-radius:6px;max-height:35vh;overflow:auto";
            section.append(heading,reason,original,text);
            body.append(section);
        }
    } catch(error) {
        body.textContent = error.message;
    }
}

let processingJobTimes = {};
const utcFormatter = new Intl.DateTimeFormat("en-GB", {
    timeZone:"UTC", year:"numeric", month:"2-digit", day:"2-digit",
    hour:"2-digit", minute:"2-digit", second:"2-digit", hourCycle:"h23"
});
function formatUtc(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (!Number.isFinite(date.getTime())) return "—";
    const parts = Object.fromEntries(utcFormatter.formatToParts(date).map(p=>[p.type,p.value]));
    return parts.year+"-"+parts.month+"-"+parts.day+" "+parts.hour+":"+parts.minute+":"+parts.second;
}
async function loadProcessingJobTimes() {
    try {
        const response = await fetch("/processing-job-times", {cache:"no-store"});
        if (!response.ok) throw new Error("Timestamp API unavailable");
        processingJobTimes = await response.json();
    } catch (_) {
        processingJobTimes = {};
    }
}
function timestampCells(job, kind) {
    const id = job.job_id || job.id;
    const timing = processingJobTimes[kind+":"+id] || {};
    const storedStatus = timing.stored_status || job.status;
    const started = timing.started_at;
    const finished = timing.finished_at;
    const submitted = timing.submitted_at || job.created_at;
    const updated = timing.last_update_at || job.updated_at;
    function cell(label, value, note) {
        const item = document.createElement("span");
        item.className = "job-timestamp";
        const heading = document.createElement("span");
        heading.className = "job-timestamp-label";
        heading.textContent = label;
        const time = document.createElement("span");
        time.className = "job-timestamp-value";
        time.textContent = value ? formatUtc(value) : "—";
        item.append(heading,time);
        if (note) {
            const hint = document.createElement("span");
            hint.className = "job-timestamp-note";
            hint.textContent = note;
            item.append(hint);
        }
        return item;
    }
    const terminal = ["complete","ready","failed","needs_revision","clarification_required"].includes(storedStatus);
    const startCell = cell("Started (UTC)",started || submitted,
        started ? "" : submitted ? (storedStatus === "queued" ? "Submitted · start not recorded" : "Submitted · start not recorded") : "Start not recorded");
    const finishCell = cell("Finished (UTC)",finished || (terminal ? updated : null),
        finished ? "" : terminal && updated ? "Last update · legacy record" : storedStatus === "stale" ? "Not recorded" : "Not finished");
    return [startCell,finishCell];
}

function renderJob(job) {
    const card = document.createElement("article");
    card.className = "job-card";
    card.dataset.jobId = job.job_id;
    const heading = document.createElement("div");
    heading.className = "job-heading";
    const name = document.createElement("h3");
    name.textContent = job.film?.title || job.document.filename;
    name.title = job.document.filename;
    const status = document.createElement("span");
    status.className = "job-state state-" + (job.interrupted ? 'paused' : job.status);
    status.textContent = job.interrupted ? 'Interrupted' : job.status.charAt(0).toUpperCase() + job.status.slice(1);
    heading.append(name,status);
    card.append(heading);
    const timestamps = document.createElement("div");
    timestamps.className = "job-timestamps";
    timestamps.append(...timestampCells(job,"builder"));
    card.append(timestamps);
    const collection = document.createElement("p");
    collection.className = "muted job-collection";
    collection.textContent = job.document.collection === "craft" ? "Craft textbook" : "Screenplay";
    card.append(collection);
    const current = processingStages.findIndex(([id])=>id===job.stage);
    const stages = document.createElement("div");
    stages.className = "job-stages";
    for (const [index,[id,label]] of processingStages.entries()) {
        const row = document.createElement("div");
        row.className = "job-stage";
        const complete = job.status==="complete" || (current>=0 && index<current);
        const active = !complete && current===index && job.status!=="queued";
        const measured = active && job.stage_total>0;
        const percent = complete ? 100 : measured ? Math.min(100,Math.max(0,100*job.stage_done/job.stage_total)) : 0;
        const title = document.createElement("div");
        title.className = "job-stage-label";
        title.textContent = (index+1)+". "+label;
        const progress = document.createElement("progress");
        progress.max = 100;
        progress.value = percent;
        progress.setAttribute("aria-label",label);
        if (complete) progress.classList.add("stage-complete");
        const value = document.createElement("span");
        value.className = "job-percent";
        value.textContent = percent.toFixed(measured && percent!==100 ? 2 : 0)+"%";
        const detail = document.createElement("div");
        detail.className = "job-stage-detail";
        detail.textContent = complete ? "Complete" : active ? (measured ? job.stage_done.toLocaleString()+" / "+job.stage_total.toLocaleString() : "Preparing…") : "Pending";
        if (active && job.status==="failed") detail.textContent += " · Failed";
        if (active && job.status==="paused") detail.textContent += " · Paused";
        if (active && job.interrupted) detail.textContent += " · Interrupted";
        row.append(title,progress,value,detail);
        stages.append(row);
    }
    card.append(stages);
    if (job.error || job.pause_reason) {
        const detail = document.createElement("p");
        detail.className = "job-error";
        detail.textContent = job.error || job.pause_reason;
        card.append(detail);
    }
    if (job.interrupted) {
        const detail = document.createElement('p');
        detail.className = 'job-error';
        detail.textContent = 'The processing worker stopped. Resume this document to continue from its saved checkpoints.';
        card.append(detail);
    }
    const s = job.review_summary;
    if (s) {
        const summary = document.createElement("p");
        summary.className = "job-collection";
        const pct = n => (100*n/s.total_lines).toFixed(2)+"%";
        summary.textContent = "Retained "+pct(s.retained_lines)+" · Intentionally excluded "+pct(s.excluded_lines)+" · Uncertain "+pct(s.flagged_lines);
        card.append(summary);
    }
    if (s?.flagged_lines || job.error==="Classifier flagged passages for manual review; no import performed") {
        if (job.status==="complete") status.textContent = "Complete with warnings";
        const review = document.createElement("button");
        review.textContent = "Review flagged passages";
        review.addEventListener("click",()=>showJobReview(job));
        card.append(review);
    }
    const cancellation = /^(Cancellation requested|Cancellation cleanup incomplete|Removal pending)/.test(job.pause_reason || '');
    const stopping = cancellation || /^Pause requested/.test(job.pause_reason || '');
    if ((job.status==="failed" || job.status==="paused" || job.interrupted) && !cancellation) {
        const resume = document.createElement("button");
        resume.type = "button";
        resume.textContent = "Resume";
        resume.disabled = !builderRuntime.ready || resumingJobs.has(job.job_id);
        resume.addEventListener("click", () => resumeBuilderJob(job));
        card.append(resume);
    }
    if (['queued','running'].includes(job.status) && !stopping) {
        card.append(managementButton('Pause', () => manageSource('pause', job.document, job), job.document));
    }
    if (job.status !== 'complete') {
        card.append(managementButton('Cancel', () => manageSource('cancel', job.document, job), job.document,
            cancellation && job.status === 'running' && !job.interrupted));
    }
    if (!['running','queued'].includes(job.status)) {
        card.append(managementButton('Delete document', () => manageSource('delete', job.document, job), job.document));
    }
    if (jobActionErrors.has(job.job_id)) {
        const error = document.createElement('p');
        error.className = 'job-error';
        error.setAttribute('role', 'status');
        error.textContent = jobActionErrors.get(job.job_id);
        card.append(error);
    }
    return card;
}

// Completed jobs remain compact; preserve expanded rows during polling.
const expandedCompletedJobs = new Set();

function renderCompletedJob(job) {
    const details = document.createElement("details");
    details.className = "completed-job";
    details.open = expandedCompletedJobs.has(job.job_id);
    const summary = document.createElement("summary");
    const name = document.createElement("span");
    name.className = "completed-job-name";
    name.textContent = job.film?.title || job.document.filename;
    name.title = job.document.filename;
    const collection = document.createElement("span");
    collection.className = "muted completed-job-collection";
    collection.textContent = job.document.collection === "craft" ? "Craft textbook" : "Screenplay";
    const status = document.createElement("span");
    status.className = "job-state state-complete";
    status.textContent = job.review_summary?.flagged_lines ? "Complete with warnings" : "Complete";
    summary.className = "job-timed-summary";
    summary.append(name, collection, ...timestampCells(job,"builder"), status);
    details.append(summary);
    let content = null;
    function updateDetails() {
        if (details.open) {
            expandedCompletedJobs.add(job.job_id);
            if (!content) {
                content = renderJob(job);
                details.append(content);
            }
        } else {
            expandedCompletedJobs.delete(job.job_id);
            if (content) {
                content.remove();
                content = null;
            }
        }
    }
    // Detached nodes can receive queued toggle events after refresh.
    details.addEventListener("toggle", () => {
        if (details.isConnected) updateDetails();
    });
    if (details.open) updateDetails();
    return details;
}

const expandedWriterJobs = new Set();
const attentionStates = new Set(["failed","paused","needs_revision","clarification_required"]);
const activeWriterStates = new Set(["queued","running"]);
let writerAlertSignature = null;
let pendingWriterJobFocus = null;
let latestWriterJobs = [];

function writerStageLabel(job) {
    if (job.phase === "writing") {
        return ({assessment:"Director assessment",research:"Local research",preparation:"Local scene preparation",writing:"Scene skeleton generation",
            reviewing:"Director review",revision_research:"Local revision research",revising:"Local revision",complete:"Scene skeleton"})[job.stage] || job.stage || "Writing";
    }
    return job.phase === "research" ? "Local research" : job.phase === "prescreen" ? "Director pre-screen" : "Director assignment";
}

function currentWriterPipelines(jobs) {
    // Only the latest job of each kind for a scene is relevant. Never turn an
    // archived failed research attempt into a current pipeline blocker.
    const groups = new Map();
    const sorted = [...jobs].sort((a,b) => Date.parse(b.created_at)-Date.parse(a.created_at));
    for (const job of sorted) {
        const key = (job.project_id || job.project_title) + ":" + (job.scene_id || job.scene_title);
        if (!groups.has(key)) groups.set(key,{});
        const kind = job.phase === "writing" ? "writing" : job.phase === "research" ? "research" : "assessment";
        if (!groups.get(key)[kind]) groups.get(key)[kind] = job;
    }
    const actionable = j => j && (attentionStates.has(j.status) || activeWriterStates.has(j.status));
    const output = [];
    for (const group of groups.values()) {
        const writing = group.writing;
        const downstream = [group.assessment,group.research].filter(j => j && j.status !== "stale" &&
            (!writing || writing.status === "stale" ||
                j.id === writing.assessment_id || j.id === writing.research_job_id ||
                Date.parse(j.created_at) >= Date.parse(writing.created_at)));
        const newer = downstream.filter(j => actionable(j) &&
            (!writing || writing.status === "stale" || Date.parse(j.created_at)>Date.parse(writing.created_at)) &&
            j.id !== writing?.assessment_id && j.id !== writing?.research_job_id);
        let chosen = newer.find(j=>attentionStates.has(j.status)) || newer.find(actionable);
        if (!chosen && actionable(writing)) {
            // A queued parent may be waiting on a blocked child. Show the actual
            // blocker rather than claiming that writing is simply in progress.
            if (attentionStates.has(writing.status)) chosen = writing;
            else chosen = downstream.find(j => attentionStates.has(j.status) &&
                (j.id === writing.assessment_id || j.id === writing.research_job_id)) || writing;
        }
        if (!chosen && (!writing || writing.status === "stale")) {
            chosen = downstream.find(j=>attentionStates.has(j.status)) || downstream.find(actionable);
        }
        if (!chosen) continue;
        const assessment = group.assessment;
        const message = chosen.error || chosen.notes ||
            (chosen.stage === "assessment" && assessment && assessment.status === "needs_revision" ? assessment.notes : "") ||
            ({needs_revision:"Review the Director’s requested changes to the scene brief.",clarification_required:"The Director needs your creative input.",
                paused:"Processing paused. Open the job for the reason and resume options.",failed:"Processing failed. Open the job for details."})[chosen.status] ||
            (chosen.status === "queued" ? "Queued — waiting for the worker or previous stage." : "Processing is running.");
        output.push({job:chosen,message,blocked:attentionStates.has(chosen.status)});
    }
    return output.sort((a,b)=>Number(b.blocked)-Number(a.blocked) || Date.parse(b.job.updated_at)-Date.parse(a.job.updated_at));
}

function showWriterJob(job) {
    expandedWriterJobs.add(job.id);
    pendingWriterJobFocus = job.id;
    document.querySelector('[data-page="jobs"]').click();
    // The history is already available from the global poll. Refresh again
    // if the view was hidden; no POST or generation request is made.
    focusPendingWriterJob();
    refreshJobs();
}
function focusPendingWriterJob() {
    if (!pendingWriterJobFocus || document.getElementById("jobs").hidden) return;
    const target = document.getElementById("writer-jobs-list").querySelectorAll(".writer-job").find
        ? document.getElementById("writer-jobs-list").querySelectorAll(".writer-job").find(el=>el.dataset.writerJobId===pendingWriterJobFocus)
        : [...document.getElementById("writer-jobs-list").querySelectorAll(".writer-job")].find(el=>el.dataset.writerJobId===pendingWriterJobFocus);
    if (!target) return;
    target.open = true;
    target.scrollIntoView({block:"center",behavior:"smooth"});
    pendingWriterJobFocus = null;
}

function renderWriterAlerts(jobs, unavailable = false) {
    const panel = document.getElementById("pipeline-alert");
    if (!panel) return;
    const current = currentWriterPipelines(jobs);
    const blockers = current.filter(item=>item.blocked);
    const active = current.length - blockers.length;
    const badge = blockers.length ? String(blockers.length) : active ? "•" : unavailable ? "!" : "";
    for (const id of ["writer-alert-count","jobs-alert-count"]) {
        const el = document.getElementById(id);
        if (!el) continue;
        el.hidden = !badge; el.textContent = badge;
        el.dataset.state = blockers.length || unavailable ? "blocked" : "active";
        el.setAttribute("aria-label",blockers.length ? blockers.length+" Writer pipelines need attention" : active ? "Writer processing active" : "Writer status unavailable");
    }
    const signature = JSON.stringify([unavailable,...current.map(item=>[item.job.id,item.job.status,item.job.stage,item.message])]);
    if (signature===writerAlertSignature) return;
    writerAlertSignature=signature;
    panel.replaceChildren();
    panel.hidden=!current.length && !unavailable;
    if (panel.hidden) return;
    panel.dataset.state=blockers.length || unavailable ? "blocked" : "active";
    const title=document.createElement("strong");
    title.textContent=blockers.length ? "Writer pipeline needs attention ("+blockers.length+")" :
        active ? "Writer processing ("+active+")" : "Writer status unavailable";
    panel.append(title);
    if (unavailable) {
        const warning=document.createElement("p");
        warning.textContent="Job status could not be refreshed. Showing last known status; retrying automatically.";
        panel.append(warning);
    }
    for (const item of current.slice(0,3)) {
        const row=document.createElement("div");row.className="pipeline-alert-row";
        const content=document.createElement("div");content.className="pipeline-alert-content";
        const name=document.createElement("strong");
        name.textContent=(item.job.scene_title || "Scene")+" · "+writerStageLabel(item.job)+" · "+item.job.status.replaceAll("_"," ");
        const message=document.createElement("p");message.textContent=item.message;
        content.append(name,message);
        const button=document.createElement("button");button.type="button";button.textContent="View job";
        button.addEventListener("click",()=>showWriterJob(item.job));
        row.append(content,button);panel.append(row);
    }
    if (current.length>3) {
        const button=document.createElement("button");button.type="button";button.textContent="View all Writer jobs";
        button.addEventListener("click",()=>document.querySelector('[data-page="jobs"]').click());panel.append(button);
    }
}


function renderWriterJob(job) {
    const details = document.createElement("details");
    details.className = "completed-job writer-job";
    details.dataset.writerJobId = job.id;
    details.open = expandedWriterJobs.has(job.id);
    const summary = document.createElement("summary");
    const name = document.createElement("span");
    name.className = "completed-job-name";
    name.textContent = job.project_title + " / " + job.scene_title;
    name.title = name.textContent;
    const phase = document.createElement("span");
    phase.className = "muted completed-job-collection";
    const writingStages = {assessment: "Pre-screen / assignment", research: "Research", preparation:"Local scene preparation", writing: "Action draft", reviewing: "Director review", revision_research: "Local research", revising: "Local revision", complete: "Complete"};
    phase.textContent = job.phase === "writing" ? "Scene writing — " + (writingStages[job.stage] || job.stage) : job.phase === "research" ? "Local research — " + job.stage : job.phase === "prescreen" ? "Pre-screen" : "Director assignment";
    const labels = {queued:"Queued",running:"Running",needs_revision:"Needs improvement",
        clarification_required:"Needs clarification",ready:"Assignment ready",paused:"Paused",
        failed:"Failed",stale:"Outdated"};
    const status = document.createElement("span");
    status.className = "job-state state-" + (job.status === "ready" ? "complete" : job.status);
    status.textContent = job.phase === "writing" && job.status === "ready" ? "Drafts ready" : job.phase === "research" && job.status === "ready" ? "Research ready" : labels[job.status] || job.status;
    summary.className = "job-timed-summary";
    const kind = job.phase === "writing" ? "writing" : job.phase === "research" ? "research" : "assessment";
    summary.append(name, phase, ...timestampCells(job,kind), status);
    details.append(summary);
    const body = document.createElement("div");
    body.className = "job-card writer-job-details";
    function line(text) {
        const p = document.createElement("p");
        p.textContent = text;
        body.append(p);
    }
    line("Stage: " + phase.textContent);
    line("Status: " + status.textContent);
    if (job.screening_passed != null) line("Pre-screen: " + (job.screening_passed ? "Passed" : "Needs improvement"));
    if (job.phase === "writing") {
        line("Revisions: " + job.revisions_done + " / " + job.options.revisions.length);
        line("Saved: " + job.draft_count + " screenplay versions; " + (job.reviews_done || 0) + " Director reviews");
    }
    if (job.notes) line(job.notes);
    if (job.revision_fields?.length) line("Fields to revise: " + job.revision_fields.join(", "));
    if (job.error) line(job.error);
    line("Last update (UTC): " + formatUtc(job.updated_at));
    line("Open the saved scene in Writer to inspect the full result or edit the brief.");
    details.append(body);
    details.addEventListener("toggle", () => {
        if (!details.isConnected) return;
        if (details.open) expandedWriterJobs.add(job.id);
        else expandedWriterJobs.delete(job.id);
    });
    return details;
}

async function refreshWriterJobs() {
    const list = document.getElementById("writer-jobs-list");
    try {
        const response = await fetch("/writer/projects/assessments", {cache:"no-store"});
        if (!response.ok) throw new Error("Writer jobs unavailable (" + response.status + ")");
        const jobs = await response.json();
        const researchResponse = await fetch("/writer/projects/research-jobs",{cache:"no-store"});
        if (!researchResponse.ok) throw new Error("Research jobs unavailable (" + researchResponse.status + ")");
        const researchJobs = await researchResponse.json();
        jobs.push(...researchJobs.map(job => ({...job,phase:"research"})));
        const writingResponse=await fetch("/writer/projects/writing-jobs",{cache:"no-store"});
        if(!writingResponse.ok)throw new Error("Writing jobs unavailable ("+writingResponse.status+")");
        jobs.push(...(await writingResponse.json()).map(job=>({...job,phase:"writing"})));
        jobs.sort((a,b)=>b.created_at.localeCompare(a.created_at));
        latestWriterJobs = jobs;
        renderWriterAlerts(jobs);
        list.replaceChildren();
        if (!jobs.length) {
            list.textContent = "No Writer jobs yet.";
            return;
        }
        const groups = [
            ["Active", ["running","queued"]],
            ["Needs attention", ["needs_revision","clarification_required","paused","failed"]],
            ["History", ["ready","stale"]]
        ];
        for (const [title, statuses] of groups) {
            const items = jobs.filter(job => statuses.includes(job.status));
            if (!items.length) continue;
            const section = document.createElement("section");
            section.className = "jobs-group";
            const heading = document.createElement("h3");
            heading.textContent = title + " (" + items.length + ")";
            section.append(heading);
            for (const job of items) section.append(renderWriterJob(job));
            list.append(section);
        }
        focusPendingWriterJob();
    } catch (error) {
        list.textContent = error.message;
        renderWriterAlerts(latestWriterJobs, true);
    }
}

function rememberJob(job) {
    lastJobs = [...lastJobs.filter(item => item.job_id !== job.job_id), job];
    renderBuilderJobs();
}

function renderJobList(list, jobs) {
    list.replaceChildren();
    if (!jobs.length) {
        const empty = document.createElement('p');
        empty.className = 'jobs-empty';
        empty.textContent = 'No processing jobs yet. Build knowledge from a source above to begin.';
        list.append(empty);
        return;
    }
    const groups = [
        ['Running', ['running']], ['Queued', ['queued']],
        ['Needs attention', ['paused','failed']], ['Completed', ['complete']]
    ];
    for (const [title, statuses] of groups) {
        const items = jobs.filter(job => title === 'Needs attention'
            ? job.interrupted || statuses.includes(job.status)
            : !job.interrupted && statuses.includes(job.status));
        if (!items.length) continue;
        const section = document.createElement('section');
        section.className = 'jobs-group';
        const heading = document.createElement('h3');
        heading.textContent = title + ' (' + items.length + ')';
        section.append(heading);
        for (const job of items) section.append(job.status === 'complete' ? renderCompletedJob(job) : renderJob(job));
        list.append(section);
    }
}

function renderBuilderJobs() {
    const active = lastJobs.filter(job => job.status !== 'complete');
    const recent = lastJobs.filter(job => job.status === 'complete').sort((a,b) => b.updated_at.localeCompare(a.updated_at)).slice(0, 5);
    renderJobList(document.getElementById('builder-jobs-list'), [...active, ...recent]);
    if (lastJobs.filter(job => job.status === 'complete').length > recent.length) {
        const more = document.createElement('button');
        more.type = 'button';
        more.textContent = 'View all processing history';
        more.addEventListener('click', () => document.querySelector('[data-page="jobs"]').click());
        document.getElementById('builder-jobs-list').append(more);
    }
}

async function refreshJobs() {
    if (refreshingJobs) return;
    refreshingJobs = true;
    const list = document.getElementById('jobs-list');
    const timingReady = loadProcessingJobTimes();
    const writerRefresh = timingReady.then(() => refreshWriterJobs());
    try {
        await timingReady;
        const response = await fetch('/jobs', {cache:'no-store'});
        if (!response.ok) throw new Error('Unable to retrieve processing progress. Try Refresh progress.');
        const jobs = await response.json();
        lastJobs = jobs;
        renderJobList(list, jobs);
        renderBuilderJobs();
        const signature = JSON.stringify(jobs.map(job => [job.job_id, job.status, !!job.interrupted]));
        const changed = jobStateSignature !== null && signature !== jobStateSignature;
        jobStateSignature = signature;
        if (changed) {
            sourceCache.clear();
            const refreshes = [loadDocumentCounts(), loadSources({quiet:true})];
            if (document.getElementById('builder-search-collection').value !== collectionSelect.value) refreshes.push(loadSearchSources());
            await Promise.all(refreshes);
        }
    } catch (error) {
        list.textContent = error.message;
        document.getElementById('builder-jobs-list').textContent = error.message;
    } finally {
        await writerRefresh;
        refreshingJobs = false;
    }
}

async function resumeBuilderJob(job) {
    if (resumingJobs.has(job.job_id)) return;
    if (!builderRuntime.ready) {
        jobActionErrors.set(job.job_id, builderRuntime.message || 'Check Builder availability before resuming.');
        renderBuilderJobs();
        return;
    }
    resumingJobs.add(job.job_id);
    jobActionErrors.delete(job.job_id);
    renderBuilderJobs();
    renderJobList(document.getElementById('jobs-list'), lastJobs);
    try {
        const response = await fetch('/jobs/' + job.job_id + '/resume', {method:'POST'});
        const result = await response.json();
        if (!response.ok) throw new Error(errorMessage(result, 'The job could not be resumed.'));
        rememberJob(result);
        await Promise.all([refreshJobs(), loadBuilderRuntime()]);
    } catch (error) {
        jobActionErrors.set(job.job_id, error.message || 'The job could not be resumed.');
    } finally {
        resumingJobs.delete(job.job_id);
        renderBuilderJobs();
        renderJobList(document.getElementById('jobs-list'), lastJobs);
    }
}

async function registerJobs() {
    if (registering || uploading) return;
    const status = document.getElementById('job-status');
    if (!requireBuilder(status)) return;
    const selected = sources.filter(item => item.status === 'unprocessed' && selectedSources.has(item.document.sha256)).map(item => item.document);
    if (!selected.length) return;
    let film = null;
    try {
        if (collectionSelect.value === 'screenplays') film = readFilm();
    } catch (error) {
        status.textContent = error.message;
        return;
    }
    registering = true;
    renderFiles();
    renderSources();
    const results = [];
    try {
        for (const document of selected) {
            try {
                const response = await fetch('/jobs', {
                    method:'POST', headers:{'Content-Type':'application/json'},
                    body:JSON.stringify({document, film})
                });
                const result = await response.json();
                if (response.ok && result.job_id) {
                    rememberJob(result);
                    results.push(document.filename + ': ' + result.status);
                    selectedSources.delete(document.sha256);
                    if (document.collection === 'screenplays') resetFilmDetails();
                } else {
                    results.push(document.filename + ': ' + errorMessage(result, 'The build could not be started.'));
                }
            } catch (error) {
                results.push(document.filename + ': the build could not be confirmed. Check progress before retrying.');
            }
        }
    } finally {
        registering = false;
        renderFiles();
        status.textContent = results.join('\n');
        await Promise.all([loadSources(), refreshJobs(), loadBuilderRuntime()]);
    }
}

let searchSourcesGeneration = 0;
let searchGeneration = 0;
let searching = false;

function renderSearchSources(items) {
    const select = document.getElementById('builder-search-source');
    const previous = select.value;
    select.replaceChildren();
    const all = document.createElement('option');
    all.value = '';
    all.textContent = 'All indexed sources';
    select.append(all);
    for (const item of items.filter(source => source.status === 'complete')) {
        const option = document.createElement('option');
        option.value = item.document.sha256;
        option.textContent = item.document.filename;
        select.append(option);
    }
    select.value = [...select.options].some(option => option.value === previous) ? previous : '';
}

async function loadSearchSources() {
    const generation = ++searchSourcesGeneration;
    const collection = document.getElementById('builder-search-collection').value;
    if (sourceCache.has(collection)) {
        renderSearchSources(sourceCache.get(collection));
        return;
    }
    renderSearchSources([]);
    try {
        const response = await fetch('/documents/inventory?collection=' + encodeURIComponent(collection), {cache:'no-store'});
        const data = await response.json();
        if (generation !== searchSourcesGeneration) return;
        if (!response.ok) throw new Error(errorMessage(data, 'Source list unavailable.'));
        sourceCache.set(collection, data);
        renderSearchSources(data);
    } catch (error) {
        if (generation !== searchSourcesGeneration) return;
        document.getElementById('builder-search-status').textContent = error.message;
    }
}

function updateSearchControls() {
    for (const id of ['builder-search-collection','builder-search-source','builder-search-mode','builder-search-query','builder-search-submit']) {
        document.getElementById(id).disabled = searching;
    }
    document.getElementById('builder-search-submit').textContent = searching ? 'Searching…' : 'Search knowledge';
}

function clearSearchResults() {
    searchGeneration++;
    document.getElementById('builder-search-results').replaceChildren();
    document.getElementById('builder-search-status').textContent = '';
}

function renderSearchHits(data) {
    const results = document.getElementById('builder-search-results');
    results.replaceChildren();
    for (const hit of data.hits) {
        const article = document.createElement('article');
        article.className = 'builder-search-hit';
        const heading = document.createElement('h3');
        heading.textContent = hit.filename;
        const location = document.createElement('p');
        location.className = 'muted';
        location.textContent = (hit.collection === 'craft' ? 'Craft textbook' : 'Screenplay') + ' · source lines ' + hit.start_line + '–' + (hit.end_exclusive - 1);
        const text = document.createElement('pre');
        text.className = 'builder-passage-text';
        text.textContent = hit.original_text;
        article.append(heading, location, text);
        if (hit.passage_explanation) {
            const explanation = document.createElement('p');
            explanation.className = 'builder-hit-explanation';
            explanation.textContent = hit.passage_explanation;
            article.append(explanation);
        }
        if (hit.labels?.length) {
            const details = document.createElement('details');
            const summary = document.createElement('summary');
            summary.textContent = 'Technique labels and explanations';
            details.append(summary);
            for (const label of hit.labels) {
                const paragraph = document.createElement('p');
                const name = document.createElement('strong');
                name.textContent = label.category_name + ' / ' + label.subcategory_name;
                const explanation = document.createElement('span');
                explanation.textContent = ' — ' + label.explanation;
                paragraph.append(name, explanation);
                details.append(paragraph);
            }
            article.append(details);
        }
        results.append(article);
    }
}

async function searchKnowledge(event) {
    event?.preventDefault();
    if (searching) return;
    const status = document.getElementById('builder-search-status');
    const query = document.getElementById('builder-search-query').value.trim();
    if (query.length < 3 || query.length > 2000) {
        status.textContent = 'Enter a writing question between 3 and 2,000 characters.';
        return;
    }
    const collection = document.getElementById('builder-search-collection').value;
    const mode = document.getElementById('builder-search-mode').value;
    const source = document.getElementById('builder-search-source').value;
    const request = {collection, mode, query, limit:5};
    if (source) request.source_sha256 = source;
    const generation = ++searchGeneration;
    searching = true;
    updateSearchControls();
    document.getElementById('builder-search-results').replaceChildren();
    status.textContent = 'Searching saved knowledge…';
    try {
        const response = await fetch('/builder/search', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(request)});
        const data = await response.json();
        if (generation !== searchGeneration) return;
        if (!response.ok) throw new Error(errorMessage(data, 'Knowledge search is unavailable.'));
        if (!Array.isArray(data.hits)) throw new Error('The search response could not be read.');
        renderSearchHits(data);
        const modes = {combined:'Combined search', explanation:'Explanation search', passage:'Original-passage search'};
        status.textContent = data.hits.length ? modes[mode] + ' returned ' + data.hits.length + ' passage' + (data.hits.length === 1 ? '' : 's') + (source ? ' from the selected source.' : '.') : 'No passages were returned for this question and source. Check that processing is complete, or try another question.';
    } catch (error) {
        if (generation !== searchGeneration) return;
        status.textContent = error.message || 'Knowledge search is unavailable.';
    } finally {
        searching = false;
        updateSearchControls();
    }
}

// All model work starts from an explicit Builder action. Navigation only reads state.
document.getElementById('browse-button').addEventListener('click', () => document.getElementById('file-input').click());
document.getElementById('file-input').addEventListener('change', event => {
    addFiles(event.target.files);
    event.target.value = '';
});
const dropZone = document.getElementById('drop-zone');
dropZone.addEventListener('dragover', event => {event.preventDefault(); dropZone.classList.add('dragging');});
dropZone.addEventListener('dragleave', () => dropZone.classList.remove('dragging'));
dropZone.addEventListener('drop', event => {event.preventDefault(); dropZone.classList.remove('dragging'); addFiles(event.dataTransfer.files);});

document.querySelectorAll('.tab').forEach(tab => {
    tab.addEventListener('click', () => {
        document.querySelectorAll('.page').forEach(page => {page.hidden = page.id !== tab.dataset.page;});
        document.querySelectorAll('.tab').forEach(button => {button.classList.toggle('active', button === tab);});
        document.dispatchEvent(new CustomEvent('workspace:page', {detail:{page:tab.dataset.page}}));
        refreshJobs();
        if (tab.dataset.page === 'builder') loadBuilderRuntime();
    });
});

uploadButton.addEventListener('click', uploadSelectedFiles);
processButton.addEventListener('click', registerJobs);
document.getElementById('builder-runtime-check').addEventListener('click', () => loadBuilderRuntime({refresh:true}));
document.getElementById('load-sources').addEventListener('click', () => loadSources());
document.getElementById('refresh-jobs').addEventListener('click', refreshJobs);
document.getElementById('builder-refresh-jobs').addEventListener('click', refreshJobs);
collectionSelect.addEventListener('change', () => {
    selectedSources.clear();
    sources = [];
    inventoryError = '';
    resetFilmDetails();
    renderFiles();
    if (collectionSelect.value === 'screenplays' && selectedFiles.length > 1) {
        document.getElementById('upload-status').textContent = 'Keep one screenplay selected for this build.';
    }
    loadSources();
});
document.getElementById('builder-search-form').addEventListener('submit', searchKnowledge);
document.getElementById('builder-search-collection').addEventListener('change', () => {clearSearchResults(); loadSearchSources();});
for (const id of ['builder-search-source','builder-search-mode']) document.getElementById(id).addEventListener('change', clearSearchResults);

// A previous Writer bookmark redirects into this same application shell.
if (window.location?.hash === '#writer') document.querySelector('[data-page="writer"]').click();

loadDocumentCounts();
loadSources();
loadBuilderRuntime();
refreshJobs();
let builderPolls = 0;
setInterval(() => {
    if (document.hidden) return;
    const builderVisible = !document.getElementById('builder').hidden;
    refreshJobs();
    if (builderVisible && ++builderPolls % 10 === 0) loadBuilderRuntime();
}, 3000);
