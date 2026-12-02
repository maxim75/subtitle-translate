"""Translate a SubtitleDocument with any :class:`Translator`.

1. Each cue is cut into *units*: runs of text with one style and speaker.
   A line break inside a unit is soft (the translation is re-wrapped), except
   before a line starting with a dialogue dash, which starts a new unit.
2. Cues without letters (e.g. a lone ".") are copied unchanged.
3. Cues are sent in batches, up to ``jobs`` requests at a time, each with a
   few preceding cues as context (with their translation when it is already
   known). Answers are validated per cue: right id, right number of segments.
   Bad cues are re-requested one per request; if a cue keeps failing it is
   translated as one joined segment, and if even that fails it is left as is.
4. Translated units are laid out again with :func:`wrap.flow`: line breaks
   between units (speaker/style changes, dialogue dashes) are kept, and the
   text between them is wrapped to the maximum line length.
"""

from __future__ import annotations

import bisect
import queue
import re
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from subtitle_translate.model import Cue, Line, Segment, SubtitleDocument
from subtitle_translate.translate.base import (
    ContextCue,
    CueText,
    InvalidResponseError,
    TranslationRequest,
    Translator,
)
from subtitle_translate.wrap import DEFAULT_MAX_LINE_LENGTH, flow

_DIALOGUE_DASH = re.compile(r"^\s*[-–—]\s")
_LEAD = re.compile(r"^\s+")
_TRAIL = re.compile(r"\s+$")

Progress = Callable[[int, int], None]


@dataclass
class _Unit:
    segments: list[Segment]  # original segments (same style and voice)
    breaks_before: bool  # starts on a new line (hard break)
    translation: str | None = None

    @property
    def text(self) -> str:
        return "".join(s.text for s in self.segments)

    @property
    def translatable(self) -> bool:
        return any(ch.isalpha() for ch in self.text)


@dataclass
class _CueJob:
    index: int
    cue: Cue
    units: list[_Unit]
    attempts: int = 0
    joined: bool = False  # fallback: all text in one segment
    finished: bool = False  # translated, or given up on

    @property
    def request_id(self) -> str:
        return str(self.index + 1)

    @property
    def to_translate(self) -> list[_Unit]:
        return [u for u in self.units if u.translatable]

    def source_segments(self) -> list[str]:
        texts = [u.text.strip() for u in self.to_translate]
        return [" ".join(texts)] if self.joined else texts


@dataclass
class TranslationResult:
    document: SubtitleDocument
    warnings: list[str] = field(default_factory=list)


def _units(cue: Cue) -> list[_Unit]:
    units: list[_Unit] = []
    for li, line in enumerate(cue.lines):
        for si, seg in enumerate(line.segments):
            new_line = li > 0 and si == 0
            hard = new_line and _DIALOGUE_DASH.match(line.text) is not None
            prev = units[-1] if units else None
            same = prev and (prev.segments[-1].style_id, prev.segments[-1].voice) == (seg.style_id, seg.voice)
            if prev and same and not hard:
                if new_line:
                    seg = seg.model_copy(update={"text": " " + seg.text.lstrip()})
                    prev.segments[-1] = prev.segments[-1].model_copy(
                        update={"text": prev.segments[-1].text.rstrip()})
                prev.segments.append(seg)
            else:
                units.append(_Unit([seg], breaks_before=new_line))
    return units


def _layout(job: _CueJob, max_len: int) -> list[Line]:
    """Rebuild the cue's lines from translated units."""
    groups: list[list[Segment]] = []
    for unit in job.units:
        if unit.translation is None:
            segs = [s.model_copy() for s in unit.segments]
        else:
            first = unit.segments[0]
            lead = " " if _LEAD.match(unit.text) else ""
            trail = " " if _TRAIL.search(unit.text) else ""
            segs = [Segment(text=f"{lead}{unit.translation}{trail}", style_id=first.style_id, voice=first.voice)]
        if unit.breaks_before or not groups:
            groups.append([])
        groups[-1].extend(segs)
    lines: list[Line] = []
    for group in groups:
        lines.extend(flow(group, 1, max_len))
    return lines


def _apply(job: _CueJob, translated: list[str]) -> None:
    units = job.to_translate
    if job.joined:
        units[0].translation = translated[0].strip()
        for unit in units[1:]:
            unit.translation = ""
    else:
        for unit, text in zip(units, translated, strict=True):
            unit.translation = text.strip()


def translate_document(
    doc: SubtitleDocument,
    translator: Translator,
    target_language: str,
    *,
    source_language: str | None = None,
    batch_size: int = 40,
    context: int = 5,
    max_line_length: int = DEFAULT_MAX_LINE_LENGTH,
    max_attempts: int = 3,
    jobs: int = 1,
    progress: Progress | None = None,
) -> TranslationResult:
    """Return a translated copy of ``doc`` (the input is not modified).

    With ``jobs > 1`` up to that many requests run at once, so ``translator``
    must be safe to call from several threads.
    """
    if jobs < 1:
        raise ValueError(f"jobs must be at least 1, got {jobs}")
    doc = doc.model_copy(deep=True)
    jobs_by_cue = [_CueJob(i, cue, _units(cue)) for i, cue in enumerate(doc.cues)]
    todo = [j for j in jobs_by_cue if j.to_translate]
    run = _Run(
        todo,
        target_language=target_language,
        source_language=source_language or doc.language,
        batch_size=batch_size,
        context=context,
        max_attempts=max_attempts,
        progress=progress,
    )
    if jobs == 1:
        while (batch := run.next_batch()) is not None:
            run.record(batch, _ask(translator, run.request_for(batch)))
    else:
        _run_concurrently(run, translator, jobs)

    for job in todo:
        if any(u.translation is not None for u in job.units):
            job.cue.lines = _layout(job, max_line_length)
    doc.language = target_language
    return TranslationResult(document=doc, warnings=run.warnings())


