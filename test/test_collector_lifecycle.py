from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wolfmark_ledger import collector


class CollectorLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.previous_auxiliary_hook_state = collector._AUXILIARY_HOOK_REGISTERED

    def tearDown(self) -> None:
        collector._AUXILIARY_HOOK_REGISTERED = self.previous_auxiliary_hook_state

    def test_install_runs_bounded_startup_prune_and_registers_host_idle_task(self) -> None:
        context = SimpleNamespace(register_hook=Mock(), register_idle_task=Mock())
        with patch.object(collector.store, "bootstrap") as bootstrap, \
             patch.object(collector.store, "prune_existing", return_value=2) as prune:
            collector.install(context)

        bootstrap.assert_called_once_with()
        prune.assert_called_once_with(max_seconds=1.0)
        self.assertEqual(context.register_hook.call_count, len(collector._HOOKS))
        self.assertTrue(collector._AUXILIARY_HOOK_REGISTERED)
        self.assertEqual(context.register_idle_task.call_count, 1)
        args, kwargs = context.register_idle_task.call_args
        self.assertEqual(args[0], "usage-retention")
        self.assertIs(args[1], collector._run_idle_retention)
        self.assertEqual(
            kwargs,
            {"interval_hours": 6, "min_idle_hours": 0, "first_run": "immediate"},
        )

        with patch.object(collector.store, "prune_existing", return_value=3) as idle_prune:
            self.assertEqual(collector._run_idle_retention(None), "removed 3 expired usage rows")
        idle_prune.assert_called_once_with(max_seconds=3.0)

    def test_install_keeps_startup_and_hook_support_without_idle_task_api(self) -> None:
        context = SimpleNamespace(register_hook=Mock())
        with patch.object(collector.store, "bootstrap"), \
             patch.object(collector.store, "prune_existing", return_value=0) as prune:
            collector.install(context)
        prune.assert_called_once_with(max_seconds=1.0)
        self.assertEqual(context.register_hook.call_count, len(collector._HOOKS))
        self.assertTrue(collector._AUXILIARY_HOOK_REGISTERED)

    def test_failed_auxiliary_hook_registration_disables_physical_event_mode(self) -> None:
        def register(name, _handler):
            if name == "post_auxiliary_call":
                raise RuntimeError("unsupported")

        context = SimpleNamespace(register_hook=register)
        with patch.object(collector.store, "bootstrap"), \
             patch.object(collector.store, "prune_existing", return_value=0):
            collector.install(context)

        self.assertFalse(collector._AUXILIARY_HOOK_REGISTERED)

    def test_idle_maintenance_failure_does_not_expose_local_diagnostics(self) -> None:
        with patch.object(
            collector.store,
            "prune_existing",
            side_effect=OSError("/private/profile/path/usage.db locked"),
        ):
            with self.assertRaisesRegex(RuntimeError, "usage retention maintenance failed") as raised:
                collector._run_idle_retention(None)
        self.assertNotIn("/private/profile/path", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
