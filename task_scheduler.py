"""Bounded parallelism with durable state owned by the caller, not a task cap."""
import heapq
import itertools
import threading
from concurrent.futures import Future


class PriorityScheduler:
    """Run queued tasks in priority/FIFO order; never discard a submitted task.

    Running work is not preempted. Low-priority work runs whenever no higher
    priority task is waiting. Persisted task states are the caller's concern.
    """
    priorities = {'high': 0, 'normal': 1, 'low': 2}

    def __init__(self, max_workers):
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError('invalid concurrency')
        self.condition = threading.Condition()
        self.queue = []
        self.sequence = itertools.count()
        self.closed = False
        self.threads = [threading.Thread(target=self._run, daemon=True, name=f'exploration-{i}')
                        for i in range(max_workers)]
        for thread in self.threads: thread.start()

    def submit(self, fn, *args, priority='normal'):
        if priority not in self.priorities: raise ValueError('invalid task priority')
        future = Future()
        with self.condition:
            if self.closed: raise RuntimeError('scheduler is shut down')
            heapq.heappush(self.queue, (self.priorities[priority], next(self.sequence), future, fn, args))
            self.condition.notify()
        return future

    def _run(self):
        while True:
            with self.condition:
                while not self.queue and not self.closed: self.condition.wait()
                if not self.queue: return
                _, _, future, fn, args = heapq.heappop(self.queue)
            if not future.set_running_or_notify_cancel(): continue
            try: result = fn(*args)
            except BaseException as exc: future.set_exception(exc)
            else: future.set_result(result)

    def shutdown(self, wait=True, cancel_futures=False):
        with self.condition:
            self.closed = True
            if cancel_futures:
                while self.queue:
                    _, _, future, _, _ = heapq.heappop(self.queue)
                    future.cancel()
            self.condition.notify_all()
        if wait:
            for thread in self.threads: thread.join()
