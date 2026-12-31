"""Controlled single-worker local ONNX runtime executor.

Boundaries:
- Depends ONLY on Python stdlib (zero top-level ONNX/tokenizers/RapidOCR/DB/LLM imports).
- Uses a dedicated `ThreadPoolExecutor(max_workers=1, thread_name_prefix="muai-local-onnx")`
  created lazily on first inference request (0 threads / 0 MB at startup).
- Enforces:
  - `intra_op_num_threads` hard-clamped to `1..2`, `inter_op_num_threads = 1`
  - bounded `max_in_flight` (`1..16`, default `4`) with immediate 0ms rejection (`None`)
  - per-request `threading.Event` cancel token + `generation` counter so timed-out or
    unloaded queued tasks are skipped cleanly with zero side effects
  - in-flight slot decremented strictly inside worker `finally` (never in coroutine
    timeout branch) to prevent slot leakage
  - independent per-`plugin_id` circuit breaker with cooldown and single-concurrency
    half-open probe
  - lazy session load, `unload_if_idle(now_mono)` (only when `in_flight == 0`),
    `unload_all()` (bumps `generation`), and bounded idempotent `aclose(timeout=2.0)`.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, cast

logger = logging.getLogger(__name__)

# === Runtime hard limits & defaults ===
MIN_ONNX_THREADS: int = 1
MAX_ONNX_THREADS: int = 2
DEFAULT_ONNX_THREADS: int = 2
INTER_OP_THREADS: int = 1

MIN_MAX_IN_FLIGHT: int = 1
MAX_MAX_IN_FLIGHT: int = 16
DEFAULT_MAX_IN_FLIGHT: int = 4

MIN_TIMEOUT_SECONDS: float = 0.01
DEFAULT_TIMEOUT_SECONDS: float = 3.0
DEFAULT_IDLE_UNLOAD_SECONDS: float = 600.0
DEFAULT_FAILURE_THRESHOLD: int = 3
DEFAULT_COOLDOWN_SECONDS: float = 300.0
DEFAULT_CLOSE_TIMEOUT_SECONDS: float = 2.0

WORKER_THREAD_NAME_PREFIX: str = "muai-local-onnx"

_SKIPPED_SENTINEL = object()
_FAILED_SENTINEL = object()


def clamp_onnx_threads(value: int) -> int:
    """Hard-clamp ONNX `intra_op_num_threads` into `[1, 2]`."""
    return max(MIN_ONNX_THREADS, min(MAX_ONNX_THREADS, int(value)))


def clamp_max_in_flight(value: int) -> int:
    """Clamp bounded in-flight request limit into `[1, 16]`."""
    return max(MIN_MAX_IN_FLIGHT, min(MAX_MAX_IN_FLIGHT, int(value)))


def configure_onnx_session_options(
    session_options: Any,
    *,
    intra_op_num_threads: int = DEFAULT_ONNX_THREADS,
    execution_mode_sequential: Any = None,
) -> Any:
    """Apply hard CPU thread caps (`intra_op` 1..2, `inter_op` 1) onto an ORT SessionOptions."""
    session_options.intra_op_num_threads = clamp_onnx_threads(intra_op_num_threads)
    session_options.inter_op_num_threads = INTER_OP_THREADS
    if execution_mode_sequential is not None:
        session_options.execution_mode = execution_mode_sequential
    return session_options


@dataclass(frozen=True)
class PluginRuntimeSnapshot:
    """Read-only per-plugin runtime diagnostics snapshot."""

    plugin_id: str
    loaded: bool
    consecutive_failures: int
    breaker_open: bool
    half_open_probe_in_flight: bool
    last_used_mono: float


@dataclass(frozen=True)
class RuntimeStatsSnapshot:
    """Read-only aggregate runtime diagnostics snapshot."""

    closed: bool
    generation: int
    in_flight: int
    max_in_flight: int
    intra_op_num_threads: int
    inter_op_num_threads: int
    loaded_plugins: tuple[str, ...]


@dataclass
class _PluginState:
    plugin_id: str
    session: Any | None = None
    unloader: Callable[[Any], None] | None = None
    loaded_generation: int = -1
    last_used_mono: float = 0.0
    consecutive_failures: int = 0
    breaker_open_until_mono: float = 0.0
    half_open_probe_in_flight: bool = False


@dataclass(eq=False)
class _RequestToken:
    plugin_id: str
    req_generation: int
    is_probe: bool
    cancel_event: threading.Event = field(default_factory=threading.Event)
    outcome_recorded: bool = False


def _safe_unload(unloader: Callable[[Any], None] | None, session: Any) -> None:
    if unloader is None or session is None:
        return
    try:
        unloader(session)
    except Exception:
        logger.debug("Local ONNX plugin unloader raised an exception; ignoring", exc_info=True)


class LocalOnnxRuntime:
    """Controlled single-worker runtime governing local ONNX plugin sessions."""

    def __init__(
        self,
        *,
        intra_op_num_threads: int = DEFAULT_ONNX_THREADS,
        max_in_flight: int = DEFAULT_MAX_IN_FLIGHT,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        idle_unload_seconds: float = DEFAULT_IDLE_UNLOAD_SECONDS,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._intra_op_num_threads: int = clamp_onnx_threads(intra_op_num_threads)
        self._max_in_flight: int = clamp_max_in_flight(max_in_flight)
        self._timeout_seconds: float = max(MIN_TIMEOUT_SECONDS, float(timeout_seconds))
        self._idle_unload_seconds: float = max(0.0, float(idle_unload_seconds))
        self._failure_threshold: int = max(1, int(failure_threshold))
        self._cooldown_seconds: float = max(0.0, float(cooldown_seconds))
        self._clock: Callable[[], float] = clock

        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._plugins: dict[str, _PluginState] = {}
        self._active_tokens: set[_RequestToken] = set()
        self._in_flight: int = 0
        self._worker_busy: bool = False
        self._active_worker_plugin_id: str | None = None
        self._generation: int = 0
        self._unload_before_generation: int = 0
        self._closed: bool = False

    # === Read-only properties ===

    @property
    def intra_op_num_threads(self) -> int:
        with self._lock:
            return self._intra_op_num_threads

    @property
    def inter_op_num_threads(self) -> int:
        return INTER_OP_THREADS

    @property
    def max_in_flight(self) -> int:
        with self._lock:
            return self._max_in_flight

    @property
    def timeout_seconds(self) -> float:
        with self._lock:
            return self._timeout_seconds

    @property
    def idle_unload_seconds(self) -> float:
        with self._lock:
            return self._idle_unload_seconds

    @property
    def failure_threshold(self) -> int:
        with self._lock:
            return self._failure_threshold

    @property
    def cooldown_seconds(self) -> float:
        with self._lock:
            return self._cooldown_seconds

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def update_limits(
        self,
        *,
        intra_op_num_threads: int | None = None,
        max_in_flight: int | None = None,
        timeout_seconds: float | None = None,
        idle_unload_seconds: float | None = None,
        failure_threshold: int | None = None,
        cooldown_seconds: float | None = None,
    ) -> None:
        """Hot-update runtime concurrency, threads, timeout, idle unload, and breaker thresholds."""
        with self._lock:
            if intra_op_num_threads is not None:
                self._intra_op_num_threads = clamp_onnx_threads(intra_op_num_threads)
            if max_in_flight is not None:
                self._max_in_flight = clamp_max_in_flight(max_in_flight)
            if timeout_seconds is not None:
                self._timeout_seconds = max(MIN_TIMEOUT_SECONDS, float(timeout_seconds))
            if idle_unload_seconds is not None:
                self._idle_unload_seconds = max(0.0, float(idle_unload_seconds))
            if failure_threshold is not None:
                self._failure_threshold = max(1, int(failure_threshold))
            if cooldown_seconds is not None:
                self._cooldown_seconds = max(0.0, float(cooldown_seconds))

    # === Internal state helpers (must hold `self._lock`) ===

    def _get_or_create_plugin_locked(self, plugin_id: str) -> _PluginState:
        state = self._plugins.get(plugin_id)
        if state is None:
            state = _PluginState(plugin_id=plugin_id)
            self._plugins[plugin_id] = state
        return state

    def _ensure_executor_locked(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix=WORKER_THREAD_NAME_PREFIX,
            )
        return self._executor

    def _record_failure_locked(
        self,
        state: _PluginState,
        now: float,
        *,
        is_probe: bool,
    ) -> None:
        state.consecutive_failures += 1
        if is_probe or state.consecutive_failures >= self._failure_threshold:
            state.breaker_open_until_mono = now + self._cooldown_seconds
        state.half_open_probe_in_flight = False

    def _record_success_locked(self, state: _PluginState, now: float) -> None:
        state.consecutive_failures = 0
        state.breaker_open_until_mono = 0.0
        state.half_open_probe_in_flight = False
        state.last_used_mono = now

    def _detach_stale_sessions_locked(
        self,
        *,
        before_generation: int | None = None,
        all_sessions: bool = False,
    ) -> list[tuple[str, Any, Callable[[Any], None] | None]]:
        detached: list[tuple[str, Any, Callable[[Any], None] | None]] = []
        for pid, state in self._plugins.items():
            if state.session is None:
                continue
            if all_sessions or (
                before_generation is not None and state.loaded_generation < before_generation
            ):
                detached.append((pid, state.session, state.unloader))
                state.session = None
                state.unloader = None
                state.loaded_generation = -1
        return detached

    # === Public inference submission ===

    async def run[TSession, TResult](
        self,
        plugin_id: str,
        loader: Callable[[], TSession],
        fn: Callable[[TSession], TResult],
        *,
        unloader: Callable[[TSession], None] | None = None,
        timeout_seconds: float | None = None,
    ) -> TResult | None:
        """Execute `fn(session)` for `plugin_id` on the single controlled worker thread.

        Lazily invokes `loader()` on the worker thread if no session is cached.
        Returns `None` immediately (0ms) on closed state, open breaker, concurrent
        half-open probe, or in-flight saturation, and returns `None` on timeout or
        loader/inference errors without leaking in-flight slots.
        """
        if not plugin_id:
            return None

        now = self._clock()
        with self._lock:
            if self._closed:
                return None

            state = self._get_or_create_plugin_locked(plugin_id)
            is_probe = False
            if state.breaker_open_until_mono > 0.0:
                if now < state.breaker_open_until_mono:
                    return None
                if state.half_open_probe_in_flight:
                    return None
                is_probe = True

            if self._in_flight >= self._max_in_flight:
                return None

            self._in_flight += 1
            if is_probe:
                state.half_open_probe_in_flight = True
            token = _RequestToken(
                plugin_id=plugin_id,
                req_generation=self._generation,
                is_probe=is_probe,
            )
            self._active_tokens.add(token)
            effective_timeout = (
                max(MIN_TIMEOUT_SECONDS, float(timeout_seconds))
                if timeout_seconds is not None
                else self._timeout_seconds
            )
            executor = self._ensure_executor_locked()

        def _worker_execute() -> Any:
            detached_before: list[tuple[str, Any, Callable[[Any], None] | None]] = []
            detached_after: list[tuple[str, Any, Callable[[Any], None] | None]] = []
            try:
                with self._lock:
                    self._worker_busy = True
                    self._active_worker_plugin_id = plugin_id
                    if (
                        token.cancel_event.is_set()
                        or token.req_generation != self._generation
                        or self._closed
                    ):
                        if token.is_probe and not token.outcome_recorded:
                            state.half_open_probe_in_flight = False
                            token.outcome_recorded = True
                        return _SKIPPED_SENTINEL

                    if (
                        state.session is not None
                        and state.loaded_generation < self._unload_before_generation
                    ):
                        detached_before.append((plugin_id, state.session, state.unloader))
                        state.session = None
                        state.unloader = None
                        state.loaded_generation = -1
                    session = state.session

                for _, old_session, old_unloader in detached_before:
                    _safe_unload(old_unloader, old_session)

                if session is None:
                    loaded = loader()
                    if loaded is None:
                        raise RuntimeError(f"Plugin '{plugin_id}' loader returned None")
                    with self._lock:
                        if (
                            token.cancel_event.is_set()
                            or token.req_generation != self._generation
                            or self._closed
                        ):
                            if token.is_probe and not token.outcome_recorded:
                                state.half_open_probe_in_flight = False
                                token.outcome_recorded = True
                            discard_session = loaded
                            discard_unloader = unloader
                            should_discard = True
                        else:
                            state.session = loaded
                            state.unloader = unloader
                            state.loaded_generation = token.req_generation
                            state.last_used_mono = self._clock()
                            session = loaded
                            discard_session = None
                            discard_unloader = None
                            should_discard = False
                    if should_discard:
                        _safe_unload(discard_unloader, discard_session)
                        return _SKIPPED_SENTINEL

                with self._lock:
                    if (
                        token.cancel_event.is_set()
                        or token.req_generation != self._generation
                        or self._closed
                    ):
                        if token.is_probe and not token.outcome_recorded:
                            state.half_open_probe_in_flight = False
                            token.outcome_recorded = True
                        return _SKIPPED_SENTINEL

                result = fn(cast(TSession, session))

                with self._lock:
                    if (
                        not token.outcome_recorded
                        and not token.cancel_event.is_set()
                        and token.req_generation == self._generation
                        and not self._closed
                    ):
                        self._record_success_locked(state, self._clock())
                        token.outcome_recorded = True
                    elif token.is_probe and not token.outcome_recorded:
                        state.half_open_probe_in_flight = False
                        token.outcome_recorded = True
                return result
            except Exception:
                logger.debug(
                    "Local ONNX inference failed for plugin '%s'",
                    plugin_id,
                    exc_info=True,
                )
                with self._lock:
                    if (
                        not token.outcome_recorded
                        and not token.cancel_event.is_set()
                        and token.req_generation == self._generation
                        and not self._closed
                    ):
                        self._record_failure_locked(
                            state,
                            self._clock(),
                            is_probe=token.is_probe,
                        )
                        token.outcome_recorded = True
                    elif token.is_probe and not token.outcome_recorded:
                        state.half_open_probe_in_flight = False
                        token.outcome_recorded = True
                return _FAILED_SENTINEL
            finally:
                with self._lock:
                    if self._closed:
                        detached_after = self._detach_stale_sessions_locked(all_sessions=True)
                    elif self._unload_before_generation > 0:
                        detached_after = self._detach_stale_sessions_locked(
                            before_generation=self._unload_before_generation
                        )
                for _, stale_session, stale_unloader in detached_after:
                    _safe_unload(stale_unloader, stale_session)
                with self._lock:
                    self._in_flight = max(0, self._in_flight - 1)
                    self._active_tokens.discard(token)
                    if token.is_probe and not token.outcome_recorded:
                        state.half_open_probe_in_flight = False
                        token.outcome_recorded = True
                    self._worker_busy = False
                    self._active_worker_plugin_id = None

        try:
            cf_future: Future[Any] = executor.submit(_worker_execute)
        except RuntimeError:
            with self._lock:
                self._in_flight = max(0, self._in_flight - 1)
                self._active_tokens.discard(token)
                if token.is_probe and not token.outcome_recorded:
                    state.half_open_probe_in_flight = False
                    token.outcome_recorded = True
            return None

        loop = asyncio.get_running_loop()
        wrapped = asyncio.wrap_future(cf_future, loop=loop)
        # Prevent unhandled future warnings if caller times out before worker returns.
        wrapped.add_done_callback(lambda fut: fut.exception() if not fut.cancelled() else None)

        try:
            # Use asyncio.shield so timeout does NOT cancel cf_future in the executor queue;
            # worker always observes cancel_event, skips execution, and releases slot in finally.
            outcome = await asyncio.wait_for(asyncio.shield(wrapped), timeout=effective_timeout)
        except TimeoutError:
            token.cancel_event.set()
            with self._lock:
                if (
                    not token.outcome_recorded
                    and token.req_generation == self._generation
                    and not self._closed
                ):
                    self._record_failure_locked(
                        state,
                        self._clock(),
                        is_probe=token.is_probe,
                    )
                    token.outcome_recorded = True
            return None
        except asyncio.CancelledError:
            token.cancel_event.set()
            raise

        if outcome is _SKIPPED_SENTINEL or outcome is _FAILED_SENTINEL:
            return None
        return outcome

    # === Diagnostics & inspection ===

    def is_loaded(self, plugin_id: str) -> bool:
        """Whether `plugin_id` currently holds a live session reference."""
        with self._lock:
            state = self._plugins.get(plugin_id)
            return state is not None and state.session is not None

    def is_breaker_open(self, plugin_id: str, now_mono: float | None = None) -> bool:
        """Whether `plugin_id`'s circuit breaker is actively open (within cooldown)."""
        now = self._clock() if now_mono is None else float(now_mono)
        with self._lock:
            state = self._plugins.get(plugin_id)
            if state is None:
                return False
            return state.breaker_open_until_mono > now

    def get_plugin_snapshot(
        self,
        plugin_id: str,
        now_mono: float | None = None,
    ) -> PluginRuntimeSnapshot:
        """Return a read-only state snapshot for `plugin_id`."""
        now = self._clock() if now_mono is None else float(now_mono)
        with self._lock:
            state = self._plugins.get(plugin_id)
            if state is None:
                return PluginRuntimeSnapshot(
                    plugin_id=plugin_id,
                    loaded=False,
                    consecutive_failures=0,
                    breaker_open=False,
                    half_open_probe_in_flight=False,
                    last_used_mono=0.0,
                )
            return PluginRuntimeSnapshot(
                plugin_id=plugin_id,
                loaded=state.session is not None,
                consecutive_failures=state.consecutive_failures,
                breaker_open=state.breaker_open_until_mono > now,
                half_open_probe_in_flight=state.half_open_probe_in_flight,
                last_used_mono=state.last_used_mono,
            )

    def get_stats(self) -> RuntimeStatsSnapshot:
        """Return a read-only aggregate snapshot of the runtime."""
        with self._lock:
            loaded = tuple(pid for pid, state in self._plugins.items() if state.session is not None)
            return RuntimeStatsSnapshot(
                closed=self._closed,
                generation=self._generation,
                in_flight=self._in_flight,
                max_in_flight=self._max_in_flight,
                intra_op_num_threads=self._intra_op_num_threads,
                inter_op_num_threads=INTER_OP_THREADS,
                loaded_plugins=loaded,
            )

    # === Unload & lifecycle management ===

    def unload_if_idle(self, now_mono: float | None = None) -> tuple[str, ...]:
        """Unload sessions idle for >= `idle_unload_seconds` ONLY when `in_flight == 0`.

        Executes session detachment and unloader callbacks on the single worker thread.
        """
        now = self._clock() if now_mono is None else float(now_mono)
        with self._lock:
            if self._closed or self._in_flight > 0 or self._worker_busy:
                return ()
            candidates = [
                pid
                for pid, state in self._plugins.items()
                if state.session is not None
                and (now - state.last_used_mono) >= self._idle_unload_seconds
            ]
            if not candidates:
                return ()
            executor = self._executor

        if executor is None:
            detached: list[tuple[str, Any, Callable[[Any], None] | None]] = []
            with self._lock:
                if self._in_flight > 0 or self._closed:
                    return ()
                for pid, state in self._plugins.items():
                    if (
                        state.session is not None
                        and (now - state.last_used_mono) >= self._idle_unload_seconds
                    ):
                        detached.append((pid, state.session, state.unloader))
                        state.session = None
                        state.unloader = None
                        state.loaded_generation = -1
            for _, session, unloader in detached:
                _safe_unload(unloader, session)
            return tuple(pid for pid, _, _ in detached)

        def _worker_unload_idle() -> tuple[str, ...]:
            local_detached: list[tuple[str, Any, Callable[[Any], None] | None]] = []
            with self._lock:
                if self._in_flight > 0 or self._closed:
                    return ()
                for pid, state in self._plugins.items():
                    if (
                        state.session is not None
                        and (now - state.last_used_mono) >= self._idle_unload_seconds
                    ):
                        local_detached.append((pid, state.session, state.unloader))
                        state.session = None
                        state.unloader = None
                        state.loaded_generation = -1
            for _, session, unloader in local_detached:
                _safe_unload(unloader, session)
            return tuple(pid for pid, _, _ in local_detached)

        try:
            cf = executor.submit(_worker_unload_idle)
            return cf.result(timeout=DEFAULT_CLOSE_TIMEOUT_SECONDS)
        except Exception:
            return ()

    def unload_all(self) -> tuple[str, ...]:
        """Bump `generation`, invalidate queued tasks, and release all loaded sessions."""
        with self._lock:
            self._generation += 1
            target_gen = self._generation
            self._unload_before_generation = max(self._unload_before_generation, target_gen)
            for token in self._active_tokens:
                token.cancel_event.set()
            loaded_pids = tuple(
                pid for pid, state in self._plugins.items() if state.session is not None
            )
            executor = self._executor
            is_idle = self._in_flight == 0 and not self._worker_busy

        if executor is None:
            with self._lock:
                detached = self._detach_stale_sessions_locked(before_generation=target_gen)
            for _, session, unloader in detached:
                _safe_unload(unloader, session)
            return tuple(pid for pid, _, _ in detached)

        def _worker_unload_before() -> tuple[str, ...]:
            with self._lock:
                local_detached = self._detach_stale_sessions_locked(before_generation=target_gen)
            for _, session, unloader in local_detached:
                _safe_unload(unloader, session)
            return tuple(pid for pid, _, _ in local_detached)

        try:
            cf = executor.submit(_worker_unload_before)
        except RuntimeError:
            return loaded_pids

        if is_idle:
            try:
                return cf.result(timeout=DEFAULT_CLOSE_TIMEOUT_SECONDS)
            except Exception:
                return loaded_pids
        return loaded_pids

    async def aclose(self, timeout: float = DEFAULT_CLOSE_TIMEOUT_SECONDS) -> None:
        """Idempotently close the runtime with bounded wait and deterministic executor shutdown."""
        wait_timeout = max(0.0, float(timeout))
        deadline = time.monotonic() + wait_timeout
        with self._lock:
            if self._closed and self._executor is None:
                return
            self._closed = True
            self._generation += 1
            self._unload_before_generation = self._generation
            for token in self._active_tokens:
                token.cancel_event.set()
            executor = self._executor

        async def _bounded_unload(
            items: list[tuple[str, Any, Callable[[Any], None] | None]],
        ) -> None:
            if not items:
                return
            loop = asyncio.get_running_loop()
            done_future: asyncio.Future[None] = loop.create_future()

            def _mark_done() -> None:
                if not done_future.done():
                    done_future.set_result(None)

            def _run_unloaders() -> None:
                try:
                    for _, sess, unl in items:
                        _safe_unload(unl, sess)
                finally:
                    try:
                        loop.call_soon_threadsafe(_mark_done)
                    except RuntimeError:
                        pass

            thread = threading.Thread(
                target=_run_unloaders,
                name=f"{WORKER_THREAD_NAME_PREFIX}-close",
                daemon=True,
            )
            thread.start()
            remaining = max(0.0, deadline - time.monotonic())
            if remaining > 0.0:
                try:
                    await asyncio.wait_for(asyncio.shield(done_future), timeout=remaining)
                except (TimeoutError, Exception):
                    pass

        if executor is None:
            with self._lock:
                detached = self._detach_stale_sessions_locked(all_sessions=True)
            await _bounded_unload(detached)
            return

        cleanup_cancelled = threading.Event()
        cleanup_started = False

        def _worker_close_cleanup() -> None:
            nonlocal cleanup_started
            with self._lock:
                if cleanup_cancelled.is_set():
                    return
                cleanup_started = True
                local_detached = self._detach_stale_sessions_locked(all_sessions=True)
            for _, session, unloader in local_detached:
                _safe_unload(unloader, session)

        cleanup_future: Future[None] | None = None
        try:
            cleanup_future = executor.submit(_worker_close_cleanup)
        except RuntimeError:
            cleanup_future = None

        if cleanup_future is not None and wait_timeout > 0.0:
            loop = asyncio.get_running_loop()
            wrapped = asyncio.wrap_future(cleanup_future, loop=loop)
            wrapped.add_done_callback(lambda fut: fut.exception() if not fut.cancelled() else None)
            try:
                await asyncio.wait_for(asyncio.shield(wrapped), timeout=wait_timeout)
            except TimeoutError:
                pass
            except Exception:
                pass

        cleanup_cancelled.set()
        if cleanup_future is not None:
            cleanup_future.cancel()

        with self._lock:
            if cleanup_started:
                # `_worker_close_cleanup` already atomically popped all sessions under `_lock`;
                # never touch or double-unload them, and return within the timeout bound.
                leftover: list[tuple[str, Any, Callable[[Any], None] | None]] = []
            elif not self._worker_busy:
                leftover = self._detach_stale_sessions_locked(all_sessions=True)
            else:
                # Immediately detach and unload all sessions NOT currently executing on the busy worker;
                # the busy worker's own `finally` block deterministically detaches its session on exit.
                leftover = []
                for pid, state in self._plugins.items():
                    if state.session is not None and pid != self._active_worker_plugin_id:
                        leftover.append((pid, state.session, state.unloader))
                        state.session = None
                        state.unloader = None
                        state.loaded_generation = -1
            if self._executor is executor:
                self._executor = None

        executor.shutdown(wait=False, cancel_futures=True)

        await _bounded_unload(leftover)
