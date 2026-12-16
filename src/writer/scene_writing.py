"""Generate a usable original screenplay; apply selected research from both knowledge collections."""
import json
import re
from copy import deepcopy
from typing import Annotated,Literal
from urllib.request import Request,urlopen
from urllib.error import HTTPError
from pydantic import BaseModel,ConfigDict,Field,StringConstraints,model_validator
from src.writer.local_model import installed_gemma,read_json_bounded,LocalModelName
from src.writer.context_budget import (context_plan,local_context_tokens,
    screenplay_output_tokens,observed_usage)
from src.writer.resources import require_local_headroom
from src.writer.documents import DIALOGUE_MARKER, contains_formatted_dialogue
from src.writer.research_audit import (
    ResearchAudit, ResearchRequest, build_research_trace, compact_author_context,
)

Effort=Literal["low","medium","high","xhigh","max","ultra"]
EFFORTS=("low","medium","high","xhigh","max","ultra")


class RevisionChoice(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True)
    model: Annotated[str,StringConstraints(pattern=r"^[A-Za-z0-9_.:-]+$",max_length=100)]
    effort: Effort
    review_effort: Effort | None = None

    def for_review(self):
        return self.model_copy(update={'effort': self.review_effort or self.effort})


class WritingOptions(BaseModel):
    model_config=ConfigDict(extra="forbid")
    # None retains historical runs and older API clients without inventing a model.
    local_model: LocalModelName | None = None
    # local_model is the research model. Missing provider fields identify legacy local runs.
    writer_provider: Literal["local","frontier"] = "local"
    writer_model: LocalModelName | None = None
    writer_effort: Effort = "low"
    evidence_mode: Literal["full","prepared"] = "full"  # legacy runs keep complete RAG
    writing_temperature: Literal[0.5,0.75,1.0,1.25] = 0.5
    assignment_effort: Effort = "high"  # legacy API requests retain historical behavior
    # Historical jobs retain their original schedules; new submissions reject nonempty schedules.
    revisions: list[RevisionChoice]=Field(default_factory=list,max_length=20)

    @model_validator(mode="after")
    def supported_writer(self):
        if self.writer_provider == "frontier":
            if self.writer_model not in (None, "gpt-6.2-astra"):
                raise ValueError("The supported frontier action writer is gpt-6.2-astra")
            if self.writing_temperature != 0.5:
                raise ValueError("Writing temperature is available only for local models")
        elif self.evidence_mode != "full":
            raise ValueError("Local preparation is for the frontier writing pipeline")
        elif self.writer_effort != "low":
            raise ValueError("Reasoning effort is available only for the frontier action writer")
        return self

    @property
    def effective_writer_model(self):
        return (self.writer_model or "gpt-6.2-astra") if self.writer_provider == "frontier" else (self.writer_model or self.local_model)


class RewriteResult(BaseModel):
    model_config=ConfigDict(extra="forbid")
    screenplay: Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=300000)]


ReviewText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
IssueStatus = Literal["unresolved", "partial", "resolved", "regressed"]
MAX_TRACKED_ISSUES = 40


class DirectorReviewContractError(ValueError):
    """A safe structural diagnostic; excludes private screenplay/model output."""


class IssueAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issue_id: Annotated[str, StringConstraints(pattern=r"^R[1-9][0-9]*-I[1-4]$")]
    status: IssueStatus
    evidence: ReviewText
    instruction: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]


class NewIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: ReviewText
    evidence: ReviewText
    instruction: ReviewText


class DirectorReviewResponse(BaseModel):
    """The reviewer assesses every earlier issue; storage assigns IDs and counters."""
    model_config = ConfigDict(extra="forbid")
    summary: ReviewText
    strengths: list[ReviewText] = Field(max_length=4)
    assessments: list[IssueAssessment] = Field(max_length=MAX_TRACKED_ISSUES)
    new_issues: list[NewIssue] = Field(max_length=4)
    research_audit: ResearchAudit | None = None
    next_action: Literal["rewrite", "research_then_rewrite"] = "rewrite"
    research_request: ResearchRequest | None = None

    @model_validator(mode="after")
    def coherent_research_action(self):
        requested = self.next_action == "research_then_rewrite"
        if requested != (self.research_request is not None):
            raise ValueError("Research action and research request must agree")
        if requested and self.research_audit is None:
            raise ValueError("A targeted research request requires a saved research audit")
        return self


class AuditedDirectorReviewResponse(DirectorReviewResponse):
    """New inference must return an audit; historical responses remain readable."""
    research_audit: ResearchAudit


