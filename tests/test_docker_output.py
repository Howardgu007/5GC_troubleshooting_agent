import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from free5gc_agent.amf_index import verify_storage
from free5gc_agent.local_milvus import docker


class DockerOutputTests(unittest.TestCase):
    @patch("free5gc_agent.amf_index.subprocess.run")
    def test_storage_check_reads_utf8_from_docker(self, run):
        root = Path("local_db") / "项目数据"
        listing = '{"ID":"abcd","Command":"milvus run…"}\r\n'.encode("utf-8")
        details = json.dumps([{
            "Config": {"Image": "milvusdb/milvus:test"},
            "NetworkSettings": {"Ports": {"19530/tcp": [{"HostPort": "19530"}]}},
            "Mounts": [{"Source": str(root / "milvus" / "data"), "Destination": "/var/lib/milvus",
                        "Type": "bind", "RW": True}],
        }], ensure_ascii=False).encode("utf-8")
        run.side_effect = [
            subprocess.CompletedProcess([], 0, listing, b""),
            subprocess.CompletedProcess([], 0, details, b""),
        ]

        verify_storage(root, 19530)

        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertNotIn("encoding", call.kwargs)
            self.assertFalse(call.kwargs.get("text"))

    @patch("free5gc_agent.amf_index.subprocess.run")
    def test_startup_preserves_docker_error_even_with_non_utf8_stderr(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, b"", b"permission denied: \xff")

        with self.assertRaisesRegex(RuntimeError, "permission denied"):
            docker("info", timeout=10)

        self.assertEqual(run.call_args.kwargs["timeout"], 10)
