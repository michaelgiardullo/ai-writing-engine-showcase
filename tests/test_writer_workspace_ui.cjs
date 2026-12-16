/* Real shipped author-editor code with a small DOM/fetch harness.
   Focus: exact authored text, concurrency, navigation, and honest legacy states. */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

class Element {
    constructor(tag = 'div') {
        this.tagName = tag.toUpperCase(); this.children = []; this.parentNode = null;
        this.attributes = {}; this.dataset = {}; this.listeners = {}; this._text = ''; this._value = '';
        this.hidden = false; this.disabled = false; this.className = '';
        this.classList = {toggle: (name, force) => { const set = new Set(this.className.split(/\s+/).filter(Boolean)); (force ?? !set.has(name)) ? set.add(name) : set.delete(name); this.className = [...set].join(' '); }, contains: name => this.className.split(/\s+/).includes(name)};
    }
    append(...items) { for (let item of items) { if (typeof item === 'string') item = Object.assign(new Element('#text'), {_text: item}); item.remove(); item.parentNode = this; this.children.push(item); } }
    appendChild(item) { this.append(item); return item; }
    remove() { if (this.parentNode) this.parentNode.children = this.parentNode.children.filter(e => e !== this); this.parentNode = null; }
    replaceChildren(...items) { for (const child of this.children) child.parentNode = null; this.children = []; this._text = ''; this.append(...items); }
    get textContent() { return this._text + this.children.map(e => e.textContent).join(''); }
    set textContent(value) { this.replaceChildren(); this._text = String(value); }
    get options() { return this.children.filter(e => e.tagName === 'OPTION'); }
    get value() { return this.tagName === 'SELECT' ? this.options.find(e => e.value === this._value)?.value ?? this.options[0]?.value ?? '' : this._value; }
    set value(value) { this._value = String(value); }
    get isConnected() { return this.tagName === 'BODY' || !!this.parentNode?.isConnected; }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    getAttribute(name) { return this.attributes[name] ?? null; }
    addEventListener(type, work) { (this.listeners[type] ||= []).push(work); }
    dispatchEvent(event) { event.target = this; event.preventDefault ||= () => {}; for (const work of this.listeners[event.type] || []) work(event); }
    matches(selector) {
        if (selector.startsWith('#')) return this.id === selector.slice(1);
        if (selector.startsWith('.')) return this.className.split(/\s+/).includes(selector.slice(1));
        const attribute = selector.match(/^\[([^=\]]+)(?:=["']?([^"'\]]+)["']?)?\]$/);
        if (attribute) { const key = attribute[1].startsWith('data-') ? attribute[1].slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase()) : null; const value = key ? this.dataset[key] : this.getAttribute(attribute[1]); return attribute[2] === undefined ? value != null : value === attribute[2]; }
        return this.tagName.toLowerCase() === selector.toLowerCase();
    }
    querySelectorAll(selector) { const result = [], selectors = selector.split(',').map(s => s.trim()); const walk = e => { for (const child of e.children) { if (selectors.some(s => child.matches(s))) result.push(child); walk(child); } }; walk(this); return result; }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    focus() {} scrollIntoView() {}
}
const source = fs.readFileSync(path.join(__dirname, '../frontend/writer-workspace.js'), 'utf8');
const code = source.replace(/\}\)\(\);\s*$/, 'window.__documentTest = {documents, entry, setSceneView, saveDocument};\n})();');
const stamp = '2026-12-07T00:00:00Z';
const clone = value => JSON.parse(JSON.stringify(value));
const seed = () => ({project_id: 'project-1', scene_id: 'scene-1', version: 1, created_at: stamp, updated_at: stamp,
    blocks: [{id: 'heading', type: 'scene_heading', text: 'INT. TEST OFFICE - DAY'}, {id: 'action', type: 'action', text: 'The author opens a folder.'},
        {id: 'area-1', type: 'dialogue_area', purpose: 'The conversation changes the scene.', complete: false, speeches: []}], screenplay: '', dialogue_areas: 1, completed_dialogue_areas: 0});
const tick = () => new Promise(resolve => setImmediate(resolve));
async function settle() { for (let i = 0; i < 10; i++) await tick(); }

