"""Manual review execution; no automatic review/rewrite loop."""
import os
from pathlib import Path

from src.classification.budget import Budget, BudgetPause, PRODUCTION_WEEKLY_RESERVE
from src.classification.frontier import CodexFrontier
from src.writer.context_budget import ContextBudgetExceeded, frontier_context_tokens
from src.writer.local_model import LocalStructuredModel, LocalModelConfig, require_local_model
from src.writer.resources import MemoryPressurePause
from src.writer.story_intelligence import (StoryIntelligenceResult, ProofreadingResult,
    story_prompt, proofread_prompt, validate_story, validate_proofreading)
from src.writer.manual_reviews import (
    ReviewReport, ReviewValidationError, coaching_contract, LocalActionProposal, review_prompt, action_revision_prompt,
    validate_report, validate_action_proposal, director_review_schema,
)


from src.writer.scene_coaching import plan_searches, coaching_references, reuse_sources, SearchUnavailable


class ReviewResearchUnavailable(RuntimeError):
    pass


def _positive_setting(name,default,maximum):
    try:
        result=int(os.environ.get(name,str(default)))
    except ValueError as exc:
        raise ReviewResearchUnavailable(name+" must be a whole number") from exc
    if not 1<=result<=maximum:
        raise ReviewResearchUnavailable(name+" is outside its supported range")
    return result


def review_retriever():
    from src.knowledge.retrieval import DualRetriever
    from src.knowledge.craft import CraftDatabase
    from src.knowledge.screenplay import ScreenplayDatabase
    from src.embedding.ollama import OllamaEmbedder, EmbeddingConfig
    craft=os.environ["CRAFT_DSN"]
    screenplays=os.environ["SCREENPLAY_DSN"]
    return DualRetriever(CraftDatabase(craft),ScreenplayDatabase(screenplays),
        OllamaEmbedder(EmbeddingConfig(context_tokens=4096,keep_alive_seconds=0)))


def retrieve_review_references(kind,inputs,engine=None):
    """Retrieve whole passages from both corpora; never trim project or script text."""
    from src.knowledge.retrieval import SearchRequest
    if kind in ("blind","proofread","story_intelligence"):
        return []
    if kind=="studio":
        from src.writer.compose_jobs import passage_search
        return coaching_references(inputs,engine or passage_search())
    if kind=="action_revision":
        references=inputs.get("research",[])
        if {r["collection"] for r in references}!={"craft","screenplays"}:
            raise ReviewResearchUnavailable("The source review has no complete craft and screenplay research snapshot")
        return references
    engine=engine or review_retriever()
    focus={
        "action":["scene progression character objectives visual action purposeful filmable prose", "dramatic tension staging subtext audience information concealment screenplay action"],
        "dialogue":["review character voice background knowledge subtext dialogue consistency", "dialogue dramatic turns exposition concealment relationship tactics"],
        "complete":["scene structure action dialogue interplay character objectives escalation", "screenplay scene rhythm continuity audience knowledge dramatic outcome"],
        "overview":["screenplay whole story structure character arcs setups payoffs", "cross scene continuity transitions pacing audience understanding revelations"],
    }[kind]
    # Retrieval follows this saved scene/story, while the reviewer receives the
    # full context below. Limit query length only, never the stored screenplay.
    selected={d["scene_id"] for d in inputs.get("documents",[])}
    outline=inputs.get("project_context",{}).get("outline",[])
    intent="; ".join(" ".join(str(s.get(key,"")) for key in ("goal","conflict","outcome"))
        for s in outline if kind=="overview" or str(s.get("id")) in selected)
    if intent.strip():
        focus=[query+". Story intent: "+intent[:1200] for query in focus]
    candidates={"craft":[],"screenplays":[]}
    seen=set()
    for collection in candidates:
        for query in focus:
            for hit in engine.search(SearchRequest(collection=collection,mode="combined",query=query,limit=10)):
                key=(collection,hit.passage_id)
                if key in seen:
                    continue
                seen.add(key)
                candidates[collection].append((hit,query))
    word_limit=_positive_setting("WRITER_REVIEW_RESEARCH_WORDS",12000,100000)
    reference_limit=_positive_setting("WRITER_REVIEW_RESEARCH_REFERENCES",24,80)
    references=[]
    words=0
    for index in range(max(map(len,candidates.values()),default=0)):
        for collection in ("craft","screenplays"):
            if index>=len(candidates[collection]) or len(references)>=reference_limit:
                continue
            hit,query=candidates[collection][index]
            size=len(hit.original_text.split())
            if not hit.original_text.strip() or words+size>word_limit:
                continue
            words+=size
            references.append({"reference_id":"review-"+collection+"-"+str(index+1),"collection":collection,
                "passage_id":hit.passage_id,"source":hit.filename,"start_line":hit.start_line,
                "end_exclusive":hit.end_exclusive,"passage":hit.original_text,
                "explanation":hit.passage_explanation,"application":query})
    if {r["collection"] for r in references}!={"craft","screenplays"}:
        raise ReviewResearchUnavailable("Review requires whole retrieved passages from both craft and screenplays; check retrieval and research limits")
    return references


