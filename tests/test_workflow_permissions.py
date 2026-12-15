"""Pin who may start a privileged job and which token each job receives."""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
GATE = "sdlc-axiom-gate.yml"
DEPENDABOT = "dependabot-auto-merge.yml"
MERGE_PERMISSIONS = {"contents": "write", "pull-requests": "write"}


def workflow(name: str) -> dict:
    # Keep the Actions key "on" a string even under YAML 1.1.
    return yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


def test_axiom_gate_requires_a_trusted_approval_of_the_current_head():
    gate = workflow(GATE)
    assert gate["on"] == {"pull_request_review": {"types": ["submitted"]}}
    # Match the entire expression so a trailing OR cannot bypass any check.
    assert gate["jobs"]["axiom-gate"]["if"] == (
        "github.event.review.state == 'approved' && "
        """contains(fromJSON('["OWNER","MEMBER","COLLABORATOR"]'), """
        "github.event.review.author_association) && "
        "github.event.review.commit_id == github.event.pull_request.head.sha && "
        "startsWith(github.event.pull_request.head.ref, 'agent/') && "
        "contains(github.event.pull_request.labels.*.name, 'agent-authored')"
    )


def test_gate_runs_the_base_judge_on_the_reviewed_tree():
    steps = workflow(GATE)["jobs"]["axiom-gate"]["steps"]
    base, candidate = [
        s["with"] for s in steps if s.get("uses", "").startswith("actions/checkout@")
    ]
    assert base == {
        "ref": "${{ github.event.pull_request.base.sha }}",
        "persist-credentials": "false",
    }
    assert candidate == {
        "ref": "${{ github.event.pull_request.head.sha }}",
        "path": "candidate",
        "persist-credentials": "false",
    }
    judge = next(s for s in steps if s.get("id") == "gate")
    assert judge["working-directory"] == "candidate"
    assert "../.venv/bin/python -I ../scripts/sdlc_axiom_judge.py" in judge["run"]


def test_merge_matches_the_approved_commit():
    (step,) = workflow(GATE)["jobs"]["merge"]["steps"]
    assert step["env"]["REVIEWED_SHA"] == "${{ github.event.review.commit_id }}"
    assert '--match-head-commit "$REVIEWED_SHA"' in step["run"]


def test_dependabot_requires_the_pr_author():
    bot = workflow(DEPENDABOT)
    assert bot["on"] == "pull_request_target"
    assert (
        bot["jobs"]["auto-merge"]["if"]
        == "github.event.pull_request.user.login == 'dependabot[bot]'"
    )


@pytest.mark.parametrize("name", [GATE, DEPENDABOT])
def test_workflow_default_is_read_only(name):
    assert workflow(name)["permissions"] == {"contents": "read"}


def test_only_a_passing_gate_can_start_the_merge_job():
    jobs = workflow(GATE)["jobs"]
    assert set(jobs) == {"axiom-gate", "merge"}
    gate = jobs["axiom-gate"]
    assert gate["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert gate["outputs"]["overall"] == "${{ steps.gate.outputs.overall }}"
    merge = jobs["merge"]
    assert merge["needs"] == "axiom-gate"
    assert merge["if"] == "needs.axiom-gate.outputs.overall == 'pass'"
    assert merge["permissions"] == MERGE_PERMISSIONS
    assert all("uses" not in step for step in merge["steps"])


def test_dependabot_writes_are_confined_to_the_guarded_job():
    jobs = workflow(DEPENDABOT)["jobs"]
    assert set(jobs) == {"auto-merge"}
    assert jobs["auto-merge"]["permissions"] == MERGE_PERMISSIONS
    assert not any(
        step.get("uses", "").startswith("actions/checkout@") for step in jobs["auto-merge"]["steps"]
    )
