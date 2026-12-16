"""Local query formulation; deterministic vector retrieval and reference packing."""
import json
from typing import Annotated
from src.writer.context_budget import ContextBudgetExceeded
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator, ValidationError
from src.knowledge.retrieval import SearchRequest, SearchHit
from src.writer.director import DirectorAssignment

Text=Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=2000)]
# Initial research should be substantial, not merely satisfy dual coverage.
# These are practical ceilings, not mandatory quotas or a hardware capacity claim.
MAX_RESEARCH_WORDS=6000
MAX_RESEARCH_REFERENCES=20
INITIAL_RESEARCH_POLICY_VERSION=10


class ResearchBrief(BaseModel):
    """Abstract writing problems, deliberately separate from scene execution."""
    model_config=ConfigDict(extra="forbid")
    challenges: list[Text]=Field(min_length=1,max_length=5)


def dramatic_context(assignment: DirectorAssignment):
    """Only dramatic and interpersonal information; omit all staging and old search directives."""
    return {
        "dramatic_purpose":assignment.dramatic_purpose,
        "conflict":assignment.conflict,
        "required_outcome":assignment.required_outcome,
        "characters":[{
            "objective":c.objective,"motivation":c.motivation,
            "knowledge_at_start":c.knowledge_at_start,
            "beliefs_and_suspicions":c.beliefs_and_suspicions,
            "unknown_or_withheld":c.unknown_or_withheld,
            "deliberately_concealed":c.deliberately_concealed,
            "discoveries":c.discoveries,
            "tactics_and_behavior":c.tactics_and_behavior,
            "emotional_progression":c.emotional_progression
        } for c in assignment.characters],
        "audience":assignment.audience.model_dump(mode="json"),
    }


def brief_from_assignment(assignment):
    """Reuse approved research objectives; do not call a model to restate them."""
    objectives = list(dict.fromkeys(need.objective for need in assignment.research_objectives))
    return ResearchBrief(challenges=objectives[:5])


class ResearchQuery(SearchRequest):
    reason: Text


class ResearchQueryBatch(BaseModel):
    """Validate partial query batches without permitting them to be executed."""
    model_config=ConfigDict(extra="forbid")
    queries: list[ResearchQuery]=Field(min_length=1,max_length=8)

    @model_validator(mode="after")
    def unique_queries(self):
        keys=[(q.collection," ".join(q.query.casefold().split())) for q in self.queries]
        if len(set(keys))!=len(keys):
            raise ValueError("Duplicate research query")
        return self

    def validate_taxonomy(self,taxonomy):
        for q in self.queries:
            approved={t.subcategory_id for t in taxonomy[q.collection]}
            if set(q.subcategory_ids)-approved:
                raise ValueError("Research plan contains unknown taxonomy IDs")
        return self


class ResearchPlan(ResearchQueryBatch):
    queries: list[ResearchQuery]=Field(min_length=2,max_length=8)

    @model_validator(mode="after")
    def coverage(self):
        for collection in ("craft","screenplays"):
            if not any(q.collection==collection for q in self.queries):
                raise ValueError("At least one useful query required for "+collection)
        return self


class ResearchSelection(BaseModel):
    model_config=ConfigDict(extra="forbid")
    candidate_id: str
    application: Text
    evidence: str | None = Field(default=None,max_length=300)  # legacy reports remain readable


class ResearchDecision(BaseModel):
    model_config=ConfigDict(extra="forbid")
    selections: list[ResearchSelection]=Field(max_length=MAX_RESEARCH_REFERENCES)
    gaps: list[Text]=Field(max_length=8)


class ResearchCandidate(BaseModel):
    candidate_id: str
    hit: SearchHit
    query_numbers: list[int]
    words: int


class ResearchReport(BaseModel):
    assessment_id: str
    context_fingerprint: str
    model: str
    plan: ResearchPlan
    candidates: list[ResearchCandidate]
    offered_candidate_ids: list[str]
    decision: ResearchDecision
    selected_words: int
    research_policy_version: int = 1
    brief: ResearchBrief | None = None


