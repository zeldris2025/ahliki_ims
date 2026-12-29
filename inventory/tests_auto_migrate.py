"""The site updates its own database when it starts."""
from unittest import mock

from django.test import SimpleTestCase

from ahliki_ims import auto_migrate


@mock.patch.object(auto_migrate, 'connection')
@mock.patch.object(auto_migrate, 'call_command')
class AutoMigrateTests(SimpleTestCase):
    def _run(self, *pending):
        with mock.patch.object(auto_migrate, 'pending', side_effect=pending):
            auto_migrate.run()

    def test_runs_what_is_waiting(self, call_command, _):
        with self.assertLogs('ahliki_ims.auto_migrate', 'INFO'):
            self._run(['inventory.0030'], ['inventory.0030'])
        call_command.assert_called_once_with('migrate', interactive=False, verbosity=1)

    def test_nothing_to_do(self, call_command, _):
        self._run([])
        call_command.assert_not_called()

    def test_another_worker_did_it_first(self, call_command, _):
        self._run(['inventory.0030'], [])
        call_command.assert_not_called()

    def test_a_failure_does_not_stop_the_site(self, call_command, _):
        call_command.side_effect = RuntimeError('no')
        with self.assertLogs('ahliki_ims.auto_migrate', 'ERROR'):
            self._run(['inventory.0030'], ['inventory.0030'])

    def test_can_be_turned_off(self, call_command, _):
        with mock.patch.dict('os.environ', AUTO_MIGRATE='0'):
            self._run(['inventory.0030'], ['inventory.0030'])
        call_command.assert_not_called()