def director_review_schema(response_type):
    """Strict frontier wire schema; historical Pydantic defaults remain readable.

    Every declared object property must be required by Codex, including
    nested definitions. Nullable fields still accept explicit null, and
    optional lists can be empty. Do not send Pydantic default annotations.
    """
    schema = response_type.model_json_schema()

    def visit(node):
        if not isinstance(node, dict):
            return
        node.pop("default", None)
        properties = node.get("properties")
        if isinstance(properties, dict):
            node["required"] = list(properties)
            node["additionalProperties"] = False
            for child in properties.values():
                visit(child)
        for child in node.get("$defs", {}).values():
            visit(child)
        for keyword in ("anyOf", "oneOf", "allOf", "prefixItems"):
            for child in node.get(keyword, []):
                visit(child)
        visit(node.get("items"))

    visit(schema)
    return schema


class TrackedIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    description: str
    status: IssueStatus
    evidence: str
    instruction: str
    original_instruction: str = ""
    first_seen: int
    times_requested: int
    ever_resolved: bool = False


def track_review(response, previous, number):
    """Retain issue identity and history without accumulating all previous reports."""
    prior = {issue.id: issue for issue in previous.issues} if previous else {}
    checks = {check.issue_id: check for check in response.assessments}
    if len(checks) != len(response.assessments) or set(checks) != set(prior):
        raise DirectorReviewContractError("Director review must assess every earlier issue exactly once")
    if len(prior) + len(response.new_issues) > MAX_TRACKED_ISSUES:
        raise DirectorReviewContractError("Director review exceeded the remaining issue slots")
    issues = []
    for issue_id, issue in prior.items():
        check = checks[issue_id]
        status = check.status
        if status != "resolved" and issue.ever_resolved:
            status = "regressed"
        elif status == "regressed" and not issue.ever_resolved:
            status = "unresolved"
        if status != "resolved" and not check.instruction:
            raise DirectorReviewContractError("Outstanding Director issue needs a concrete instruction")
        issues.append(issue.model_copy(update={
            "status": status, "evidence": check.evidence,
            "instruction": check.instruction,
            "times_requested": issue.times_requested + (status != "resolved"),
            "ever_resolved": issue.ever_resolved or status == "resolved",
        }))
    for index, issue in enumerate(response.new_issues, 1):
        issues.append(TrackedIssue(id=f"R{number}-I{index}", **issue.model_dump(),
            original_instruction=issue.instruction,
            status="unresolved", first_seen=number, times_requested=1))
    return issues


def frontier_choices():
    """Only expose models and effort levels the signed-in CLI actually advertises."""
    from src.classification.models import discover_models
    return [{"model":m["model"],"efforts":[e for e in EFFORTS if e in m["efforts"]]}
        for m in discover_models() if m.get("model") and any(e in m["efforts"] for e in EFFORTS)]


def selected_references(report):
    """No research gaps or discarded candidates enter the writing prompt."""
    if report is None:
        return []
    return build_research_trace(report)["references"]


def writer_research_payload(references):
    """Send each original passage and its writing explanation once.

    Full provenance, label records, retrieval ranks, and historical evidence remain
    in the saved research report for inspection, not in the writer's prompt.
    """
    return [{key: ref[key] for key in ("reference_id","collection","source","passage","application")
             if key in ref} for ref in (_json_value(reference) for reference in references)]


def writer_assignment_payload(assignment):
    """Project the Director's contract onto the local action writer's role.

    Historical Director assignments remain intact for informed dialogue review.
    Character objectives, tactics, knowledge, discoveries and all other scene
    direction stay available; only dialogue-composition fields are omitted.
    """
    payload = deepcopy(assignment.model_dump(mode="json"))
    payload.pop("dialogue_direction", None)
    for character in payload.get("characters", []):
        character.pop("dialogue_voice_and_subtext", None)
    return payload


