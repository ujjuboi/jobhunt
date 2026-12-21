"""
Chat screen for the JobHunt TUI.

An interactive transcript with the agent, streaming reply text as chunks
arrive (when the agent exposes ``chat_stream``) or falling back to blocking
``chat`` replies, with errors surfaced in-line rather than polluting the
conversation history. The selected resume (or the profile synced to the
database) is injected as system context, and agent replies are rendered from
Markdown.
"""
import asyncio
import logging
import threading
from dataclasses import dataclass
from typing import Any, Dict, List

from rich.console import RenderableType
from rich.markdown import Markdown
from rich.segment import Segment
from rich.text import Text
from textual.containers import Container, Horizontal
from textual.widgets import Button, Input, LoadingIndicator, RichLog, Select, Static

from ...config import get_user_config
from ...db import JobHuntDB
from ...models import Job
from ...resume import ResumeManager
from ..components import ActionButton, ButtonRow
from .base import BaseScreen

logger = logging.getLogger(__name__)


def _max_job_context_chars() -> int:
    """Return the configured character limit for job descriptions.

    Returns:
        The ``context.max_job_context_chars`` value from the user config.
    """
    return get_user_config().context.max_job_context_chars


def _max_resume_context_chars() -> int:
    """Return the configured character limit for resume profiles.

    Returns:
        The ``context.max_resume_context_chars`` value from the user config.
    """
    return get_user_config().context.max_resume_context_chars


def _truncate_to_limit(text: str, limit: int, label: str) -> str:
    """Truncate ``text`` to at most ``limit`` characters on a line boundary.

    Cutting on the last newline before the limit keeps the retained head
    readable (no bullet or sentence is sliced mid-line). When the text is
    truncated, a marker records how many characters were omitted so the user
    and the model know the block is incomplete.

    Args:
        text: The text to truncate.
        limit: Maximum number of characters to keep from ``text``.
        label: Label used in the truncation marker (e.g. ``"description"``).

    Returns:
        ``text`` unchanged when it fits within ``limit``; otherwise the
        truncated head followed by the omission marker.
    """
    if len(text) <= limit:
        return text
    head = text[:limit]
    last_newline = head.rfind("\n")
    if last_newline > 0:
        head = head[:last_newline]
    omitted = len(text) - len(head)
    return (
        f"{head}\n… ({label} truncated: {omitted:,} of {len(text):,} "
        "characters omitted)"
    )


def _profile_value(profile: Any, field: str, default: Any = "") -> Any:
    """Read a field from either a parsed or a database profile.

    Args:
        profile: A ``resume.Profile``, a ``models.Profile``, or a mapping.
        field: The field name to read.
        default: The value to return when the field is absent or ``None``.

    Returns:
        The field value, or ``default`` when it is missing or ``None``.
    """
    if isinstance(profile, dict):
        value = profile.get(field, default)
    else:
        value = getattr(profile, field, default)
    return default if value is None else value


def _format_profile_section(section: Any) -> List[str]:
    """Render one experience/education/project entry as context lines.

    Args:
        section: A ``ResumeSection`` or a database dictionary describing one
            entry of a resume section.

    Returns:
        Plain-text lines describing the entry (title, content, bullets).
    """
    if isinstance(section, dict):
        title = section.get("title") or ""
        content = section.get("content") or ""
        bullets = section.get("bullets") or []
    else:
        title = getattr(section, "title", "") or ""
        content = getattr(section, "content", "") or ""
        bullets = getattr(section, "bullets", []) or []

    lines: List[str] = []
    if title:
        lines.append(f"- {title}")
    if content:
        lines.append(f"  {content}")
    for bullet in bullets:
        if bullet:
            lines.append(f"  - {bullet}")
    return lines