function fixture({record = seed(), draftSource = null, failGet = false, reviews = [], failReviews = false, failReviewPost = false, executionEnabled = true, knowledge = [], generatedDrafts = [], popupBlocked = false} = {}) {
    const body = new Element('body'), root = new Element('section'); root.id = 'writer'; body.append(root);
    for (const id of ['writer-runtime-status', 'writer-workspace', 'writer-scene-tabs', 'writer-brief-view', 'writer-draft-view', 'writer-knowledge-view', 'writer-review-view', 'writer-history-view', 'writer-document-history', 'writer-run-history', 'writer-project-review-view', 'writer-status']) {
        const element = new Element(); element.id = id; root.append(element);
    }
    const get = id => body.id === id ? body : body.querySelector('#' + id);
    for (const name of ['brief', 'draft', 'knowledge', 'review', 'history']) { const b = new Element('button'); b.dataset.sceneView = name; get('writer-scene-tabs').append(b); }
    const document = {body, hidden: false, getElementById: get, createElement: tag => new Element(tag), addEventListener() {}};
    const timers = new Map(), requests = [], errors = [], records = new Map([['scene-1', clone(record)]]);
    let holdSave = null, heldReviewGet = null, getFailure = failGet, saveConflict = false, saveFailure = false;
    const copied = [], popups=[];
    const window = {open(url,name,features){if(popupBlocked)return null;const p={url,name,features,closed:false,focused:0,focus(){this.focused++;}};popups.push(p);return p;},navigator:{clipboard:{writeText:async text=>copied.push(text)}}, confirm: () => true, addEventListener() {}, setTimeout(work) {const id = timers.size + 1; timers.set(id, work); return id;}, clearTimeout(id) {timers.delete(id);}};
    function response(value, status = 200) { return {ok: status < 400, status, json: async () => clone(value)}; }
    async function fetch(url, options = {}) {
        const method = options.method || 'GET', submitted = options.body ? JSON.parse(options.body) : undefined;
        requests.push({url, method, body: submitted});
        if (url === '/writer/runtime') return response({execution_enabled: executionEnabled, message: executionEnabled ? 'Writer execution enabled.' : 'Writer execution is paused for GUI validation.'});
        const sceneId = url.match(/\/scenes\/([^/]+)/)?.[1] || 'scene-1';
        if (url === '/writer/projects/project-1') return response({...workspace,knowledge_ledger:[]});
        if (url.endsWith('/knowledge')) {
            if(method==='GET')return response(knowledge);
            if(submitted.expected_revision!==(knowledge[0]?.revision||0))return response({detail:'Knowledge changed'},409);
            const saved={...submitted,scene_id:sceneId,scene_position:1,revision:submitted.expected_revision+1,updated_at:stamp};knowledge.unshift(saved);return response(saved);
        }
        if(url.endsWith("/document/generated-sources"))return response(generatedDrafts.map(({screenplay,...metadata})=>metadata));
        if(url.includes("/document/source?")){
            const item=generatedDrafts.find(x=>url.includes("job_id="+x.job_id)&&url.endsWith("draft_number="+x.draft_number));
            return item?response(item):response({detail:"Source unavailable"},404);
        }
        if(url.endsWith("/document/revision")){
            const prev=records.get(sceneId);
            const text=prev.revision_text||"INT. TEST OFFICE - DAY\n\nThe author opens a folder.\n\n[[AREA 1]]\n\n******\nINSERT DIALOGUE HERE\n******";
            if(method==="GET")return response({version:prev.version,text});
            if(saveFailure)return response({detail:"Revision unavailable"},503);
            if(saveConflict||submitted.expected_version!==prev.version)return response({detail:"Document changed"},409);
            const next=clone(prev);next.version++;next.revision_text=submitted.text;
            next.blocks[1].text=submitted.text.split("\n\n")[1];
            records.set(sceneId,next);return response({document:next,text:submitted.text});
        }
        if (url.endsWith('/document/source')) return response(draftSource);
        if (url.endsWith('/document/versions')) return response(records.get(sceneId) ? [{version: records.get(sceneId).version, created_at: stamp, label: 'Author save'}] : []);
        if (/\/document\/versions\/\d+$/.test(url)) return response(records.get(sceneId));
        if (url.endsWith('/document/import')) {
            if (holdSave) {const waiter = holdSave; holdSave = null; await new Promise(resolve => {waiter.release = resolve;});}
            const saved = seed(); records.set(sceneId, saved); return response(saved);
        }
        if (url.endsWith('/document/action-edits')) {
            if (holdSave) {const waiter = holdSave; holdSave = null; await new Promise(resolve => {waiter.release = resolve;});}
            const previous = records.get(sceneId);
            if (submitted.expected_version !== previous.version) return response({detail: 'Document changed'}, 409);
            const next = clone(previous); next.version++;
            for (const edit of submitted.edits) next.blocks.find(block => block.id === edit.block_id).text = edit.text;
            records.set(sceneId, next); return response(next);
        }
        if (url.endsWith('/document')) {
            if (method === 'GET') return getFailure ? response({detail: 'Storage unavailable'}, 503) : response(records.get(sceneId) ?? null);
            if (holdSave) { const waiter = holdSave; holdSave = null; await new Promise(resolve => {waiter.release = resolve;}); }
            if (saveFailure) return response({detail: 'Document storage unavailable'}, 503);
            const previous = records.get(sceneId);
            if (saveConflict || submitted.expected_version !== (previous?.version || 0)) return response({detail: 'Document changed'}, 409);
            const next = {...(previous || seed()), version: (previous?.version || 0) + 1, blocks: clone(submitted.blocks), updated_at: stamp}; records.set(sceneId, next); return response(next);
        }
        if (url.endsWith('/frontier-models')) return response([{model: 'test-frontier', efforts: ['high', 'medium', 'low']}]);
        if (url.endsWith('/local-models')) return response([{model: 'test-local'}]);
        if (url.endsWith("/accept-proofreading")) {
            const prev=records.get(sceneId); const next=clone(prev);next.version++;
            const job=reviews.find(x=>url.includes(x.id));
            for(const block of next.blocks)for(const speech of block.speeches||[]){const edit=job.proofreading.edits.find(x=>x.speech_id===speech.id&&submitted.proposal_ids.includes(x.speech_id));if(edit)speech.text=edit.after;}
            records.set(sceneId,next);return response(next);
        }
        if (url.endsWith('/reviews')) {
            if (method === 'GET' && heldReviewGet) {const waiter = heldReviewGet; heldReviewGet = null; await new Promise(resolve => {waiter.release = resolve;});}
            return method === 'POST' && failReviewPost ? response({detail: 'The review could not be queued.'}, 503) : failReviews ? response({detail: 'Reviews unavailable'}, 503) : response(reviews);
        }
        throw new Error('Unexpected URL ' + url);
    }
    vm.runInNewContext(code, {window, document, fetch, console, Date, Math, JSON, Map, Set, Promise}, {filename: 'writer-workspace.js'});
    const workspace = {project: {id: 'project-1'}, characters: [{id: 'person-1', name: 'AUTHOR'}], scenes: [{id: 'scene-1', position:1, title: 'Test scene', goal: 'A clear dramatic purpose.', setting: 'INT. TEST OFFICE - DAY'}]};
    const api = window.WriterWorkspace; api.setProject(workspace); api.openScene(workspace.scenes[0]);
    const change = (id, value) => {const e = get(id); assert(e, 'field ' + id); e.value = value; e.dispatchEvent({type: 'input'});};
    const click = id => {const b = get(id); assert(b, 'control ' + id); assert(!b.disabled, 'control disabled ' + id); b.dispatchEvent({type: 'click'});};
    const clickText = text => {const b = root.querySelectorAll('button').find(b => b.textContent === text); assert(b, 'button ' + text); assert(!b.disabled, 'disabled ' + text); b.dispatchEvent({type: 'click'});};
    return {api, testApi: window.__documentTest, workspace, root, get, change, click, clickText, requests, records, timers, copied, popups,
        conflict() { saveConflict = true; }, failSave() {saveFailure = true;}, holdSave() {const waiter = {}; holdSave = waiter; return () => waiter.release();}, recoverGet() {getFailure = false;},
        holdReviewGet() {const waiter = {}; heldReviewGet = waiter; return () => waiter.release();},
        view(name) {get('writer-scene-tabs').children.find(b => b.dataset.sceneView === name).dispatchEvent({type: 'click'});}};
}

