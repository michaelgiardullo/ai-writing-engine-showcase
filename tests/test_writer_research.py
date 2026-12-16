from types import SimpleNamespace
import pytest
from pydantic import ValidationError
from src.writer.research import ResearchPlan,ResearchCandidate,offer_candidates,select_ranked_research
from src.knowledge.retrieval import SearchHit,TaxonomyEntry


def query(collection,mode,query):
    return dict(collection=collection,mode=mode,query=query,reason="Relevant",subcategory_ids=["a.1"],limit=3)


def plan():
    return ResearchPlan(queries=[query(c,m,m+" query") for c in ("craft","screenplays") for m in ("passage","explanation")])


def test_plan_coverage_and_taxonomy():
    taxonomy={c:[TaxonomyEntry(category_id="a",category_name="A",subcategory_id="a.1",subcategory_name="One")] for c in ("craft","screenplays")}
    assert plan().validate_taxonomy(taxonomy)
    with pytest.raises(ValueError,match="unknown taxonomy"):
        plan().validate_taxonomy({"craft":[],"screenplays":taxonomy["screenplays"]})
    with pytest.raises(ValidationError):
        ResearchPlan(queries=[query("craft","passage","same query")]*4)


def candidate(i,words,queries):
    return ResearchCandidate(candidate_id=str(i),words=words,query_numbers=queries,
        hit=SearchHit(collection="craft",passage_id=str(i),filename="book",start_line=1,end_exclusive=2,
            original_text="text "*words,passage_explanation="Reason",labels=[],rank_score=.1))


def test_whole_passage_budget_and_direct_vector_selection():
    items=[candidate(1,6001,[1]),candidate(2,3000,[2]),candidate(3,1000,[1,2])]
    offered=offer_candidates(items,2)
    assert len(offered)==3
    decision,words=select_ranked_research(offered)
    assert words==4000 and [s.candidate_id for s in decision.selections]==["2","3"]
    assert all(s.evidence is None for s in decision.selections)


def test_bounded_validation_correction():
    from src.writer.research import bounded_validate
    calls=[]
    def provider(prompt,schema):
        calls.append(prompt)
        return "wrong" if len(calls)==1 else "correct"
    def validate(raw):
        if raw!="correct": raise ValueError("Need passage search")
        return raw
    assert bounded_validate(provider,"prompt",{},validate,"plan")=="correct"
    assert len(calls)==2
    assert "Need passage search" in calls[1]


def test_research_modes_are_not_a_quota():
    assert ResearchPlan(queries=[query("craft","explanation","hidden motivation"),
        query("screenplays","combined","credible concealment")])
    with pytest.raises(ValidationError):
        ResearchPlan(queries=[query("craft","explanation","hidden motivation"),
            query("craft","combined","another technique")])
    with pytest.raises(ValidationError):
        ResearchPlan(queries=[query("craft","explanation","hidden motivation"),
            query("craft","combined","hidden motivation"),
            query("screenplays","combined","concealment")])


def test_planner_prioritizes_transferable_unsolved_craft_not_staging():
    from src.writer.research import plan_research
    taxonomy={c:[TaxonomyEntry(category_id="a",category_name="A",
        subcategory_id="a.1",subcategory_name="One")] for c in ("craft","screenplays")}
    from src.writer.research import ResearchBrief
    assignment=ResearchBrief(challenges=["Credible concealment under questioning"])
    def provider(prompt,schema):
        assert "Treat explicit author choices as settled" in prompt
        assert "unresolved writing problem" in prompt
        assert "research objectives are suggestions" in prompt
        assert "Credible concealment under questioning" in prompt
        assert "hallway" not in prompt
        return {"queries":[query("craft","explanation","credible concealment"),
            query("screenplays","combined","dialogue concealing motives")]}
    assert len(plan_research(provider,assignment,taxonomy).queries)==2


def test_approved_research_brief_needs_no_model_call():
    from src.writer.research import brief_from_assignment
    assignment=SimpleNamespace(research_objectives=[SimpleNamespace(objective="Subtext"),
        SimpleNamespace(objective="Natural dialogue")])
    assert brief_from_assignment(assignment).challenges==["Subtext","Natural dialogue"]


