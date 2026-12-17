"""
Settings screen / Config UI tests: mount, populate from config, save.
oMLX settings, config I/O, and the model catalog are stubbed so these run
offline.
"""
import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

from textual.widgets import SelectionList, Select

from jobhunt.app import JobHuntApp
from jobhunt.app.screens import settings as settings_module
from jobhunt.config.user_config import UserConfig, get_default_user_config
from jobhunt.llm import DEFAULT_CHAT_MODEL, DEFAULT_EMBEDDING_MODEL

#: Default model catalog used by :func:`_stub_deps` unless a test overrides it.
DEFAULT_CATALOG = [DEFAULT_CHAT_MODEL, DEFAULT_EMBEDDING_MODEL, "qwen3-32b"]


def _stub_deps(monkeypatch, catalog=None, config=None):
    """Stub every external dependency of the settings screen (all offline).

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        catalog: The model ids ``list_available_models`` returns, or an
            exception instance for it to raise (simulating an unreachable
            oMLX server). Defaults to :data:`DEFAULT_CATALOG`.
        config: The user config ``load_user_config`` returns; defaults to a
            fresh builtin default config.

    Returns:
        A dict that captures the config passed to ``save_user_config``.
    """
    captured = {}

    def fake_load(path=None):
        return config if config is not None else get_default_user_config()

    def fake_save(config, path=None):
        captured["config"] = config
        return path or "/tmp/config.toml"

    def fake_list_models():
        if isinstance(catalog, Exception):
            raise catalog
        return list(DEFAULT_CATALOG if catalog is None else catalog)

    monkeypatch.setattr(settings_module, "get_omlx_settings",
                        lambda: SimpleNamespace(base_url="http://omlx/v1", api_key="k"))
    monkeypatch.setattr(settings_module, "load_user_config", fake_load)
    monkeypatch.setattr(settings_module, "save_user_config", fake_save)
    monkeypatch.setattr(settings_module, "list_available_models", fake_list_models)
    return captured