def manual_review_provider(root,job):
    if job.kind=="blind" and job.provider!="local":
        raise BudgetPause("Blind reading requires a stateless local provider; frontier CLI context is not isolated.")
    if job.provider=="local":
        model=require_local_model(job.model)
        return LocalStructuredModel(LocalModelConfig(model=model,max_output_tokens=8192,keep_alive_seconds=0))
    if os.environ.get("WRITER_FRONTIER_ENABLED")!="1":
        raise BudgetPause("Frontier review calls are disabled in this worker. Enable the configured Writer worker before starting a frontier review.")
    folder=root/str(job.id)
    options=getattr(job,"options",None)
    budget=Budget(folder/"budget",max_calls=2 if job.kind=="studio" and not job.research_from else 1,
                  max_increase=100,weekly_reserve=options.weekly_reserve if options else PRODUCTION_WEEKLY_RESERVE)
    return CodexFrontier(folder/"calls",job.model,job.effort,budget,
        context_limit_tokens=frontier_context_tokens(),output_reserve_tokens=8192,reasoning_reserve_tokens=4096 if job.kind=="studio" else 8192)


def review_usage(provider, plan_usage):
    """Keep the original final-call fields and expose per-stage measured usage."""
    last=getattr(provider,"last_context_usage",None) or {}
    stages={}
    if plan_usage is not None:
        stages["planning"]=plan_usage
    stages["review"]=last
    result=dict(last,stages=stages)
    budget=getattr(provider,"budget",None)
    result["calls"]=budget.calls if budget else len(stages)
    if budget and budget.events:
        for label,event in (("weekly_before",budget.events[0]),("weekly_after",budget.events[-1])):
            weekly=next((w for w in event["windows"].values() if w["duration"]>=10080),None)
            if weekly:
                result[label]=round(100-weekly["used"],2)
                result["weekly_reset"]=weekly.get("resets_at")
    return result


class ManualReviewWorker:
    def __init__(self,jobs,provider_factory=None,retriever=retrieve_review_references,*,studio_only=False):
        self.jobs=jobs
        self.provider_factory=provider_factory or (lambda job:manual_review_provider(jobs.projects.database.parent/"writer-reviews",job))
        self.retriever=retriever
        self.studio_only=studio_only

    def run_once(self):
        work=self.jobs.claim(studio_only=True) if self.studio_only else self.jobs.claim()
        if work is None:
            return False
        job,inputs=work
        provider=None
        plan_usage=None
        try:
            # Check provider authorization before starting retrieval/model loading.
            provider=self.provider_factory(job)
            if job.kind=="proofread":
                raw=provider(proofread_prompt(inputs),director_review_schema(ProofreadingResult))
                self.jobs.finish(job,proofreading=validate_proofreading(raw,inputs),context_usage=getattr(provider,"last_context_usage",None))
                print("PROOFREADING_COMPLETE",job.id,flush=True)
                return True
            if job.kind=="story_intelligence":
                raw=provider(story_prompt(inputs),director_review_schema(StoryIntelligenceResult))
                self.jobs.finish(job,intelligence=validate_story(raw,inputs),context_usage=getattr(provider,"last_context_usage",None))
                print("STORY_INTELLIGENCE_COMPLETE",job.id,flush=True)
                return True
            if job.kind=="studio":
                inputs["cut_previews"]=True
                inputs["exchange_previews"]=True
                inputs["depth"]=job.options.depth if job.options else "lean"
                if job.research_from:
                    prior=self.jobs.get(job.project_id,job.research_from)
                    snapshot=self.jobs.inputs(job.project_id,job.research_from)
                    inputs["changed_block_ids"]=job.changed_block_ids
                    references=reuse_sources(inputs,prior,snapshot)
                else:
                    inputs["searches"]=plan_searches(provider,inputs)
                    plan_usage=getattr(provider,"last_context_usage",None) or {}
                    references=self.retriever(job.kind,inputs)
            else:
                references=[] if job.kind=="blind" else self.retriever(job.kind,inputs)
            if job.kind!="blind" and {r["collection"] for r in references}!={"craft","screenplays"}:
                raise ReviewResearchUnavailable("Both craft and screenplay research are required for an informed review")
            inputs=self.jobs.attach_research(job,inputs,references)
            if job.kind=="action_revision":
                raw=provider(action_revision_prompt(inputs),director_review_schema(LocalActionProposal))
                report=validate_action_proposal(raw,inputs)
            else:
                raw=provider(review_prompt(job.kind,inputs),director_review_schema(coaching_contract(inputs) if job.kind=="studio" else ReviewReport))
                report=validate_report(raw,inputs)
            usage=review_usage(provider,plan_usage) if job.kind=="studio" else getattr(provider,"last_context_usage",None)
            self.jobs.finish(job,result=report,context_usage=usage)
            print("MANUAL_REVIEW_COMPLETE",job.id,job.kind,len(report.findings),flush=True)
        except (BudgetPause,ContextBudgetExceeded,MemoryPressurePause) as error:
            self.jobs.finish(job,error=str(error),paused=True,context_usage=getattr(provider,"last_context_usage",None))
        except (ReviewResearchUnavailable, SearchUnavailable) as error:
            self.jobs.finish(job,error=str(error),paused=True)
        except ReviewValidationError as error:
            usage=review_usage(provider,plan_usage) if job.kind=="studio" else None
            self.jobs.finish(job,error=f"Could not verify the review. {error}. Your screenplay is unchanged.",
                             context_usage=usage)
            print("MANUAL_REVIEW_INVALID",job.id,str(error),flush=True)
        except Exception as error:
            self.jobs.finish(job,error="Review failed: "+type(error).__name__+". Saved screenplay and review inputs are unchanged.")
            print("MANUAL_REVIEW_ERROR",job.id,type(error).__name__,flush=True)
        return True


