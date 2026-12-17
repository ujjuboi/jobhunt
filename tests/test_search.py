"""
Test cases for the search screen (config-driven browse + local filtering).

The screen fetches jobs from every configured source on mount/refresh and
then narrows the result list as the user types. Greenhouse/Lever/Ashby are
company-only boards; only Indeed/LinkedIn provide a site-wide search.
"""
import asyncio

import pytest
from unittest.mock import Mock, patch

from jobhunt.app import JobHuntApp
from jobhunt.app.screens.search import SearchScreen


def _make_job(title, company, job_id=None, location=None, source=None):
    """Build a lightweight job stand-in (Mock is enough for the screen logic)."""
    job = Mock()
    job.title = title
    job.company = company
    job.location = location
    job.description = ""
    job.tags = []
    job.id = job_id or f"{title}-{company}"
    job.source = source or "indeed"
    return job


def _make_config(sources, companies=None):
    """Build a mocked UserConfig with iterable per-source company lookups."""
    mock_config = Mock()
    mock_config.sources.enabled = list(sources)
    mock_config.sources.companies = dict(companies or {})
    mock_config.companies_for = Mock(
        side_effect=lambda source: list((companies or {}).get(source, []))
    )
    return mock_config


def test_browse_no_enabled_sources_returns_empty():
    """Test browse when no sources are enabled."""
    mock_config = _make_config([])

    with patch('jobhunt.app.screens.search.get_user_config', return_value=mock_config):
        screen = SearchScreen()
        jobs = screen._browse()
        assert jobs == []
        assert screen.search_notes == []


def test_browse_keyword_source_uses_board_search():
    """Indeed/LinkedIn are browsed with a full board search (no company)."""
    mock_config = _make_config(["indeed"])

    mock_agent = Mock()
    mock_agent.run_tool.return_value = [_make_job("Software Engineer", "Test Corp")]

    with patch('jobhunt.app.screens.search.get_user_config', return_value=mock_config):
        screen = SearchScreen()
        screen.agent = mock_agent

        jobs = screen._browse()

        mock_agent.run_tool.assert_called_once_with(
            "search_jobs",
            query="",
            source="indeed",
            company="",
            limit=50,
            raise_errors=True
        )
        assert len(jobs) == 1


def test_browse_company_only_boards_fetch_each_slug():
    """Greenhouse/Lever/Ashby fetch every configured company slug."""
    mock_config = _make_config(
        ["greenhouse"],
        companies={"greenhouse": ["gitlab", "stripe"]},
    )

    mock_agent = Mock()
    mock_agent.run_tool.side_effect = [
        [_make_job("Backend Engineer", "gitlab", source="greenhouse")],
        [_make_job("Staff Engineer", "stripe", source="greenhouse")],
    ]

    with patch('jobhunt.app.screens.search.get_user_config', return_value=mock_config):
        screen = SearchScreen()
        screen.agent = mock_agent

        jobs = screen._browse()

        assert mock_agent.run_tool.call_count == 2
        mock_agent.run_tool.assert_any_call(
            "search_jobs", query="", source="greenhouse", company="gitlab",
            limit=50, raise_errors=True
        )
        mock_agent.run_tool.assert_any_call(
            "search_jobs", query="", source="greenhouse", company="stripe",
            limit=50, raise_errors=True
        )
        assert len(jobs) == 2


def test_browse_company_only_without_companies_notes_them():
    """A company-only source with no configured slugs records a note."""
    mock_config = _make_config(["greenhouse"])

    mock_agent = Mock()

    with patch('jobhunt.app.screens.search.get_user_config', return_value=mock_config):
        screen = SearchScreen()
        screen.agent = mock_agent

        jobs = screen._browse()

        assert jobs == []
        assert not mock_agent.run_tool.called
        assert len(screen.search_notes) == 1
        assert "greenhouse" in screen.search_notes[0]
        assert "no companies configured" in screen.search_notes[0]


def test_browse_surface_source_failures():
    """A failing source/slug is recorded as a note; other results survive."""
    mock_config = _make_config(
        ["greenhouse", "indeed"],
        companies={"greenhouse": ["gitlab"]},
    )

    mock_agent = Mock()
    ok = _make_job("Backend Engineer", "gitlab", source="greenhouse")
    mock_agent.run_tool.side_effect = [[ok], Exception("404 Not Found")]

    with patch('jobhunt.app.screens.search.get_user_config', return_value=mock_config):
        screen = SearchScreen()
        screen.agent = mock_agent

        jobs = screen._browse()

        assert len(jobs) == 1
        assert any("404" in note for note in screen.search_notes)


