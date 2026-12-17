"""Where a cited passage comes from: date, page or time, and link (issue #1108).

Runs with the API's dependencies, in the built API image with no network
(`02_ingest.sh`):

    docker run --rm --network none -v "$PWD:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api \\
      "$(docker compose images -q api)" python scripts/tests/test_citation_metadata.py

Weaviate and Ollama are faked; nothing reaches a backend.
`scripts/verify/citation_fields.py` checks the schema change on a real Weaviate.
"""
import asyncio
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

sys.path.insert(0, os.environ.get("RAG_TEST_API_DIR") or str(Path(__file__).resolve().parents[2] / "api"))

import numpy as np
from fastapi import UploadFile
from fastapi.testclient import TestClient

from main import app
from auth import testing as auth_testing  # a real session in a temporary store (#25)
from config import settings
from services import (chunker, ingest_pipeline, metrics, origins, packager, positions, rag_pipeline,
                      sources, splitter, subtitles, tuning)
from services import weaviate_client as wc

URL = "https://example.org/a.pdf"


def meta(**entries):
    return json.dumps({name.replace("__", "."): value for name, value in entries.items()}).encode()


def zip_bytes(**members):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return out.getvalue()


def upload(name, data):
    return UploadFile(file=io.BytesIO(data), filename=name)


