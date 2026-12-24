import errno
from unittest import TestCase, main
from unittest.mock import Mock, call, patch

from plex_loudness.config import Config
from plex_loudness.worker import HEARTBEAT_GIVE_UP_SECONDS, Worker


class HeartbeatTests(TestCase):
    def test_write_failures_keep_loop_alive_and_gate_claims_until_recovery(self):
        worker = Worker(Config(), 1)
        worker.status = Mock(return_value={})
        worker.queue = Mock()
        worker.queue.batches.return_value = []
        eio = OSError(errno.EIO, 'simulated SSHFS outage')
        observed = []

        def tick(delay):
            self.assertEqual(delay, 15)
            observed.append(worker.heartbeat_ready.is_set())
            worker.queue.batches.reset_mock()
            self.assertEqual(worker.next_tracks(1), [])
            self.assertEqual(worker.queue.batches.called, observed[-1])
            return len(observed) == 5

        worker.queue.write_worker.side_effect = [None, eio, eio, None]
        with patch.object(worker.stop, 'wait', side_effect=tick), patch('builtins.print') as log:
            worker.heartbeat()
        self.assertEqual(observed, [False, True, False, False, True])
        self.assertEqual(worker.queue.write_worker.call_args_list, [call(worker.name, {})] * 4)
        self.assertEqual(log.call_count, 2)
        self.assertIn('Heartbeat write failed', log.call_args_list[0].args[0])
        self.assertIn('Heartbeat writes recovered', log.call_args_list[1].args[0])

    def test_failed_heartbeat_leaves_active_work_running(self):
        worker = Worker(Config(), 1)
        worker.status = Mock(return_value={})
        worker.queue = Mock()
        worker.queue.write_worker.side_effect = OSError(errno.EIO, 'simulated SSHFS outage')
        worker.heartbeat_ready.set()
        stop = Mock()
        worker.track_stops['batch', 1] = stop
        with patch('builtins.print'):
            worker.publish_heartbeat()
        self.assertFalse(worker.stop.is_set())
        self.assertFalse(worker.heartbeat_ready.is_set())
        self.assertEqual(worker.track_stops, {('batch', 1): stop})
        self.assertEqual(stop.mock_calls, [])

    def _failing_worker(self, once):
        worker = Worker(Config(), 1, once=once)
        worker.status = Mock(return_value={})
        worker.queue = Mock()
        worker.queue.batches.return_value = []
        worker.queue.write_worker.side_effect = OSError(errno.EIO, 'simulated outage')
        return worker

    def test_once_gives_up_straight_away_if_the_work_dir_was_never_writable(self):
        worker = self._failing_worker(once=True)
        with patch('builtins.print') as log:
            self.assertEqual(worker.run(), 1)
        self.assertTrue(any('Giving up' in c.args[0] for c in log.call_args_list))

    def test_brief_outage_keeps_waiting_and_long_one_gives_up(self):
        worker = self._failing_worker(once=False)
        worker.heartbeat_ever_ok = True
        with patch('builtins.print'):
            worker.publish_heartbeat()
        self.assertFalse(worker.heartbeat_given_up(0))
        worker.heartbeat_failed_since -= HEARTBEAT_GIVE_UP_SECONDS
        self.assertTrue(worker.heartbeat_given_up(0))
        self.assertFalse(worker.heartbeat_given_up(1))   # never while a track is still running

    def test_once_waits_for_an_outage_after_a_good_start(self):
        worker = self._failing_worker(once=True)
        worker.heartbeat_ever_ok = True
        with patch('builtins.print'):
            worker.publish_heartbeat()
        self.assertFalse(worker.heartbeat_given_up(0))

    def test_recovery_clears_the_outage_clock(self):
        worker = self._failing_worker(once=False)
        with patch('builtins.print'):
            worker.publish_heartbeat()
            worker.queue.write_worker.side_effect = None
            worker.publish_heartbeat()
        self.assertIsNone(worker.heartbeat_failed_since)
        self.assertFalse(worker.heartbeat_given_up(0))


if __name__ == '__main__':
    main()
