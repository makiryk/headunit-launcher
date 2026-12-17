from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import headunit


class SendTests(unittest.TestCase):
    def send(self, command, unsupported=()):
        app = Mock(unsupported=set(unsupported))
        headunit.App.send(app, command, quiet=True)
        return [call.args[0] for call in app.dhu.send.call_args_list]

    def test_empty_parts_are_ignored(self):
        self.assertEqual(self.send('day;'), ['day'])
        self.assertEqual(self.send('speed 3; ; night'), ['speed 3; night'])
        self.assertEqual(self.send(' ; '), [])

    def test_unsupported_commands_are_skipped(self):
        self.assertEqual(self.send('gear 100; day', unsupported={'gear'}), ['day'])


if __name__ == '__main__':
    unittest.main()
