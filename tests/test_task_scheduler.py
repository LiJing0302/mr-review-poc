import threading
import unittest
from task_scheduler import PriorityScheduler


class SchedulerTests(unittest.TestCase):
    def test_waiting_tasks_run_by_priority_and_fifo_without_preemption(self):
        scheduler=PriorityScheduler(1)
        started=threading.Event(); release=threading.Event(); order=[]
        def first():
            started.set(); release.wait(3); order.append('running')
        try:
            current=scheduler.submit(first)
            self.assertTrue(started.wait(2))
            tasks=[scheduler.submit(order.append, name, priority=priority) for name,priority in
                   [('low1','low'),('normal','normal'),('high','high'),('low2','low')]]
            release.set(); current.result(3)
            for task in tasks:task.result(3)
            self.assertEqual(order,['running','high','normal','low1','low2'])
        finally:
            release.set();scheduler.shutdown()

    def test_shutdown_cancels_only_queued_tasks(self):
        scheduler=PriorityScheduler(1)
        started=threading.Event();release=threading.Event();order=[]
        def first():started.set();release.wait(3);order.append('finished')
        current=scheduler.submit(first)
        self.assertTrue(started.wait(2))
        pending=scheduler.submit(order.append,'unexpected')
        scheduler.shutdown(wait=False,cancel_futures=True)
        self.assertTrue(pending.cancelled())
        release.set();current.result(3);scheduler.shutdown()
        self.assertEqual(order,['finished'])

    def test_worker_exception_reaches_future(self):
        scheduler=PriorityScheduler(1)
        try:
            future=scheduler.submit(lambda:1/0)
            with self.assertRaises(ZeroDivisionError):future.result(3)
        finally:scheduler.shutdown()
