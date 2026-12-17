"""
Tests for the chat context character limits: generous defaults, TOML config
overrides, fallback for invalid values, and line-boundary truncation of long
resumes and job descriptions.
"""
import pytest

from jobhunt.app.screens.chat import build_job_context, build_resume_context
from jobhunt.config.user_config import (
    get_default_user_config,
    get_user_config,
    load_user_config,
    save_user_config,
)
from jobhunt.models import Job
from jobhunt.resume.profile_parser import Profile


@pytest.fixture(autouse=True)
def _clear_config_cache():
    get_user_config.cache_clear()
    yield
    get_user_config.cache_clear()


def _make_job(description: str) -> Job:
    """Build a minimal job carrying the given description.

    Args:
        description: The job description text.

    Returns:
        A ``Job`` with the required fields filled in.
    """
    return Job(
        id="job-1",
        title="Backend Engineer",
        company="Acme",
        description=description,
        source="greenhouse",
    )


def _line_corpus(prefix: str, count: int) -> str:
    """Build a multi-line text of ``count`` distinct lines.

    Args:
        prefix: The line prefix (each line gets a unique index suffix).
        count: The number of lines to generate.

    Returns:
        The lines joined with newlines.
    """
    return "\n".join(
        f"{prefix} {index}: " + "requirement detail " * 4 for index in range(count)
    )


def test_default_context_limits_cover_full_resumes_and_jobs():
    config = get_default_user_config()
    assert config.context.max_job_context_chars == 16_000
    assert config.context.max_resume_context_chars == 32_000


def _parse_omission_marker(context: str, label: str) -> tuple[int, int]:
    """Extract the omitted/total character counts from a truncation marker.

    Args:
        context: The truncated context containing the marker.
        label: The marker label (``"description"`` or ``"resume context"``).

    Returns:
        The ``(omitted, total)`` character counts as integers.
    """
    tail = context.split(f"\n… ({label} truncated: ", 1)[1]
    omitted_text, rest = tail.split(" of ", 1)
    total_text, _ = rest.split(" characters omitted)", 1)
    return int(omitted_text.replace(",", "")), int(total_text.replace(",", ""))


def test_build_job_context_truncates_at_line_boundary():
    lines = _line_corpus("Requirement", 200).splitlines()
    description = "\n".join(lines)
    job_entry = _make_job(description)

    context = build_job_context(job_entry, max_chars=1000)

    assert "description truncated:" in context
    head = context.split("\n… (description truncated:")[0]
    retained = [line for line in head.splitlines() if line.startswith("Requirement ")]
    assert retained
    # The retained description is exactly the leading whole lines of the
    # original (never a sliced line), and the first dropped line does not
    # fit within the limit.
    assert retained == lines[: len(retained)]
    kept_description = "\n".join(retained)
    assert len(kept_description) <= 1000
    # The first dropped line does not fit within the limit (equality is the
    # boundary case where the line ends exactly at the cap).
    assert len(kept_description) + 1 + len(lines[len(retained)]) >= 1000
    omitted, total = _parse_omission_marker(context, "description")
    assert omitted == len(description) - len(kept_description)
    assert total == len(description)


def test_build_job_context_keeps_short_description_intact():
    description = "Build APIs with Python.\nOwn the service lifecycle."
    job_entry = _make_job(description)

    context = build_job_context(job_entry, max_chars=16_000)

    assert "truncated" not in context
    assert description in context


def test_build_resume_context_truncates_long_profile_at_line_boundary():
    summary_lines = _line_corpus("Accomplishment", 300).splitlines()
    profile = Profile(
        name="Alice Example",
        summary="\n".join(summary_lines),
        skills=["Python"],
    )

    context = build_resume_context(profile, max_chars=800)
    untruncated = build_resume_context(profile, max_chars=10**9)

    assert "resume context truncated:" in context
    head = context.split("\n… (resume context truncated:")[0]
    retained = [line for line in head.splitlines() if line.startswith("Accomplishment ")]
    assert retained
    # The retained summary is exactly the leading whole lines of the original
    # (never a sliced line), and the identity/contact lines survive.
    assert retained == summary_lines[: len(retained)]
    assert "Alice Example" in context
    # The marker accounts for every dropped character of the full context.
    omitted, total = _parse_omission_marker(context, "resume context")
    assert omitted == len(untruncated) - len(head)
    assert total == len(untruncated)


def test_job_context_limit_comes_from_user_config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    config = get_default_user_config()
    config.context.max_job_context_chars = 500
    save_user_config(config, str(path))
    monkeypatch.setenv("JOBHUNT_CONFIG", str(path))
    get_user_config.cache_clear()

    job_entry = _make_job(_line_corpus("Requirement", 200))
    context = build_job_context(job_entry)

    assert "description truncated:" in context
    head = context.split("\n… (description truncated:")[0]
    description_head = head.split("Description:\n", 1)[1]
    assert len(description_head) <= 500


def test_nonpositive_context_limits_fall_back_to_defaults(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        "[context]\n"
        "max_job_context_chars = 0\n"
        "max_resume_context_chars = -5\n"
    )

    config = load_user_config(str(path))

    defaults = get_default_user_config()
    assert config.context.max_job_context_chars == defaults.context.max_job_context_chars
    assert (
        config.context.max_resume_context_chars
        == defaults.context.max_resume_context_chars
    )
