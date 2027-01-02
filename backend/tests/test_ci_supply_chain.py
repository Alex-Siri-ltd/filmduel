"""Guard the CI supply-chain and secret-scoping contracts behind issues #795 and #1114.

Workflows hold deploy tokens, so every action they run must be pinned to an immutable
commit, the Railway CLI the deploy jobs execute must be checksum-verified before use,
and staging jobs that read staging credentials must declare the staging environment.
"""

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
STAGING_PIPELINE = WORKFLOWS / "staging-pipeline.yml"
PINNED_ACTION = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
STAGING_SECRETS = frozenset({
    "RAILWAY_STAGING_TOKEN",
    "SMOKE_USER_ID_STAGING",
    "SMOKE_SESSION_KEY_STAGING",
})


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _uses(workflow: dict) -> list[str]:
    """Every action or reusable workflow a workflow references, at job or step level."""
    jobs = workflow["jobs"].values()
    owners = [*jobs, *(step for job in jobs for step in job.get("steps", []))]
    return [owner["uses"] for owner in owners if "uses" in owner]


def _environment_name(job: dict) -> str | None:
    env = job.get("environment")
    if isinstance(env, dict):
        return env.get("name")
    return env if isinstance(env, str) else None


def _referenced_secrets(node: object) -> set[str]:
    if isinstance(node, str):
        return set(re.findall(r"\bsecrets\.([A-Z0-9_]+)\b", node))
    if isinstance(node, dict):
        return {secret for value in node.values() for secret in _referenced_secrets(value)}
    if isinstance(node, list):
        return {secret for item in node for secret in _referenced_secrets(item)}
    return set()


def test_every_action_is_sha_pinned():
    refs = [
        (path.name, ref)
        for path in sorted(WORKFLOWS.glob("*.y*ml"))
        for ref in _uses(_load(path))
    ]
    assert refs, "expected workflows to use actions"
    unpinned = [f"{name}: {ref}" for name, ref in refs if not PINNED_ACTION.match(ref)]
    assert not unpinned, f"actions not pinned to a full commit SHA: {unpinned}"


def test_railway_cli_is_verified_before_use():
    workflow = _load(STAGING_PIPELINE)
    assert re.fullmatch(r"[0-9a-f]{64}", workflow["env"]["RAILWAY_CLI_SHA256"])
    installs = {
        job_name: (job, step)
        for job_name, job in workflow["jobs"].items()
        for step in job.get("steps", [])
        if step.get("name") == "Install Railway CLI"
    }
    assert set(installs) == {"deploy-staging", "deploy-production"}
    for job_name, (job, step) in installs.items():
        overrides = {"RAILWAY_CLI_VERSION", "RAILWAY_CLI_SHA256"} & (
            set(job.get("env") or {}) | set(step.get("env") or {})
        )
        assert not overrides, f"{job_name} shadows the shared Railway CLI pin: {overrides}"
        lines = step["run"].splitlines()
        verify = next(
            (i for i, line in enumerate(lines)
             if "sha256sum -c" in line and "${RAILWAY_CLI_SHA256}" in line),
            None,
        )
        assert verify is not None, f"{job_name} installs Railway CLI without sha256sum -c"
        first_use = next(i for i, line in enumerate(lines) if "tar " in line)
        assert verify < first_use, f"{job_name} extracts Railway CLI before verifying it"


def test_staging_jobs_declare_staging_environment():
    staging_jobs = {
        (path.name, job_name): _environment_name(job)
        for path in sorted(WORKFLOWS.glob("*.y*ml"))
        for job_name, job in _load(path)["jobs"].items()
        if _referenced_secrets(job) & STAGING_SECRETS
    }
    assert set(staging_jobs) == {
        ("staging-pipeline.yml", "deploy-staging"),
        ("staging-pipeline.yml", "smoke-tests"),
    }
    for (workflow_name, job_name), env_name in staging_jobs.items():
        assert env_name == "staging", (
            f"{workflow_name}:{job_name} reads staging secrets without environment: staging (#1114)"
        )