def writing_prompt(assignment,cast,references,author_context=None,preparation=None,*,frontier=False):
    # The frontier writer needs full conversational context to build action
    # around human dialogue. The local action-only projection stays unchanged.
    direction=assignment.model_dump(mode="json") if frontier else writer_assignment_payload(assignment)
    payload={"director_assignment":direction,
        "cast":cast,"effective_research":writer_research_payload(references)}
    if author_context is not None:
        payload["author_context"] = compact_author_context(_json_value(author_context))
    if preparation is not None:
        payload["local_preparation"] = preparation
    instructions = """You are a professional spec screenplay action writer, not a novelist.

Write what physically happens on screen and what the audience hears. Use direct, economical, present-tense language.

Describe ordinary actions simply. Include visual details only when they establish necessary context, communicate character, advance the story or are explicitly required by the author.

Do not embellish actions with decorative imagery, metaphors, unnecessary adjectives, atmospheric descriptions or repetitive sensory information.

Do not narrate a character's internal thoughts, motivations or emotions. Express them through meaningful observable behaviour when necessary.

Do not invent gestures, pauses, props, lighting, scenery or movements merely to demonstrate dramatic tension or satisfy research recommendations.

Research and Director instructions inform dramatic decisions. They are not material that must be reproduced in the screenplay.

A simple action may require only one sentence. A significant action may require more. Use as many words as necessary and no more.

The target length refers to the completed screenplay, including dialogue written by the author. Never compensate for missing dialogue by expanding action descriptions.

Preserve all author-required events, details, information boundaries and continuity. The author writes all dialogue.

Follow the approved assignment and author notes. Use professional spec screenplay scene headings. Start with a scene heading. No camera directions unless explicitly required by the author. Complete the required physical progression without padding it.
Style example (illustrative only, not scene content): instead of describing the silence, polished walls, measured pace and echoes repeatedly, write: "Footsteps echo down the hallway."
The author alone writes spoken dialogue. Never write spoken lines, dialogue samples, voice-over or off-screen speech. Do not paraphrase intended dialogue as action prose.
Where a conversational beat belongs, insert exactly these three lines:
******
INSERT DIALOGUE HERE
******
Place as many dialogue areas as the scene's dramatic progression requires. A genuinely silent scene may have none. Do not add character cues, conversation objective notes, or descriptions of the words to be spoken. Use the supplied character objectives and information boundaries to place each area and shape the action around it. Do not invent plot events.
Apply research from both craft and screenplay collections selectively to solve the scene's actual dramatic and action-writing problems. Adapt techniques, not plots or distinctive wording. Do not add description or behavior solely to display a technique. Author intent takes precedence.
Return only the plain-text screenplay action and dialogue areas, without commentary, explanations, JSON or Markdown fences.
INPUT JSON:
"""
    if frontier:
        instructions=instructions.replace("Apply research from both craft and screenplay collections",
            "Use the full Director assignment, including conversational objectives, voice and subtext, and the complete selected RAG passages (including dialogue examples) to understand the scene. These are reference material, not permission to write dialogue. Economize the wording of each action, not the dramatic content or progression of the scene. Preserve every required beat and include meaningful physical transitions. Do not place successive empty dialogue areas without intervening action: one continuous exchange uses one area.\nApply research from both craft and screenplay collections")
    if preparation is not None:
        instructions=instructions.replace("Apply research from both craft and screenplay collections",
            "Use the local preparation skeleton as the working scene plan, not merely a suggestion to compress. Realize its meaningful observable beats in screenplay form, developing them where necessary. Preserve their order, objectives and conversational turning points unless they contradict author intent or the approved assignment. The complete original research remains available; prioritized reference IDs highlight useful material but do not restrict it.\nApply research from both craft and screenplay collections")
    return instructions+json.dumps(payload,ensure_ascii=False,separators=(",",":"))

def _json_value(value):
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else value


class SkeletonValidationError(ValueError):
    """A structural output diagnostic that never includes private model text."""


def normalize_generated_dialogue_markers(text):
    """Repair formatting only for unambiguous, empty placeholder blocks.

    Never remove a character cue, line of dialogue, prose or commentary.
    A malformed or partial delimiter remains for the strict validator to reject.
    """
    if not isinstance(text, str):
        return text
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Accept only a complete three-line placeholder, optionally with blank
    # lines or indentation. The canonical storage/import format is unchanged.
    block = re.compile(r"(?im)^[ \t]*\*{3,}[ \t]*\n(?:[ \t]*\n)*[ \t]*INSERT[ \t]+DIALOGUE[ \t]+HERE[ \t]*\n(?:[ \t]*\n)*[ \t]*\*{3,}[ \t]*$")
    text = block.sub(lambda _: DIALOGUE_MARKER, text)
    # A standalone bracketed marker is likewise unambiguous, but bare phrases
    # and incomplete star-delimited blocks are left untouched.
    return re.sub(r"(?im)^[ \t]*\[INSERT[ \t]+DIALOGUE[ \t]+HERE\][ \t]*$",
                  lambda _: DIALOGUE_MARKER, text)