def build_resume_context(
    profile: Any,
    source: str | None = None,
    max_chars: int | None = None,
) -> str:
    """Describe a candidate profile for the model.

    Accepts either the parsed resume profile or the profile stored in the
    database so the same context works for a selected DOCX and for the
    database fallback.

    Args:
        profile: A ``resume.Profile`` or ``models.Profile`` describing the
            candidate.
        source: Optional label for where the profile came from (for example
            the selected resume filename).
        max_chars: Optional character limit for the rendered context; when
            ``None``, the configured ``context.max_resume_context_chars``
            limit is used.

    Returns:
        A block of text with the candidate's contact details, summary,
        skills, experience, education, certifications, and projects, ready
        to be used as chat context. Long profiles are truncated on a line
        boundary with an omission marker. Returns an empty string when
        ``profile`` is ``None``.
    """
    if profile is None:
        return ""

    lines = ["The user's resume/profile (candidate background):"]
    if source:
        lines.append(f"Source: {source}")

    for label, field in (
        ("Name", "name"),
        ("Email", "email"),
        ("Phone", "phone"),
        ("Location", "location"),
        ("LinkedIn", "linkedin_url"),
    ):
        value = _profile_value(profile, field, "")
        if value:
            lines.append(f"{label}: {value}")

    summary = _profile_value(profile, "summary", "")
    if summary:
        lines.extend(["", "Summary:", str(summary)])

    skills = _profile_value(profile, "skills", []) or []
    if skills:
        lines.extend(["", "Skills:", ", ".join(str(skill) for skill in skills)])

    for heading, field in (
        ("Experience", "experience"),
        ("Education", "education"),
        ("Projects", "projects"),
    ):
        sections = _profile_value(profile, field, []) or []
        if sections:
            lines.extend(["", f"{heading}:"])
            for section in sections:
                lines.extend(_format_profile_section(section))

    certifications = _profile_value(profile, "certifications", []) or []
    if certifications:
        lines.extend(["", "Certifications:"])
        for certification in certifications:
            lines.append(f"- {certification}")

    context = "\n".join(lines)
    limit = max_chars if max_chars is not None else _max_resume_context_chars()
    return _truncate_to_limit(context, limit, "resume context")


def build_job_context(job_entry: Job, max_chars: int | None = None) -> str:
    """Describe a job for the model.

    Args:
        job_entry: The job to describe.
        max_chars: Optional character limit for the description; when
            ``None``, the configured ``context.max_job_context_chars``
            limit is used.

    Returns:
        A block of text with the job's metadata and description, ready to
        be used as chat context. Long descriptions are truncated on a line
        boundary with an omission marker.
    """
    limit = max_chars if max_chars is not None else _max_job_context_chars()
    description = _truncate_to_limit(job_entry.description or "", limit, "description")
    posted = (
        job_entry.posted_date.strftime("%Y-%m-%d")
        if job_entry.posted_date
        else "N/A"
    )
    lines = [
        "The user is asking about this job posting:",
        f"Title: {job_entry.title}",
        f"Company: {job_entry.company}",
        f"Location: {job_entry.location or 'N/A'}",
        f"Posted: {posted}",
        f"Job ID: {job_entry.id}",
        f"URL: {job_entry.url or 'N/A'}",
        "",
        "Description:",
        description,
    ]
    return "\n".join(lines)


class _LabelledMarkdown:
    """Render a literal label followed inline by Markdown content.

    Agent replies use this so the ``Agent: `` prefix stays on the first line
    while the reply itself is rendered with Rich's Markdown renderer (bold,
    lists, inline code, headings, tables, ...). The label is emitted as a
    literal text segment so markup-looking text in the label never parses.

    Args:
        label: The literal prefix to show before the Markdown content.
        markdown: The Markdown text of the reply.
        label_style: Rich style name applied to the label.
    """

    def __init__(
        self, label: str, markdown: str = "", label_style: str = "green"
    ) -> None:
        self.label = label
        self.markdown = markdown
        self.label_style = label_style

    def __rich_console__(self, console, options):
        """Yield the label segment followed by the rendered Markdown.

        Args:
            console: The Rich console doing the rendering.
            options: The render options for the current width.

        Yields:
            Rich segments for the complete labelled line.
        """
        yield Segment(self.label, console.get_style(self.label_style))
        yield from console.render(Markdown(self.markdown), options)


@dataclass
class _TranscriptEntry:
    """One entry in the chat transcript.

    Args:
        plain: Plain-text representation used by ``ChatScreen.transcript``.
        renderable: Rich renderable written to the ``RichLog`` transcript.
        kind: Entry kind (``"text"``, ``"context"``, ``"thinking"``,
            ``"marker"``, or ``"agent"``) used for in-place updates.
    """

    plain: str
    renderable: RenderableType
    kind: str = "text"


