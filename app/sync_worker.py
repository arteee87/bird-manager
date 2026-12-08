"""Background worker for periodic online source synchronization."""

import threading
import time
from datetime import timedelta

try:
    from . import context as ctx
    from .log import log
    from .models import NetworkSource
    from .source_sync import sync_source, _is_staged_clean, _do_apply
    from .utils import local_now
except ImportError:  # pragma: no cover
    import context as ctx
    from log import log
    from models import NetworkSource
    from source_sync import sync_source, _is_staged_clean, _do_apply
    from utils import local_now


_WORKER = None
_WORKER_LOCK = threading.Lock()


class SyncWorker:
    def __init__(self, tick_seconds=15):
        self.tick_seconds = tick_seconds
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name='source-sync-worker', daemon=True)
        self._thread.start()
        log.info(f'[SYNC] worker started (tick={self.tick_seconds}s)')

    def stop(self, timeout=5):
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        log.info('[SYNC] worker stopped')

    def wake(self):
        self._wake.set()

    def _run(self):
        while not self._stop.is_set():
            try:
                self._cycle()
            except Exception as exc:
                log.error(f'[SYNC] worker cycle error: {exc.__class__.__name__}: {exc}')
            self._wake.wait(self.tick_seconds)
            self._wake.clear()

    def _due_source_ids(self):
        session = ctx.get_session()
        try:
            now = local_now()
            sources = session.query(NetworkSource).filter(NetworkSource.enabled.is_(True)).all()
            due = []
            for src in sources:
                if src.last_checked_at is None:
                    due.append(src.id)
                    continue
                try:
                    interval = int(src.interval_seconds or 3600)
                except Exception:
                    interval = 3600
                if interval < 60:
                    interval = 60
                if now >= src.last_checked_at + timedelta(seconds=interval):
                    due.append(src.id)
            return due
        finally:
            try:
                session.close()
            except Exception:
                pass

    def _cycle(self):
        due_ids = self._due_source_ids()
        if not due_ids:
            return

        ctx.APPLY_LOCK.acquire()
        try:
            baseline_clean = _is_staged_clean()
            start_seq = ctx.get_mutation_seq()
        finally:
            ctx.APPLY_LOCK.release()

        affected = []  # [{'id': int, 'changed': bool, 'needs_apply_retry': bool}]
        any_changed = False
        any_retry = False
        any_guard = False
        expected_seq = start_seq

        for source_id in due_ids:
            if self._stop.is_set():
                break
            before_seq = ctx.get_mutation_seq()
            try:
                result = sync_source(source_id, apply_now=False, worker_mode=True)
            except Exception as exc:
                log.error(f'[SYNC] worker source={source_id} error: {exc.__class__.__name__}: {exc}')
                continue
            after_seq = ctx.get_mutation_seq()
            expected_seq += (after_seq - before_seq)

            if result.get('status') in ('skipped', 'not_due', 'busy', 'not_found'):
                continue

            changed = bool(result.get('changed'))
            needs_retry = bool(result.get('needs_apply_retry'))
            if result.get('guard_trip'):
                any_guard = True
            if changed or needs_retry:
                affected.append({'id': source_id, 'changed': changed, 'needs_apply_retry': needs_retry})
                any_changed = any_changed or changed
                any_retry = any_retry or needs_retry

        if not affected:
            return

        # One apply per cycle.
        self._apply_cycle(affected, baseline_clean, any_changed, any_retry,
                          expected_seq, any_guard)

    def _apply_cycle(self, affected, baseline_clean, any_changed, any_retry,
                     expected_seq, any_guard=False):
        ctx.APPLY_LOCK.acquire()
        try:
            clean_now = _is_staged_clean()
            external = ctx.get_mutation_seq() != expected_seq
            # "снова clean" means baseline was clean and no external mutation.
            # A guarded source blocks the whole cycle: staged is global, so
            # its destructive changes cannot be published without the
            # innocent ones.
            can_apply = bool(baseline_clean) and (not external) and (not any_guard)

            if not can_apply:
                if any_guard:
                    # sync_source already wrote per-source provisional
                    # statuses ('pending_approval' for the guarded source,
                    # 'skipped_dirty' for the rest) — keep them.
                    log.info('[SYNC] worker cycle apply deferred: guard '
                             f'pending_approval affected={len(affected)}')
                    return
                self._set_apply_status_many([a['id'] for a in affected], 'skipped_dirty',
                                            'Есть неприменённые изменения; нажмите Apply')
                return

            if not (any_changed or any_retry):
                self._set_apply_status_many([a['id'] for a in affected], 'not_needed', None)
                return

            if any_retry and not any_changed:
                session = ctx.get_session()
                try:
                    regen = ctx._regenerate_staged(session)
                finally:
                    try:
                        session.close()
                    except Exception:
                        pass
                if regen is None:
                    self._set_apply_status_many([a['id'] for a in affected], 'error',
                                                'staged regeneration failed')
                    return
                ctx.bump_mutation_seq()

            apply_status, apply_detail, _ = _do_apply()
            log.info(f'[SYNC] worker cycle apply={apply_status} attempt=1 affected={len(affected)}')
            self._set_apply_status_many([a['id'] for a in affected], apply_status, apply_detail)
        finally:
            ctx.APPLY_LOCK.release()

    def _set_apply_status_many(self, source_ids, apply_status, detail):
        session = ctx.get_session()
        try:
            for sid in source_ids:
                src = session.query(NetworkSource).filter(NetworkSource.id == sid).first()
                if src is None:
                    continue
                src.last_apply_status = apply_status
                src.last_apply_detail = detail
                if apply_status == 'ok':
                    src.last_error = None
                    src.last_stage = None
                elif apply_status in ('error', 'warning'):
                    src.last_stage = 'apply'
                    if detail:
                        src.last_error = str(detail)[:1000]
                elif apply_status == 'skipped_dirty':
                    src.last_stage = src.last_stage  # keep
                elif apply_status == 'pending_approval':
                    src.last_stage = src.last_stage  # keep; awaits operator
                elif apply_status == 'not_needed':
                    src.last_apply_detail = None
            session.commit()
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass
        finally:
            try:
                session.close()
            except Exception:
                pass


def get_worker():
    global _WORKER
    with _WORKER_LOCK:
        return _WORKER


def start_worker(tick_seconds=15):
    global _WORKER
    with _WORKER_LOCK:
        if _WORKER is None:
            _WORKER = SyncWorker(tick_seconds=tick_seconds)
        _WORKER.start()
        return _WORKER


def stop_worker(timeout=5):
    global _WORKER
    with _WORKER_LOCK:
        if _WORKER is not None:
            _WORKER.stop(timeout=timeout)


def wake_worker():
    w = get_worker()
    if w is not None:
        w.wake()