def test_browse_dedupes_across_sources_by_title_company():
    """Duplicate (title, company) pairs are dropped across sources."""
    mock_config = _make_config(["indeed", "linkedin"])

    j1 = _make_job("Software Engineer", "Acme", job_id="a", source="indeed")
    j2 = _make_job("Software Engineer", "Acme", job_id="b", source="linkedin")
    j3 = _make_job("Product Manager", "Acme", job_id="c", source="indeed")

    mock_agent = Mock()
    mock_agent.run_tool.side_effect = [[j1, j3], [j2]]

    with patch('jobhunt.app.screens.search.get_user_config', return_value=mock_config):
        screen = SearchScreen()
        screen.agent = mock_agent

        jobs = screen._browse()

        assert len(jobs) == 2


def test_dedupe_empty_title_falls_back_to_id():
    """Jobs with empty title/company are deduplicated by job.id."""
    screen = SearchScreen()

    j1 = _make_job("", "", job_id="job-1")
    j2 = _make_job("", "", job_id="job-2")
    j3 = _make_job("", "", job_id="job-1")

    jobs = screen._dedupe([j1, j3, j2])

    assert {j.id for j in jobs} == {"job-1", "job-2"}


def test_filter_matches_against_job_fields():
    """Local filtering matches title/company/location/description/tags."""
    screen = SearchScreen()

    j1 = _make_job("Backend Engineer", "gitlab", location="Remote")
    j2 = _make_job("Recruiter", "gitlab")
    j2.tags = ["talent"]

    assert screen._filter([j1, j2], "engineer") == [j1]
    assert screen._filter([j1, j2], "gitlab") == [j1, j2]
    assert screen._filter([j1, j2], "talent") == [j2]


def test_render_filters_and_sets_status(monkeypatch):
    """Typing a query narrows the results and reports the count."""
    mock_config = _make_config(["indeed"])
    screen = SearchScreen()
    screen.status = None

    all_jobs = [_make_job("Backend Engineer", "gitlab"), _make_job("Recruiter", "gitlab")]
    screen.all_jobs = all_jobs

    with patch('jobhunt.app.screens.search.get_user_config', return_value=mock_config):
        monkeypatch.setattr(screen, "_set_status", lambda msg: setattr(screen, "status", msg))
        fake_table = _FakeTable()
        monkeypatch.setattr(screen, "query_one", lambda *a, **k: fake_table)
        screen._render_results("engineer")
        assert "narrowed" in (screen.status or "").lower()
        assert fake_table.keys == ["Backend Engineer-gitlab"]

        screen._render_results("")
        assert "2 jobs found" in screen.status
        assert len(fake_table.keys) == 2


def test_filter_by_location_narrows_results():
    """The location predicate is independent of the keyword query."""
    screen = SearchScreen()

    j1 = _make_job("Backend Engineer", "gitlab", location="San Francisco, CA")
    j2 = _make_job("Software Engineer", "acme", location="New York, NY")
    j3 = _make_job("Recruiter", "acme", location="Remote")

    assert screen._filter([j1, j2, j3], "engineer", "new york") == [j2]
    assert screen._filter([j1, j2, j3], "", "remote") == [j3]
    assert screen._filter([j1, j2, j3], "engineer", "") == [j1, j2]


def test_render_with_location_filter_sets_status(monkeypatch):
    """A location-only filter narrows the table and reports the count."""
    screen = SearchScreen()
    screen.status = None
    screen.all_jobs = [
        _make_job("Backend Engineer", "gitlab", job_id="a", location="Remote"),
        _make_job("Software Engineer", "acme", job_id="b", location="Berlin"),
    ]
    fake_table = _FakeTable()
    monkeypatch.setattr(screen, "_set_status", lambda msg: setattr(screen, "status", msg))
    monkeypatch.setattr(screen, "query_one", lambda *a, **k: fake_table)

    screen._render_results("", "berlin")

    assert fake_table.keys == ["b"]
    assert "narrowed" in screen.status.lower()
    assert "1 of 2" in screen.status