test('Structured document loads real fields and exact six-star dialogue marker', async () => {
    const f = fixture(); await settle();
    assert.equal(f.get('writer-document-status').dataset.state, 'ready');
    assert.equal(f.get('writer-document-status').dataset.version, '1');
    assert.equal(f.root.querySelector('.writer-dialogue-slot').textContent, '******\nINSERT DIALOGUE HERE\n******');
    assert(!f.requests.some(r => r.method !== 'GET'));
});

test('Author dialogue preserves whitespace, Unicode, and literal markup across save and navigation', async () => {
    const f = fixture(); await settle();
    const words = '  [AUTHOR TEST] & <literal> — 日本語.\nSecond line.  ';
    f.change('writer-dialogue-character', 'Author'); f.change('writer-dialogue-text', words); f.click('writer-dialogue-add'); await settle();
    f.view('brief'); f.view('draft'); await settle();
    assert.equal(f.root.querySelector('.writer-spoken-text').textContent, words);
    f.click('writer-document-save'); await settle();
    assert.equal(f.records.get('scene-1').blocks[2].speeches[0].text, words);
    assert.equal(f.get('writer-document-status').dataset.version, '2');
    assert.equal(f.api.hasPendingEdits(), false);
});

test('Pending speech editing survives screen changes and updates instead of duplicating', async () => {
    const doc = seed(); doc.blocks[2].speeches = [{id: 'speech-1', character: 'Author', text: 'Old text', parenthetical: ''}];
    const f = fixture({record: doc}); await settle();
    f.clickText('Edit'); await settle(); f.change('writer-dialogue-text', 'Updated exact text');
    f.api.closeScene(); f.api.setProject(f.workspace); f.api.openScene(f.workspace.scenes[0]); await settle();
    assert.equal(f.get('writer-dialogue-add').textContent, 'Update your dialogue');
    assert.equal(f.get('writer-dialogue-text').value, 'Updated exact text');
    f.click('writer-dialogue-add'); await settle(); f.click('writer-document-save'); await settle();
    assert.equal(f.records.get('scene-1').blocks[2].speeches.length, 1);
    assert.equal(f.records.get('scene-1').blocks[2].speeches[0].text, 'Updated exact text');
});

