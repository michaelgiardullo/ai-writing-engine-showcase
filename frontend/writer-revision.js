/* Dedicated writing window. No inference, no parent document mutation. */
(() => {
    "use strict";
    const $=id=>document.getElementById(id);
    const original=$("writer-generated-text"),author=$("writer-revision-text"),select=$("writer-generated-select"),save=$("writer-revision-save"),status=$("writer-document-status");
    const params=new URLSearchParams(location.search),project=params.get("project"),scene=params.get("scene");
    const valid=id=>typeof id==="string"&&/^[0-9a-f-]{36}$/i.test(id);
    const endpoint="/writer/projects/"+encodeURIComponent(project)+"/scenes/"+encodeURIComponent(scene);
    let version=0,baseline="",loading=true,saving=false,sources=[],sourceEpoch=0,source=null,error="",sourceError="",syncTarget=null;
    const dirty=()=>author.value!==baseline;
    function update(){
        author.readOnly=loading||saving||!version;
        save.disabled=loading||saving||!version||!dirty();
        $("writer-revision-reset").disabled=loading||saving||!dirty();
        $("revision-version").textContent=version?"Author document v"+version:"";
        status.dataset.version=String(version);
        status.dataset.state=error?"error":loading?"loading":"ready";
        status.textContent=error|| (saving?"Saving revision…":loading?"Loading screenplay…":!version?"Open the generated draft to start writing.":dirty()?"Unsaved changes · Cmd/Ctrl+S to save":"Saved · "+author.value.trim().split(/\s+/).filter(Boolean).length+" words")+(sourceError?" · "+sourceError:"");
    }
    async function request(path,method="GET",body){
        const options={method,cache:"no-store"};
        if(body!==undefined){options.headers={"Content-Type":"application/json"};options.body=JSON.stringify(body);}
        const response=await fetch(endpoint+path,options);
        if(!response.ok){
            const data=await response.json().catch(()=>({}));
            const message=Array.isArray(data.detail)?data.detail.map(x=>x.msg||"Invalid input").join("; "):data.detail;
            const err=new Error(typeof message==="string"?message:"Request failed ("+response.status+")");err.status=response.status;throw err;
        }
        return response.json();
    }
    const key=s=>s?s.job_id+":"+s.draft_number:"";
    async function showSource(choice){
        const selected=sources.find(s=>key(s)===choice);if(!selected)return;
        const epoch=++sourceEpoch;sourceError="";source=null;original.value="Loading generated draft…";
        try{
            const data=await request("/document/source?job_id="+encodeURIComponent(selected.job_id)+"&draft_number="+selected.draft_number);
            if(epoch!==sourceEpoch)return;
            if(!data||key(data)!==choice)throw new Error("Generated draft unavailable.");
            source=data;original.value=data.screenplay;original.scrollTop=0;
        }catch(exc){if(epoch===sourceEpoch){sourceError=exc.message;original.value="Generated draft unavailable.";}}
        finally{if(epoch===sourceEpoch)update();}
    }
    async function init(){
        if(!valid(project)||!valid(scene)){error="Invalid project or scene link.";loading=false;update();return;}
        try{
            const [doc,items,workspace]=await Promise.all([request("/document"),request("/document/generated-sources"),fetch("/writer/projects/"+encodeURIComponent(project),{cache:"no-store"}).then(r=>r.ok?r.json():null)]);
            const title=workspace?.scenes?.find(s=>s.id===scene)?.title||"Scene";
            $("scene-title").textContent=title;document.title=title+" — Writing window";
            sources=items;select.replaceChildren();
            for(const item of sources){
                const option=document.createElement("option");option.value=key(item);
                option.textContent=item.model+" · "+new Date(item.created_at).toLocaleString()+" · draft "+item.draft_number;select.append(option);
            }
            if(!sources.length){const option=document.createElement("option");option.textContent="No generated drafts";select.append(option);original.value="No generated draft available.";}
            select.disabled=!sources.length;
            const origin=sources.find(s=>s.job_id===doc?.source_job_id&&s.draft_number===doc?.source_draft_number)||sources[0];
            if(origin){select.value=key(origin);await showSource(key(origin));}
            if(doc){
                const view=await request("/document/revision");version=view.version;author.value=baseline=view.text;
            }else{
                $("revision-import").hidden=!source?.importable;
                if(!source?.importable)error="Start an author document in the main application first.";
            }
        }catch(exc){error=exc.message;}
        finally{loading=false;update();if(version)author.focus();}
    }
    async function importDraft(){
        if(loading||saving||version||!source?.importable)return;
        saving=true;error="";update();
        try{
            await request("/document/import","POST",{job_id:source.job_id,draft_number:source.draft_number,expected_version:0});
            const view=await request("/document/revision");version=view.version;author.value=baseline=view.text;
            $("revision-import").hidden=true;author.focus();
        }catch(exc){error=exc.message;}
        finally{saving=false;update();}
    }
    async function saveRevision(){
        if(loading||saving||!version||!dirty())return;
        const text=author.value,position=author.selectionStart,scroll=author.scrollTop;
        saving=true;error="";update();
        try{
            const result=await request("/document/revision","PUT",{expected_version:version,text,allow_remove_noted_areas:$("writer-revision-remove").checked});
            version=result.document.version;baseline=result.text;
            if(author.value===text){author.value=result.text;author.setSelectionRange(Math.min(position,author.value.length),Math.min(position,author.value.length));author.scrollTop=scroll;}
            $("writer-revision-remove").checked=false;
        }catch(exc){error=exc.message+" Your revision remains in this window. Copy it before closing.";}
        finally{saving=false;update();}
    }
    author.addEventListener("input",()=>{error="";update();});
    select.addEventListener("change",async()=>{await showSource(select.value);$("revision-import").hidden=!!version||!source?.importable;});
    save.addEventListener("click",saveRevision);
    $("revision-import").addEventListener("click",importDraft);
    $("writer-revision-reset").addEventListener("click",()=>{if(!saving&&dirty()&&window.confirm("Discard unsaved changes and restore your last saved revision?")){author.value=baseline;error="";update();}});
    $("revision-help").addEventListener("click",()=>$("guide").showModal());
    $("guide-close").addEventListener("click",()=>$("guide").close());
    $("revision-close").addEventListener("click",()=>{if(!saving)window.close();});
    $("revision-fullscreen").addEventListener("click",async()=>{
        try{if(document.fullscreenElement)await document.exitFullscreen();else await document.documentElement.requestFullscreen();}
        catch(_){error="Full screen is unavailable. Maximize the writing window instead.";update();}
    });
    document.addEventListener("fullscreenchange",()=>{$("revision-fullscreen").textContent=document.fullscreenElement?"Exit full screen":"Full screen";});
    function link(from,to){
        if(!$("sync-scroll").checked)return;
        if(syncTarget===from){syncTarget=null;return;}
        const a=from.scrollHeight-from.clientHeight,b=to.scrollHeight-to.clientHeight;
        if(a<=0||b<=0)return;
        const next=from.scrollTop/a*b;
        if(Math.abs(next-to.scrollTop)>2){syncTarget=to;to.scrollTop=next;}
    }
    original.addEventListener("scroll",()=>link(original,author));author.addEventListener("scroll",()=>link(author,original));
    for(const pane of [original,author])pane.addEventListener("pointerdown",()=>{syncTarget=null;});
    document.addEventListener("keydown",event=>{if((event.metaKey||event.ctrlKey)&&event.key.toLowerCase()==="s"){event.preventDefault();saveRevision();}});
    window.addEventListener("beforeunload",event=>{if(dirty()||saving){event.preventDefault();event.returnValue="";}});
    init();
})();