Answers = dict[str, list[str]]
#: What a worker thread hands back: the batch and its answers, or the error it hit.
_Result = tuple[list["_CueJob"], Answers | Exception]


def _ask(translator: Translator, request: TranslationRequest) -> Answers:
    """Send one request; an unusable answer counts as no answer for every cue."""
    try:
        return {c.id: c.segments for c in translator.translate(request).cues}
    except InvalidResponseError:
        return {}


def _run_concurrently(run: _Run, translator: Translator, jobs: int) -> None:
    """Keep up to ``jobs`` requests in flight; handle answers on this thread.

    Requests run on daemon threads so Ctrl+C exits at once instead of
    waiting for slow requests. Only this thread touches the run's state.
    """
    results: queue.Queue[_Result] = queue.Queue()

    def work(batch: list[_CueJob], request: TranslationRequest) -> None:
        try:
            results.put((batch, _ask(translator, request)))
        except Exception as e:  # handed to the main thread, which raises it
            results.put((batch, e))

    in_flight = 0
    while True:
        while in_flight < jobs and (batch := run.next_batch()) is not None:
            request = run.request_for(batch)
            threading.Thread(target=work, args=(batch, request), name="subtitle-translate", daemon=True).start()
            in_flight += 1
        if not in_flight:
            return
        batch, outcome = _next_result(results)
        in_flight -= 1
        if isinstance(outcome, Exception):
            raise outcome
        run.record(batch, outcome)


def _next_result(results: queue.Queue[_Result]) -> _Result:
    # Wait in short slices: a blocking get() cannot be interrupted by Ctrl+C on Windows.
    while True:
        try:
            return results.get(timeout=0.2)
        except queue.Empty:
            continue


class _Run:
    """Which cues still need a request, and what to do with each answer."""

    def __init__(
        self,
        todo: list[_CueJob],
        *,
        target_language: str,
        source_language: str | None,
        batch_size: int,
        context: int,
        max_attempts: int,
        progress: Progress | None,
    ) -> None:
        self.todo = todo  # in cue order
        self.pending: deque[_CueJob] = deque(todo)
        self.target_language = target_language
        self.source_language = source_language
        self.batch_size = batch_size
        self.context = context
        self.max_attempts = max_attempts
        self.progress = progress
        self.finished = 0
        self._warnings: list[tuple[int, str]] = []
        self._indexes = [j.index for j in todo]
        self._report()

    def next_batch(self) -> list[_CueJob] | None:
        """Retried cues go one per request, so a bad batch cannot fail again as a whole."""
        if not self.pending:
            return None
        if self.pending[0].attempts:
            return [self.pending.popleft()]
        batch: list[_CueJob] = []
        while self.pending and len(batch) < self.batch_size and not self.pending[0].attempts:
            batch.append(self.pending.popleft())
        return batch

    def request_for(self, batch: list[_CueJob]) -> TranslationRequest:
        return TranslationRequest(
            source_language=self.source_language,
            target_language=self.target_language,
            context=self._context_before(batch[0].index),
            cues=[CueText(id=j.request_id, segments=j.source_segments()) for j in batch],
        )

    def record(self, batch: list[_CueJob], answers: Answers) -> None:
        retry: list[_CueJob] = []
        for job in batch:
            got = answers.get(job.request_id)
            if got is not None and len(got) == len(job.source_segments()):
                _apply(job, got)
                self._finish(job)
            elif self._retry(job):
                retry.append(job)
        self.pending.extendleft(reversed(retry))

    def warnings(self) -> list[str]:
        return [message for _, message in sorted(self._warnings, key=lambda w: w[0])]

    def _retry(self, job: _CueJob) -> bool:
        """Count a failed attempt; return whether to request the cue again."""
        job.attempts += 1
        if job.attempts < self.max_attempts:
            return True
        name = job.cue.id or job.request_id
        if not job.joined and len(job.to_translate) > 1:
            job.joined, job.attempts = True, 1
            self._warnings.append((job.index, f"cue {name}: segments could not be kept apart; translated as one block"))
            return True
        self._warnings.append((job.index, f"cue {name}: translation failed; left untranslated"))
        self._finish(job)
        return False

    def _finish(self, job: _CueJob) -> None:
        job.finished = True
        self.finished += 1
        self._report()

    def _report(self) -> None:
        if self.progress:
            self.progress(self.finished, len(self.todo))

    def _context_before(self, index: int) -> list[ContextCue]:
        """The cues just before ``index``; their translation only if already done."""
        if not self.context:
            return []
        end = bisect.bisect_left(self._indexes, index)
        return [
            ContextCue(
                id=j.request_id,
                segments=[u.text.strip() for u in j.to_translate],
                translation=(
                    [u.translation for u in j.to_translate if u.translation is not None] or None
                    if j.finished
                    else None
                ),
            )
            for j in self.todo[max(0, end - self.context) : end]
        ]