test('Text entered after a save starts is retained as newer unsaved action', async () => {
    const f = fixture(); await settle();
    f.change('writer-dialogue-character', 'Author'); f.change('writer-dialogue-text', 'Human wording'); f.click('writer-dialogue-add'); await settle();
    const release = f.holdSave(); f.click('writer-document-save'); await settle();
    const action = f.root.querySelectorAll('button').find(b => b.dataset.blockId === 'action'); action.dispatchEvent({type: 'click'}); await settle();
    f.change('writer-action-text', 'New action typed while the save is running.'); release(); await settle();
    assert.equal(f.testApi.entry().document.blocks[1].text, 'New action typed while the save is running.');
    assert(f.api.hasPendingEdits());
    assert.equal(f.testApi.entry().document.version, 2);
    f.click('writer-document-save'); await settle();
    assert.equal(f.records.get('scene-1').blocks[1].text, 'New action typed while the save is running.');
    assert.equal(f.records.get('scene-1').blocks[2].speeches[0].text, 'Human wording');
});

test('Editing after a successful save targets the new document version', async () => {
    const f = fixture(); await settle();
    f.change('writer-dialogue-character', 'Author'); f.change('writer-dialogue-text', 'First human line'); f.click('writer-dialogue-add'); await settle(); f.click('writer-document-save'); await settle();
    f.change('writer-dialogue-character', 'Author'); f.change('writer-dialogue-text', 'Second human line'); f.click('writer-dialogue-add'); await settle(); f.click('writer-document-save'); await settle();
    assert.equal(f.records.get('scene-1').version, 3);
    assert.deepEqual(f.records.get('scene-1').blocks[2].speeches.map(s => s.text), ['First human line', 'Second human line']);
});

test('Save conflict preserves authored text and does not silently reload it', async () => {
    const f = fixture(); await settle();
    f.change('writer-dialogue-character', 'Author'); f.change('writer-dialogue-text', 'Keep this exact wording'); f.click('writer-dialogue-add'); await settle(); f.conflict();
    const reads = f.requests.filter(r => r.url.endsWith('/document') && r.method === 'GET').length;
    f.click('writer-document-save'); await settle();
    assert(f.get('writer-document-status').textContent.includes('Save conflict'));
    assert.equal(f.root.querySelector('.writer-spoken-text').textContent, 'Keep this exact wording');
    assert.equal(f.requests.filter(r => r.url.endsWith('/document') && r.method === 'GET').length, reads);
    assert(f.api.hasPendingEdits());
});

test('Legacy generated dialogue stays read-only and is never automatically imported', async () => {
    const text = 'INT. ARCHIVE - DAY\n\nLEGACY\n    Earlier generated words.';
    const f = fixture({record: null, draftSource: {job_id: 'run-1', draft_number: 0, model: 'old-local', screenplay: text, created_at: stamp, importable: false, reason: 'Earlier generated dialogue stays read only.'}}); await settle();
    assert.equal(f.get('writer-document-status').dataset.state, 'legacy');
    assert.equal(f.get('writer-document-page').textContent, text);
    assert.equal(f.get('writer-dialogue-text'), null);
    assert(!f.requests.some(r => r.method !== 'GET'));
});

test('Skeleton import is explicit and submits the original zero-based draft number', async () => {
    const f = fixture({record: null, draftSource: {job_id: 'run-1', draft_number: 0, model: 'local', screenplay: '******\nINSERT DIALOGUE HERE\n******', created_at: stamp, importable: true}}); await settle();
    assert(!f.requests.some(r => r.method === 'POST'));
    f.click('writer-document-import'); await settle();
    const post = f.requests.find(r => r.method === 'POST');
    assert.deepEqual(post.body, {job_id: 'run-1', draft_number: 0, expected_version: 0});
    assert.equal(f.get('writer-document-status').dataset.state, 'ready');
});