def replacement_provider(root,job):
    """An explicit single-note request has its own one-call allowance and cache."""
    if os.environ.get("WRITER_FRONTIER_ENABLED")!="1":
        raise BudgetPause("ChatGPT is disabled. Start the studio to request a replacement.")
    reserve=job.options.weekly_reserve if job.options else PRODUCTION_WEEKLY_RESERVE
    budget=Budget(root/"budget",max_calls=1,max_increase=100,weekly_reserve=reserve)
    return CodexFrontier(root/"calls",job.model,job.effort,budget,
        context_limit_tokens=frontier_context_tokens(),output_reserve_tokens=4096,reasoning_reserve_tokens=4096)


def suggest_replacement(jobs,project_id,review_id,finding_id):
    from src.writer.manual_reviews import passage_edit
    from src.writer.review_passages import Passage, eligible_block, build_change, replacement_prompt
    from src.writer.store import WorkspaceConflict

    job=jobs.get(project_id,review_id)
    if job.kind!="studio" or job.provider!="frontier" or job.status!="ready" or not job.result:
        raise WorkspaceConflict("Choose a completed scene review.")
    if finding_id in job.edits:
        return job
    note=next((f for f in job.result.findings if f.id==finding_id),None)
    original=jobs.documents.version(project_id,job.scene_id,job.document_versions[0].version)
    target=eligible_block(note,original,job.changed_block_ids)
    current=jobs.documents.get(project_id,job.scene_id)
    if not target or not current or target not in current.blocks:
        raise WorkspaceConflict("This passage changed or is unavailable. No replacement was requested.")
    inputs=jobs.inputs(project_id,review_id)
    prompt=replacement_prompt(note,original,inputs,target)
    folder=jobs.projects.database.parent/"writer-reviews"/str(job.id)/"suggestions"/note.id
    try:
        provider=replacement_provider(folder,job)
        proposal=Passage.model_validate(provider(prompt,director_review_schema(Passage)))
        change=build_change(note,original,job.changed_block_ids,proposal)
    except BudgetPause as error:
        raise WorkspaceConflict(str(error)) from error
    except (RuntimeError,ValueError,TimeoutError) as error:
        raise WorkspaceConflict("Could not prepare a valid replacement. Your screenplay is unchanged.") from error
    if not change:
        raise WorkspaceConflict("No distinct replacement could be verified for this passage.")
    with jobs.projects._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        saved,_=jobs._require(db,project_id,review_id)
        if saved.status!="ready" or not saved.result or note not in saved.result.findings:
            raise WorkspaceConflict("The review changed while preparing this suggestion.")
        if finding_id not in saved.edits:
            saved.edits[finding_id]=passage_edit(change)
            db.execute("UPDATE writer_manual_reviews SET record_json=? WHERE id=?",
                       (saved.model_dump_json(),str(saved.id)))
        return jobs._staleness(db,saved)