class ChatScreen(BaseScreen):
    """Screen for chatting with the JobHunt agent."""

    THINKING_TEXT = "Thinking..."
    MAX_REPLY_CHARS = 20000
    #: The question pre-filled in the input when a job is loaded as context.
    JOB_CONTEXT_PROMPT = "What should I know about this job?"
    #: The tail inspected for periodicity. The reply must already be longer
    #: than ``LOOP_WINDOW * 2`` before the check runs, so a short but legitimately
    #: periodic fragment (a rule of ``-``, a table separator) cannot trip it.
    LOOP_WINDOW = 80
    LOOP_MAX_PERIOD = 20

    BINDINGS = [("escape", "stop_chat", "Stop")]

    def __init__(self, database: JobHuntDB | None = None) -> None:
        super().__init__(name="chat", database=database)
        self._base_system_prompt = get_user_config().prompts.system
        self._base_system_message: Dict[str, str] = {
            "role": "system",
            "content": self._base_system_prompt,
        }
        self.messages: List[Dict[str, str]] = [self._base_system_message]
        self._transcript_entries: List[_TranscriptEntry] = []
        self._generation_stop: threading.Event | None = None
        self._is_loading = False
        self._pending_job_context: Job | None = None
        self._job_context_message: Dict[str, str] | None = None
        self._job_context_entry: _TranscriptEntry | None = None
        self._jobs_by_id: Dict[str, Job] = {}
        self._job_option_ids: set[str] = set()
        self._selected_job_context_id: str | None = None
        self.resume_manager: ResumeManager | None = None
        self._selected_resume: str | None = None
        self._resume_context_message: Dict[str, str] | None = None
        self._resume_context_entry: _TranscriptEntry | None = None

    @property
    def transcript(self) -> str:
        """The transcript as plain text (markdown source for agent replies)."""
        return "".join(f"{entry.plain}\n" for entry in self._transcript_entries)

    @property
    def is_loading(self) -> bool:
        """Whether the agent is currently generating a reply."""
        return self._is_loading

    def _get_content(self):
        """Compose the chat body.

        Returns:
            A container with the page title, the resume context selector, the
            scrolling ``RichLog`` transcript (non-agent lines are literal Rich
            ``Text``; agent replies are Markdown renderables), the message
            input, and the Send/Stop buttons (ids preserved).
        """
        return Container(
            self._title("Agent Chat", id="chat_title"),
            Horizontal(
                Static("Job context:", id="chat_job_label"),
                Select(
                    options=[],
                    allow_blank=True,
                    prompt="No job selected",
                    id="chat_job_select",
                ),
                id="chat_job_row",
            ),
            Horizontal(
                Static("Resume context:", id="chat_resume_label"),
                Select(
                    options=[],
                    allow_blank=True,
                    prompt="No resume selected",
                    id="chat_resume_select",
                ),
                id="chat_resume_row",
            ),
            RichLog(id="chat_messages", markup=True, wrap=True),
            ButtonRow(
                Input(placeholder="Type your message...", id="chat_input"),
                LoadingIndicator(id="chat_loading"),
                ActionButton("Send", id="send_button"),
                ActionButton("Stop", id="stop_button", disabled=True),
            ),
            id="chat_content"
        )

    def on_mount(self) -> None:
        """Populate context choices, then show pending job/resume context."""
        self._load_resume_options()
        self._load_job_options()
        self._render_job_context()
        self._load_saved_resume_context()
        self._set_loading(False)

    def on_screen_resume(self) -> None:
        """Refresh saved job choices whenever the chat screen is shown."""
        super().on_screen_resume()
        if self.is_mounted:
            self._load_job_options()

    def _load_job_options(self) -> None:
        """Populate the job selector from the jobs saved in the database."""
        if self.database is None:
            jobs: List[Job] = []
        else:
            try:
                jobs = list(self.database.get_jobs())
            except Exception as error:
                logger.warning("Could not list jobs for chat context: %s", error)
                return
        self._jobs_by_id = {job_entry.id: job_entry for job_entry in jobs}
        self._job_option_ids = set(self._jobs_by_id)
        select = self.query_one("#chat_job_select", Select)
        current_value = select.value
        select.set_options(
            [
                (f"{job_entry.title} — {job_entry.company}", job_entry.id)
                for job_entry in jobs
            ]
        )
        if current_value in self._job_option_ids:
            try:
                select.value = current_value
            except Exception as error:
                logger.warning("Could not restore chat job selection: %s", error)

    def _load_resume_options(self) -> None:
        """Populate the resume selector from the configured resume directory."""
        try:
            if self.resume_manager is None:
                self.resume_manager = ResumeManager()
            resumes = self.resume_manager.list_available_resumes()
            select = self.query_one("#chat_resume_select", Select)
            select.set_options([(name, name) for name in resumes])
        except FileNotFoundError as error:
            logger.info("No resume directory for chat context: %s", error)
        except Exception as error:
            logger.warning("Could not list resumes for chat context: %s", error, exc_info=True)

    def _load_saved_resume_context(self) -> None:
        """Use the profile synced to the database when no resume is selected."""
        if self._selected_resume is not None or self.database is None:
            return
        try:
            profile = self.database.get_profile()
        except Exception as error:
            logger.warning("Could not load saved profile for chat context: %s", error)
            return
        if profile is not None:
            self._apply_resume_context(
                profile, source="saved profile", fallback=True
            )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Send the submitted input text.

        Args:
            event: The input-submitted event.
        """
        self._send(event.value)

    def set_job_context(self, job_entry: Job) -> None:
        """Pre-load (or replace) a job as context for the next chat turn.

        The job is added to the conversation as a system message (so the
        model treats it as background, not as something the user said) and
        echoed in the transcript so the user can see what the agent knows.
        The input is pre-filled with a starter question the user can edit
        or send as-is.

        The screen does not have to be open yet: when it is not mounted the
        transcript and the input are updated as soon as it is.

        Args:
            job_entry: The job to describe to the agent.
        """
        self._apply_job_context(job_entry)

    def _apply_job_context(self, job_entry: Job, prefill: bool = True) -> None:
        """Inject a job as system context and echo a summary line.

        Replacing the context removes the previous job system message and
        updates the existing transcript echo in place.

        Args:
            job_entry: The job to describe to the agent.
            prefill: Whether to pre-fill the starter question in the input.
        """
        self._remove_job_system_message()
        message = {"role": "system", "content": build_job_context(job_entry)}
        self.messages.append(message)
        self._job_context_message = message
        self._selected_job_context_id = job_entry.id
        self._pending_job_context = job_entry
        if self.is_mounted:
            self._render_job_context(prefill=prefill)

    def _render_job_context(self, prefill: bool = True) -> None:
        """Show the pending job context in the transcript and the input.

        Args:
            prefill: Whether to pre-fill the starter question in the input.
        """
        job_entry = self._pending_job_context
        if job_entry is None:
            return
        self._pending_job_context = None
        summary = f"{job_entry.title} at {job_entry.company}"
        entry = _TranscriptEntry(
            plain=f"Job context: {summary}",
            renderable=Text.assemble(("Job context: ", "bold cyan"), (summary, "")),
            kind="context",
        )
        replaced = False
        if self._job_context_entry is not None:
            for index, existing in enumerate(self._transcript_entries):
                if existing is self._job_context_entry:
                    self._transcript_entries[index] = entry
                    replaced = True
                    break
        if not replaced:
            self._transcript_entries.append(entry)
        self._job_context_entry = entry
        self._render_transcript()
        if prefill:
            self.query_one("#chat_input", Input).value = self.JOB_CONTEXT_PROMPT
        if job_entry.id in self._job_option_ids:
            select = self.query_one("#chat_job_select", Select)
            if select.value != job_entry.id:
                try:
                    select.value = job_entry.id
                except Exception as error:
                    logger.warning(
                        "Could not sync chat job selection: %s", error
                    )

    def _remove_job_system_message(self) -> None:
        """Drop the previously injected job system message, if any."""
        if self._job_context_message is None:
            return
        self.messages[:] = [
            message
            for message in self.messages
            if message is not self._job_context_message
        ]
        self._job_context_message = None
        self._selected_job_context_id = None

    def clear_job_context(self) -> None:
        """Remove the job context from the conversation and transcript."""
        self._pending_job_context = None
        changed = self._job_context_message is not None
        self._remove_job_system_message()
        if self._job_context_entry is not None:
            self._transcript_entries[:] = [
                entry
                for entry in self._transcript_entries
                if entry is not self._job_context_entry
            ]
            self._job_context_entry = None
            changed = True
        if changed and self.is_mounted:
            self._render_transcript()
        if self.is_mounted:
            select = self.query_one("#chat_job_select", Select)
            if select.value not in (Select.NULL, Select.BLANK):
                select.value = Select.NULL

    def set_resume_context(self, profile: Any, source: str | None = None) -> None:
        """Set (or replace) the resume context injected into the conversation.

        Args:
            profile: The parsed or database profile to describe to the agent.
            source: Optional label for the profile's origin (for example the
                selected resume filename).
        """
        self._apply_resume_context(profile, source=source)

    def clear_resume_context(self) -> None:
        """Remove the resume context from the conversation and transcript."""
        self._clear_resume_context()

    def _apply_resume_context(
        self,
        profile: Any,
        source: str | None = None,
        fallback: bool = False,
    ) -> None:
        """Inject a profile as system context and echo a summary line.

        Replacing the context removes the previous resume system message and
        updates the existing transcript echo in place. An explicitly selected
        resume is appended as its own system message (like job context); the
        database-only fallback is merged into the base system prompt so no
        extra system turn is added when no file was chosen.

        Args:
            profile: The parsed or database profile to inject.
            source: Optional label for the profile's origin.
            fallback: True when using the database profile without an
                explicitly selected resume.
        """
        context = build_resume_context(profile, source=source)
        if not context:
            self._clear_resume_context()
            return
        self._remove_resume_system_message()
        if fallback:
            combined = (
                f"{self._base_system_prompt}\n\n{context}"
                if self._base_system_prompt
                else context
            )
            self._base_system_message["content"] = combined
            self._resume_context_message = self._base_system_message
        else:
            message = {"role": "system", "content": context}
            self.messages.append(message)
            self._resume_context_message = message

        name = str(_profile_value(profile, "name", "") or "Candidate")
        summary = f"{name} ({source})" if source else name
        entry = _TranscriptEntry(
            plain=f"Resume context: {summary}",
            renderable=Text.assemble(("Resume context: ", "bold cyan"), (summary, "")),
            kind="context",
        )
        replaced = False
        if self._resume_context_entry is not None:
            for index, existing in enumerate(self._transcript_entries):
                if existing is self._resume_context_entry:
                    self._transcript_entries[index] = entry
                    replaced = True
                    break
        if not replaced:
            self._transcript_entries.append(entry)
        self._resume_context_entry = entry
        if self.is_mounted:
            self._render_transcript()

    def _remove_resume_system_message(self) -> None:
        """Restore the base system prompt without resume context, if active."""
        if self._resume_context_message is None:
            return
        if self._resume_context_message is self._base_system_message:
            self._base_system_message["content"] = self._base_system_prompt
        else:
            self.messages[:] = [
                message
                for message in self.messages
                if message is not self._resume_context_message
            ]
        self._resume_context_message = None

    def _clear_resume_context(self) -> None:
        """Remove resume context from messages and from the transcript."""
        changed = self._resume_context_message is not None
        self._remove_resume_system_message()
        if self._resume_context_entry is not None:
            self._transcript_entries[:] = [
                entry
                for entry in self._transcript_entries
                if entry is not self._resume_context_entry
            ]
            self._resume_context_entry = None
            changed = True
        if changed and self.is_mounted:
            self._render_transcript()

    def on_select_changed(self, event: Select.Changed) -> None:
        """Load or detach context when a selector changes.

        Args:
            event: The select-changed event; for the job selector a job id
                loads that saved job as context, for the resume selector a
                filename loads that DOCX's parsed profile, and the blank
                option detaches the corresponding context.
        """
        if event.select.id == "chat_job_select":
            self._on_job_selected(event.value)
            return
        if event.select.id != "chat_resume_select":
            return
        if event.value is Select.NULL or event.value is Select.BLANK:
            self._selected_resume = None
            self._clear_resume_context()
            return
        filename = str(event.value)
        self._selected_resume = filename
        if self.resume_manager is None:
            try:
                self.resume_manager = ResumeManager()
            except Exception as error:
                logger.warning("Could not open resume directory: %s", error)
                self._clear_resume_context()
                return
        try:
            profile = self.resume_manager.load_profile_from_docx(filename)
        except Exception as error:
            logger.warning(
                "Failed to load resume context from %s: %s",
                filename,
                error,
                exc_info=True,
            )
            self._clear_resume_context()
            return
        self._apply_resume_context(profile, source=filename)

    def _on_job_selected(self, value: Any) -> None:
        """Apply or clear the job context picked in the job selector.

        Args:
            value: The selected job id, or ``Select.NULL``/``Select.BLANK``
                to detach the current job context.
        """
        if value is Select.NULL or value is Select.BLANK:
            self.clear_job_context()
            return
        job_id = str(value)
        if (
            job_id == self._selected_job_context_id
            and self._job_context_message is not None
        ):
            return
        job_entry = self._jobs_by_id.get(job_id)
        if job_entry is None and self.database is not None:
            try:
                job_entry = self.database.get_job(job_id)
            except Exception as error:
                logger.warning("Could not load saved job %s: %s", job_id, error)
                job_entry = None
        if job_entry is None:
            logger.warning("Selected chat job context was not found: %s", job_id)
            self.clear_job_context()
            return
        self._apply_job_context(job_entry, prefill=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle the Send and Stop buttons.

        Args:
            event: The button-pressed event; ``send_button`` starts a chat
                turn and ``stop_button`` interrupts the in-flight reply,
                everything else is delegated to the base.
        """
        super().on_button_pressed(event)
        if event.button.id == "send_button":
            input_widget = self.query_one("#chat_input", Input)
            self._send(input_widget.value)
        elif event.button.id == "stop_button":
            self._stop_chat()

    def action_stop_chat(self) -> None:
        """Interrupt the in-flight chat reply (bound to the Esc key)."""
        self._stop_chat()

    def _stop_chat(self) -> None:
        """Cancel the in-flight reply so the conversation can continue.

        Best-effort: cancels the consumers in the ``chat`` and ``chat_stream``
        worker groups; an underlying network thread cannot be killed, but a
        looping stream stops producing between chunks.
        """
        if not self._is_busy("chat"):
            return
        if self._generation_stop is not None:
            self._generation_stop.set()
        for worker in list(self.workers):
            if worker.group in ("chat", "chat_stream"):
                worker.cancel()

    def _mark_stopped(self, note: str = "Stopped", suffix: str = "stopped") -> None:
        """Mark the transcript with a visible stop marker.

        Replaces the trailing ``Thinking...`` line when nothing was produced,
        otherwise appends a marker after the partial reply.

        Args:
            note: The marker text shown when no reply was produced.
            suffix: The trailing marker appended after a partial reply.
        """
        if (
            self._transcript_entries
            and self._transcript_entries[-1].kind == "thinking"
        ):
            entry = self._transcript_entries[-1]
            entry.plain = note
            entry.renderable = Text(note, style="yellow")
            entry.kind = "marker"
        else:
            self._append_entry(
                f" [{suffix}]",
                Text(f" [{suffix}]", style="yellow"),
                kind="marker",
            )
            return
        if self.is_mounted:
            self._render_transcript()

    def _is_runaway(self, text: str) -> bool:
        """Return True when a reply looks like a degenerate repetition loop.

        Guards against models that stream an endless repeat (e.g.
        ``Assistant: hi`` forever): either the reply exceeds a hard length cap
        or the tail of the reply is a single repeating block of at most
        ``LOOP_MAX_PERIOD`` chars repeated across ``LOOP_WINDOW`` chars.

        The periodicity check only runs once the reply already exceeds twice
        ``LOOP_WINDOW``, so a short but legitimately periodic fragment (a
        horizontal rule, a markdown table separator) is never mistaken for a
        runaway.

        Args:
            text: The accumulated reply text to inspect.

        Returns:
            True when the reply should be abandoned as a runaway.
        """
        if len(text) > self.MAX_REPLY_CHARS:
            return True
        if len(text) <= self.LOOP_WINDOW * 2:
            return False
        window = text[-self.LOOP_WINDOW:]
        for period in range(1, self.LOOP_MAX_PERIOD + 1):
            if len(window) < period * 4:
                continue
            if all(
                window[i] == window[i - period]
                for i in range(period, len(window))
            ):
                return True
        return False

    def _mark_repetition_loop(self) -> None:
        """Mark the transcript for a runaway reply and log a warning."""
        logger.warning("Chat reply abandoned: possible repetition loop")
        self._mark_stopped(
            "Reply stopped - possible repetition loop. Try a different chat model in Settings.",
            "stopped: possible repetition loop",
        )

    def _set_loading(self, loading: bool) -> None:
        """Toggle the generating state and the controls it locks.

        While the agent is generating, the chat loading indicator is shown,
        Send is disabled (so a second click cannot race the busy guard), and
        Stop is enabled so the user can interrupt the reply. When generation
        finishes or is cancelled, the reverse is applied.

        Args:
            loading: True while an agent reply is in flight.
        """
        self._is_loading = loading
        if not self.is_mounted:
            return
        self.query_one("#chat_loading", LoadingIndicator).display = loading
        self.query_one("#send_button", Button).disabled = loading
        self.query_one("#stop_button", Button).disabled = not loading

    def _set_stop_available(self, available: bool) -> None:
        """Enable or disable the Stop button along with the loading state.

        Args:
            available: True to enable the Stop button, False to disable it.
        """
        self._set_loading(available)

    def _send(self, text: str) -> None:
        """Queue a user message and ask the agent in the background.

        Args:
            text: The raw message text (stripped before sending).
        """
        text = text.strip()
        if not text or self._is_busy("chat"):
            return
        self.messages.append({"role": "user", "content": text})
        self._append_entry(
            f"You: {text}",
            Text.assemble(("You: ", "bold blue"), (text, "")),
            kind="user",
        )
        input_widget = self.query_one("#chat_input", Input)
        input_widget.value = ""
        self._append_entry(
            self.THINKING_TEXT,
            Text(self.THINKING_TEXT, style="dim"),
            kind="thinking",
        )
        self._generation_stop = threading.Event()
        self._set_loading(True)
        self._run_worker(self._ask_agent, "chat")

    def _render_transcript(self) -> None:
        """Re-render the full transcript into the RichLog widget.

        Clears the widget and writes each entry's renderable in order. Text
        entries are literal Rich :class:`~rich.text.Text` values (user and
        app-generated lines are never parsed as markup), while agent replies
        use :class:`_LabelledMarkdown` so Markdown is rendered as styled
        content rather than literal syntax.

        The full rewrite is required rather than an incremental append:
        :meth:`RichLog.write` starts a new rendered line on every call, so
        writing streamed chunks separately would split one reply across many
        lines. The reply size is bounded by :attr:`MAX_REPLY_CHARS`, which caps
        the worst-case re-render cost.
        """
        chat_log = self.query_one("#chat_messages", RichLog)
        chat_log.clear()
        for entry in self._transcript_entries:
            chat_log.write(entry.renderable)

    def _append_entry(
        self,
        plain: str,
        renderable: RenderableType,
        kind: str = "text",
        render: bool = True,
    ) -> _TranscriptEntry:
        """Append one transcript entry.

        Args:
            plain: Plain-text representation for ``transcript``.
            renderable: Rich renderable rendered into the ``RichLog``.
            kind: Entry kind used for in-place streaming updates.
            render: Whether to re-render the widget immediately.

        Returns:
            The appended transcript entry.
        """
        entry = _TranscriptEntry(plain=plain, renderable=renderable, kind=kind)
        self._transcript_entries.append(entry)
        if render and self.is_mounted:
            self._render_transcript()
        return entry

    def _append_error(self, message: str) -> None:
        """Append an error line with a red label and escaped message text.

        Args:
            message: The error text to display.
        """
        self._append_entry(
            f"Error: {message}",
            Text.assemble(("Error: ", "bold red"), (str(message), "red")),
            kind="error",
        )

    def _start_streaming_entry(self) -> _TranscriptEntry:
        """Replace the thinking line with an empty agent reply entry.

        Returns:
            The transcript entry updated as the reply streams in.
        """
        if (
            self._transcript_entries
            and self._transcript_entries[-1].kind == "thinking"
        ):
            entry = self._transcript_entries[-1]
            entry.plain = "Agent: "
            entry.renderable = _LabelledMarkdown("Agent: ", "")
            entry.kind = "agent"
            if self.is_mounted:
                self._render_transcript()
            return entry
        return self._append_entry(
            "Agent: ",
            _LabelledMarkdown("Agent: ", ""),
            kind="agent",
        )

    def _update_agent_entry(self, entry: _TranscriptEntry, reply: str) -> None:
        """Update a streamed agent reply entry and re-render.

        Args:
            entry: The transcript entry being streamed into.
            reply: The accumulated raw Markdown reply text.
        """
        entry.plain = f"Agent: {reply}"
        entry.renderable = _LabelledMarkdown("Agent: ", reply)
        if self.is_mounted:
            self._render_transcript()

    def _remove_entry(self, entry: _TranscriptEntry) -> None:
        """Remove an entry from the transcript and re-render.

        Args:
            entry: The transcript entry to remove.
        """
        self._transcript_entries[:] = [
            existing
            for existing in self._transcript_entries
            if existing is not entry
        ]
        if self.is_mounted:
            self._render_transcript()

    def _append_agent_reply(self, reply: str) -> None:
        """Append a complete non-streamed agent reply as Markdown.

        Args:
            reply: The raw Markdown reply text.
        """
        self._append_entry(
            f"Agent: {reply}",
            _LabelledMarkdown("Agent: ", reply),
            kind="agent",
        )

    def _finish_streaming_entry(self) -> None:
        """Finish a completed streamed reply entry.

        Entries are separate rendered lines, so the reply is already complete;
        this hook keeps the streaming flow symmetrical and forces a final
        render.
        """
        if self.is_mounted:
            self._render_transcript()

    async def _ask_agent(self) -> None:
        """Request a reply for the current conversation history.

        An unavailable agent (``_require_agent`` raising
        :class:`~jobhunt.app.components.AgentUnavailableError` when oMLX is
        unavailable/offline) is handled in-line by the ``except Exception``
        branch below: the cause is logged, shown as a status line in the
        transcript, and recorded in the history as the neutral
        ``[error: see logs]`` marker.

        Raises:
            asyncio.CancelledError: Always re-raised after the stop marker is
                written, so a Stop/Esc cancellation still reaches the worker.
        """
        try:
            agent = self._require_agent()
            if hasattr(agent, "chat_stream"):
                await self._ask_agent_streaming(agent)
            else:
                reply = await asyncio.to_thread(agent.chat, list(self.messages))
                if self._is_runaway(reply):
                    self._mark_repetition_loop()
                    return
                self.messages.append({"role": "assistant", "content": reply})
                self._append_agent_reply(reply)
        except asyncio.CancelledError:
            # Interrupted by the user (Stop/Esc): never append the partial
            # reply to the model context, just mark the transcript and stop.
            self._mark_stopped()
            logger.info("Chat reply interrupted by user")
            raise
        except Exception as error:
            # Log error but don't append the error text to conversation history
            logger.warning("Agent chat failed: %s", error, exc_info=True)
            # Append a marker instead of the raw error text to keep it out of
            # the model's context budget.
            self.messages.append({"role": "assistant", "content": "[error: see logs]"})
            self._append_error(str(error))
        finally:
            self._set_loading(False)

    async def _ask_agent_streaming(self, agent) -> None:
        """Stream the agent reply, updating the transcript as chunks arrive.

        On a mid-stream failure the partial reply stays visible in the
        transcript and is stored with the ``[error: see logs]`` marker, so the
        next turn keeps what was already produced without exposing the raw
        error text.

        Args:
            agent: The resolved agent exposing ``chat_stream``. Passed in rather
                than re-read from the ``agent`` property so a concurrent
                reassignment cannot leave the producer thread with ``None``.
        """
        queue: "asyncio.Queue[str | tuple[str, str] | None]" = asyncio.Queue()
        entry = self._start_streaming_entry()
        reply_parts: List[str] = []
        stream_failed: bool = False
        stopped: bool = False

        def _produce() -> None:
            nonlocal stream_failed
            try:
                for piece in agent.chat_stream(list(self.messages)):
                    if self._generation_stop is not None and self._generation_stop.is_set():
                        break
                    queue.put_nowait(piece)
            except Exception as streaming_error:
                stream_failed = True
                logger.warning("Agent streaming failed: %s", streaming_error, exc_info=True)
                queue.put_nowait(("error", "[error: see logs]"))
            finally:
                queue.put_nowait(None)

        self._run_worker(asyncio.to_thread(_produce), "chat_stream")

        while True:
            piece = await queue.get()
            if piece is None:
                break
            if isinstance(piece, tuple):
                if piece[0] == "error":
                    partial_reply = "".join(reply_parts)
                    if partial_reply:
                        self._update_agent_entry(entry, partial_reply)
                        self._append_error(piece[1])
                    else:
                        self._remove_entry(entry)
                        self._append_error(piece[1])
                continue
            reply_parts.append(piece)
            reply = "".join(reply_parts)
            if self._is_runaway(reply):
                self._mark_repetition_loop()
                if self._generation_stop is not None:
                    self._generation_stop.set()
                for worker in list(self.workers):
                    if worker.group == "chat_stream":
                        worker.cancel()
                stopped = True
                break
            self._update_agent_entry(entry, reply)

        if stopped:
            return
        if stream_failed:
            partial_reply = "".join(reply_parts)
            stored_reply = (
                f"{partial_reply}\n[error: see logs]"
                if partial_reply
                else "[error: see logs]"
            )
            self.messages.append({"role": "assistant", "content": stored_reply})
        else:
            self.messages.append({"role": "assistant", "content": "".join(reply_parts)})
            self._finish_streaming_entry()
