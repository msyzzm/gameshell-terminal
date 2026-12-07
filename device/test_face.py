import queue
import unittest
import clockpi_face as app


class Screen:
    def draw(self, *args):
        self.last = args

    def hide(self):
        self.hidden = True
        self.pending_open = False


class Keys:
    def __init__(self, presses):
        self.presses = iter(presses)
        self.events = queue.Queue()
        self.grabbed = False

    def wait(self, timeout):
        return next(self.presses, (None, 'timeout'))


class Tests(unittest.TestCase):
    def setUp(self):
        app.screen = Screen()
        app.keys = Keys([])
        app.tasks.clear()
        app.task_seq[0] = 0

    def test_physical_a(self):
        app.keys = Keys([(37, 'A')])
        tid = self._tid(app.tool_call('ask', {'question': 'q', 'options': ['yes', 'no']}))
        self.assertEqual(app.tool_call('answer', {'task_id': tid}), 'yes')

    def test_navigation_start(self):
        app.keys = Keys([(108, 'DOWN'), (28, 'START')])
        tid = self._tid(app.tool_call('ask', {'question': 'q', 'options': ['yes', 'no']}))
        self.assertEqual(app.tool_call('answer', {'task_id': tid}), 'no')

    def test_b_cancel(self):
        app.keys = Keys([(36, 'B')])
        tid = self._tid(app.tool_call('ask', {'question': 'q', 'options': ['yes']}))
        self.assertEqual(app.tool_call('answer', {'task_id': tid}), 'cancel')

    def test_timeout(self):
        tid = self._tid(app.tool_call('ask', {'question': 'q', 'options': ['yes']}))
        self.assertEqual(app.tool_call('answer', {'task_id': tid}), 'timeout')

    def test_pending_then_unknown(self):
        with self.assertRaisesRegex(ValueError, 'unknown task_id'):
            app.tool_call('answer', {'task_id': 'nope-1'})
        with self.assertRaisesRegex(ValueError, 'unknown task_id'):
            app.tool_call('cancel', {'task_id': 'nope-2'})

    def test_wait_seconds_bounds(self):
        tid = self._tid(app.tool_call('ask', {'question': 'q', 'options': ['yes']}))
        with self.assertRaisesRegex(ValueError, 'wait_seconds'):
            app.tool_call('answer', {'task_id': tid, 'wait_seconds': 999})

    def test_hide(self):
        self.assertEqual(app.tool_call('hide', {}), 'ok')
        self.assertTrue(app.screen.hidden)

    def test_busy(self):
        app.interaction_lock.acquire()
        try:
            with self.assertRaisesRegex(ValueError, 'busy'):
                app.tool_call('show', {'text': 'overwrite'})
        finally:
            app.interaction_lock.release()

    def test_validation(self):
        for args in ({'question': 'q', 'timeout': -1},
                     {'question': 'q', 'options': 'bad'},
                     {'question': 42}):
            with self.assertRaises(ValueError):
                app.tool_call('ask', args)

    @staticmethod
    def _tid(message):
        return message.split(' ')[0].split('=')[1]


if __name__ == '__main__':
    unittest.main()