test('Storage failure shows an honest retry state without model calls or invented content', async () => {
    const f = fixture({failGet: true}); await settle();
    assert.equal(f.get('writer-document-status').dataset.state, 'error');
    assert(f.root.textContent.includes('Storage unavailable'));
    f.recoverGet(); f.clickText('Retry loading screenplay'); await settle();
    assert.equal(f.get('writer-document-status').dataset.state, 'ready');
    assert(!f.requests.some(r => r.method !== 'GET'));
});

test('Unsaved pending dialogue cannot be mistaken for a completed area or saved document', async () => {
    const doc = seed(); doc.blocks[2].speeches = [{id: 'one', character: 'Author', text: 'Existing wording', parenthetical: ''}];
    const f = fixture({record: doc}); await settle();
    f.change('writer-dialogue-character', 'Author'); f.change('writer-dialogue-text', 'Unsubmitted words');
    assert.equal(f.get('writer-dialogue-complete').disabled, true);
    assert.equal(f.get('writer-document-save').disabled, true);
    f.view('brief'); f.view('draft'); await settle();
    assert.equal(f.get('writer-dialogue-text').value, 'Unsubmitted words');
});

test('Scene and blind review screens load history without launching a model', async () => {
    const f = fixture(); await settle(); f.view('review'); await settle();
    assert(f.root.textContent.includes('Action & structure'));
    f.clickText('Complete scene'); await settle(); assert.equal(f.get('writer-review-start').disabled, true);
    f.api.openProjectReview('readers'); await settle();
    assert(f.root.textContent.includes('screenplay only'));
    assert(f.root.textContent.includes('Excluded: outline, character notes'));
    const provider = f.get('writer-project-review-view').querySelector('[aria-label="Reviewer provider"]');
    assert.equal(provider.value, 'local'); assert.equal(provider.disabled, true);
    assert.equal(f.get('writer-review-results').dataset.state, 'ready');
    assert(!f.get('writer-review-results').textContent.includes('Loading saved reviews'));
    assert(!f.requests.some(r => r.method !== 'GET'));
});

test('Review loading errors remain visible and never claim the saved history is empty', async () => {
    const f = fixture({failReviews: true}); await settle(); f.view('review'); await settle();
    assert.equal(f.get('writer-review-results').dataset.state, 'error');
    assert(f.get('writer-review-results').textContent.includes('Reviews unavailable'));
    assert(!f.get('writer-review-results').textContent.includes('No saved reviews yet'));
});

test('Accepting an action proposal preserves newer author edits made during its request', async () => {
    const record = seed(); record.blocks[2].speeches = [{id: 'earlier', character: 'Author', text: '  Exact human line.  ', parenthetical: ''}];
    const review = {id: 'review-one', kind: 'action_revision', status: 'ready', provider: 'local', model: 'test-local', effort: 'high', created_at: stamp,
        document_versions: [{scene_id: 'scene-1', version: 1, title: 'Test scene'}], stale: false,
        result: {summary: 'Proposed action changes.', findings: [], scope_limits: [], action_changes: [
            {block_id: 'heading', before: record.blocks[0].text, after: 'INT. TEST OFFICE - NIGHT'},
            {block_id: 'action', before: record.blocks[1].text, after: 'An accepted action proposal.'}]}};
    const f = fixture({record, reviews: [review]}); await settle(); f.view('review'); await settle();
    const release = f.holdSave(); f.clickText('Apply selected action changes'); await settle(); f.view('draft'); await settle();
    f.root.querySelectorAll('button').find(b => b.dataset.blockId === 'action').dispatchEvent({type: 'click'}); await settle();
    f.change('writer-action-text', 'New author action during acceptance.');
    f.root.querySelector('.writer-dialogue-slot').dispatchEvent({type: 'click'}); await settle();
    f.change('writer-dialogue-character', 'Author'); f.change('writer-dialogue-text', '  A second human line.  '); f.click('writer-dialogue-add'); await settle();
    release(); await settle();
    const local = f.testApi.entry().document;
    assert.equal(local.version, 2); assert.equal(local.blocks[0].text, 'INT. TEST OFFICE - NIGHT');
    assert.equal(local.blocks[1].text, 'New author action during acceptance.'); assert(f.api.hasPendingEdits());
    assert.equal(local.blocks[2].speeches[0].text, '  Exact human line.  ');
    assert.equal(local.blocks[2].speeches[1].text, '  A second human line.  ');
    assert.equal(f.records.get('scene-1').blocks[1].text, 'An accepted action proposal.');
    f.click('writer-document-save'); await settle();
    assert.equal(f.records.get('scene-1').blocks[1].text, 'New author action during acceptance.');
    assert.equal(f.records.get('scene-1').version, 3);
});

