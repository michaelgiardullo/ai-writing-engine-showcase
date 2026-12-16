"""Recover one failed studio report from its exact local response. Never run inference."""
from argparse import ArgumentParser
from pathlib import Path
from uuid import UUID

from src.classification.frontier import cached_call
from src.writer.manual_reviews import (
    ManualReviewStore, SCENE_PROTOCOL, coaching_contract, director_review_schema,
    review_prompt, validate_report,
)
from src.writer.scene_coaching import search_request
from src.writer.store import ProjectStore, WorkspaceConflict


def recover(store, project_id, review_id, calls_root):
    job=store.get(project_id,review_id)
    inputs=store.inputs(project_id,review_id)
    if (job.kind!="studio" or job.status!="failed" or job.provider!="frontier"
            or inputs.get("protocol")!=SCENE_PROTOCOL or not inputs.get("research")):
        raise WorkspaceConflict("Expected a failed scene review with saved research.")
    root=calls_root/str(job.id)/"calls"

    def read(prompt,contract):
        return cached_call(root,job.model,job.effort,prompt,director_review_schema(contract))

    response=read(review_prompt("studio",inputs),coaching_contract(inputs))
    report=validate_report(response["answer"],inputs)
    stages={}
    if not job.research_from:
        try:
            stages["planning"]=read(*search_request(inputs)).get("context_usage") or {}
        except FileNotFoundError:
            stages["planning"]={}
    stages["review"]=response.get("context_usage") or {}
    usage=dict(stages["review"],stages=stages,calls=len(stages),recovered=True)
    return store.finish(job,result=report,context_usage=usage,recovered_inputs=inputs)


if __name__=="__main__":
    parser=ArgumentParser(description=__doc__)
    parser.add_argument("data_root",type=Path)
    parser.add_argument("project_id",type=UUID)
    parser.add_argument("review_id",type=UUID)
    args=parser.parse_args()
    database=args.data_root/"writer.sqlite3"
    if not database.is_file():
        parser.error("Writer database not found.")
    jobs=ManualReviewStore(ProjectStore(database))
    saved=recover(jobs,args.project_id,args.review_id,args.data_root/"writer-reviews")
    print("Recovered",len(saved.result.findings),"notes and",len(saved.edits),"edits. No model calls.")
