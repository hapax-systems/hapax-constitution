"""Pin who may start a privileged job and which token each job receives."""

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from scripts import sdlc_axiom_judge as judge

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


def test_only_the_merge_job_invokes_merge():
    jobs = workflow(GATE)["jobs"]
    assert [
        name
        for name, job in jobs.items()
        for step in job["steps"]
        if "gh pr merge" in step.get("run", "")
    ] == ["merge"]


def test_dependabot_merge_requires_minor_or_patch():
    metadata, merge, create, label = workflow(DEPENDABOT)["jobs"]["auto-merge"]["steps"]
    assert metadata["id"] == "metadata"
    assert metadata["uses"].startswith("dependabot/fetch-metadata@")
    assert merge["if"] == (
        "steps.metadata.outputs.update-type == 'version-update:semver-minor' || "
        "steps.metadata.outputs.update-type == 'version-update:semver-patch'"
    )
    for step in (create, label):
        assert step["if"] == "steps.metadata.outputs.update-type == 'version-update:semver-major'"
        assert "gh pr merge" not in step["run"]


def test_dependabot_merge_is_bound_to_the_classified_head():
    merge = workflow(DEPENDABOT)["jobs"]["auto-merge"]["steps"][1]
    assert merge["env"] == {
        "GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
        "GH_REPO": "${{ github.repository }}",
        "PR_NUMBER": "${{ github.event.pull_request.number }}",
        "PR_HEAD": "${{ github.event.pull_request.head.sha }}",
    }
    assert merge["run"] == 'gh pr merge "$PR_NUMBER" --auto --squash --match-head-commit "$PR_HEAD"'
    assert "continue-on-error" not in merge


@pytest.mark.parametrize(
    "path, content, verdict, label",
    [
        ("normal.yml", "key: true", "pass", "sdlc:ready-for-human"),
        ("axioms/registry.yaml", "axioms: []", "advisory", "axiom:precedent-review"),
        ("invalid.yml", "key: [", "block", "axiom:blocked"),
    ],
)
def test_judge_posts_verdict_and_label(tmp_path, monkeypatch, path, content, verdict, label):
    monkeypatch.chdir(tmp_path)
    candidate = tmp_path / path
    candidate.parent.mkdir(exist_ok=True)
    candidate.write_text(content)
    with (
        patch.object(judge, "fetch_pr_changed_files", return_value=[path]),
        patch.object(judge, "post_pr_comment") as comment,
        patch.object(judge, "add_pr_labels") as labels,
    ):
        result = judge.run_axiom_gate(17)
    assert result.overall == verdict
    comment.assert_called_once()
    number, body = comment.call_args.args
    assert number == 17
    assert f"Axiom Compliance Gate: {verdict.upper()}" in body
    labels.assert_called_once_with(17, label)