test('Paused execution blocks review requests while human authoring and saving remain available', async () => {
    const f = fixture({executionEnabled: false}); await settle();
    assert.equal(f.get('writer-runtime-status').dataset.state, 'disabled');
    f.change('writer-dialogue-character', 'Author'); f.change('writer-dialogue-text', 'I can still write.'); f.click('writer-dialogue-add'); await settle();
    f.click('writer-document-save'); await settle();
    assert.equal(f.records.get('scene-1').blocks[2].speeches[0].text, 'I can still write.');
    f.view('review'); await settle(); assert.equal(f.get('writer-review-start').disabled, true);
    f.get('writer-review-start').dispatchEvent({type: 'click'}); await settle();
    assert(!f.requests.some(r => r.method === 'POST' && r.url.endsWith('/reviews')));
    assert(f.get('writer-review-message').textContent.includes('paused'));
});

test('Storage save errors stay visible after rendering and preserve pending human words', async () => {
    const f = fixture(); await settle();
    f.change('writer-dialogue-character', 'Author'); f.change('writer-dialogue-text', 'Please preserve this.'); f.click('writer-dialogue-add'); await settle();
    f.failSave(); f.click('writer-document-save'); await settle();
    assert(f.get('writer-workspace-message').textContent.includes('Document storage unavailable'));
    assert.equal(f.get('writer-workspace-message').hidden, false);
    assert.equal(f.root.querySelector('.writer-spoken-text').textContent, 'Please preserve this.');
    assert(f.api.hasPendingEdits()); assert.equal(f.get('writer-document-status').dataset.version, '1');
});

test('A completed generation refreshes the active screenplay and protects pending edits', async () => {
    const f = fixture(); await settle();
    const generated = seed();
    generated.version = 2; generated.source_job_id = 'new-run';
    generated.blocks[1].text = 'The new generated action.';
    f.records.set('scene-1', generated);
    f.api.generatedReady('scene-1', 'new-run'); await settle();
    assert.equal(f.get('writer-document-status').dataset.version, '2');
    assert(f.get('writer-document-page').textContent.includes('The new generated action.'));
    f.change('writer-dialogue-character', 'Author');
    f.change('writer-dialogue-text', 'Unsaved dialogue stays here.');
    assert.equal(f.api.canGenerateScene('scene-1'), false);
    const newer = seed(); newer.version = 3; newer.source_job_id = 'newer-run';
    f.records.set('scene-1', newer);
    f.api.generatedReady('scene-1', 'newer-run'); await settle();
    assert.equal(f.testApi.entry().document.version, 2);
    assert(f.api.hasPendingEdits());
    assert.equal(f.get('writer-dialogue-text').value, 'Unsaved dialogue stays here.');
});

test('Returning to a scene during its save renders that scene, not the previous scene', async () => {
    const f = fixture(); await settle();
    const secondScene = {id: 'scene-2', title: 'Second scene', goal: 'Another scene.'};
    const second = seed(); second.scene_id = 'scene-2'; second.blocks[1].text = 'This belongs only to the second scene.';
    f.workspace.scenes.push(secondScene); f.records.set('scene-2', second);
    f.change('writer-dialogue-character', 'Author'); f.change('writer-dialogue-text', 'First scene exact words'); f.click('writer-dialogue-add'); await settle();
    const release = f.holdSave(); f.click('writer-document-save'); await settle();
    f.api.openScene(secondScene); await settle(); assert(f.get('writer-document-page').textContent.includes('only to the second'));
    f.api.openScene(f.workspace.scenes[0]); await settle();
    assert(f.get('writer-document-page').textContent.includes('First scene exact words'));
    assert(!f.get('writer-document-page').textContent.includes('only to the second'));
    assert(f.get('writer-document-status').textContent.includes('Saving'));
    release(); await settle(); assert.equal(f.get('writer-document-status').dataset.version, '2');
});

test('An in-flight skeleton import cannot be replaced by an empty author document', async () => {
    const f = fixture({record: null, draftSource: {job_id: 'run-1', draft_number: 0, model: 'local', screenplay: '******\nINSERT DIALOGUE HERE\n******', created_at: stamp, importable: true}}); await settle();
    const release = f.holdSave(); f.click('writer-document-import'); await settle();
    const blank = f.root.querySelectorAll('button').find(b => b.textContent === 'Start an empty author document');
    assert.equal(blank.disabled, true); blank.dispatchEvent({type: 'click'}); await settle();
    assert.equal(f.testApi.entry().document, null);
    release(); await settle(); assert.equal(f.get('writer-document-status').dataset.version, '1');
    assert.equal(f.get('writer-document-status').dataset.state, 'ready');
    assert(!f.api.hasPendingEdits());
});

