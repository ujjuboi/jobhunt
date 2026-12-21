"""
Tests for issue #42: resume context injection and Markdown-rendered agent
replies on the Chat screen.
"""
import asyncio

import pytest
from textual.widgets import RichLog, Select

from jobhunt.app import JobHuntApp
from jobhunt.app import components as components_module
from jobhunt.app.screens import chat as chat_module
from jobhunt.app.screens.chat import ChatScreen, build_resume_context
from jobhunt.db import JobHuntDB
from jobhunt.models import Profile as DBProfile
from jobhunt.resume.profile_parser import Profile, ResumeSection


class FakeResumeManager:
    """Resume manager stub exposing one parsed DOCX resume."""

    def __init__(self):
        self.loaded = []

    def list_available_resumes(self):
        return ["alice.docx"]

    def load_profile_from_docx(self, filename):
        self.loaded.append(filename)
        return Profile(
            name="Alice Example",
            email="alice@example.com",
            phone="123",
            summary="Backend engineer",
            skills=["Python", "SQL"],
            experience=[
                ResumeSection(
                    title="Senior Engineer",
                    content="Acme",
                    bullets=["Built APIs"],
                )
            ],
            education=[],
            certifications=[],
            projects=[],
        )


class FakeStreamAgent:
    def __init__(self, chunks):
        self.chunks = chunks

    def chat_stream(self, messages, model=None):
        yield from self.chunks


def _rendered_lines(chat_log: RichLog) -> str:
    return "\n".join(
        "".join(segment.text for segment in strip)
        for strip in chat_log.lines
    )


async def _wait_for(predicate, attempts: int = 100) -> bool:
    for _ in range(attempts):
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


def test_build_resume_context_handles_parsed_and_db_profiles():
    parsed = Profile(
        name="Alice",
        email="alice@example.com",
        summary="Backend",
        skills=["Python"],
        experience=[ResumeSection(title="Engineer", content="Acme", bullets=["Built X"])],
    )
    db_profile = DBProfile(
        name="Bob",
        summary="Frontend",
        skills=["TypeScript"],
        experience=[{"title": "Developer", "content": "Co", "bullets": ["Shipped Y"]}],
    )
    parsed_context = build_resume_context(parsed, source="alice.docx")
    assert "Alice" in parsed_context
    assert "alice@example.com" in parsed_context
    assert "Python" in parsed_context
    assert "Built X" in parsed_context
    assert "alice.docx" in parsed_context
    db_context = build_resume_context(db_profile)
    assert "Bob" in db_context
    assert "TypeScript" in db_context
    assert "Shipped Y" in db_context


def test_chat_selects_replaces_and_detaches_resume_context(tmp_path, monkeypatch):
    fake_manager = FakeResumeManager()
    monkeypatch.setattr(chat_module, "ResumeManager", lambda: fake_manager)

    async def run():
        app = JobHuntApp()
        app.database = JobHuntDB(str(tmp_path / "empty.db"))
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#chat_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            assert isinstance(screen, ChatScreen)

            select = screen.query_one("#chat_resume_select", Select)
            select.value = "alice.docx"
            assert await _wait_for(lambda: "Resume context:" in screen.transcript)
            assert fake_manager.loaded == ["alice.docx"]
            assert any(
                message["role"] == "system"
                and "Alice Example" in message["content"]
                and "Python" in message["content"]
                for message in screen.messages
            )
            rendered = _rendered_lines(screen.query_one("#chat_messages", RichLog))
            assert "Resume context:" in rendered
            assert "Alice Example" in rendered

            # Blank selection detaches the resume context.
            select.value = Select.NULL
            assert await _wait_for(lambda: "Resume context:" not in screen.transcript)
            assert not any(
                "Alice Example" in message["content"]
                for message in screen.messages
            )

    asyncio.run(run())


def test_chat_falls_back_to_database_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_module, "ResumeManager", lambda: FakeResumeManager())

    async def run():
        database = JobHuntDB(str(tmp_path / "profile.db"))
        database.save_profile(
            DBProfile(
                name="Saved User",
                summary="Data engineer",
                skills=["Go", "SQL"],
            )
        )
        app = JobHuntApp()
        app.database = database
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#chat_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            assert isinstance(screen, ChatScreen)
            assert any(
                message["role"] == "system"
                and "Saved User" in message["content"]
                and "Go" in message["content"]
                for message in screen.messages
            )
            assert "Resume context: Saved User (saved profile)" in screen.transcript

    asyncio.run(run())


def test_chat_renders_agent_markdown(tmp_path, monkeypatch):
    class EmptyResumeManager:
        def list_available_resumes(self):
            return []

    monkeypatch.setattr(chat_module, "ResumeManager", lambda: EmptyResumeManager())
    fake_agent = FakeStreamAgent(("**bold**", " and `code`\n\n- item one"))
    monkeypatch.setattr(
        components_module, "JobHuntAgent", lambda database=None: fake_agent
    )

    async def run():
        app = JobHuntApp()
        app.database = JobHuntDB(str(tmp_path / "empty.db"))
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#chat_btn")
            await asyncio.sleep(0.1)
            await pilot.click("#chat_input")
            await pilot.press("h", "i")
            await pilot.press("enter")
            screen = app.screen
            assert await _wait_for(lambda: "item one" in screen.transcript)
            await asyncio.sleep(0.1)
            chat_log = screen.query_one("#chat_messages", RichLog)
            rendered = _rendered_lines(chat_log)
            assert "bold" in rendered
            assert "code" in rendered
            assert "item one" in rendered
            assert "**" not in rendered
            assert "`" not in rendered

            bold_segments = [
                segment
                for strip in chat_log.lines
                for segment in strip
                if "bold" in segment.text
            ]
            assert any(
                segment.style is not None and segment.style.bold
                for segment in bold_segments
            )

    asyncio.run(run())
