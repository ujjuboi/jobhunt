"""
Tests for the resume screen functionality
"""
import asyncio
from types import SimpleNamespace

import pytest
from unittest.mock import Mock, patch

from jobhunt.app import JobHuntApp
from jobhunt.app.components import ScrollableTextWindow, StatusText
from jobhunt.app.screens.jobs import JobsScreen
from jobhunt.app.screens.resume import ResumeScreen
from jobhunt.db import JobHuntDB
from jobhunt.models import Job
from jobhunt.resume.profile_parser import Profile


def test_resume_screen_instantiation():
    screen = ResumeScreen()
    assert screen is not None
    assert screen.screen_name == "resume"


def test_resume_screen_with_db():
    screen = ResumeScreen(database=None)
    assert screen.database is None
    assert screen.resume_manager is None
    assert screen._agent is None


def test_resume_screen_get_content():
    screen = ResumeScreen()
    content = screen._get_content()
    assert content is not None


def test_resume_screen_profile_auto_save():
    """Test that profile is auto-saved to database when loaded."""
    # Create mock resume manager
    mock_resume_manager = Mock()
    mock_profile = Profile(
        name="Test User",
        email="test@test.com",
        phone="123-456-7890",
        summary="Test summary",
        skills=["Python", "JavaScript"],
        experience=[],
        education=[],
        certifications=[],
        projects=[]
    )
    mock_resume_manager.load_profile_from_docx.return_value = mock_profile
    
    # Create mock database
    mock_database = Mock()
    
    # Create screen with mock database and resume manager
    screen = ResumeScreen(database=mock_database)
    screen.resume_manager = mock_resume_manager
    
    # Test profile auto-save
    with patch.object(screen, 'query_one') as mock_query:
        screen._update_resume_preview("test_resume.docx")
        
        # Verify database save was called
        mock_database.save_profile.assert_called_once()
        
        # Verify status was updated
        mock_query.assert_any_call("#resume_status", StatusText)


def test_resume_screen_profile_auto_save_no_db():
    """Test that profile auto-save doesn't fail when database is None."""
    screen = ResumeScreen(database=None)
    
    # Should not raise any exceptions even when db is None
    with patch.object(screen, 'query_one') as mock_query:
        # Mock the resume manager to avoid actual file loading 
        with patch('jobhunt.app.screens.resume.ResumeManager') as mock_manager_class:
            mock_manager = Mock()
            mock_manager_class.return_value = mock_manager
            mock_profile = Profile(
                name="Test User",
                email="test@test.com",
                phone="123-456-7890",
                summary="Test summary",
                skills=["Python", "JavaScript"],
                experience=[],
                education=[],
                certifications=[],
                projects=[]
            )
            mock_manager.load_profile_from_docx.return_value = mock_profile
            screen.resume_manager = mock_manager
            
            screen._update_resume_preview("test_resume.docx")
            
            # Should not call save_profile when db is None
            mock_manager.save_profile.assert_not_called()


def _seed_job(database: JobHuntDB, job_id: str, favourite: bool = False) -> None:
    """Insert one job, optionally favourited.

    Args:
        database: The database to write to.
        job_id: The id of the job to insert.
        favourite: Whether to mark the job as a favourite.
    """
    database.save_job(Job(
        id=job_id,
        title="Engineer",
        company="Acme",
        location="Remote",
        description="Do the thing",
        url=f"https://example.com/jobs/{job_id}",
        source="test",
    ))
    if favourite:
        database.set_favourite(job_id, True)


async def _wait_until(predicate, attempts: int = 100) -> bool:
    """Poll ``predicate`` until it is true or the attempts run out.

    Args:
        predicate: Zero-argument callable polled between sleeps.
        attempts: How many 50ms polls to try.

    Returns:
        Whether the predicate became true in time.
    """
    for _ in range(attempts):
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


def test_generate_without_favourites_offers_the_jobs_screen(tmp_path):
    """Without a preselected job or favourites, Generate explains the empty
    state and offers a button that switches to the Jobs screen."""

    async def run():
        app = JobHuntApp()
        database = JobHuntDB(str(tmp_path / "jobs.db"))
        _seed_job(database, "job-001", favourite=False)
        app.database = database
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#resume_btn")
            screen = pilot.app.screen
            assert isinstance(screen, ResumeScreen)
            screen.resume_manager = Mock()
            screen._selected_resume = "resume.docx"
            app.selected_job_id = None

            screen._generate_tailored_resume()
            await asyncio.sleep(0.1)

            status = str(screen.query_one("#resume_status", StatusText).content)
            assert "No favourited jobs" in status
            # The picker stays hidden and the go-to-jobs button appears.
            assert screen.query_one("#favourite_job_picker").display is False
            assert screen.query_one("#go_to_jobs_btn").display is True
            # No worker was started.
            assert not screen._is_busy("resume")

            await pilot.click("#go_to_jobs_btn")
            assert await _wait_until(lambda: isinstance(pilot.app.screen, JobsScreen))

    asyncio.run(run())


