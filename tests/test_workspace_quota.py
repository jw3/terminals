import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from machines.backends import workspace_quota as workspace
from machines.backends.errors import ManagedError


class WorkspaceQuotaTests(unittest.IsolatedAsyncioTestCase):
    key = 'a' * 32

    async def test_disabled(self):
        with patch.object(workspace, "settings", virtman_workspace_limit_mib=0), \
                patch.object(asyncio, "create_subprocess_exec") as spawn:
            await workspace.ensure_workspace_quota(self.key, (1, 5))
            spawn.assert_not_called()

    async def test_restrict_key_and_pass_identity(self):
        with patch.object(workspace, "settings", virtman_workspace_limit_mib=64), \
                patch.object(asyncio, "create_subprocess_exec") as spawn:
            with self.assertRaises(ManagedError) as err:
                await workspace.ensure_workspace_quota("../" + self.key, (1, 5))
            self.assertEqual(err.exception.code, "ownership_conflict")
            spawn.assert_not_called()
            spawn.return_value.returncode = 0
            spawn.return_value.wait = AsyncMock(return_value=0)
            await workspace.ensure_workspace_quota(self.key, (1, 5, 22))
            self.assertEqual(spawn.call_args.args, (
                "/usr/bin/sudo", "-n", "/usr/local/sbin/virtman-workspace-quota",
                self.key, "1", "5", "64",
            ))

    async def test_unavailable_or_failed_helper_blocks_launch(self):
        with patch.object(workspace, "settings", virtman_workspace_limit_mib=64), \
                patch.object(asyncio, "create_subprocess_exec") as spawn:
            spawn.return_value.returncode = 1
            spawn.return_value.wait = AsyncMock(return_value=1)
            for error in (None, FileNotFoundError("private path")):
                spawn.side_effect = error
                with self.assertRaises(ManagedError) as err:
                    await workspace.ensure_workspace_quota(self.key, (1, 5))
                self.assertEqual(err.exception.code, "storage_failed")
                self.assertNotIn("private path", str(err.exception))
