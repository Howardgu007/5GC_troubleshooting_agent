"""Failure injections for the offline parts of the historical comparison."""

import unittest
from unittest.mock import patch

from compare_history_retrieval import CORPUS, dense_rank, fuse, local_digest, unit_embeddings
from free5gc_agent.case_history import parse_history_corpus


class HistoricalComparisonTest(unittest.TestCase):
    def test_dominant_out_of_scope_cards_cannot_push_out_an_authentication_match(self):
        cards = {card.id: card for card in parse_history_corpus(CORPUS.read_bytes()).values()}
        auth = cards["F01"]
        wrong_stage = cards["F04"]
        wrong_implementation = auth.model_copy(update={"implementation": "open5gs", "id": "OTHER"})
        ranked = dense_rank(
            [1.0, 0.0], [auth, wrong_stage, wrong_implementation],
            [[0.0, 1.0], [1.0, 0.0], [1.0, 0.0]], "authentication",
        )
        self.assertEqual(ranked, ["F01"])

    def test_rrf_rewards_overlap_and_breaks_ties_by_case_id(self):
        self.assertEqual(fuse(["F03", "F01"], ["F02", "F01"]), ["F01", "F02", "F03"])

    @patch("compare_history_retrieval.http_json")
    def test_invalid_embeddings_fail_instead_of_becoming_retrieval_misses(self, http):
        for vectors in ([[1.0, 0.0]], [[1.0, 0.0], [1.0]], [[0.0], [1.0]], [[float("nan")], [1.0]]):
            with self.subTest(vectors=vectors):
                http.return_value = {"model": "test:latest", "embeddings": vectors}
                with self.assertRaises(ValueError):
                    unit_embeddings(11434, "test:latest", ["case", "query"])

    @patch("compare_history_retrieval.http_json")
    def test_remote_model_tag_is_rejected(self, http):
        http.return_value = {
            "models": [{"name": "test:latest", "digest": "a" * 64, "remote_host": "https://example.org"}],
        }
        with self.assertRaises(ValueError):
            local_digest(11434, "test:latest")