def plan_research(provider, brief: ResearchBrief, taxonomy, assignment=None):
    """A bounded research task, not a request to write or invent categories."""
    # The taxonomies are identical in this corpus; avoid doubling prompt tokens.
    grouped={}
    for collection,entries in taxonomy.items():
        grouped[collection]=[[t.subcategory_id,t.subcategory_name,t.category_name] for t in entries]
    payload={"research_brief":brief.model_dump(mode="json"),
        "taxonomy_columns":["subcategory_id","subcategory_name","category_name"],
        "taxonomy":({"both_collections":grouped["craft"]} if grouped["craft"]==grouped["screenplays"] else grouped)}
    if assignment is not None:
        payload["dramatic_context"] = dramatic_context(assignment)
        payload["approved_research_objectives"] = [need.model_dump(mode="json") for need in assignment.research_objectives]
    prompt="""Formulate semantic retrieval queries for the approved dramatic challenges.
Generalize the supplied dramatic context to transferable writing techniques; do not invent scene details.
Treat explicit author choices as settled; research the unresolved writing problem, not staging.
The research objectives are suggestions for technique, not mandatory phrases.
Prioritize economical professional spec screenplay action: direct present-tense descriptions of what the audience sees and hears, necessary physical behavior, and scene construction. Research character objectives, conflict, pacing, tension, concealment and revelation only as relevant to the actual challenge. The author writes all spoken dialogue; research the dramatic function of conversations, not their wording.
A craft search finds principles; a screenplay search finds examples demonstrating them.
Choose 2 to 8 focused searches, aiming for 6 to 8 distinct useful searches spanning
both craft and screenplays. Cover multiple relevant mechanisms rather than one generic
query per collection. For conversation-heavy scenes, look for visual action, changing
character objectives and tactics, dramatic beats, subtext and information boundaries.
Prefer professional screenplay passages demonstrating concise observable action and the appropriate level of detail for ordinary versus significant actions. Avoid research about decorative imagery, literary prose, atmospheric padding or spoken-line composition. Do not search for details the author has already supplied.
Prefer combined retrieval when useful.
Use real taxonomy IDs or an empty list when a filter would exclude useful analogues.
Avoid invented professions, settings, objects, camera directions or plot matches.
For each reason explain how the query addresses a supplied challenge and what writing decision it improves.
Request 8 to 10 hits per query where useful. Python will use the vector-ranked passages directly.
Return only structured JSON.
INPUT JSON:
"""+json.dumps(payload,ensure_ascii=False)
    partial = None

    def validate(raw):
        nonlocal partial
        # Retain a valid one-collection batch for targeted recovery only.
        # Invalid taxonomy, malformed queries and duplicate searches are not
        # eligible for recovery or retrieval.
        batch = ResearchQueryBatch.model_validate(raw)
        batch.validate_taxonomy(taxonomy)
        collections = {q.collection for q in batch.queries}
        if len(collections) == 1:
            partial = batch
        return ResearchPlan.model_validate(raw).validate_taxonomy(taxonomy)

    try:
        return bounded_validate(provider,prompt,ResearchPlan.model_json_schema(),validate,"plan")
    except RuntimeError as error:
        if partial is None or not str(error).startswith("Local plan failed validation"):
            raise
        missing = next(c for c in ("craft","screenplays")
                       if c not in {q.collection for q in partial.queries})
        print("LOCAL_PLAN_COVERAGE_RECOVERY",missing,flush=True)
        # Scope the smaller recovery response to one database. The collection
        # itself is controlled by Python; the model still authors the query.
        schema=ResearchQuery.model_json_schema()
        schema["properties"].pop("collection")
        schema["required"].remove("collection")
        recovery_payload={"research_brief":brief.model_dump(mode="json"),
            "target_collection":missing,"taxonomy_columns":payload["taxonomy_columns"],
            "taxonomy":grouped[missing]}
        recovery_prompt=(
            "Generate ONE useful semantic search for the specified target collection only. "
            "Craft finds transferable writing principles; screenplays finds examples. "
            "Focus on direct, economical, observable screenplay action, relevant structural execution and conversational objectives, not decorative imagery or spoken dialogue composition. "
            "Address an abstract challenge, not literal scene details. Use real taxonomy IDs "
            "or an empty list. Return the query fields and reason, not a collection field, "
            "not a list of queries, and not a screenplay.\nINPUT JSON:\n"
            +json.dumps(recovery_payload,ensure_ascii=False))

        def validate_missing(raw):
            if not isinstance(raw,dict) or "collection" in raw:
                raise ValueError("Return one query without a collection field")
            query=ResearchQuery.model_validate(raw | {"collection":missing})
            # Reserve one of the eight slots for the missing collection.
            return ResearchPlan(queries=[*partial.queries[:7],query]).validate_taxonomy(taxonomy)

        return bounded_validate(provider,recovery_prompt,schema,validate_missing,"plan coverage recovery")