test('Review submission errors remain visible after saved-history refresh', async () => {
    const f = fixture({failReviewPost: true}); await settle(); f.view('review'); await settle();
    f.click('writer-review-start'); await settle();
    assert.equal(f.get('writer-review-message').hidden, false);
    assert(f.get('writer-review-message').textContent.includes('could not be queued'));
    assert.equal(f.get('writer-review-results').dataset.state, 'ready');
});

test('Parenthetical display wraps raw text once and preserves already bracketed exact text', async () => {
    const record = seed();
    record.blocks[2].speeches = [
        {id: 'raw', character: 'Author', text: 'First line.', parenthetical: '  quietly  '},
        {id: 'bracketed', character: 'Author', text: 'Second line.', parenthetical: '  (quietly)  '}
    ];
    const f = fixture({record}); await settle();
    assert.deepEqual(f.root.querySelectorAll('.writer-parenthetical').map(e => e.textContent), ['(  quietly  )', '  (quietly)  ']);
    assert.deepEqual(f.testApi.entry().document.blocks[2].speeches.map(s => s.parenthetical), ['  quietly  ', '  (quietly)  ']);
    assert(!f.requests.some(r => r.method !== 'GET'));
});

test('Review navigation keeps shared controls unique and renders results in the active host', async () => {
    const f = fixture(); await settle();
    const verifyHost = id => {
        const host = f.get(id);
        for (const shared of ['writer-review-results', 'writer-review-start', 'writer-review-message']) {
            assert.equal(f.root.querySelectorAll('#' + shared).length, 1, shared + ' must be unique');
            assert.equal(f.get(shared), host.querySelector('#' + shared), shared + ' belongs to active host');
        }
        assert.equal(host.querySelector('#writer-review-results').dataset.state, 'ready');
        assert(host.querySelector('#writer-review-results').textContent.includes('No saved reviews yet'));
    };
    f.view('review'); await settle(); f.clickText('Complete scene'); await settle(); verifyHost('writer-review-view');
    f.view('history'); await settle();
    f.api.openProjectReview('overview'); await settle(); verifyHost('writer-project-review-view');
    assert.equal(f.get('writer-review-view').children.length, 0);
    f.api.openProjectReview('readers'); await settle(); verifyHost('writer-project-review-view');
    f.api.openScene(f.workspace.scenes[0]); await settle(); f.view('review'); await settle(); verifyHost('writer-review-view');
    assert.equal(f.get('writer-project-review-view').children.length, 0);
    const selectedMode = f.get('writer-review-view').querySelectorAll('button').find(b => b.textContent === 'Complete scene');
    assert.equal(selectedMode.getAttribute('aria-pressed'), 'true', 'scene review selection survives released DOM');
    assert(!f.requests.some(r => r.method !== 'GET'));
});

test('A late hidden scene review response cannot cancel the active project review poll', async () => {
    const pending = {status: 'queued', provider: 'frontier', model: 'test-frontier', effort: 'high', created_at: stamp, document_versions: [], result: null};
    const f = fixture({reviews: [{...pending, id: 'scene-review', kind: 'action'}, {...pending, id: 'project-review', kind: 'overview'}]}); await settle();
    const release = f.holdReviewGet(); f.view('review'); await settle();
    assert.equal(f.get('writer-review-results').dataset.state, 'loading');
    f.api.openProjectReview('overview'); await settle();
    assert.equal(f.get('writer-review-results').dataset.state, 'ready');
    assert.equal(f.timers.size, 1, 'queued project review schedules one poll');
    const activePoll = [...f.timers.entries()][0];
    release(); await settle();
    assert.equal(f.timers.size, 1, 'hidden scene response retains the project poll');
    assert.equal(f.timers.get(activePoll[0]), activePoll[1], 'the original active poll is unchanged');
    assert(f.get('writer-project-review-view').textContent.includes('Status: queued'));
});

test('Copy screenplay copies the exact generated source without importing or saving it', async()=>{
    const text='INT. TEST OFFICE - DAY\n\nThe author waits.\n\n******\nINSERT DIALOGUE HERE\n******';
    const f=fixture({record:null,draftSource:{job_id:'run-1',draft_number:0,model:'local',screenplay:text,created_at:stamp,importable:true}});
    await settle(); f.click('writer-copy-screenplay'); await settle();
    assert.deepEqual(f.copied,[text]);
    assert.equal(f.get('writer-copy-screenplay').textContent,'Copied');
    assert(!f.requests.some(r=>r.method!=='GET'));
});
test('Copy screenplay renders current author blocks, keeps exact dialogue and omits private notes',async()=>{
    const record=seed();
    record.blocks[2].speeches=[{id:'speech-1',character:'Author',parenthetical:'quietly',text:'My exact words.  With spacing.'}];
    const f=fixture({record});await settle();
    const e=f.testApi.entry(); e.document.blocks[1].text='Unsaved action change.';
    f.click('writer-copy-screenplay'); await settle();
    assert.deepEqual(f.copied,['INT. TEST OFFICE - DAY\n\nUnsaved action change.\n\nAUTHOR\n(quietly)\nMy exact words.  With spacing.\n\n******\nINSERT DIALOGUE HERE\n******']);
    assert(!f.requests.some(r=>r.method!=='GET'));
    f.change('writer-dialogue-text','Pending words');f.click('writer-copy-screenplay');await settle();
    assert.equal(f.copied.length,1);assert.match(f.get('writer-workspace-message').textContent,/pending dialogue/);
});

