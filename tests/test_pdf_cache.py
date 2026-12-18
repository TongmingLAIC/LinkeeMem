import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from linkeemem.engine.capabilities.ingest import formats
from linkeemem.engine.capabilities.ingest.service import IngestService


class PdfCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_pages_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LINKEE_MINERU", None)
            root = Path(directory) / "demo"
            root.mkdir()
            path = root / "sample.pdf"
            path.write_bytes(b"example")
            service = IngestService(kb=None, db=None, graph=None, llm_client=None, llm_model="",
                                    profile_data_dir=root, chunk_size=512, chunk_overlap=32)
            with patch.object(formats, "_mineru_text") as external, patch.object(
                formats, "_pdf_text", return_value=("abcdef", [])) as local:
                for offset in (0, 2, 4):
                    result = await service.raw_file_read(path=str(path), offset=offset, max_chars=2)
                    self.assertEqual(result["text"], "abcdef"[offset:offset+2])
                local.assert_called_once()
                path.write_bytes(b"changed")
                await service.raw_file_read(path=str(path))
                self.assertEqual(local.call_count, 2)
                external.assert_not_called()
                os.environ["LINKEE_MINERU"] = "on"
                external.return_value = ("remote", [])
                self.assertEqual((await service.raw_file_read(path=str(path)))["text"], "remote")
                external.assert_called_once()
