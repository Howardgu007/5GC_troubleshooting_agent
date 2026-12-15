"""Acceptance of dry-run WAL retention for the isolated PITR drill."""

import unittest

from retention import Chain, retention_plan


class RetentionTests(unittest.TestCase):
    def test_D_P05_keeps_shared_segments_and_required_timeline_history(self):
        history = "00000002.history"
        oldest, shared, latest, obsolete = (
            f"00000002000000000000000{segment}" for segment in "2341"
        )
        plan = retention_plan(
            [
                Chain("newest-unverified", False, frozenset({latest})),
                Chain("backup-new", True, frozenset({shared, latest, history})),
                Chain("missing", True, frozenset({latest, "00000003.history"})),
                Chain("backup-old", True, frozenset({oldest, shared, history})),
                Chain("backup-previous", True, frozenset({obsolete, oldest, history})),
            ],
            {history, oldest, shared, latest, obsolete},
        )
        self.assertEqual(plan["retained"], ["backup-new", "backup-old"])
        self.assertEqual(set(plan["protected"]), {history, oldest, shared, latest})
        self.assertEqual(plan["candidates"], [obsolete])
        self.assertEqual(plan["unusable"]["missing"], ["00000003.history"])

    def test_D_P05_suppresses_expiration_when_a_required_segment_is_missing(self):
        needed = "000000010000000000000001"
        plan = retention_plan(
            [Chain("incomplete", True, frozenset({needed}))],
            {"000000010000000000000002"},
        )
        self.assertEqual(plan["retained"], [])
        self.assertEqual(plan["candidates"], [])
        self.assertEqual(plan["unusable"]["incomplete"], [needed])
