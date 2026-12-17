"""
Resume screen for the JobHunt TUI.

Lets the user pick a DOCX resume, previews its parsed profile (auto-syncing
it to the database for fit scoring), and generates/saves tailored resumes
and cover letters for a selected job. When no job is preselected from the
Jobs screen, generation offers a picker of the user's favourited jobs (or
guides them to the Jobs screen when nothing is favourited yet).
"""
import asyncio
import logging

from textual.containers import Container
from textual.widgets import Button, Select, Static

from jobhunt.resume import ResumeManager
from ..components import ActionButton, ButtonRow, ScrollableTextWindow, StatusText
from .base import BaseScreen

logger = logging.getLogger(__name__)


class ResumeScreen(BaseScreen):
    """Resume management screen: select, preview, tailor, cover letter."""

    def __init__(self, database=None):
        super().__init__(name="resume", database=database)
        self.resume_manager = None
        self._selected_resume = None
        self._selected_job_id = None
        self._selected_job_description = None
        self._selected_company = None
        self._last_tailored = None
        self._last_cover_letter = None
        #: Which generation the favourites picker should continue with once
        #: a job is chosen (``"tailored"`` or ``"cover_letter"``).
        self._pending_generation_kind: str | None = None

    def _get_content(self):
        """Compose the resume management body.

        Returns:
            A container with the title, resume selector, status line, the
            read-only preview, the hidden favourites job picker, and the
            generation/save buttons (ids kept).
        """
        go_to_jobs_btn = ActionButton("Go to Jobs", id="go_to_jobs_btn")
        go_to_jobs_btn.display = False
        return Container(
            self._title("Resume Management", id="resume_title"),
            Static("Select a resume file:", id="resume_select_label"),
            Select(
                options=[],
                id="resume_select",
            ),
            self._status("", id="resume_status"),
            self._build_job_picker(),
            ScrollableTextWindow(id="resume_preview"),
            ButtonRow(
                ActionButton("Generate Tailored Resume", id="generate_tailored_btn", disabled=True),
                ActionButton("Generate Cover Letter", id="generate_cover_letter_btn", disabled=True),
                ActionButton("Save to Outputs", id="save_outputs_btn", disabled=True),
                go_to_jobs_btn,
            ),
            id="resume_content",
        )

    def _build_job_picker(self) -> Container:
        """Build the hidden picker used to choose a favourited job.

        Returns:
            A container (id ``#favourite_job_picker``) holding the picker
            label, the favourited-jobs selector (id
            ``#favourite_job_select``), and the confirm button (id
            ``#use_favourite_job_btn``). Hidden until a generation is
            requested without a resolvable job.
        """
        picker = Container(
            Static("Pick a favourited job:", id="favourite_job_label"),
            Select(options=[], id="favourite_job_select"),
            ActionButton("Use Selected Job", id="use_favourite_job_btn"),
            id="favourite_job_picker",
        )
        picker.display = False
        return picker

    def on_mount(self) -> None:
        """Populate the resume selector from the configured resume directory."""
        try:
            self.resume_manager = ResumeManager()
            resumes = self.resume_manager.list_available_resumes()
            select = self.query_one("#resume_select", Select)
            select.set_options([(name, name) for name in resumes])
        except FileNotFoundError as error:
            self.query_one("#resume_status", StatusText).set_message(f"⚠ {error}")
        except Exception as error:
            logger.exception("ResumeScreen on_mount failed")
            self.query_one("#resume_status", StatusText).set_message(f"Error: {error}")

    def on_select_changed(self, event: Select.Changed) -> None:
        """React to a resume selection.

        Args:
            event: The select-changed event; changes coming from the
                favourites job picker are confirmed by its own button, so
                only ``#resume_select`` changes are handled here.
        """
        if getattr(event.control, "id", None) != "resume_select":
            return
        if event.value is Select.BLANK:
            return
        self._selected_resume = event.value
        self._update_resume_preview(event.value)

    def _update_resume_preview(self, filename: str) -> None:
        """Preview a resume and auto-save its profile to the database.

        Args:
            filename: The DOCX filename (within the resumes dir) to load.
        """
        try:
            profile = self.resume_manager.load_profile_from_docx(filename)
            lines = [
                f"Name: {profile.name}",
                f"Email: {profile.email}",
                f"Phone: {profile.phone}",
                "",
                f"Summary: {profile.summary}",
                "",
                "Skills:",
            ]
            for skill in profile.skills:
                lines.append(f"  • {skill}")
            lines.append("")
            lines.append("Experience:")
            for exp in profile.experience:
                lines.append(f"  {exp.title}:")
                for bullet in exp.bullets:
                    lines.append(f"    • {bullet}")

            self.query_one("#resume_preview", ScrollableTextWindow).text = "\n".join(lines)
            self.query_one("#generate_tailored_btn", Button).disabled = False
            self.query_one("#generate_cover_letter_btn", Button).disabled = False

            # Auto-save profile to database for Fit scoring
            if self.database is not None:
                try:
                    db_profile = self.resume_manager.to_db_profile(profile)
                    self.database.save_profile(db_profile)
                    self.query_one("#resume_status", StatusText).set_message("✓ Profile synced for Fit scoring")
                except Exception as save_error:
                    logger.warning(f"Failed to save profile to database: {save_error}")
        except Exception as error:
            logger.exception("Failed to load resume preview")
            self.query_one("#resume_status", StatusText).set_message(f"Error loading resume: {error}")
            self.query_one("#resume_preview", ScrollableTextWindow).text = ""
            self.query_one("#generate_tailored_btn", Button).disabled = True
            self.query_one("#generate_cover_letter_btn", Button).disabled = True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle the generation/save buttons.

        Args:
            event: The button-pressed event; routes to the requested action
                and delegates everything else to the base.
        """
        super().on_button_pressed(event)
        if event.button.id == "generate_tailored_btn":
            self._generate_tailored_resume()
        elif event.button.id == "generate_cover_letter_btn":
            self._generate_cover_letter()
        elif event.button.id == "save_outputs_btn":
            self._save_outputs()
        elif event.button.id == "use_favourite_job_btn":
            self._use_favourite_job()
        elif event.button.id == "go_to_jobs_btn":
            self.app.switch_screen("jobs")

    def _resolve_selected_job(self, job_id_override: str = None) -> tuple:
        """Helper function to resolve job details from the selected job.

        Args:
            job_id_override: An explicit job id to use instead of the
                app's currently selected job.

        Returns:
            A ``(job, job_id, company)`` tuple, or ``(None, None, None)``
            when no job could be resolved.
        """
        if job_id_override is not None:
            job_id = job_id_override
        elif self.app.selected_job_id is not None:
            job_id = self.app.selected_job_id
        elif self._selected_job_id is not None:
            # A job chosen through the favourites picker: it stays valid
            # until the user selects a different job on the Jobs screen.
            job_id = self._selected_job_id
        else:
            return None, None, None

        # Get job from database
        if self.database is not None:
            job_entry = self.database.get_job(job_id)
            if job_entry:
                return job_entry, job_entry.id, job_entry.company
        return None, None, None

    def _generate_tailored_resume(self) -> None:
        """Generate a tailored resume for the selected job in the background.

        Validation runs inline; the blocking DOCX parse and LLM call run in
        a worker so the UI stays responsive and the loading bar animates.
        When no job can be resolved, the favourites picker (or the empty
        state) takes over and generation resumes once a job is chosen.
        """
        self._pending_generation_kind = "tailored"
        if self._validate_generation_request() is None:
            return

        self.query_one("#resume_status", StatusText).set_message("Generating tailored resume...")
        self._set_generation_buttons_disabled(True)
        self._run_worker(
            self._async_generate_tailored_resume,
            "resume",
            loading_message="Generating tailored resume…",
        )

    async def _async_generate_tailored_resume(self) -> None:
        """Run the blocking tailored-resume generation off the event loop."""
        try:
            profile = await asyncio.to_thread(
                self.resume_manager.load_profile_from_docx, self._selected_resume
            )
            tailored = await asyncio.to_thread(
                self.resume_manager.generate_tailored_resume,
                profile,
                self._selected_job_description,
                agent=self.agent,
            )
            self.call_after_refresh(self._apply_tailored_resume, tailored)
        except Exception as error:
            logger.exception("Tailored resume generation failed")
            self.call_after_refresh(self._generation_failed, error)

    def _apply_tailored_resume(self, tailored) -> None:
        """Render the generated tailored resume and enable saving.

        Args:
            tailored: The generated tailored-resume result.
        """
        lines = [f"Summary: {tailored.summary}", "", "Skills:"]
        for skill in tailored.updated_skills:
            lines.append(f"  • {skill}")
        lines.append("")
        lines.append("Tailored Experience:")
        for bullet in tailored.tailored_sections.get("experience", []):
            lines.append(f"  • {bullet}")

        self.query_one("#resume_preview", ScrollableTextWindow).text = "\n".join(lines)
        self.query_one("#resume_status", StatusText).set_message("✓ Tailored resume generated")
        self._last_tailored = tailored
        # Capture the job info when generation succeeds
        self._last_tailored_job_id = self._selected_job_id
        self._last_tailored_company = self._selected_company
        self.query_one("#save_outputs_btn", Button).disabled = False
        self._set_generation_buttons_disabled(False)

    def _generate_cover_letter(self) -> None:
        """Generate a cover letter for the selected job in the background.

        Validation runs inline; the blocking DOCX parse and LLM call run in
        a worker so the UI stays responsive and the loading bar animates.
        When no job can be resolved, the favourites picker (or the empty
        state) takes over and generation resumes once a job is chosen.
        """
        self._pending_generation_kind = "cover_letter"
        if self._validate_generation_request() is None:
            return

        self.query_one("#resume_status", StatusText).set_message("Generating cover letter...")
        self._set_generation_buttons_disabled(True)
        self._run_worker(
            self._async_generate_cover_letter,
            "resume",
            loading_message="Generating cover letter…",
        )

    async def _async_generate_cover_letter(self) -> None:
        """Run the blocking cover-letter generation off the event loop."""
        try:
            profile = await asyncio.to_thread(
                self.resume_manager.load_profile_from_docx, self._selected_resume
            )
            cover_letter = await asyncio.to_thread(
                self.resume_manager.generate_cover_letter,
                profile,
                self._selected_job_description,
                company_name=self._selected_company,
                agent=self.agent,
            )
            self.call_after_refresh(self._apply_cover_letter, cover_letter)
        except Exception as error:
            logger.exception("Cover letter generation failed")
            self.call_after_refresh(self._generation_failed, error)

    def _apply_cover_letter(self, cover_letter) -> None:
        """Render the generated cover letter and enable saving.

        Args:
            cover_letter: The generated cover-letter result.
        """
        self.query_one("#resume_preview", ScrollableTextWindow).text = cover_letter.content
        self.query_one("#resume_status", StatusText).set_message("✓ Cover letter generated")
        self._last_cover_letter = cover_letter
        # Capture the job info when generation succeeds
        self._last_cover_letter_job_id = self._selected_job_id
        self._last_cover_letter_company = self._selected_company
        self.query_one("#save_outputs_btn", Button).disabled = False
        self._set_generation_buttons_disabled(False)

    def _validate_generation_request(self):
        """Check that a resume and job are resolvable before generating.

        Returns:
            The resolved job entry, or ``None`` when generation cannot
            proceed yet (the status line explains why; a missing job
            selection opens the favourites picker or the empty state
            instead of dead-ending).
        """
        if self._is_busy("resume"):
            self.query_one("#resume_status", StatusText).set_message(
                "Generation already in progress…"
            )
            return None
        if not self._selected_resume:
            self.query_one("#resume_status", StatusText).set_message("Select a resume first")
            return None

        job_entry = self._resolve_generation_job()
        if job_entry is None:
            return None

        self._selected_job_description = job_entry.description
        self._selected_company = job_entry.company
        self._selected_job_id = job_entry.id
        return job_entry

    def _resolve_generation_job(self):
        """Resolve which job to tailor for, offering the picker when needed.

        A job preselected on the Jobs screen (or already chosen through
        the picker) is used as-is. When nothing is selected, the list of
        favourited jobs is offered instead; when nothing is favourited,
        the empty state guides the user to the Jobs screen.

        Returns:
            The resolved job entry, or ``None`` when the user must pick a
            job first (the picker or the empty state has been shown).
        """
        job_entry, job_id, company = self._resolve_selected_job()
        if job_entry is not None:
            self._hide_job_picker()
            return job_entry

        if self.app.selected_job_id is not None or self._selected_job_id is not None:
            self._hide_job_picker()
            self.query_one("#resume_status", StatusText).set_message(
                "Selected job not found in database"
            )
            return None

        favourited_jobs = self._favourited_jobs()
        if not favourited_jobs:
            self._show_favourites_empty_state()
            return None
        self._show_job_picker(favourited_jobs)
        return None

    def _favourited_jobs(self) -> list:
        """List the favourited jobs from the database.

        Returns:
            The favourited job entries, or an empty list when no database
            is available.
        """
        if self.database is None:
            return []
        return self.database.list_favourited_jobs()

    def _show_job_picker(self, favourited_jobs: list) -> None:
        """Show the favourites picker so the user can choose the job.

        Args:
            favourited_jobs: The favourited jobs to offer as picker
                options.
        """
        select = self.query_one("#favourite_job_select", Select)
        select.set_options([
            (f"{job_entry.title} — {job_entry.company}", job_entry.id)
            for job_entry in favourited_jobs
        ])
        self.query_one("#go_to_jobs_btn", Button).display = False
        self.query_one("#favourite_job_picker", Container).display = True
        self.query_one("#resume_status", StatusText).set_message(
            "Choose one of your favourited jobs, then select 'Use Selected Job'."
        )

    def _hide_job_picker(self) -> None:
        """Hide the favourites picker and the go-to-jobs fallback button."""
        self.query_one("#favourite_job_picker", Container).display = False
        self.query_one("#go_to_jobs_btn", Button).display = False

    def _show_favourites_empty_state(self) -> None:
        """Explain why generation stopped and offer a path to favourites.

        Shown when no job is preselected and nothing is favourited yet, so
        the user is guided to the Jobs screen instead of hitting a dead-end
        error.
        """
        self._hide_job_picker()
        self.query_one("#go_to_jobs_btn", Button).display = True
        self.query_one("#resume_status", StatusText).set_message(
            "No favourited jobs yet — add jobs to favourites from the Jobs "
            "screen (open a job's row menu), then generate here."
        )

    def _use_favourite_job(self) -> None:
        """Continue the pending generation for the job chosen in the picker.

        Reads the picker selection, stores it as this screen's selected
        job, hides the picker, and restarts the generation the user
        originally requested.
        """
        select = self.query_one("#favourite_job_select", Select)
        job_id = select.value
        if not isinstance(job_id, str) or not job_id:
            self.query_one("#resume_status", StatusText).set_message(
                "Pick one of your favourited jobs first"
            )
            return

        job_entry = self.database.get_job(job_id) if self.database is not None else None
        if job_entry is None:
            self.query_one("#resume_status", StatusText).set_message(
                "Selected job not found in database"
            )
            return

        self._hide_job_picker()
        self._selected_job_id = job_entry.id
        self._selected_job_description = job_entry.description
        self._selected_company = job_entry.company
        if self._pending_generation_kind == "cover_letter":
            self._generate_cover_letter()
        else:
            self._generate_tailored_resume()

    def _set_generation_buttons_disabled(self, disabled: bool) -> None:
        """Disable the generation buttons and resume selector while a worker runs.

        The resume selector is included because changing it re-enables the
        generate buttons via :meth:`_update_resume_preview`, which would let
        the user re-trigger generation mid-run.

        Args:
            disabled: True to disable the controls, False to re-enable them.
        """
        self.query_one("#generate_tailored_btn", Button).disabled = disabled
        self.query_one("#generate_cover_letter_btn", Button).disabled = disabled
        self.query_one("#resume_select", Select).disabled = disabled

    def _generation_failed(self, error: Exception) -> None:
        """Surface a generation failure in the status line and re-enable buttons.

        The traceback is logged by the worker's ``except`` block (the
        callback runs outside any exception context, so ``logger.exception``
        here would log ``NoneType: None`` instead of the real traceback).

        Args:
            error: The exception raised during generation.
        """
        self.query_one("#resume_status", StatusText).set_message(f"Error: {error}")
        self._set_generation_buttons_disabled(False)

    def _save_outputs(self) -> None:
        """Save the latest generated resume/cover letter to disk."""
        # Check if generation happened and the job is known
        if self._last_tailored is None and self._last_cover_letter is None:
            self.query_one("#resume_status", StatusText).set_message("No generated output to save")
            return

        # Use the captured job info from generation time instead of current selection
        job_id = None
        company = None
        if self._last_tailored is not None:
            job_id = self._last_tailored_job_id
            company = self._last_tailored_company
        elif self._last_cover_letter is not None:
            job_id = self._last_cover_letter_job_id
            company = self._last_cover_letter_company

        if job_id is None or company is None:
            # Snapshots should always be set when generation succeeds.
            # If we reach here, something went wrong — warn rather than
            # silently falling back to the current selection.
            self.query_one("#resume_status", StatusText).set_message(
                "Warning: Could not determine which job to save for. "
                "Please regenerate and save immediately."
            )
            return

        # Save tailored resume if available
        saved_paths = []
        if self._last_tailored is not None:
            try:
                paths = self.resume_manager.save_tailored_resume(
                    self._last_tailored, company, job_id
                )
                if paths["docx"]:
                    saved_paths.append(f"DOCX: {paths['docx']}")
                if paths["pdf"]:
                    saved_paths.append(f"PDF: {paths['pdf']}")
            except Exception as error:
                self.query_one("#resume_status", StatusText).set_message(f"Error saving resume: {error}")
                return

        # Save cover letter if available
        if self._last_cover_letter is not None:
            try:
                path = self.resume_manager.save_cover_letter_to_output(
                    self._last_cover_letter, company, job_id
                )
                saved_paths.append(f"Cover letter: {path}")
            except Exception as error:
                self.query_one("#resume_status", StatusText).set_message(f"Error saving cover letter: {error}")
                return

        # Report saved paths in status widget
        if saved_paths:
            status_message = "✓ Saved: " + ", ".join(saved_paths)
            self.query_one("#resume_status", StatusText).set_message(status_message)
        else:
            self.query_one("#resume_status", StatusText).set_message("No files saved")