class MetadataFileTests(unittest.TestCase):
    def test_entries_are_read_relative_to_the_files_folder(self):
        data = json.dumps({"a.pdf": {"url": URL, "date": "2024-02-29"},
                           "sub/./b.txt": {"date": "1999"}}).encode()
        self.assertEqual(origins.parse(b"\xef\xbb\xbf" + data, "docs"), {
            "docs/a.pdf": {"url": URL, "date": "2024-02-29"}, "docs/sub/b.txt": {"date": "1999"}})

    def test_a_wrong_file_is_refused_with_its_reason(self):
        for data, reason in (
                (b"{", "not valid JSON"), (b"\xff\xfe", "not UTF-8"), (b"[]", "a JSON object"),
                (b"[" * 200_000, "nested too deeply"),
                (b'{"a": {"date": "2024"}, "a": {"date": "2025"}}', "'a' is in it twice"),
                (b'{"a": {"date": "2024"}, "./a": {"date": "2024"}}', "'./a' is in it twice"),
                (b'{"a": {"date": "2024", "date": "2025"}}', "'date' is in it twice"),
                (b'{"../a": {"date": "2024"}}', "doesn't name a file"),
                (b'{"/a": {"date": "2024"}}', "doesn't name a file"),
                (b'{"": {"date": "2024"}}', "doesn't name a file"),
                (b'{"a": {}}', 'must have "url"'), (b'{"a": "2024"}', 'must have "url"'),
                (b'{"a": {"date": "2024", "title": "x"}}', "nothing else"),
                (b'{"a": {"date": 2024}}', "'a': the date"),
                (b" " * (origins.MAX_METADATA_BYTES + 1), "over 5 MB")):
            with self.subTest(data=data[:60]), self.assertRaises(ValueError) as caught:
                origins.parse(data)
            self.assertIn(reason, str(caught.exception))

    def test_dates(self):
        for value in ("2024", "2024-12", "2024-12-31", "2000-02-29"):
            self.assertEqual(origins.check_date(value), value)
        for value in ("24", "2024-13", "2023-02-29", "2024-1-1", "0000", "2024-12-31T00:00:00Z",
                      "2024\n", "٢٠٢٤", "", None, 2024):
            with self.subTest(value=value), self.assertRaises(ValueError):
                origins.check_date(value)

    def test_urls(self):
        for value in (URL, "http://h", "https://h:8443/a?b=c#d", "https://example.org/caf\u00e9"):
            self.assertEqual(origins.check_url(value), value)
        for value in ("javascript:alert(1)", "data:text/html,x", "//h/a", "/a", "https://", "ftp://h/a",
                      "https://user:pw@h/a", "https://user@h/a", "https://h/a b", "https://h/a\nb",
                      "https://h\\@evil/", " https://h", "https://h:port/", "https://[::1/", "https://h/\u202e",
                      "https://h/" + "a" * 2048, "", None, 5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                origins.check_url(value)

    def test_a_stored_value_that_fails_is_dropped(self):
        self.assertEqual(origins.clean({"url": "javascript:x", "date": "2024", "other": 1}), {"date": "2024"})
        for value in (None, [], "x", {"url": ["a"]}):
            self.assertEqual(origins.clean(value), {})


class LinkTests(unittest.TestCase):
    def test_links(self):
        for url, page, start, expected in (
                (URL, 7, None, URL + "#page=7"),
                (URL + "#top", 7, None, URL + "#top"),
                (URL, None, None, URL),
                ("https://www.youtube.com/watch?v=x&t=5&list=y", None, 83.9,
                 "https://www.youtube.com/watch?v=x&list=y&t=83"),
                ("https://youtu.be/x", None, 0.0, "https://youtu.be/x?t=0"),
                ("https://www.youtube-nocookie.com/embed/x?start=1", None, 83.0,
                 "https://www.youtube-nocookie.com/embed/x?start=83"),
                ("https://notyoutube.com/watch?v=x", None, 83.0, "https://notyoutube.com/watch?v=x"),
                ("https://youtube.com.example.org/x", None, 83.0, "https://youtube.com.example.org/x"),
                ("https://example.org/talk.MP4?k=1", None, 83.9, "https://example.org/talk.MP4?k=1#t=83"),
                ("https://example.org/talk.mp3#t=1", None, 83.9, "https://example.org/talk.mp3#t=1"),
                ("https://example.org/talk", None, 83.9, "https://example.org/talk"),
                ("javascript:alert(1)", 7, None, None), (None, 7, None, None)):
            with self.subTest(url=url, page=page, start=start):
                self.assertEqual(origins.link(url, page, start), expected)


class UploadTests(unittest.TestCase):
    """The upload request, up to the job it starts."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.uploads = Path(temp.name)
        self.running = threading.Event()
        self.job = Mock(side_effect=lambda *args: self.running.set())
        for target, name, value in (
                (settings, "upload_dir", temp.name), (wc, "collection_exists", AsyncMock(return_value=True)),
                (ingest_pipeline, "_process_job_sync", self.job)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        client = TestClient(app, headers=auth_testing.headers(), raise_server_exceptions=False)
        self.addCleanup(client.close)
        self.client = client

    def post(self, *files):
        response = self.client.post(
            "/ingest/upload", data={"collection": "Coll", "strategy": "fixed", "chunk_size": "200",
                             "chunk_overlap": "0", "similarity_threshold": "0.85", "min_chunk_size": "0"},
            files=[("files", (name, data)) for name, data in files])
        return response.status_code, response.json()

    def started(self, *files):
        """({logical name: origin}, skipped) of the job an upload starts."""
        status, body = self.post(*files)
        self.assertEqual(status, 202, body)
        self.assertTrue(self.running.wait(10))
        self.running.clear()
        args = self.job.call_args.args
        names, origin_of = args[-2], args[-1]
        self.assertEqual(sorted(names), sorted(args[1]))
        return ({name: origin_of.get(path) for path, name in names.items()},
                ingest_pipeline._jobs[args[0]]["skipped"])

    def refused(self, *files):
        before = list(self.uploads.iterdir())           # the faked jobs don't remove theirs
        status, body = self.post(*files)
        self.assertEqual((status, body["error"]["code"]), (400, "METADATA_INVALID"), body)
        self.job.assert_not_called()
        self.assertEqual(list(self.uploads.iterdir()), before)
        return body["error"]["message"]

    def test_loose_files_in_any_order(self):
        for files in ([("rag-metadata.json", meta(a__txt={"url": URL})), ("a.txt", b"text"), ("b.srt", b"x")],
                      [("b.srt", b"x"), ("a.txt", b"text"), ("RAG-Metadata.json", meta(a__txt={"url": URL}))]):
            with self.subTest(files[0][0]):
                self.job.reset_mock()
                self.assertEqual(self.started(*files), ({"a.txt": {"url": URL}, "b.srt": None}, []))

    def test_each_folder_of_a_zip_has_its_own(self):
        data = zip_bytes(**{"a.txt": "one", "rag-metadata.json": meta(a__txt={"date": "2001"}),
                            "sub/a.txt": "two", "sub/c.vtt": "x",
                            "sub/rag-metadata.json": json.dumps({"a.txt": {"date": "2002"},
                                                                 "c.vtt": {"date": "2003"}})})
        self.assertEqual(self.started(("docs.zip", data)), (
            {"a.txt": {"date": "2001"}, "sub/a.txt": {"date": "2002"}, "sub/c.vtt": {"date": "2003"}}, []))

    def test_a_name_that_was_not_uploaded_is_listed(self):
        found, skipped = self.started(("a.txt", b"text"), ("rag-metadata.json", meta(b__txt={"date": "2001"})))
        self.assertEqual(found, {"a.txt": None})
        self.assertEqual(skipped, ["'b.txt' (named in rag-metadata.json, but not among the uploaded documents)"])

    def test_many_names_that_were_not_uploaded_are_counted(self):
        entries = {f"{i:02}.txt": {"date": "2001"} for i in range(25)}
        _, skipped = self.started(("a.txt", b"text"), ("rag-metadata.json", json.dumps(entries).encode()))
        self.assertEqual(len(skipped), 11)
        self.assertTrue(skipped[-1].startswith("15 more names"), skipped[-1])

    def test_a_wrong_metadata_file_refuses_the_upload(self):
        self.assertIn("'rag-metadata.json' can't be used: it is not valid JSON",
                      self.refused(("a.txt", b"text"), ("rag-metadata.json", b"{")))
        data = zip_bytes(**{"a.txt": "one", "sub/rag-metadata.json": meta(a__txt={"url": "javascript:x"})})
        self.assertIn("'docs.zip:sub/rag-metadata.json' can't be used: 'a.txt': the url",
                      self.refused(("docs.zip", data)))

    def test_two_that_disagree_refuse_the_upload(self):
        data = zip_bytes(**{"a.txt": "one", "rag-metadata.json": meta(a__txt={"date": "2001"})})
        same = ("rag-metadata.json", meta(a__txt={"date": "2001"}))
        self.assertEqual(self.started(("docs.zip", data), same)[0], {"a.txt": {"date": "2001"}})
        self.job.reset_mock()
        self.assertIn("different values", self.refused(
            ("docs.zip", data), ("rag-metadata.json", meta(a__txt={"date": "2002"}))))

    def test_prepare_skips_both_with_the_reason(self):
        work = self.uploads / "prepare"
        work.mkdir()
        data = zip_bytes(**{"b.txt": "b", "c.vtt": "x", "rag-metadata.json": "{"})
        queue, skipped = asyncio.run(ingest_pipeline.stage_uploads(
            [upload("a.srt", b"x"), upload("rag-metadata.json", b"{"), upload("docs.zip", data)], work))
        self.assertEqual(list(queue.entries), ["b.txt"])
        self.assertEqual(len(skipped), 4)
        self.assertEqual(sum("subtitles need no preparation" in s for s in skipped), 2)
        self.assertEqual(sum("upload it in an import" in s for s in skipped), 2)

    def test_a_prepared_part_is_a_document_whatever_its_name(self):
        work = self.uploads / "parts"
        work.mkdir()
        queue, skipped = asyncio.run(ingest_pipeline.stage_uploads(
            [upload("rag-metadata.json", b'{"a": 1}')], work, ["docs/rag-metadata.json"]))
        self.assertEqual((list(queue.entries), skipped), (["docs/rag-metadata.json"], []))


class StoredTests(unittest.TestCase):
    """What an ingest and a re-chunk store with each chunk."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        patcher = patch.object(settings, "sources_dir", str(self.root / "retained"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def ingest(self, name, data, origin=None):
        work = self.root / uuid.uuid4().hex
        work.mkdir()
        path = work / Path(name).name
        path.write_bytes(data)
        job_id = uuid.uuid4().hex
        job = {"status": "queued", "files_total": 1, "files_completed": 0, "files_failed": 0,
               "chunks_stored": 0, "errors": []}
        with patch.dict(ingest_pipeline._jobs, {job_id: job}, clear=True), \
                patch.object(wc, "_insert_chunks_sync") as insert, \
                patch.object(wc, "_source_has_chunks_sync", return_value=False):
            ingest_pipeline._process_job_sync(job_id, [path], work, "Coll", "fixed", 50, 0, 0.85, 0,
                                              None, {path: name}, {path: origin} if origin else {})
        self.assertEqual(job["errors"], [])
        return [chunk for call in insert.call_args_list for chunk in call.args[1]]

    def entries(self):
        return list(sources.load_index("Coll")["documents"].values())

    def test_a_document_without_any_stores_what_it_did_before(self):
        chunks = self.ingest("a.txt", b"Plain text.")
        self.assertEqual(set(chunks[0]), {p.name for p in wc.STANDARD_PROPERTIES})
        self.assertIs(type(chunks[0]["content"]), str)
        self.assertNotIn("origins", self.entries()[0])

    def test_url_date_and_times_are_stored(self):
        chunks = self.ingest("talk.srt", SRT.encode(), {"url": URL, "date": "2020-05"})
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertEqual((chunk["source_url"], chunk["source_date"], chunk["source_type"]),
                             (URL, "2020-05", "srt"))
            self.assertNotIn("page", chunk)
        self.assertEqual((chunks[0]["start_seconds"], chunks[-1]["end_seconds"]), (1.5, 3603.25))

    def test_the_index_keeps_the_latest_uploads_values_by_name(self):
        self.ingest("a.txt", b"same", {"url": URL})
        self.ingest("b.txt", b"same", {"date": "2001"})
        self.assertEqual([e["origins"] for e in self.entries()],
                         [{"a.txt": {"url": URL}, "b.txt": {"date": "2001"}}])
        self.ingest("a.txt", b"same")                       # uploaded again without any
        self.assertEqual([e.get("origins") for e in self.entries()], [{"b.txt": {"date": "2001"}}])
        self.ingest("b.txt", b"changed", {"date": "2002"})
        self.assertEqual({tuple(e["filenames"]): e.get("origins") for e in self.entries()},
                         {("a.txt",): None, ("b.txt",): {"b.txt": {"date": "2002"}}})

    def rechunk(self):
        """Every chunk a rebuild from the retained sources gives."""
        documents = sources.load_index("Coll")["documents"]
        stored = {name for entry in documents.values() for name in entry["filenames"]}
        with patch.object(settings, "upload_dir", str(self.root)):
            return list(tuning._SourceChunks("Coll", documents, stored,
                                             splitter.Settings("fixed", 50, 0, 0.85, 0)))

    def test_a_rechunk_keeps_them_and_finds_positions_again(self):
        self.ingest("talk.srt", SRT.encode(), {"url": URL, "date": "2020-05"})
        chunks = self.rechunk()
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertEqual((chunk["source_url"], chunk["source_date"]), (URL, "2020-05"))
        self.assertEqual((chunks[0]["start_seconds"], chunks[-1]["end_seconds"]), (1.5, 3603.25))

    def test_a_rechunk_drops_unsafe_values_from_an_imported_index(self):
        self.ingest("a.txt", b"text", {"url": URL, "date": "2001"})
        path = sources.collection_dir("Coll") / "index.json"
        index = json.loads(path.read_text())
        for entry in index["documents"].values():
            entry["origins"] = {"a.txt": {"url": "javascript:x", "date": "2001"}}
        path.write_text(json.dumps(index))
        self.assertEqual([(c.get("source_url"), c["source_date"]) for c in self.rechunk()], [(None, "2001")])
        for entry in index["documents"].values():
            entry["origins"] = ["a.txt"]
        path.write_text(json.dumps(index))
        self.assertEqual([c.get("source_date") for c in self.rechunk()], [None])


SRT = """1
00:00:01,500 --> 00:00:04,000
<i>Good morning.</i>

2
00:00:04,000 --> 00:00:09,000 X1:1 X2:2
{\\an8}Today we look
at pumps &amp; valves.

3
01:00:00,000 --> 01:00:03,250
1984
"""


class SubtitleTests(unittest.TestCase):
    def read(self, text, suffix=".srt"):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / f"talk{suffix}"
            path.write_bytes(text if isinstance(text, bytes) else text.encode())
            return [(c.text, c.start, c.end) for c in subtitles.parse(path)]

    EXPECTED = [("Good morning.", 1.5, 4.0), ("Today we look at pumps & valves.", 4.0, 9.0),
                ("1984", 3600.0, 3603.25)]

    def test_srt(self):
        for text in (SRT, SRT.replace("\n", "\r\n"), SRT.replace("\n", "\r"), "\ufeff" + SRT,
                     SRT.encode("utf-16")):
            with self.subTest(text[:12]):
                self.assertEqual(self.read(text), self.EXPECTED)

    def test_srt_without_blank_lines_or_counters(self):
        self.assertEqual(self.read(re.sub(r"\n\n", "\n", SRT)), self.EXPECTED)
        self.assertEqual(self.read(re.sub(r"(?m)^[123]\n", "", SRT)), self.EXPECTED)

    def test_srt_keeps_text_after_a_blank_line_inside_a_cue(self):
        text = "1\n00:00:01,000 --> 00:00:02,000\nfirst\n\nsecond\n\n2\n00:00:02,000 --> 00:00:03,000\nthird\n"
        self.assertEqual(self.read(text), [("first second", 1.0, 2.0), ("third", 2.0, 3.0)])

    def test_vtt(self):
        text = ("WEBVTT - talk\nKind: captions\n\nNOTE a comment\n00:01.000 is no cue\n\nSTYLE\n::cue { color: red }\n\n"
                "intro\n00:01.500 --> 00:04.000 align:start\n<v Ana>Good <c.loud>morning</c>.</v>\n\n"
                "01:00:00.000 --> 01:00:03.250\n1 &lt; 2 and 3 < 4 <00:00:02.000>ok\n\n"
                "00:05.000 --> 00:06.000\n\n")
        self.assertEqual(self.read(text, ".vtt"),
                         [("Good morning.", 1.5, 4.0), ("1 < 2 and 3 < 4 ok", 3600.0, 3603.25)])

    def test_a_wrong_file_is_refused_and_names_the_line(self):
        cue = "1\n00:00:01,000 --> 00:00:02,000\ntext\n"
        for text, suffix, reason in (
                ("", ".srt", "no subtitles"), ("1\n00:00:01,000 --> 00:00:02,000\n", ".srt", "no subtitles"),
                ("Just text", ".srt", "at line 1"),
                (cue + "\n2\n00:00:03 --> 00:00:04\nmore\n", ".srt", "at line 6"),
                (cue + "\n2\n00:00:03,000 -> 00:00:04,000\nmore\n", ".srt", "at line 6"),
                ("1\n00:00:02,000 --> 00:00:01,000\ntext\n", ".srt", "ends before it starts, at line 2"),
                (cue, ".vtt", "WEBVTT"), ("WEBVTTX\n", ".vtt", "WEBVTT"),
                ("WEBVTT\n\n00:01 --> 00:02\ntext\n", ".vtt", "at line 3")):
            with self.subTest(text[-40:]), self.assertRaises(ValueError) as caught:
                self.read(text, suffix)
            self.assertIn(reason, str(caught.exception))

    def test_size_limit(self):
        with patch.object(subtitles, "MAX_SUBTITLE_BYTES", 10), self.assertRaisesRegex(ValueError, "is over"):
            self.read(SRT)


class FakeModel:
    """Sentence vectors that change direction every third sentence."""

    def encode(self, sentences, **kwargs):
        return np.array([[1.0, 0.0] if i // 3 % 2 else [0.0, 1.0] for i in range(len(sentences))])


class PositionTests(unittest.TestCase):
    """Each line says which element it is from, between lines that repeat."""

    STRATEGIES = ("fixed", "language", "context_aware", "overlap", "semantic")

    def cues(self, count):
        return [subtitles.Cue("Yes, that is right. All of it." if i % 3 else f"Marker m{i}m is said here.",
                              float(i), i + 0.5) for i in range(count)]

    def pages(self, count):
        from unstructured.documents.elements import ElementMetadata, NarrativeText
        return [NarrativeText(text="The same header line. Every page." if i % 4 == 0 else f"Marker m{i}m is on it.",
                              metadata=ElementMetadata(page_number=i // 4 + 1)) for i in range(count)]

    def split(self, elements, suffix, **changes):
        """Every chunk of a file with these elements, and how many parts it has."""
        options = {"strategy": "fixed", "chunk_size": 120, "chunk_overlap": 0,
                   "similarity_threshold": 0.85, "min_chunk_size": 0, **changes}
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(chunker, "_get_semantic_model", return_value=FakeModel()):
            path = Path(folder) / f"file{suffix}"
            path.write_bytes(b"x")
            parts = list(splitter.split_file(
                path, splitter.Settings(**options),
                lambda _: ("\n".join(str(e) for e in elements), elements)))
        return [chunk for _, chunks in parts for chunk in chunks], len(parts)

    def check_times(self, chunks, least):
        marked = 0
        for chunk in chunks:
            where = positions.of(chunk)
            found = [int(m) for m in re.findall(r"m(\d+)m", chunk)]
            self.assertLessEqual(where["start_seconds"], where["end_seconds"])
            if found:
                marked += 1
                self.assertLessEqual(where["start_seconds"], min(found), chunk)
                self.assertGreaterEqual(where["start_seconds"], min(found) - 3, chunk)
                self.assertGreaterEqual(where["end_seconds"], max(found) + 0.5, chunk)
                self.assertLessEqual(where["end_seconds"], max(found) + 3.5, chunk)
        self.assertGreaterEqual(marked, least)

    def test_times_on_every_strategy(self):
        for strategy in self.STRATEGIES:
            # The last two join short chunks: 52 in semantic, 100 in language and overlap.
            for overlap, smallest in ((0, 0), (40, 0), (40, 52), (40, 100)):
                if (strategy, smallest) == ("semantic", 100):
                    continue                # every chunk is shorter, so all join into one
                with self.subTest(strategy=strategy, overlap=overlap, smallest=smallest):
                    chunks, _ = self.split(self.cues(90), ".srt", strategy=strategy,
                                           chunk_overlap=overlap, min_chunk_size=smallest)
                    self.assertGreater(len(chunks), 5)
                    self.check_times(chunks, 5)

    def test_pages_on_every_strategy(self):
        for strategy in self.STRATEGIES:
            with self.subTest(strategy=strategy):
                chunks, _ = self.split(self.pages(80), ".pdf", strategy=strategy)
                seen = [positions.of(chunk) for chunk in chunks]
                self.assertEqual([set(where) for where in seen], [{"page"}] * len(chunks))
                self.assertEqual(sorted(seen, key=lambda w: w["page"]), seen)
                for chunk, where in zip(chunks, seen):
                    # The page the passage starts on: its first marker's, or the one before.
                    marker = re.search(r"m(\d+)m", chunk)
                    if marker:
                        self.assertIn(int(marker[1]) // 4 + 1 - where["page"], (0, 1), chunk)
                self.assertEqual((seen[0]["page"], seen[-1]["page"]), (1, 20))

    def test_a_file_in_parts_continues_where_the_last_part_ended(self):
        with patch.object(chunker, "MAX_CHUNKS_PER_FILE", 10):
            chunks, count = self.split(self.cues(300), ".srt")
        self.assertGreater(count, 2)
        self.check_times(chunks, 50)

    def test_a_cut_element_keeps_its_position(self):
        long = subtitles.Cue(" ".join(f"word{i}" for i in range(400)), 7.0, 9.0)
        with patch.object(chunker, "MAX_TEXT_CHARACTERS", 1000):
            chunks, count = self.split([long], ".vtt")
            pages, _ = self.split([page_element("word " * 400, 3)], ".pdf")
        self.assertGreater(count, 1)
        self.assertEqual({tuple(positions.of(c).values()) for c in chunks}, {(7.0, 9.0)})
        self.assertEqual({positions.of(c)["page"] for c in pages}, {3})

    def test_a_chunk_that_is_not_found_has_none_and_the_next_one_does(self):
        cues = self.cues(6)
        where = [positions.of(c) for c in positions.locate(
            Path("a.srt"), ["Marker m0m is said here.", "not in it", "Marker m3m"], cues,
            splitter.Settings("fixed", 100, 0, 0.85, 0))]
        self.assertEqual(where, [{"start_seconds": 0.0, "end_seconds": 0.5}, {},
                                 {"start_seconds": 3.0, "end_seconds": 3.5}])

    def test_other_types_have_none_and_text_never_changes(self):
        options = splitter.Settings("fixed", 100, 0, 0.85, 0)
        chunks = ["a", "b"]
        self.assertIs(positions.locate(Path("a.docx"), chunks, self.pages(2), options), chunks)
        self.assertIs(positions.locate(Path("a.pdf"), chunks, [], options), chunks)
        self.assertEqual(positions.locate(Path("a.pdf"), chunks, self.pages(2), options), chunks)

    def test_a_real_pdf_gives_its_pages(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "real.pdf"
            path.write_bytes(pdf_bytes("The first page has a line of text about pumps.", "The second page has one about valves."))
            chunks = [c for _, part in splitter.split_file(path, splitter.Settings("fixed", 50, 0, 0.85, 0))
                      for c in part]
        self.assertEqual([positions.of(c)["page"] for c in chunks if "pumps" in c or "valves" in c], [1, 2])


def page_element(text, number):
    from unstructured.documents.elements import ElementMetadata, Text
    return Text(text=text, metadata=ElementMetadata(page_number=number))


def pdf_bytes(*pages):
    """A small PDF with one line of text on each page."""
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    bodies = ["<< /Type /Catalog /Pages 2 0 R >>",
              f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>",
              "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
        bodies.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {5 + 2 * i} 0 R "
                      "/Resources << /Font << /F1 3 0 R >> >> >>")
        bodies.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(bodies, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    table = "".join(f"{offset:010} 00000 n \n" for offset in offsets)
    return out + (f"xref\n0 {len(bodies) + 1}\n0000000000 65535 f \n{table}"
                  f"trailer << /Size {len(bodies) + 1} /Root 1 0 R >>\nstartxref\n{len(out)}\n%%EOF\n").encode()


class AnswerTests(unittest.TestCase):
    """The query route, with a fake collection under the real pipeline."""

    BASE = {"content": "Text.", "source_file": "a.pdf", "source_type": "pdf", "chunk_index": 0,
            "created_at": "2026-01-01T00:00:00Z"}

    def ask(self, mode="hnsw", citations=True, **stored):
        coll = MagicMock()
        coll.config.get.return_value = SimpleNamespace(vector_index_config=None)
        row = SimpleNamespace(properties={**self.BASE, **stored},
                              metadata=SimpleNamespace(distance=0.5, score=0.5))
        for query in (coll.query.near_vector, coll.query.near_text, coll.query.hybrid):
            query.return_value = SimpleNamespace(objects=[row])
        weaviate = MagicMock()
        weaviate.collections.get.return_value = coll
        client = TestClient(app, headers=auth_testing.headers(), raise_server_exceptions=False)
        self.addCleanup(client.close)
        with patch.object(wc, "get_client", return_value=weaviate), \
                patch.object(wc, "collection_exists", AsyncMock(return_value=True)), \
                patch.object(rag_pipeline.ollama, "chat", AsyncMock(return_value="Answer")), \
                patch.object(rag_pipeline.ollama, "embed", AsyncMock(return_value=[0.1])), \
                patch.object(metrics, "record", AsyncMock()):
            response = client.post("/query", json={"question": "q", "collection": "Coll",
                                                   "retrieval_mode": mode, "include_citations": citations})
        self.assertEqual(response.status_code, 200, response.text)
        for query in (coll.query.near_vector, coll.query.near_text, coll.query.hybrid):
            for call in query.call_args_list:
                self.assertNotIn("return_properties", call.kwargs)
        return response.json()

    def test_without_any_the_response_is_what_it_was(self):
        for mode in ("hnsw", "flat", "semantic", "hybrid"):
            for stored in ({}, dict.fromkeys(wc.CITATION_FIELDS)):
                with self.subTest(mode=mode, stored=stored):
                    body = self.ask(mode, **stored)
                    self.assertEqual(set(body), {"answer", "citations", "retrieval_latency_ms",
                                                 "llm_latency_ms", "chunks_retrieved"})
                    self.assertEqual(body["citations"][0].keys(),
                                     {"source_file", "chunk_index", "score", "excerpt"})
                    if mode != "hybrid":
                        self.assertIsNone(body["citations"][0]["score"])
        body = self.ask(citations=False)
        self.assertIn("citations", body)
        self.assertIsNone(body["citations"])

    def extra(self, **stored):
        citation = self.ask(**stored)["citations"][0]
        return {k: v for k, v in citation.items() if k not in ("source_file", "chunk_index", "score", "excerpt")}

    def test_a_page(self):
        self.assertEqual(self.extra(source_url=URL, source_date="2020-05", page=7),
                         {"source_date": "2020-05", "page": 7, "link": URL + "#page=7"})

    def test_a_subtitle(self):
        self.assertEqual(
            self.extra(source_type="vtt", source_url="https://youtu.be/x", start_seconds=83.5, end_seconds=90.0),
            {"start_seconds": 83.5, "end_seconds": 90.0, "link": "https://youtu.be/x?t=83", "transcript": True})

    def test_unusable_stored_values_are_left_out(self):
        self.assertEqual(self.extra(source_url="javascript:alert(1)", source_date="soon", page=0), {})
        self.assertEqual(self.extra(start_seconds=-1.0, end_seconds=5.0), {})
        self.assertEqual(self.extra(start_seconds=5.0, end_seconds=1.0), {"start_seconds": 5.0})


class FakeConfig:
    def __init__(self, properties, fail=False):
        self.properties, self.fail = list(properties), fail

    def get(self):
        return SimpleNamespace(properties=self.properties)

    def add_property(self, prop):
        if self.fail:
            raise RuntimeError("refused")
        self.properties.append(prop)


class SchemaTests(unittest.TestCase):
    def client(self, **collections):
        fakes = {name: MagicMock(config=config) for name, config in collections.items()}
        client = MagicMock()
        client.collections.list_all.return_value = fakes
        client.collections.get.side_effect = fakes.__getitem__
        return client

    def names(self, config):
        return [p.name for p in config.properties]

    def test_startup_adds_what_is_missing_and_only_that(self):
        old = FakeConfig(wc.STANDARD_PROPERTIES)
        half = FakeConfig(wc.COLLECTION_PROPERTIES[:-2])
        new = FakeConfig(wc.COLLECTION_PROPERTIES)
        broken = FakeConfig(wc.STANDARD_PROPERTIES, fail=True)
        foreign = FakeConfig(wc.STANDARD_PROPERTIES[:3])
        client = self.client(A=broken, Foreign=foreign, Half=half, New=new, Old=old)
        with patch.object(wc, "get_client", return_value=client), self.assertLogs(wc.log, "ERROR") as logs:
            self.assertEqual(wc.upgrade_collections(), ["Half", "Old"])
            self.assertEqual(len(logs.output), 1)
            self.assertEqual([wc._upgrade_collection_sync(n) for n in ("Half", "Old")], [[], []])
        for config in (old, half, new):
            self.assertEqual(self.names(config), [p.name for p in wc.COLLECTION_PROPERTIES])
        self.assertEqual(len(foreign.properties), 3)
        for fake in ("Old", "Half"):
            self.assertEqual(client.collections.get(fake).data.mock_calls, [])

    def test_the_new_properties_stay_out_of_embeddings_and_search(self):
        self.assertEqual(wc.CITATION_FIELDS,
                         ("source_url", "source_date", "page", "start_seconds", "end_seconds"))
        for prop in wc.CITATION_PROPERTIES:
            with self.subTest(prop.name):
                described = prop._to_dict()
                self.assertIs(described["indexFilterable"], False)
                self.assertTrue(prop.skip_vectorization)


class PackageTests(unittest.TestCase):
    SCRIPT = Path(__file__).resolve().parents[1] / "verify" / "validate_package.py"
    EIGHT = {"content": "c", "source_file": "a.txt", "source_type": "text", "chunk_index": 0,
             "chunk_strategy": "fixed", "chunk_size": 512, "chunk_overlap": 0,
             "created_at": "2026-12-17T00:00:00Z"}

    def build(self, *extra):
        """The manifest's format and the chunk properties of a package. Sets
        `self.checked`, what validate_package.py says about it."""
        stored = [Mock(uuid=uuid.uuid4(), vector=[0.5],
                       properties={"content": f"c{i}", "source_file": "a.txt", **more})
                  for i, more in enumerate(extra)]
        backend = Mock()
        backend.collections.get.return_value.iterator.return_value = iter(stored)
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(packager, "exports_dir", return_value=Path(folder)), \
                patch.object(settings, "sources_dir", folder + "/sources"), \
                patch.object(wc, "get_client", return_value=backend), \
                patch.object(wc, "_collection_config_sync",
                             return_value={"embedding_model": settings.embed_model}), \
                patch.object(wc, "_meta_sync", return_value={}), \
                patch.object(packager, "_ingest_config", return_value=None), \
                patch.object(packager, "_export_retrieval_settings", return_value=({}, True)), \
                patch.object(packager, "_goldstandard_sessions", return_value=[]):
            result = packager.build("Coll")
            opened = Path(folder) / "opened"
            opened.mkdir()
            package, manifest = packager.open_package(Path(folder) / result["filename"], opened)
            rows = [json.loads(line) for line in (package / "chunks.jsonl").read_text().splitlines()]
            self.checked = subprocess.run(
                [sys.executable, str(self.SCRIPT), str(Path(folder) / result["filename"])],
                capture_output=True, text=True, timeout=120)
        return manifest["package_format"], [row["properties"] for row in rows]

    def test_format_2_only_when_a_chunk_uses_one(self):
        base = {"content": "c0", "source_file": "a.txt"}
        empty = dict.fromkeys(wc.CITATION_FIELDS)
        self.assertEqual(self.build({}), (1, [base]))
        self.assertEqual(self.build(empty), (1, [base]))
        self.assertEqual(self.build(empty, {**empty, "page": 2}),
                         (2, [base, {"content": "c1", "source_file": "a.txt", "page": 2}]))

    def test_validate_package_accepts_both_formats(self):
        for fmt, more in ((1, {}), (2, {"page": 2, "source_url": URL})):
            with self.subTest(package_format=fmt):
                self.assertEqual(self.build(self.EIGHT, {**self.EIGHT, **more})[0], fmt)
                self.assertEqual(self.checked.returncode, 0, self.checked.stdout + self.checked.stderr)

    def test_validate_package_refuses_a_wrong_record(self):
        record = "FAIL  §4.5 every chunk has the 4 fields, its properties and a full vector"
        cited = "FAIL  §4.5 a format 2 package has a chunk with a citation property"
        page = {**self.EIGHT, "page": 2}
        short = {k: v for k, v in page.items() if k != "source_type"}
        read = packager.read_chunks

        def with_null(*args, **kwargs):
            for row in read(*args, **kwargs):
                row["properties"].setdefault("source_url", None)
                yield row

        self.build(page, {**self.EIGHT, "other": 1})
        self.assertIn(record, self.checked.stdout)
        self.build(short)
        self.assertIn(record, self.checked.stdout)
        with patch.object(packager, "read_chunks", with_null):
            self.build(page)
        self.assertIn(record, self.checked.stdout)
        # The format and the records disagree: 1 with a page, 2 without one. The
        # packager is given other field names so that it writes the wrong format.
        for wrong, fields, chunk, line in ((1, (), page, record),
                                           (2, ("content",), self.EIGHT, cited)):
            with self.subTest(package_format=wrong), \
                    patch.object(wc, "CITATION_FIELDS", fields):
                self.assertEqual(self.build(chunk)[0], wrong)
                self.assertIn(line, self.checked.stdout)


if __name__ == "__main__":
    unittest.main()