def test_selected_row_hands_off_to_jobs_screen(monkeypatch):
    """Enter on a selected result opens it on the Jobs screen."""
    screen = SearchScreen()
    switched = []
    mock_app = Mock()
    mock_app.switch_screen = lambda name: switched.append(name)
    monkeypatch.setattr(type(screen), "app", property(lambda self: mock_app))

    event = Mock()
    event.cell_key.row_key.value = "job-42"
    screen.on_data_table_cell_selected(event)

    assert mock_app.selected_job_id == "job-42"
    assert mock_app.pending_open_job_id == "job-42"
    assert switched == ["jobs"]


class _FakeTable:
    def __init__(self):
        self.keys = []

    def clear(self, columns=False):
        self.keys = []

    def add_column(self, *args, **kwargs):
        pass

    def add_row(self, *args, key=None, **kwargs):
        self.keys.append(key)

def test_browse_uses_query_and_location_filters():
    """Refreshing with inputs sends the query to sources and filters results."""
    mock_config = _make_config(["indeed"])

    match = _make_job("Backend Engineer", "Acme", location="Remote")
    wrong_location = _make_job("Backend Engineer", "Acme", location="New York")
    wrong_query = _make_job("Recruiter", "Acme", location="Remote")

    mock_agent = Mock()
    mock_agent.run_tool.return_value = [match, wrong_location, wrong_query]

    with patch('jobhunt.app.screens.search.get_user_config', return_value=mock_config):
        screen = SearchScreen()
        screen.agent = mock_agent

        jobs = screen._browse("engineer", "remote")

        mock_agent.run_tool.assert_called_once_with(
            "search_jobs",
            query="engineer",
            source="indeed",
            company="",
            limit=50,
            raise_errors=True
        )
        assert jobs == [match]


def _stub_mount(screen):
    """Prepare ``screen`` for a headless ``on_mount()`` call.

    Returns:
        A ``(statuses, started)`` pair recording status messages and the
        worker groups started by the mount.
    """
    statuses: list[str] = []
    started: list[str] = []
    screen._apply_default_filters = lambda: None
    screen._set_status = statuses.append
    screen._set_loading = lambda loading: None
    screen._async_browse = lambda *args, **kwargs: None

    def fake_run_worker(coro, group, loading_message=None):
        started.append(group)

    screen._run_worker = fake_run_worker
    return statuses, started


def test_on_mount_browses_board_only_sources():
    """Board-only configs (Greenhouse/Lever/Ashby) browse on mount.

    Regression test: the mount gate used to refuse to browse unless Indeed
    or LinkedIn was enabled, leaving board-only configurations with a
    useless "Search requires Indeed or LinkedIn" message.
    """
    mock_config = _make_config(
        ["greenhouse"], companies={"greenhouse": ["stripe"]}
    )
    screen = SearchScreen()
    statuses, started = _stub_mount(screen)

    with patch('jobhunt.app.screens.search.get_user_config', return_value=mock_config):
        screen.on_mount()

    assert started == ["search"]
    assert "Searching configured sources" in statuses[-1]


def test_on_mount_reports_when_no_sources_are_enabled():
    """Without any enabled source the screen explains what to do."""
    mock_config = _make_config([])
    screen = SearchScreen()
    statuses, started = _stub_mount(screen)

    with patch('jobhunt.app.screens.search.get_user_config', return_value=mock_config):
        screen.on_mount()

    assert started == []
    assert "No sources enabled" in statuses[-1]


def test_search_tab_is_shown_for_board_only_config(tmp_path, monkeypatch):
    """The Search tab is present even when only board sources are enabled."""
    from jobhunt.config.user_config import (
        get_default_user_config,
        get_user_config,
        save_user_config,
    )

    config = get_default_user_config()
    config.sources.enabled = ["greenhouse"]
    config.sources.companies = {"greenhouse": ["stripe"]}
    path = tmp_path / "config.toml"
    save_user_config(config, str(path))
    monkeypatch.setenv("JOBHUNT_CONFIG", str(path))
    get_user_config.cache_clear()

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            nav = app.screen.query_one("#nav_bar")
            assert nav.query_one("#search_btn") is not None

    try:
        asyncio.run(run())
    finally:
        get_user_config.cache_clear()