test('Scene knowledge editor saves explicit author states and preserves unsaved changes across tabs', async()=>{
    const f=fixture();await settle();f.view('knowledge');await settle();
    assert.equal(f.get('writer-knowledge-status').textContent,'Not yet reviewed');
    f.clickText('Add knowledge entry');await settle();
    const fact=f.get('writer-knowledge-view').querySelectorAll('textarea')[0];
    fact.value='The secret is withheld.';fact.dispatchEvent({type:'input'});
    f.view('draft');f.view('knowledge');await settle();
    assert.equal(f.get('writer-knowledge-view').querySelectorAll('textarea')[0].value,'The secret is withheld.');
    const reviewed=f.get('writer-knowledge-view').querySelectorAll('input')[0];reviewed.checked=true;reviewed.dispatchEvent({type:'change'});
    f.clickText('Save knowledge');await settle();
    const put=f.requests.find(r=>r.method==='PUT'&&r.url.endsWith('/knowledge'));
    assert.equal(put.body.entries[0].fact,'The secret is withheld.');
    assert.equal(put.body.entries[0].holder,'audience');
    assert.equal(put.body.reviewed,true);
    assert.equal(f.get('writer-knowledge-status').textContent,'Reviewed by you');
    assert.equal(f.api.hasPendingEdits(),false);
});

test('Proofreading proposals require explicit selection and preserve original dialogue until accepted',async()=>{
    const record=seed();record.blocks[2].speeches=[{id:'sp1',character:'AUTHOR',text:'I has the file.',parenthetical:''}];
    const review={id:'proof-1',kind:'proofread',status:'ready',model:'gpt-6.2-astra',effort:'low',created_at:stamp,document_versions:[{scene_id:'scene-1',version:1}],
        proofreading:{summary:'One correction.',edits:[{speech_id:'sp1',before:'I has the file.',after:'I have the file.',reason:'Grammar'}]}};
    const f=fixture({record,reviews:[review]});await settle();
    f.clickText('Proofread dialogue');await settle();
    assert(f.get('writer-review-results').textContent.includes('I have the file.'));
    const choices=f.get('writer-review-results').querySelectorAll('input');assert.equal(choices.length,1);assert.equal(choices[0].checked,false);
    assert.equal(f.records.get('scene-1').blocks[2].speeches[0].text,'I has the file.');
    f.clickText('Accept selected corrections');await settle();
    assert(!f.requests.some(x=>x.url.endsWith('/accept-proofreading')));
    choices[0].checked=true;f.clickText('Accept selected corrections');await settle();
    assert.equal(f.records.get('scene-1').blocks[2].speeches[0].text,'I have the file.');
    assert.equal(f.get('writer-document-status').dataset.version,'2');
});


test('Writing window opens separately and main editor locks until child closes',async()=>{
    const f=fixture();await settle();
    f.click("writer-open-revision");await settle();
    assert.equal(f.popups.length,1);
    assert.equal(f.popups[0].url,"/static/writer-revision.html?project=project-1&scene=scene-1");
    assert.match(f.popups[0].features,/popup=yes/);
    assert.equal(f.get("writer-generated-text"),null);
    assert.equal(f.get("writer-revision-text"),null);
    assert.match(f.get("writer-document-status").textContent,/main editor locked/);
    f.click("writer-open-revision");await settle();assert.equal(f.popups.length,1);assert.equal(f.popups[0].focused,1);
    const saved=clone(f.records.get("scene-1"));saved.version=2;saved.blocks[1].text="Saved in writing window.";f.records.set("scene-1",saved);
    f.popups[0].closed=true;
    [...f.timers.values()].forEach(work=>work());await settle();
    assert.equal(f.get("writer-document-status").dataset.version,"2");
    assert(f.get("writer-document-page").textContent.includes("Saved in writing window."));
    assert(!f.requests.some(r=>r.method!=="GET"));
});

test('Blocked popup leaves existing editor usable with explicit instructions',async()=>{
    const f=fixture({popupBlocked:true});await settle();f.click("writer-open-revision");await settle();
    assert.match(f.get("writer-workspace-message").textContent,/Allow pop-ups/);
    assert(f.get("writer-document-page"));
});
