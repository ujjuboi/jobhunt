"""
Settings screen for the JobHunt TUI.

Edits the user configuration (enabled sources, chat and embedding models,
scoring mode, system prompt), shows the oMLX endpoint, and provides the
one-time LinkedIn browser login flow. The LinkedIn block reports the
current sign-in state: signed out, or signed in as the resolved account
email.

The enabled sources are a multi-select over the known sources and the chat
and embedding models are selectors backed by the oMLX model catalog
(fetched in the background on mount); when the catalog cannot be reached
the selectors fall back to the configured models so saving keeps working.
"""
import asyncio
import logging
import os
from typing import Optional

from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, SelectionList, Select, Static, TextArea

from ...config import get_omlx_settings
from ...config.user_config import (
    ALLOWED_SOURCES,
    UserConfig,
    load_user_config,
    save_user_config,
)
from ...llm import (
    DEFAULT_CHAT_MODEL,
    DEFAULT_EMBEDDING_MODEL,
    list_available_models,
)
from ..components import ActionButton, ButtonRow, StatusText
from .base import BaseScreen

logger = logging.getLogger(__name__)


class SettingsScreen(BaseScreen):
    """Settings screen for configuration (sources, models, scoring)."""

    def __init__(self, database=None) -> None:
        super().__init__(name="settings", database=database)
        #: (session mtime, resolved email) tuple. Caching the resolution
        #: against the session file's mtime means failed lookups are not
        #: retried on every resume, and a freshly saved session (a new
        #: login) invalidates the cache.
        self._linkedin_resolution: Optional[tuple[float, Optional[str]]] = None
        #: Base URL of the configured oMLX endpoint (recorded on mount, used
        #: in the "oMLX unreachable" status message).
        self._omlx_base_url: str = ""
        #: Whether the oMLX model catalog has been loaded at least once; a
        #: failed fetch is retried when the screen is resumed.
        self._model_catalog_loaded: bool = False
        #: Whether the user has saved (and therefore owns the status line);
        #: a late catalog result must not overwrite the save outcome.
        self._save_status_written: bool = False

    def _get_content(self):
        """Compose the settings body.

        Returns:
            A container with the oMLX block, application settings (sources
            multi-select beside the model/scoring selectors), LinkedIn login
            block, system prompt editor, save button, and status line.
        """
        return Container(
            self._title("Settings", id="settings_title"),
            VerticalScroll(
                Vertical(
                    Static("oMLX Configuration:", classes="section_title"),
                    Static(id="base_url"),
                    Static("API Key: [hidden]", id="api_key"),
                    id="omlx_block",
                ),
                Vertical(
                    Static("Application Settings:", classes="section_title"),
                    Horizontal(
                        Vertical(
                            Static("Enabled sources:"),
                            SelectionList(
                                *[(source, source) for source in ALLOWED_SOURCES],
                                id="sources_select",
                            ),
                            id="sources_column",
                        ),
                        Vertical(
                            Static("Embedding model:"),
                            Select(
                                [(DEFAULT_EMBEDDING_MODEL, DEFAULT_EMBEDDING_MODEL)],
                                id="embedding_model_select",
                            ),
                            Static("Chat model:"),
                            Select(
                                [(DEFAULT_CHAT_MODEL, DEFAULT_CHAT_MODEL)],
                                id="model_select",
                            ),
                            Static("Scoring mode:"),
                            Select(
                                options=[
                                    ("Hybrid (embedding + LLM confirm)", "hybrid"),
                                    ("Embedding only", "embedding"),
                                    ("LLM only", "llm"),
                                ],
                                id="score_mode_select",
                                value="hybrid",
                            ),
                            id="model_column",
                        ),
                        id="settings_columns",
                    ),
                    Horizontal(
                        Vertical(
                            Static("Default search string:"),
                            Input(
                                placeholder="e.g. software engineer",
                                id="default_search_input",
                            ),
                            classes="settings_field",
                        ),
                        Vertical(
                            Static("Default search location:"),
                            Input(
                                placeholder="e.g. remote",
                                id="default_location_input",
                            ),
                            classes="settings_field",
                        ),
                        id="search_defaults_row",
                    ),
                    id="app_settings_block",
                ),
                Vertical(
                    Static("LinkedIn login:", classes="section_title"),
                    Static("Sign in through the browser once; the session is reused from cache."),
                    self._status("", id="linkedin_status"),
                    id="linkedin_block",
                ),
                Vertical(
                    Static("System prompt (shown on the Chat screen):", classes="section_title"),
                    TextArea(id="system_prompt", show_line_numbers=False),
                    id="prompt_block",
                ),
                id="settings_scroll",
            ),
            ButtonRow(
                ActionButton("Login to LinkedIn", id="linkedin_login_btn"),
                ActionButton("Save Config", id="save_config_btn"),
            ),
            self._status("", id="settings_status"),
            id="settings_content",
        )

    def on_mount(self) -> None:
        """Populate the form from the current oMLX and user config."""
        settings = get_omlx_settings()
        self._omlx_base_url = settings.base_url
        self.query_one("#base_url", Static).update(f"Base URL: {settings.base_url}")

        config = load_user_config()

        sources_select = self.query_one("#sources_select", SelectionList)
        for source in config.sources.enabled:
            normalized = source.lower()
            if normalized in ALLOWED_SOURCES:
                sources_select.select(normalized)

        self._seed_model_select(
            "#embedding_model_select",
            config.model.embedding,
            DEFAULT_EMBEDDING_MODEL,
        )
        self._seed_model_select(
            "#model_select",
            config.model.chat,
            DEFAULT_CHAT_MODEL,
        )
        self.query_one("#default_search_input", Input).value = config.search.query
        self.query_one("#default_location_input", Input).value = config.search.location
        self.query_one("#score_mode_select", Select).value = config.scoring.mode
        self.query_one("#system_prompt", TextArea).text = config.prompts.system
        self._toggle_linkedin_block()
        self._load_model_catalog()

    def on_selection_list_selected_changed(
        self, event: SelectionList.SelectedChanged
    ) -> None:
        """Show/hide the LinkedIn login block when the checked sources change.

        Args:
            event: The selection-changed message from the sources selection
                list (the only :class:`SelectionList` on this screen).
        """
        self._toggle_linkedin_block()

    def _toggle_linkedin_block(self) -> None:
        """Display the LinkedIn login block only when linkedin is a source.

        Reads the checked sources from the selection list, so the visibility
        keys off the selected values rather than free text. Also disables the
        login button while the block is hidden, so the login flow (whose
        status lives inside the hidden block) can never be started without
        visible feedback.
        """
        selected = set(self.query_one("#sources_select", SelectionList).selected)
        show = "linkedin" in selected
        self.query_one("#linkedin_block").display = "block" if show else "none"
        self.query_one("#linkedin_login_btn", Button).disabled = not show
        if show:
            self._refresh_linkedin_status()
        else:
            self._set_linkedin_status("")

    def _set_linkedin_status(self, message: str, state: str = "") -> None:
        """Write a message to the LinkedIn status line and restyle it.

        Args:
            message: The status text to display (markup is sanitized away, so
                plain strings only).
            state: The sign-in state CSS class to apply: ``"signed_in"``
                (green), ``"signed_out"`` (red), or ``""`` for neutral.
        """
        status = self.query_one("#linkedin_status", StatusText)
        status.remove_class("signed_in", "signed_out")
        if state:
            status.add_class(state)
        status.set_message(message)

    def on_screen_resume(self) -> None:
        """Re-apply the nav highlight, refresh the sign-in state, and retry
        the model catalog when an earlier fetch failed."""
        super().on_screen_resume()
        if not self.is_mounted:
            return
        if self.query_one("#linkedin_block").display:
            self._refresh_linkedin_status()
        if not self._model_catalog_loaded:
            self._load_model_catalog()

    # ------------------------------------------------------------------
    # Model catalog
    # ------------------------------------------------------------------

    def _seed_model_select(
        self,
        selector_id: str,
        saved_model: str,
        default_model: str,
    ) -> None:
        """Offer the saved model (plus the builtin default) in a selector.

        This is the pre-catalog state: if the oMLX fetch fails the selector
        keeps these options, so the saved model always stays selectable.

        Args:
            selector_id: The model selector widget id.
            saved_model: The currently configured model id; blank values fall
                back to the builtin default so the selector is never empty.
            default_model: The builtin default for this selector.
        """
        resolved = (saved_model or "").strip() or default_model
        options = [(resolved, resolved)]
        if default_model != resolved:
            options.append((default_model, default_model))
        model_select = self.query_one(selector_id, Select)
        model_select.set_options(options)
        model_select.value = resolved

    def _load_model_catalog(self) -> None:
        """Fetch the oMLX model catalog in the background.

        Skipped while a fetch is already running. The saved model stays in
        the selector options either way (see :meth:`_seed_model_select`), so
        a failed fetch never locks the user out of their current setting.
        """
        if self._is_busy("model-catalog"):
            return
        self._run_worker(
            self._async_model_catalog,
            "model-catalog",
            loading_message="Loading oMLX model catalog…",
        )

    async def _async_model_catalog(self) -> None:
        """Query the oMLX models endpoint off the event loop."""
        try:
            models = await asyncio.to_thread(list_available_models)
        except Exception as error:
            logger.warning("Could not load the oMLX model catalog: %s", error)
            self.call_after_refresh(self._model_catalog_failed)
            return
        self.call_after_refresh(self._apply_model_catalog, models)

    def _populate_model_select(
        self,
        selector_id: str,
        models: list[str],
        fallback_model: str,
    ) -> str:
        """Refill one model selector from the catalog, keeping its selection.

        Args:
            selector_id: The model selector widget id.
            models: The model ids reported by the oMLX endpoint.
            fallback_model: Builtin default used when the selector is blank
                and the catalog is empty.

        Returns:
            The model id selected after the refill.
        """
        model_select = self.query_one(selector_id, Select)
        selected_value = model_select.value
        saved_model = selected_value if isinstance(selected_value, str) else ""
        options = [(model_id, model_id) for model_id in models]
        if saved_model and saved_model not in models:
            options.append((saved_model, saved_model))
        if not options:
            saved_model = fallback_model
            options = [(fallback_model, fallback_model)]
        model_select.set_options(options)
        model_select.value = saved_model
        return saved_model

    def _apply_model_catalog(self, models: list[str]) -> None:
        """Refill the embedding and chat model selectors from the catalog.

        Each saved model is kept selectable even when the catalog omits it
        (``/v1/models`` may lag behind or omit models), and the status line
        reports the outcome.

        Args:
            models: The model ids reported by the oMLX endpoint.
        """
        embedding_model = self._populate_model_select(
            "#embedding_model_select",
            models,
            DEFAULT_EMBEDDING_MODEL,
        )
        chat_model = self._populate_model_select(
            "#model_select",
            models,
            DEFAULT_CHAT_MODEL,
        )
        self._model_catalog_loaded = True

        if self._save_status_written:
            return
        status = self.query_one("#settings_status", StatusText)
        missing = []
        if embedding_model not in models:
            missing.append(("embedding", embedding_model))
        if chat_model not in models:
            missing.append(("chat", chat_model))
        if not models:
            status.set_message(
                "oMLX listed no models — keeping the configured models selectable."
            )
        elif missing:
            details = ", ".join(
                f"{role} '{model_id}'" for role, model_id in missing
            )
            status.set_message(
                f"oMLX does not list the saved {details} — keeping them selectable."
            )
        else:
            status.set_message(f"Loaded {len(models)} models from oMLX.")

    def _model_catalog_failed(self) -> None:
        """Report an unreachable oMLX endpoint and keep the seeded options.

        The selector keeps offering the saved model (and the builtin default)
        so saving still works; the real cause is logged, never dumped into
        the UI. The fetch is retried when the screen is resumed.
        """
        if self._save_status_written:
            return
        self.query_one("#settings_status", StatusText).set_message(
            f"Could not reach oMLX at {self._omlx_base_url} — "
            "showing the configured model only."
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle the Save Config and LinkedIn login buttons.

        Args:
            event: The button-pressed event; only the two in-screen actions
                are handled, everything else is delegated to the base.
        """
        super().on_button_pressed(event)
        if event.button.id == "save_config_btn":
            self._save_config()
        elif event.button.id == "linkedin_login_btn":
            self._login_linkedin()

    def _login_linkedin(self) -> None:
        """Kick off a one-time LinkedIn browser login in the background."""
        self._set_linkedin_status("Launching browser for LinkedIn login...")
        self.query_one("#linkedin_login_btn", Button).disabled = True
        self._run_worker(
            self._async_linkedin_login,
            "linkedin",
            loading_message="Launching browser for LinkedIn login…",
        )

    async def _async_linkedin_login(self) -> None:
        """Run the blocking LinkedIn login off the event loop.

        Waits for an in-flight status resolution to finish first so the
        interactive login never runs two browsers at once, and only resolves
        the account email when the LinkedIn block is actually shown.
        """
        try:
            while self._is_busy("linkedin-status"):
                await asyncio.sleep(0.2)
            await asyncio.to_thread(self._linkedin_login_blocking)
            if not self._linkedin_block_shown():
                self._set_linkedin_status(
                    "LinkedIn logged in. Session saved for headless reuse.",
                    "signed_in",
                )
                return
            email = await asyncio.to_thread(self._linkedin_session_email_blocking)
            self._set_linkedin_resolution(email)
            if email:
                self._set_linkedin_status(
                    f"Signed in as {email}. Session saved for headless reuse.",
                    "signed_in",
                )
            else:
                self._set_linkedin_status(
                    "LinkedIn logged in. Session saved for headless reuse.",
                    "signed_in",
                )
        except Exception as error:
            self._set_linkedin_status(f"LinkedIn login failed: {error}", "signed_out")
        finally:
            self.query_one("#linkedin_login_btn", Button).disabled = (
                not self._linkedin_block_shown()
            )

    def _linkedin_login_blocking(self) -> bool:
        """Blocking Playwright login, run off the event loop.

        Returns:
            True on success (the session storage state is persisted).
        """
        from ...sources.linkedin import LinkedInAdapter

        adapter = LinkedInAdapter()
        adapter.login()
        return True

    def _refresh_linkedin_status(self) -> None:
        """Reflect the current LinkedIn sign-in state in the status line.

        Shows "Not signed in" when no persisted session exists; otherwise
        resolves the account email in the background so the block reads, e.g.,
        "Signed in as user@example.com". The resolved value is cached against
        the session file's mtime: a failed lookup is not retried on every
        resume, and a freshly saved session (a new login) invalidates the
        cache. Skipped while a login or an earlier lookup is still running.
        """
        if self._is_busy("linkedin") or self._is_busy("linkedin-status"):
            return
        from ...sources.linkedin import LinkedInAdapter

        session_file = getattr(LinkedInAdapter(), "session_file", None)
        if not session_file or not os.path.exists(session_file):
            self._linkedin_resolution = None
            self._set_linkedin_status(
                "Not signed in. Sign in once to enable LinkedIn browsing.",
                "signed_out",
            )
            return
        cached = self._linkedin_resolution
        if cached is not None and cached[0] == os.path.getmtime(session_file):
            self._apply_linkedin_email(cached[1])
            return
        self._set_linkedin_status("Signed in — resolving account email…")
        self._run_worker(
            self._async_refresh_linkedin_status,
            "linkedin-status",
            loading_message="Resolving LinkedIn account…",
        )

    async def _async_refresh_linkedin_status(self) -> None:
        """Resolve the signed-in email off the event loop."""
        email = await asyncio.to_thread(self._linkedin_session_email_blocking)
        self.call_after_refresh(self._apply_linkedin_email, email)

    def _linkedin_session_email_blocking(self) -> Optional[str]:
        """Blocking account-email lookup, run off the event loop.

        Returns:
            The signed-in account email, or ``None`` when the adapter exposes
            no lookup or the address could not be determined (logged).
        """
        from ...sources.linkedin import LinkedInAdapter

        try:
            adapter = LinkedInAdapter()
            lookup = getattr(adapter, "session_email", None)
            if lookup is None:
                return None
            return lookup()
        except Exception as error:
            logger.warning("Could not resolve LinkedIn session email: %s", error)
            return None

    def _apply_linkedin_email(self, email: Optional[str]) -> None:
        """Render the resolved email without clobbering an in-flight login.

        Args:
            email: The resolved account email, or ``None`` when unavailable.
        """
        self._set_linkedin_resolution(email)
        current = str(self.query_one("#linkedin_status", StatusText).content).strip()
        if current and current != "Signed in — resolving account email…":
            return
        if email:
            self._set_linkedin_status(f"Signed in as {email}.", "signed_in")
        else:
            self._set_linkedin_status("Signed in — account email unavailable.")

    def _set_linkedin_resolution(self, email: Optional[str]) -> None:
        """Cache the resolved email against the current session file mtime.

        A ``None`` email is cached just like a successful one so a failed
        lookup is not retried on every resume while the session is unchanged.

        Args:
            email: The resolved account email, or ``None`` when unavailable.
        """
        mtime = self._linkedin_session_mtime()
        self._linkedin_resolution = (mtime, email) if mtime is not None else None

    def _linkedin_session_mtime(self) -> Optional[float]:
        """Return the LinkedIn session file mtime, or None when absent.

        Returns:
            The session file's modification time, or ``None`` when the
            adapter exposes no session file or it does not exist.
        """
        from ...sources.linkedin import LinkedInAdapter

        session_file = getattr(LinkedInAdapter(), "session_file", None)
        if not session_file or not os.path.exists(session_file):
            return None
        return os.path.getmtime(session_file)

    def _linkedin_block_shown(self) -> bool:
        """Return True when the LinkedIn login block is currently displayed.

        Returns:
            True when the ``#linkedin_block`` widget is currently visible.
        """
        return bool(self.query_one("#linkedin_block").display)

    def _save_config(self) -> None:
        """Validate the form and write it to the user config TOML."""
        status = self.query_one("#settings_status", StatusText)

        selected = set(self.query_one("#sources_select", SelectionList).selected)
        sources = [source for source in ALLOWED_SOURCES if source in selected]

        selected_model = self.query_one("#model_select", Select).value
        model = selected_model if isinstance(selected_model, str) else ""
        selected_embedding = self.query_one("#embedding_model_select", Select).value
        embedding_model = (
            selected_embedding if isinstance(selected_embedding, str) else ""
        )
        default_search = self.query_one("#default_search_input", Input).value.strip()
        default_location = self.query_one("#default_location_input", Input).value.strip()
        mode = str(self.query_one("#score_mode_select", Select).value)
        system_prompt = self.query_one("#system_prompt", TextArea).text

        config: UserConfig = load_user_config()
        notes = []
        kept_previous_sources = not sources
        if sources:
            config.sources.enabled = sources
        else:
            notes.append("no sources selected, kept the previous list")
        config.search.query = default_search
        config.search.location = default_location
        if model:
            config.model.chat = model
        if embedding_model:
            config.model.embedding = embedding_model
        config.scoring.mode = mode
        config.prompts.system = system_prompt

        self._save_status_written = True
        try:
            path = save_user_config(config)
            if kept_previous_sources:
                self._restore_sources_selection(config.sources.enabled)
            message = f"Saved config to {path}"
            if notes:
                message += f" ({'; '.join(notes)})"
            status.set_message(message)
        except Exception as error:
            status.set_message(f"Failed to save config: {error}")

    def _restore_sources_selection(self, enabled_sources: list[str]) -> None:
        """Re-check the kept sources so the UI matches the saved config.

        Args:
            enabled_sources: The source names persisted to the config file.
        """
        sources_select = self.query_one("#sources_select", SelectionList)
        for source in enabled_sources:
            normalized = source.lower()
            if normalized in ALLOWED_SOURCES:
                sources_select.select(normalized)