async def _wait_for(predicate, timeout=3.0):
    """Poll a UI predicate until it holds, so assertions do not race workers.

    Args:
        predicate: A zero-argument callable returning the condition to await.
        timeout: Maximum number of seconds to keep polling.

    Returns:
        True if the predicate held before the timeout expired, else False.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return bool(predicate())


def test_settings_screen_mounts_and_populates(monkeypatch):
    _stub_deps(monkeypatch)

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            from jobhunt.app.screens.settings import SettingsScreen
            assert isinstance(app.screen, SettingsScreen)
            assert app.screen.query_one("#base_url").content == "Base URL: http://omlx/v1"
            # Default sources are checked in the multi-select.
            selected = app.screen.query_one("#sources_select", SelectionList).selected
            assert {"greenhouse", "lever", "ashby"} <= set(selected)
            # The saved chat model is preselected once the catalog loads.
            status = app.screen.query_one("#settings_status")
            assert await _wait_for(lambda: "Loaded" in str(status.content))
            assert app.screen.query_one("#model_select", Select).value == DEFAULT_CHAT_MODEL
            assert (
                app.screen.query_one("#embedding_model_select", Select).value
                == DEFAULT_EMBEDDING_MODEL
            )

    asyncio.run(run())


def test_settings_saves_user_config(monkeypatch):
    captured = _stub_deps(monkeypatch)
    monkeypatch.setattr(
        "jobhunt.sources.linkedin.LinkedInAdapter",
        lambda: SimpleNamespace(session_file=None),
    )

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            sources = app.screen.query_one("#sources_select", SelectionList)
            sources.deselect("lever")
            sources.deselect("ashby")
            sources.select("linkedin")
            # The revealed LinkedIn block shifts the button row; let the
            # layout settle before clicking.
            await pilot.pause()
            await pilot.click("#save_config_btn")
            await asyncio.sleep(0.1)

    asyncio.run(run())

    saved_config = captured["config"]
    assert saved_config.sources.enabled == ["greenhouse", "linkedin"]


def test_linkedin_block_toggles_with_sources(monkeypatch):
    _stub_deps(monkeypatch)
    monkeypatch.setattr(
        "jobhunt.sources.linkedin.LinkedInAdapter",
        lambda: SimpleNamespace(session_file=None),
    )

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            # Default sources (greenhouse, lever, ashby) keep the block hidden.
            assert screen.query_one("#linkedin_block").display is False
            # Checking linkedin reveals the block.
            sources = screen.query_one("#sources_select", SelectionList)
            sources.select("linkedin")
            assert await _wait_for(
                lambda: screen.query_one("#linkedin_block").display is True
            )
            # Unchecking it hides the block again.
            sources.deselect("linkedin")
            assert await _wait_for(
                lambda: screen.query_one("#linkedin_block").display is False
            )

    asyncio.run(run())


def test_linkedin_login_button_flows(monkeypatch):
    _stub_deps(monkeypatch)
    calls = {}

    class FakeLinkedInAdapter:
        def __init__(self, session_file=None):
            self.session_file = session_file

        def login(self):
            calls["logged_in"] = True
            return True

    monkeypatch.setattr("jobhunt.sources.linkedin.LinkedInAdapter", FakeLinkedInAdapter)

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            screen.query_one("#sources_select", SelectionList).select("linkedin")
            assert await _wait_for(
                lambda: screen.query_one("#linkedin_block").display is True
            )
            # The revealed block shifts the button row; settle before clicking.
            await pilot.pause()
            await pilot.click("#linkedin_login_btn")
            assert await _wait_for(
                lambda: "LinkedIn logged in" in str(
                    screen.query_one("#linkedin_status").content
                )
            )
            assert screen.query_one("#linkedin_login_btn").disabled is False

    asyncio.run(run())

    assert calls["logged_in"] is True


def test_linkedin_login_button_toggles_with_block(monkeypatch):
    _stub_deps(monkeypatch)
    monkeypatch.setattr(
        "jobhunt.sources.linkedin.LinkedInAdapter",
        lambda: SimpleNamespace(session_file=None),
    )

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            # Default sources (greenhouse, lever, ashby): block and login hidden.
            assert screen.query_one("#linkedin_login_btn").disabled is True
            sources = screen.query_one("#sources_select", SelectionList)
            sources.select("linkedin")
            assert await _wait_for(
                lambda: screen.query_one("#linkedin_block").display is True
                and screen.query_one("#linkedin_login_btn").disabled is False
            )
            sources.deselect("linkedin")
            assert await _wait_for(
                lambda: screen.query_one("#linkedin_block").display is False
                and screen.query_one("#linkedin_login_btn").disabled is True
            )

    asyncio.run(run())


def test_linkedin_status_resolves_when_revealed_by_selecting(monkeypatch, tmp_path):
    """The block hidden at mount and enabled by checking must still resolve.

    Regression: the interactive path used to leave the status stuck on
    "Signed in — resolving account email…" with no worker started.
    """
    _stub_deps(monkeypatch)
    session = str(tmp_path / "linkedin_session.json")
    Path(session).write_text("{}")

    class FakeLinkedInAdapter:
        def __init__(self, session_file=session):
            self.session_file = session_file

        def session_email(self):
            return "me@example.com"

    monkeypatch.setattr("jobhunt.sources.linkedin.LinkedInAdapter", FakeLinkedInAdapter)

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            screen.query_one("#sources_select", SelectionList).select("linkedin")
            status = screen.query_one("#linkedin_status")
            assert await _wait_for(
                lambda: "Signed in as me@example.com" in str(status.content)
            )

    asyncio.run(run())


def test_linkedin_status_failed_lookup_is_cached(monkeypatch, tmp_path):
    """A failed email lookup must not relaunch the browser on every refresh."""
    _stub_deps(monkeypatch)
    session = str(tmp_path / "linkedin_session.json")
    Path(session).write_text("{}")

    class FakeLinkedInAdapter:
        def __init__(self, session_file=session):
            self.session_file = session_file

        def session_email(self):
            calls["lookups"] += 1
            return None

    calls = {"lookups": 0}
    monkeypatch.setattr("jobhunt.sources.linkedin.LinkedInAdapter", FakeLinkedInAdapter)

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            screen.query_one("#sources_select", SelectionList).select("linkedin")
            status = screen.query_one("#linkedin_status")
            assert await _wait_for(
                lambda: "account email unavailable" in str(status.content)
            )
            assert calls["lookups"] == 1
            screen._refresh_linkedin_status()
            await asyncio.sleep(0.1)
            screen._refresh_linkedin_status()
            await asyncio.sleep(0.1)
            assert calls["lookups"] == 1

    asyncio.run(run())


def test_settings_save_writes_user_config(monkeypatch):
    captured = _stub_deps(monkeypatch)

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            app.screen.query_one("#sources_select", SelectionList).deselect("lever")
            # Wait for the catalog to land before picking a non-default model.
            status = app.screen.query_one("#settings_status")
            assert await _wait_for(lambda: "Loaded" in str(status.content))
            app.screen.query_one("#model_select", Select).value = "qwen3-32b"
            app.screen.query_one("#embedding_model_select", Select).value = (
                "qwen3-32b"
            )
            app.screen.query_one("#score_mode_select", Select).value = "llm"
            app.screen.query_one("#system_prompt").text = "Be concise."
            await pilot.pause()
            await pilot.click("#save_config_btn")
            await asyncio.sleep(0.1)
            assert "Saved config" in app.screen.query_one("#settings_status").content

    asyncio.run(run())

    saved_config = captured["config"]
    assert isinstance(saved_config, UserConfig)
    assert saved_config.sources.enabled == ["greenhouse", "ashby"]
    assert saved_config.model.chat == "qwen3-32b"
    assert saved_config.model.embedding == "qwen3-32b"
    assert saved_config.scoring.mode == "llm"
    assert saved_config.prompts.system == "Be concise."


def test_model_select_prefills_from_catalog(monkeypatch):
    """The catalog populates the selectors and preselects the saved models."""
    _stub_deps(
        monkeypatch,
        catalog=[DEFAULT_CHAT_MODEL, DEFAULT_EMBEDDING_MODEL, "model-b"],
    )

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            status = screen.query_one("#settings_status")
            assert await _wait_for(lambda: "Loaded 3 models" in str(status.content))
            model_select = screen.query_one("#model_select", Select)
            assert model_select.value == DEFAULT_CHAT_MODEL
            # Both catalog models are selectable.
            model_select.value = "model-b"
            assert model_select.value == "model-b"
            embedding_select = screen.query_one("#embedding_model_select", Select)
            assert embedding_select.value == DEFAULT_EMBEDDING_MODEL
            embedding_select.value = "model-b"
            assert embedding_select.value == "model-b"

    asyncio.run(run())


def test_saved_model_missing_from_catalog_stays_selectable(monkeypatch):
    """An unlisted saved model is kept as an option (escape hatch) with a note."""
    _stub_deps(monkeypatch, catalog=["model-a", "model-b"])

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            status = screen.query_one("#settings_status")
            assert await _wait_for(
                lambda: "does not list the saved" in str(status.content)
            )
            model_select = screen.query_one("#model_select", Select)
            assert model_select.value == DEFAULT_CHAT_MODEL
            embedding_select = screen.query_one("#embedding_model_select", Select)
            assert embedding_select.value == DEFAULT_EMBEDDING_MODEL
            # Switching away and back proves the unlisted saved model is still
            # offered (otherwise the assignment would raise).
            model_select.value = "model-a"
            model_select.value = DEFAULT_CHAT_MODEL
            embedding_select.value = "model-b"
            embedding_select.value = DEFAULT_EMBEDDING_MODEL

    asyncio.run(run())


def test_empty_catalog_keeps_configured_model(monkeypatch):
    _stub_deps(monkeypatch, catalog=[])

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            status = screen.query_one("#settings_status")
            assert await _wait_for(
                lambda: "oMLX listed no models" in str(status.content)
            )
            assert screen.query_one("#model_select", Select).value == DEFAULT_CHAT_MODEL

    asyncio.run(run())


def test_model_catalog_failure_falls_back_to_configured_model(monkeypatch):
    """An unreachable oMLX server degrades gracefully; saving still works."""
    custom_config = get_default_user_config()
    custom_config.model.chat = "my-custom-model"
    custom_config.model.embedding = "my-custom-embed"
    captured = _stub_deps(
        monkeypatch, config=custom_config, catalog=ConnectionError("connection refused")
    )

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            status = screen.query_one("#settings_status")
            assert await _wait_for(
                lambda: "Could not reach oMLX at http://omlx/v1" in str(status.content)
            )
            assert "showing the configured model only" in str(status.content)
            model_select = screen.query_one("#model_select", Select)
            assert model_select.value == "my-custom-model"
            # The builtin default stays offered alongside the saved model.
            model_select.value = DEFAULT_CHAT_MODEL
            embedding_select = screen.query_one("#embedding_model_select", Select)
            assert embedding_select.value == "my-custom-embed"
            # Same escape hatch for the saved embedding model: switching to
            # the builtin default proves the option is really offered.
            embedding_select.value = DEFAULT_EMBEDDING_MODEL
            await pilot.pause()
            await pilot.click("#save_config_btn")
            await asyncio.sleep(0.1)
            assert "Saved config" in str(status.content)

    asyncio.run(run())

    assert captured["config"].model.chat == DEFAULT_CHAT_MODEL
    assert captured["config"].model.embedding == DEFAULT_EMBEDDING_MODEL


def test_model_catalog_retried_on_resume(monkeypatch):
    """A failed catalog fetch is retried when the settings tab is revisited."""
    _stub_deps(monkeypatch)
    state = {"calls": 0}

    def flaky_list_models():
        state["calls"] += 1
        if state["calls"] == 1:
            raise ConnectionError("down")
        return list(DEFAULT_CATALOG)

    monkeypatch.setattr(settings_module, "list_available_models", flaky_list_models)

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            status = screen.query_one("#settings_status")
            assert await _wait_for(
                lambda: "Could not reach oMLX" in str(status.content)
            )
            await pilot.click("#dashboard_btn")
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            assert await _wait_for(lambda: "Loaded" in str(status.content))
            assert state["calls"] == 2

    asyncio.run(run())


def test_save_without_sources_keeps_previous_with_note(monkeypatch):
    captured = _stub_deps(monkeypatch)

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            app.screen.query_one("#sources_select", SelectionList).deselect_all()
            await pilot.pause()
            await pilot.click("#save_config_btn")
            await asyncio.sleep(0.1)
            status = app.screen.query_one("#settings_status").content
            assert "Saved config" in str(status)
            assert "kept the previous list" in str(status)
            # The checkboxes are re-checked to match the kept config.
            selected = app.screen.query_one("#sources_select", SelectionList).selected
            assert set(selected) == {"greenhouse", "lever", "ashby"}

    asyncio.run(run())

    saved_config = captured["config"]
    assert saved_config.sources.enabled == ["greenhouse", "lever", "ashby"]


def test_linkedin_status_shows_not_signed_in(monkeypatch):
    _stub_deps(monkeypatch)
    monkeypatch.setattr(
        "jobhunt.sources.linkedin.LinkedInAdapter",
        lambda: SimpleNamespace(session_file=None),
    )

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            screen.query_one("#sources_select", SelectionList).select("linkedin")
            status = screen.query_one("#linkedin_status")
            assert await _wait_for(lambda: "Not signed in" in str(status.content))
            assert status.has_class("signed_out")

    asyncio.run(run())


def test_linkedin_status_shows_signed_in_email(monkeypatch, tmp_path):
    _stub_deps(monkeypatch)
    session = str(tmp_path / "linkedin_session.json")
    Path(session).write_text("{}")

    class FakeLinkedInAdapter:
        def __init__(self, session_file=session):
            self.session_file = session_file

        def session_email(self):
            return "me@example.com"

    monkeypatch.setattr("jobhunt.sources.linkedin.LinkedInAdapter", FakeLinkedInAdapter)

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 40)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            screen = app.screen
            screen.query_one("#sources_select", SelectionList).select("linkedin")
            status = screen.query_one("#linkedin_status")
            assert await _wait_for(
                lambda: "Signed in as me@example.com" in str(status.content)
            )
            assert status.has_class("signed_in")

    asyncio.run(run())


def test_settings_saves_default_search_strings(monkeypatch):
    captured = _stub_deps(monkeypatch)

    async def run():
        app = JobHuntApp()
        async with app.run_test(size=(140, 45)) as pilot:
            await asyncio.sleep(0.1)
            await pilot.click("#settings_btn")
            await asyncio.sleep(0.1)
            app.screen.query_one("#default_search_input").value = "python developer"
            app.screen.query_one("#default_location_input").value = "berlin"
            await pilot.click("#save_config_btn")
            await asyncio.sleep(0.1)

    asyncio.run(run())

    config = captured["config"]
    assert config.search.query == "python developer"
    assert config.search.location == "berlin"