def test_generate_opens_the_favourites_picker_and_generates(tmp_path):
    """With favourites but no preselection, Generate opens the picker and
    the chosen job drives the generation."""

    async def run():
        app = JobHuntApp()
        database = JobHuntDB(str(tmp_path / "jobs.db"))
        _seed_job(database, "job-001", favourite=True)
        app.database = database
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#resume_btn")
            screen = pilot.app.screen
            assert isinstance(screen, ResumeScreen)
            screen.resume_manager = Mock()
            screen.resume_manager.load_profile_from_docx.return_value = Mock()
            screen.resume_manager.generate_tailored_resume.return_value = SimpleNamespace(
                summary="Summary",
                updated_skills=["Python"],
                tailored_sections={"experience": ["Bullet"]},
            )
            screen._selected_resume = "resume.docx"
            app.selected_job_id = None

            screen._generate_tailored_resume()
            await asyncio.sleep(0.1)

            # The picker is shown with the favourited job as an option.
            picker = screen.query_one("#favourite_job_picker")
            assert picker.display is True
            select = screen.query_one("#favourite_job_select")
            # ``_options`` holds ``(label, value)`` pairs plus a blank
            # placeholder; Textual 8.x has no public options accessor.
            assert [
                value
                for _label, value in select._options
                if isinstance(value, str)
            ] == ["job-001"]
            assert not screen.resume_manager.generate_tailored_resume.called

            # Choosing the job continues with generation.
            select.value = "job-001"
            await pilot.click("#use_favourite_job_btn")
            assert await _wait_until(lambda: not screen._is_busy("resume"))
            assert await _wait_until(
                lambda: "✓ Tailored resume generated"
                in str(screen.query_one("#resume_status", StatusText).content)
            )
            assert screen.resume_manager.generate_tailored_resume.called
            assert screen._selected_job_id == "job-001"
            # The picker is hidden once a job was resolved.
            assert picker.display is False

    asyncio.run(run())


def test_generate_uses_a_preselected_job_without_the_picker(tmp_path):
    """A job preselected on the Jobs screen keeps the existing quick path:
    no picker, generation starts right away."""

    async def run():
        app = JobHuntApp()
        database = JobHuntDB(str(tmp_path / "jobs.db"))
        _seed_job(database, "job-001", favourite=False)
        app.database = database
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#resume_btn")
            screen = pilot.app.screen
            assert isinstance(screen, ResumeScreen)
            screen.resume_manager = Mock()
            screen.resume_manager.load_profile_from_docx.return_value = Mock()
            screen.resume_manager.generate_tailored_resume.return_value = SimpleNamespace(
                summary="Summary",
                updated_skills=[],
                tailored_sections={},
            )
            screen._selected_resume = "resume.docx"
            app.selected_job_id = "job-001"

            screen._generate_tailored_resume()
            assert await _wait_until(lambda: not screen._is_busy("resume"))
            assert await _wait_until(
                lambda: "✓ Tailored resume generated"
                in str(screen.query_one("#resume_status", StatusText).content)
            )
            # The picker never appeared and the quick path was used.
            assert screen.query_one("#favourite_job_picker").display is False
            assert screen.query_one("#go_to_jobs_btn").display is False
            call_args = screen.resume_manager.generate_tailored_resume.call_args
            assert "Do the thing" in call_args.args[1]

    asyncio.run(run())


def test_resume_preview_keeps_scrollable_viewport():
    """The resume preview must stay a usable, scrollable viewport on short terminals.

    Regression test for issue #6: the preview is a ``1fr`` TextArea inside a
    clipping container, so the fixed-height chrome above it (title, label,
    Select, status, button row) can squeeze the preview to zero rows on a short
    terminal, leaving scrolling with nowhere to go.
    """

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(120, 20)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#resume_btn")
            await asyncio.sleep(0.1)

            preview = app.screen.query_one("#resume_preview", ScrollableTextWindow)
            preview.text = "\n".join(f"Line {i}: resume content" for i in range(200))
            await asyncio.sleep(0.1)

            assert preview.max_scroll_y > 0
            # ``region`` is the allocated box (see the ``min-height: 5`` rule in
            # app.tcss), which must keep enough rows for the TextArea to scroll.
            assert preview.region.height >= 5

            preview.focus()
            await asyncio.sleep(0.1)
            await pilot.press("pagedown")
            await asyncio.sleep(0.1)
            assert preview.scroll_offset.y > 0

    asyncio.run(run())