def bounded_validate(provider,prompt,schema,validate,stage):
    """At most one corrective local generation; never execute invalid output."""
    for attempt in range(2):
        try:
            return validate(provider(prompt,schema))
        except ContextBudgetExceeded:
            # A request that does not fit has not produced invalid model output.
            # Repeating the same oversized prompt cannot repair it.
            raise
        except (ValueError,ValidationError) as error:
            if isinstance(error,ValidationError):
                message="; ".join(str(x["loc"])+": "+x["msg"] for x in error.errors(include_input=False,include_context=False,include_url=False))
            else:
                message=str(error)
            # Error messages are validator diagnostics, not raw story/model output.
            if attempt:
                raise RuntimeError("Local "+stage+" failed validation after one correction: "+message[:300]) from None
            print("LOCAL_VALIDATION_RETRY",stage,message[:300],flush=True)
            prompt+="\nYour previous response failed validation. Generate a complete corrected JSON object. Validation issue: "+message[:1000]
    raise RuntimeError("Unreachable")


def collect_candidates(engine,plan):
    candidates={}
    for i,q in enumerate(plan.queries,1):
        request=SearchRequest.model_validate(q.model_dump(exclude={"reason"}))
        for hit in engine.search(request):
            key=hit.collection+":"+hit.passage_id
            if key in candidates:
                candidates[key].query_numbers.append(i)
            else:
                candidates[key]=ResearchCandidate(candidate_id="C"+str(len(candidates)+1),hit=hit,query_numbers=[i],
                    words=len(hit.original_text.split()))
    return list(candidates.values())


def offer_candidates(candidates,query_count):
    """Interleave existing per-query rankings; keep the entire retrieved pool."""
    groups=[[c for c in candidates if i in c.query_numbers] for i in range(1,query_count+1)]
    ranked={}
    for rank in range(max((len(g) for g in groups),default=0)):
        for group in groups:
            if rank < len(group):
                c=group[rank]
                ranked.setdefault((c.hit.collection,c.hit.passage_id),c)
    return list(ranked.values())


def validate_research_decision(raw,offered,*,require_evidence=False):
    """Validate fresh or checkpointed selections against the actual offered text."""
    decision=ResearchDecision.model_validate(raw)
    by_id={c.candidate_id:c for c in offered}
    ids=[s.candidate_id for s in decision.selections]
    if len(ids)!=len(set(ids)) or set(ids)-by_id.keys():
        raise ValueError("Invalid or duplicate research selection")
    if not ids and not decision.gaps:
        raise ValueError("Explain unresolved problems when selecting no references")
    words=sum(by_id[i].words for i in ids)
    if words>MAX_RESEARCH_WORDS:
        raise ValueError("Selected research exceeds the word budget")
    invalid=[]
    for selection in decision.selections:
        if selection.evidence is None and not require_evidence:
            continue
        evidence=" ".join((selection.evidence or "").split()).casefold()
        original=" ".join(by_id[selection.candidate_id].hit.original_text.split()).casefold()
        if not 4<=len(evidence.split())<=16 or evidence not in original:
            invalid.append(selection.candidate_id)
    if invalid:
        raise ValueError("Saved evidence does not match the original passage")
    return decision,words


def select_ranked_research(ranked, *, max_words=MAX_RESEARCH_WORDS,
                           max_references=MAX_RESEARCH_REFERENCES, exclude=()):
    """Pack whole vector-ranked passages in Python; no selection-model call."""
    excluded=set(exclude)
    groups={"craft":[],"screenplays":[]}
    seen=set()
    for candidate in ranked:
        key=candidate.hit.collection+":"+candidate.hit.passage_id
        if key in excluded or key in seen or not 0 < candidate.words <= max_words:
            continue
        seen.add(key)
        groups[candidate.hit.collection].append(candidate)
    chosen=[]
    words=0

    def admit(candidate):
        nonlocal words
        if candidate in chosen or len(chosen)>=max_references or words+candidate.words>max_words:
            return
        chosen.append(candidate)
        words+=candidate.words

    if max_references>=2:
        pair=next(((c,s) for c in groups["craft"] for s in groups["screenplays"]
                   if c.words+s.words<=max_words),None)
        if pair:
            for candidate in pair:
                admit(candidate)
    for rank in range(max((len(group) for group in groups.values()),default=0)):
        for group in groups.values():
            if rank<len(group):
                admit(group[rank])
    selections=[ResearchSelection(candidate_id=c.candidate_id,
        application=(c.hit.passage_explanation.strip()[:2000] or "Vector-ranked source passage."),
        evidence=None) for c in chosen]
    gaps=[] if selections else ["No retrieved whole passage fits the available research budget."]
    return ResearchDecision(selections=selections,gaps=gaps),words