def validate_draft(text):
    """Validate newly generated action, never revalidate archived draft history.

    These checks reject conventional dialogue and malformed output. They do not
    certify prose quality or final screenplay pagination; informed review covers
    dramatic quality and the document renderer covers presentation.
    """
    if not isinstance(text,str) or not text.strip():
        raise SkeletonValidationError("Model returned an empty screenplay")
    text=text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if "```" in text:
        raise SkeletonValidationError("Return plain screenplay text without Markdown fences")
    first = text.splitlines()[0]
    if not re.match(r"^(?:INT\.?|EXT\.?|INT\.?/EXT\.?|EXT\.?/INT\.?|I/E\.?)\s", first, re.I):
        raise SkeletonValidationError("The action draft must begin with a screenplay scene heading")
    # Remove only complete three-line areas. Embedded or padded fragments are
    # invalid new output even if their words resemble the marker.
    without_areas = re.sub(r"(?m)^" + re.escape(DIALOGUE_MARKER) + r"$", "", text)
    if re.search(r"INSERT\s+DIALOGUE\s+HERE", without_areas, re.I) or re.search(r"(?m)^\s*\*{3,}\s*$", without_areas):
        raise SkeletonValidationError("Dialogue areas must use exactly six asterisks, INSERT DIALOGUE HERE, and six asterisks on separate lines")
    if re.search(r"(?im)^\s*(?:Conversation objective|Notes|Commentary|Explanation|Analysis|Scene summary)\s*:", text):
        raise SkeletonValidationError("Keep conversation notes and model commentary outside the screenplay")
    if contains_formatted_dialogue(without_areas):
        raise SkeletonValidationError("The action writer must not generate character cues or spoken dialogue")
    if not any(line.strip() for line in without_areas.splitlines()[1:]):
        raise SkeletonValidationError("The action draft needs screenplay action beyond its heading")
    return RewriteResult(screenplay=text).screenplay


class LocalScreenplayWriter:
    """Ordinary text completion avoids the MLX structured-output limitation."""
    def __init__(self,model=None,host="http://127.0.0.1:11434",temperature=0.5):
        self.model=model or installed_gemma(host)
        self.temperature=temperature
        self.host=host.rstrip("/")
        self.last_context_usage=None
        self.last_generation_settings=None

    def generation_settings(self,target_words):
        """The exact request settings available for capture before inference."""
        return {"stream":False,"think":False,"keep_alive":0,
            "options":{"temperature":self.temperature,"num_ctx":local_context_tokens(),
                "num_predict":screenplay_output_tokens(target_words)}}

    def __call__(self,prompt,target_words):
        settings=self.generation_settings(target_words)
        self.last_generation_settings=settings
        output_tokens=settings["options"]["num_predict"]
        limit=settings["options"]["num_ctx"]
        plan=context_plan(prompt,context_tokens=limit,output_tokens=output_tokens)
        self.last_context_usage=plan
        require_local_headroom(self.host)
        payload={"model":self.model,"messages":[{"role":"user","content":prompt}],**settings}
        request=Request(self.host+"/api/chat",data=json.dumps(payload).encode(),
            headers={"Content-Type":"application/json"},method="POST")
        try:
            with urlopen(request,timeout=900) as response:
                data=read_json_bounded(response)
        except HTTPError as error:
            error.close()
            raise
        self.last_context_usage=observed_usage(plan,data)
        if not data.get("done") or data.get("done_reason")=="length":
            raise ValueError("Incomplete local screenplay; output limit reached")
        return validate_draft(normalize_generated_dialogue_markers(data["message"]["content"]))



class FrontierScreenplayWriter:
    """The same action-only contract through a single usage-guarded structured call."""
    def __init__(self, root, model, effort):
        import os
        from src.classification.budget import Budget, BudgetPause, PRODUCTION_WEEKLY_RESERVE
        if os.environ.get("WRITER_FRONTIER_ENABLED") != "1":
            raise BudgetPause("Frontier writing disabled. Enable the Writer worker before resuming.")
        self.root=root
        self.model=model
        self.effort=effort
        self.budget=Budget(root/"budget",max_calls=1,max_increase=100,weekly_reserve=PRODUCTION_WEEKLY_RESERVE)
        self.last_context_usage=None

    @staticmethod
    def prepare_prompt(prompt):
        return prompt+"\n\nTRANSPORT ONLY: Put the requested plain-text screenplay verbatim in the screenplay string of the required JSON response. Do not add commentary. Do not use tools, read files, or obtain external context."

    def generation_settings(self,target_words):
        from src.writer.context_budget import frontier_context_tokens
        return {"provider":"frontier","model":self.model,"reasoning_effort":self.effort,
                "context_limit_tokens":frontier_context_tokens(),
                "output_reserve_tokens":screenplay_output_tokens(target_words),
                "reasoning_reserve_tokens":4096,"response_schema":director_review_schema(RewriteResult)}

    def __call__(self,prompt,target_words):
        from src.classification.frontier import CodexFrontier
        settings=self.generation_settings(target_words)
        provider=CodexFrontier(self.root/"calls",self.model,self.effort,self.budget,
            context_limit_tokens=settings["context_limit_tokens"],
            output_reserve_tokens=settings["output_reserve_tokens"],
            reasoning_reserve_tokens=settings["reasoning_reserve_tokens"])
        try:
            answer=provider(prompt,settings["response_schema"])
        finally:
            self.last_context_usage=provider.last_context_usage
        return validate_draft(normalize_generated_dialogue_markers(RewriteResult.model_validate(answer).screenplay))
