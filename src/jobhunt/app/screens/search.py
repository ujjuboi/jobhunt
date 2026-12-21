"""
Search screen for the JobHunt TUI.

Config-driven browse: fetches jobs from every enabled source (company-only
boards via slug, site-wide keyword search for Indeed/LinkedIn), deduplicates
them, and renders them in a selectable table with live client-side keyword
and location filtering as the user types. Pressing Enter on a result hands
the job off to the Jobs screen with its details open.
"""
import asyncio
import logging
from typing import List, Optional

from textual.containers import Container
from textual.widgets import Button, Input, Static

from ...config.user_config import (
    KEYWORD_SOURCES,
    get_user_config,
)
from ...db import JobHuntDB
from ...models import Job
from ..components import ActionButton, ButtonRow, RowClickTable, StatusText
from .base import BaseScreen

logger = logging.getLogger(__name__)


class SearchScreen(BaseScreen):
    """Screen for browsing job boards and filtering results locally."""

    def __init__(self, database: Optional[JobHuntDB] = None) -> None:
        super().__init__(name="search", database=database)
        self.all_jobs: List[Job] = []
        self.search_notes: List[str] = []
        self.is_loading: bool = False

    # ── layout ────────────────────────────────────────────────────────────

    def _get_content(self):
        """Compose the search body.

        Returns:
            A container with the page title, query input, action button,
            the status line, and the scrolling results window.
        """
        return Container(
            self._title("Job Search", id="search_title"),
            Static("Enter your search criteria:"),
            ButtonRow(
                Input(placeholder="Job title, keywords, company...", id="search_input"),
                Input(placeholder="Location (city, state, or remote)...", id="location_input"),
                ActionButton("Search / Refresh", id="search_button"),
            ),
            self._status("", id="search_results_title"),
            RowClickTable(id="search_results"),
            id="search_content"
        )

    # ── lifecycle ─────────────────────────────────────────────────────────

    def on_mount(self) -> None:
        """Auto-browse the configured sources when the screen mounts."""
        self._apply_default_filters()
        config = get_user_config()
        if not config.sources.enabled:
            self._set_status(
                "No sources enabled — enable at least one in Settings."
            )
            return

        self._set_status("Searching configured sources…")
        self.all_jobs = []
        self._set_loading(True)
        self._run_worker(
            self._async_browse(),
            "search",
            loading_message="Searching configured sources…",
        )

    def _apply_default_filters(self) -> None:
        """Populate the search inputs from the configured default strings."""
        config = get_user_config()
        search_defaults = getattr(config, "search", None)
        default_query = getattr(search_defaults, "query", "")
        default_location = getattr(search_defaults, "location", "")
        if not isinstance(default_query, str):
            default_query = ""
        if not isinstance(default_location, str):
            default_location = ""
        self.query_one("#search_input", Input).value = default_query
        self.query_one("#location_input", Input).value = default_location

    # ── events ────────────────────────────────────────────────────────────

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle the refresh button.

        Args:
            event: The button-pressed event; only ``search_button`` is
                handled, everything else is delegated to the base.
        """
        super().on_button_pressed(event)
        if event.button.id == "search_button":
            self._set_loading(True)
            self._set_status("Refreshing…")
            self._run_worker(
                self._async_browse(),
                "search",
                loading_message="Refreshing from configured sources…",
            )

    def on_input_changed(self, event: Input.Changed) -> None:
        """Filter the results as the user types.

        Args:
            event: The input-changed event; ``search_input`` and
                ``location_input`` both trigger a re-filter.
        """
        if event.input.id not in ("search_input", "location_input"):
            return
        query = self.query_one("#search_input", Input).value
        location = self.query_one("#location_input", Input).value
        self._render_results(query, location)

    def on_row_click_table_row_clicked(self, event: RowClickTable.RowClicked) -> None:
        """Move the table cursor to a clicked result row.

        Args:
            event: The row-clicked event; only rows from the search results
                table are handled.
        """
        if event.table.id != "search_results":
            return
        table = self.query_one("#search_results", RowClickTable)
        table.move_cursor(row=event.row_index)

    def on_data_table_cell_selected(self, event) -> None:
        """Open the selected result on the Jobs screen when Enter is pressed.

        Args:
            event: The cell-selected event; its cell key carries the job id.
        """
        job_id = event.cell_key.row_key.value
        self._open_job_in_jobs(job_id)

    def on_data_table_row_selected(self, event) -> None:
        """Open the selected result on the Jobs screen (row cursor mode).

        Args:
            event: The row-selected event; its row key carries the job id.
        """
        job_id = event.row_key.value
        self._open_job_in_jobs(job_id)

    def _open_job_in_jobs(self, job_id: Optional[str]) -> None:
        """Hand a searched job off to the Jobs screen with details open.

        Args:
            job_id: The id of the job to preselect and open on the Jobs tab.
        """
        if not job_id:
            return
        self.app.selected_job_id = job_id
        self.app.pending_open_job_id = job_id
        self.app.switch_screen("jobs")

    # ── browse (network) ──────────────────────────────────────────────────

    async def _async_browse(
        self,
        query: Optional[str] = None,
        location: Optional[str] = None,
    ) -> None:
        """Async wrapper: runs blocking browse off the event loop.

        Args:
            query: Keyword search text; defaults to the current
                ``#search_input`` value.
            location: Location filter text; defaults to the current
                ``#location_input`` value.
        """
        try:
            if query is None:
                query = self.query_one("#search_input", Input).value
            if location is None:
                location = self.query_one("#location_input", Input).value
            self.all_jobs = await asyncio.to_thread(self._browse, query, location)
            self.call_after_refresh(self._render_results, query, location)
        except Exception as error:
            self.call_after_refresh(self._set_status, f"Error: {error}")
        finally:
            self.call_after_refresh(self._set_loading, False)

    def _browse(self, query: str = "", location: str = "") -> List[Job]:
        """Blocking config-driven browse, run off the event loop.

        Args:
            query: Keyword text sent to keyword-search sources and used to
                narrow board results locally.
            location: Location text used to narrow fetched results locally.

        Returns:
            The deduplicated list of jobs across all enabled sources.
        """
        config = get_user_config()

        if not config.sources.enabled:
            return []

        query = (query or "").strip()
        location = (location or "").strip()
        agent = self._require_agent()

        self.search_notes = []
        all_jobs: List[Job] = []

        for source in config.sources.enabled:
            try:
                if source.lower() in KEYWORD_SOURCES:
                    source_jobs = agent.run_tool(
                        "search_jobs",
                        query=query,
                        source=source,
                        company="",
                        limit=50,
                        raise_errors=True,
                    )
                    all_jobs.extend(source_jobs)
                else:
                    companies = config.companies_for(source)
                    if not companies:
                        self.search_notes.append(
                            f"{source}: no companies configured — "
                            "add company slugs in Settings to browse this board."
                        )
                        continue
                    for slug in companies:
                        try:
                            slug_jobs = agent.run_tool(
                                "search_jobs",
                                query=query,
                                source=source,
                                company=slug,
                                limit=50,
                                raise_errors=True,
                            )
                            all_jobs.extend(slug_jobs)
                        except Exception as error:
                            self.search_notes.append(f"{source}/{slug}: {error}")
            except Exception as error:
                self.search_notes.append(f"{source}: {error}")

        if query or location:
            all_jobs = self._filter(all_jobs, query, location)
        all_jobs = self._dedupe(all_jobs)

        if self.search_notes:
            logger.warning("Search notes: %s", self.search_notes)

        return all_jobs

    # ── filtering & rendering ─────────────────────────────────────────────

    def _render_results(self, query: str, location: str = "") -> None:
        """Filter ``all_jobs`` by query and location and update the table.

        Args:
            query: The current keyword filter text (empty shows everything).
            location: The current location filter text (empty shows all
                locations).
        """
        query = query or ""
        location = location or ""
        filtered = self._filter(self.all_jobs, query, location)
        total = len(self.all_jobs)

        table = self.query_one("#search_results", RowClickTable)
        table.clear(columns=True)

        if not filtered:
            table.add_column("Message", key="message", width=40)
            table.add_row("No jobs found.")
        else:
            table.add_column("Title", key="title", width=30)
            table.add_column("Company", key="company", width=20)
            table.add_column("Location", key="location", width=20)
            table.add_column("Source", key="source", width=12)
            table.add_column("Posted", key="posted", width=12)
            for job_entry in filtered:
                title = job_entry.title or ""
                company = job_entry.company or ""
                posted = job_entry.posted_date
                if posted is not None and hasattr(posted, "strftime"):
                    posted_text = posted.strftime("%Y-%m-%d")
                else:
                    posted_text = str(posted) if posted else "N/A"
                table.add_row(
                    title[:30] + "..." if len(title) > 30 else title,
                    company[:20] + "..." if len(company) > 20 else company,
                    job_entry.location or "N/A",
                    job_entry.source or "N/A",
                    posted_text,
                    key=str(job_entry.id) if job_entry.id is not None else None,
                )

        if query or location:
            self._set_status(
                f"Narrowed to {len(filtered)} of {total} jobs"
            )
        else:
            message = f"{total} jobs found"
            if self.search_notes:
                note_count = len(self.search_notes)
                plural = "" if note_count == 1 else "s"
                message += f" ({note_count} note{plural})"
            self._set_status(message)

    def _filter(
        self,
        jobs: List[Job],
        query: str,
        location: str = "",
    ) -> List[Job]:
        """Return only the jobs matching the query and location.

        Args:
            jobs: The full job list to filter.
            query: The keyword filter text.
            location: The location filter text.

        Returns:
            The subset of ``jobs`` whose key fields contain the query and
            whose location contains the location text.
        """
        lower_query = (query or "").lower().strip()
        lower_location = (location or "").lower().strip()
        return [
            job_entry for job_entry in jobs
            if self._matches(job_entry, lower_query, lower_location)
        ]

    @staticmethod
    def _matches(
        job: Job,
        lower_query: str,
        lower_location: str = "",
    ) -> bool:
        """Case-insensitive substring check across key fields.

        Args:
            job: The job to test.
            lower_query: The lower-cased keyword filter text.
            lower_location: The lower-cased location filter text.

        Returns:
            True when the job matches both the keyword query and the
            location filter (empty filters match everything).
        """
        if lower_query:
            haystack = " ".join([
                job.title or "",
                job.company or "",
                job.location or "",
                job.description or "",
                " ".join(job.tags) if job.tags else "",
            ]).lower()
            if lower_query not in haystack:
                return False
        if lower_location:
            if lower_location not in (job.location or "").lower():
                return False
        return True

    @staticmethod
    def _dedupe(jobs: List[Job]) -> List[Job]:
        """Remove duplicate jobs across sources by (title, company).

        Args:
            jobs: The combined job list, possibly with duplicates.

        Returns:
            A list with one entry per distinct (title, company); jobs with
            an empty title and company fall back to their ID for the key.
        """
        seen_keys: set = set()
        deduplicated: List[Job] = []
        for job_entry in jobs:
            title = (job_entry.title or "").lower()
            company = (job_entry.company or "").lower()
            dedupe_key = (title, company) if (title or company) else getattr(job_entry, "id", None)
            if dedupe_key is not None and dedupe_key not in seen_keys:
                seen_keys.add(dedupe_key)
                deduplicated.append(job_entry)
        return deduplicated

    def _set_loading(self, is_loading: bool) -> None:
        """Toggle the loading state for both inputs and the search button.

        Args:
            is_loading: True to disable the controls while a search runs,
                False to re-enable them.
        """
        self.is_loading = is_loading
        self.query_one("#search_button", Button).disabled = is_loading
        self.query_one("#search_input", Input).disabled = is_loading
        self.query_one("#location_input", Input).disabled = is_loading

    def _disable_button(self, disabled: bool) -> None:
        """Backwards-compatible alias for :meth:`_set_loading`.

        Args:
            disabled: True to disable the controls, False to re-enable them.
        """
        self._set_loading(disabled)

    def _set_status(self, message: str) -> None:
        """Update the status line under the results window.

        Args:
            message: The new status message to display.
        """
        self.query_one("#search_results_title", StatusText).set_message(message)