@pytest.mark.parametrize("present,missing",[("screenplays","craft"),("craft","screenplays")])
def test_planner_recovers_missing_collection_without_inventing_queries(present,missing):
    import json
    from src.writer.research import plan_research,ResearchBrief
    taxonomy={c:[TaxonomyEntry(category_id="a",category_name="A",
        subcategory_id="a.1",subcategory_name="One")] for c in ("craft","screenplays")}
    calls=[]
    def provider(prompt,schema):
        calls.append(prompt)
        if len(calls)<=2:
            return {"queries":[query(present,"combined","credible concealment"),
                               query(present,"passage","responsive dialogue")]}
        payload=json.loads(prompt.split("INPUT JSON:\n",1)[1])
        assert payload["target_collection"]==missing
        assert "collection" not in schema["properties"]
        return {k:v for k,v in query(missing,"combined","competing character objectives").items() if k!="collection"}
    result=plan_research(provider,ResearchBrief(challenges=["Natural dialogue"]),taxonomy)
    assert len(calls)==3
    assert [q.collection for q in result.queries]==[present,present,missing]
    assert result.queries[-1].query=="competing character objectives"


def test_missing_collection_recovery_is_bounded_and_rejects_unknown_taxonomy():
    from src.writer.research import plan_research,ResearchBrief
    taxonomy={c:[] for c in ("craft","screenplays")}
    calls=[]
    def provider(prompt,schema):
        calls.append(prompt)
        if len(calls)<=2:
            return {"queries":[query("screenplays","combined","responsive dialogue") | {"subcategory_ids":[]}]}
        return {k:v for k,v in query("craft","combined","competing objectives").items() if k!="collection"}
    with pytest.raises(RuntimeError,match="plan coverage recovery failed validation"):
        plan_research(provider,ResearchBrief(challenges=["Natural dialogue"]),taxonomy)
    assert len(calls)==4


def test_planner_does_not_recover_malformed_or_duplicate_queries():
    from src.writer.research import plan_research,ResearchBrief
    taxonomy={c:[] for c in ("craft","screenplays")}
    calls=[]
    def provider(prompt,schema):
        calls.append(prompt)
        q=query("screenplays","combined","responsive dialogue") | {"subcategory_ids":[]}
        return {"queries":[q,q]}
    with pytest.raises(RuntimeError,match="Local plan failed validation"):
        plan_research(provider,ResearchBrief(challenges=["Natural dialogue"]),taxonomy)
    assert len(calls)==2


def test_context_overflow_is_not_retried_as_invalid_model_output():
    from src.writer.context_budget import ContextBudgetExceeded
    from src.writer.research import bounded_validate
    calls=[]
    def provider(prompt,schema):
        calls.append(prompt)
        raise ContextBudgetExceeded("Input will not fit")
    with pytest.raises(ContextBudgetExceeded,match="Input will not fit"):
        bounded_validate(provider,"too large",{},lambda x:x,"selection")
    assert calls==["too large"]


def test_large_vector_pool_directly_builds_one_writer_prompt():
    import json
    from src.writer.scene_writing import writing_prompt
    assignment=SimpleNamespace(model_dump=lambda **kw:{})
    candidates=[]
    for i in range(12):
        collection="craft" if i<6 else "screenplays"
        c=candidate(i+1,800,[1 if i<6 else 3])
        c=c.model_copy(update={"hit":c.hit.model_copy(update={"collection":collection})})
        candidates.append(c)
    decision,words=select_ranked_research(offer_candidates(candidates,4))
    assert len(decision.selections)==7 and words==5600
    by_id={c.candidate_id:c for c in candidates}
    references=[{"collection":by_id[s.candidate_id].hit.collection,
        "passage":by_id[s.candidate_id].hit.original_text} for s in decision.selections]
    assert {r["collection"] for r in references}=={"craft","screenplays"}
    payload=json.loads(writing_prompt(assignment,[],references).split("INPUT JSON:\n",1)[1])
    assert payload["effective_research"]==references
    assert all(len(r["passage"].split())==800 for r in payload["effective_research"])


def test_direct_ranking_keeps_both_collections_and_excludes_existing():
    craft=candidate(1,6000,[1])
    small=candidate(2,100,[1])
    script=candidate(3,100,[3])
    script=script.model_copy(update={"hit":script.hit.model_copy(update={"collection":"screenplays"})})
    decision,words=select_ranked_research([craft,small,script,script])
    assert [s.candidate_id for s in decision.selections]==["2","3"]
    assert words==200
    decision,words=select_ranked_research([small,script],exclude=["screenplays:3"])
    assert [s.candidate_id for s in decision.selections]==["2"]
