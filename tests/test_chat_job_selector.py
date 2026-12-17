"""Tests for selecting a saved job as chat context from the Chat screen."""
import asyncio

from textual.widgets import Input, Select

from jobhunt.app import JobHuntApp
from jobhunt.app.screens import chat as chat_module
from jobhunt.app.screens.chat import ChatScreen
from jobhunt.db import JobHuntDB
from jobhunt.models import Job


class EmptyResumeManager:
    """Resume manager stub with no resumes available."""

    def list_available_resumes(self):
        return []


async def _wait_for(predicate, attempts: int = 100) -> bool:
    for _ in range(attempts):
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


def _make_job(job_id: str, title: str, company: str) -> Job:
    return Job(
        id=job_id,
        title=title,
        company=company,
        description=f"{title} description",
        source="test",
    )


def test_chat_job_selector_loads_replaces_and_detaches_context(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_module, "ResumeManager", lambda: EmptyResumeManager())

    async def run():
        database = JobHuntDB(str(tmp_path / "jobs.db"))
        database.save_job(_make_job("job-1", "Backend Engineer", "Acme Corp"))
        database.save_job(_make_job("job-2", "Data Engineer", "Globex"))
        app = JobHuntApp()
        app.database = database
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#chat_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            assert isinstance(screen, ChatScreen)

            select = screen.query_one("#chat_job_select", Select)
            option_ids = {value for _, value in select._options}
            assert {"job-1", "job-2"} <= option_ids

            select.value = "job-1"
            assert await _wait_for(lambda: "Backend Engineer at Acme Corp" in screen.transcript)
            assert screen.query_one("#chat_input", Input).value == screen.JOB_CONTEXT_PROMPT
            assert "Backend Engineer description" in screen.messages[1]["content"]
            assert screen.messages[1]["role"] == "system"

            select = screen.query_one("#chat_job_select", Select)
            select.value = "job-2"
            assert await _wait_for(lambda: "Data Engineer at Globex" in screen.transcript)
            assert "Backend Engineer at Acme Corp" not in screen.transcript
            assert screen.transcript.count("Job context:") == 1
            job_messages = [
                message
                for message in screen.messages
                if message["role"] == "system" and "job posting" in message["content"]
            ]
            assert len(job_messages) == 1
            assert "Data Engineer" in job_messages[0]["content"]

            select = screen.query_one("#chat_job_select", Select)
            select.value = Select.NULL
            assert await _wait_for(lambda: "Job context:" not in screen.transcript)
            assert not any(
                message["role"] == "system" and "job posting" in message["content"]
                for message in screen.messages
            )

    asyncio.run(run())


def test_chat_job_selector_syncs_when_jobs_screen_hands_off(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_module, "ResumeManager", lambda: EmptyResumeManager())

    async def run():
        database = JobHuntDB(str(tmp_path / "jobs.db"))
        database.save_job(_make_job("job-1", "Backend Engineer", "Acme Corp"))
        app = JobHuntApp()
        app.database = database
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#chat_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            assert isinstance(screen, ChatScreen)

            screen.set_job_context(database.get_job("job-1"))
            await asyncio.sleep(0.05)
            select = screen.query_one("#chat_job_select", Select)
            assert select.value == "job-1"
            assert screen.transcript.count("Job context:") == 1

    asyncio.run(run())
