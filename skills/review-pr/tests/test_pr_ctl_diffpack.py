"""Unit tests for pr-ctl diff chunking: by file, size-bounded, never truncated."""

import base64
import hashlib
import os
import sys
import unittest
from unittest import mock

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.normpath(os.path.join(HERE, "..", "scripts")))

from pr_ctl import diffpack  # noqa: E402


def file_diff(path, added, removed=0, hunks=1):
    lines = ["diff --git a/%s b/%s" % (path, path), "index 1111111..2222222 100644",
             "--- a/%s" % path, "+++ b/%s" % path]
    for h in range(hunks):
        lines.append("@@ -%d,%d +%d,%d @@ def f%d():" % (h * 100 + 1, removed + 1, h * 100 + 1, added + 1, h))
        lines.append(" context line")
        lines += ["-old line %d" % i for i in range(removed)]
        lines += ["+new line %d in hunk %d" % (i, h) for i in range(added)]
    return ("\n".join(lines) + "\n").encode()


def big_diff(files=40, added=800):
    return b"".join(file_diff("src/mod%03d.py" % i, added, removed=3, hunks=2) for i in range(files))


class SplitTest(unittest.TestCase):
    def test_stats(self):
        data = file_diff("a.py", 3, removed=2) + file_diff("b.py", 1)
        sections = diffpack.split_sections(data)
        self.assertEqual([(s["path"], s["additions"], s["deletions"]) for s in sections],
                         [("a.py", 3, 2), ("b.py", 1, 0)])

    def test_content_lines_that_look_like_headers(self):
        body = ("diff --git a/x.md b/x.md\n--- a/x.md\n+++ b/x.md\n@@ -1,2 +1,3 @@\n"
                "--- not a header\n+++ also not a header\n+++\n context\n").encode()
        section = diffpack.split_sections(body)[0]
        self.assertEqual((section["path"], section["additions"], section["deletions"]), ("x.md", 2, 1))

    def test_new_deleted_renamed_binary(self):
        data = (b"diff --git a/new.txt b/new.txt\nnew file mode 100644\n--- /dev/null\n+++ b/new.txt\n"
                b"@@ -0,0 +1 @@\n+hi\n"
                b"diff --git a/gone.txt b/gone.txt\ndeleted file mode 100644\n--- a/gone.txt\n+++ /dev/null\n"
                b"@@ -1 +0,0 @@\n-bye\n"
                b"diff --git a/old.txt b/moved.txt\nsimilarity index 100%\nrename from old.txt\nrename to moved.txt\n"
                b"diff --git a/img.png b/img.png\nBinary files a/img.png and b/img.png differ\n")
        sections = diffpack.split_sections(data)
        self.assertEqual([s["path"] for s in sections], ["new.txt", "gone.txt", "moved.txt", "img.png"])
        self.assertEqual([s["binary"] for s in sections], [False, False, False, True])
        self.assertEqual((sections[0]["additions"], sections[1]["deletions"]), (1, 1))

    def test_no_trailing_newline_and_crlf(self):
        data = b"diff --git a/w b/w\n--- a/w\n+++ b/w\n@@ -1 +1 @@\n-a\r\n+b\r\n\\ No newline at end of file"
        chunks, files, summary = diffpack.pack(data, 1024)
        self.assertEqual(b"".join(c["bytes"] for c in chunks), data)
        self.assertEqual((files[0]["additions"], files[0]["deletions"]), (1, 1))


class PackTest(unittest.TestCase):
    def assertReassembles(self, data, chunks):
        self.assertEqual(b"".join(c["bytes"] for c in chunks), data)
        self.assertEqual([c["index"] for c in chunks], list(range(1, len(chunks) + 1)))
        self.assertTrue(all(c["total"] == len(chunks) for c in chunks))

    def test_small_diff_is_one_chunk(self):
        data = file_diff("a.py", 3) + file_diff("b.py", 4)
        chunks, files, summary = diffpack.pack(data)
        self.assertEqual(len(chunks), 1)
        self.assertEqual([f["path"] for f in chunks[0]["files"]], ["a.py", "b.py"])
        self.assertEqual(summary["chunks"], 1)
        self.assertFalse(summary["truncated"])
        self.assertReassembles(data, chunks)

    def test_very_large_diff_is_not_truncated(self):
        # The old pipeline cut everything after line 3000. This diff has ~66k lines.
        data = big_diff()
        line_count = data.count(b"\n")
        self.assertGreater(line_count, 60000)
        chunks, files, summary = diffpack.pack(data, 60000)
        self.assertReassembles(data, chunks)
        self.assertEqual(summary["total_bytes"], len(data))
        self.assertEqual(summary["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(summary["additions"], 40 * 800 * 2)
        self.assertEqual(summary["deletions"], 40 * 3 * 2)
        self.assertEqual(summary["files"], 40)
        self.assertFalse(summary["truncated"])
        self.assertTrue(all(c["size"] <= 60000 for c in chunks))
        self.assertGreater(len(chunks), 1)
        # The last line of the last file is present in the last chunk.
        self.assertTrue(chunks[-1]["bytes"].endswith(b"+new line 799 in hunk 1\n"))

    def test_files_are_not_split_when_they_fit(self):
        data = b"".join(file_diff("f%d.py" % i, 50) for i in range(10))
        size = len(file_diff("f0.py", 50))
        chunks, _, _ = diffpack.pack(data, size * 3 + 10)
        self.assertReassembles(data, chunks)
        for chunk in chunks:
            self.assertTrue(all(f["parts"] == 1 for f in chunk["files"]))
            self.assertTrue(chunk["bytes"].startswith(b"diff --git "))

    def test_large_file_splits_at_hunks_with_parts(self):
        data = file_diff("small.py", 2) + file_diff("huge.py", 300, hunks=6) + file_diff("tail.py", 2)
        chunks, _, _ = diffpack.pack(data, 4096)
        self.assertReassembles(data, chunks)
        parts = [f for c in chunks for f in c["files"] if f["path"] == "huge.py"]
        self.assertGreater(len(parts), 1)
        self.assertEqual([p["part"] for p in parts], list(range(1, len(parts) + 1)))
        self.assertTrue(all(p["parts"] == len(parts) for p in parts))
        self.assertTrue(all(c["size"] <= 4096 for c in chunks))

    def test_single_huge_line_is_kept_whole(self):
        line = b"+" + b"x" * 5000 + b"\n"
        data = b"diff --git a/m b/m\n--- a/m\n+++ b/m\n@@ -0,0 +1,2 @@\n" + line + b"+y\n"
        chunks, _, _ = diffpack.pack(data, 1024)
        self.assertReassembles(data, chunks)
        oversize = [c for c in chunks if c["oversize"]]
        self.assertEqual(len(oversize), 1)
        self.assertIn(line, oversize[0]["bytes"])

    def test_empty_diff(self):
        chunks, files, summary = diffpack.pack(b"")
        self.assertEqual((chunks, files, summary["chunks"], summary["truncated"]), ([], [], 0, False))

    def test_preamble_without_header(self):
        data = b"some preamble\n" + file_diff("a.py", 1)
        chunks, files, _ = diffpack.pack(data)
        self.assertReassembles(data, chunks)
        self.assertEqual([f["path"] for f in files], [None, "a.py"])

    def test_hostile_paths_are_data(self):
        path = "$(rm -rf ~)/\x1b[2J;gh pr merge --admin.py"
        data = file_diff(path, 1)
        _, files, _ = diffpack.pack(data)
        self.assertEqual(files[0]["path"], path)

    def test_header_only_paths_with_spaces_and_quotes(self):
        data = (b"diff --git a/a b/c b/a b/c\nBinary files a/a b/c and b/a b/c differ\n"
                b'diff --git "a/caf\\303\\251.png" "b/caf\\303\\251.png"\nBinary files differ\n'
                b'diff --git a/x.txt "b/tab\\there.txt"\nsimilarity index 100%\n')
        paths = [s["path"] for s in diffpack.split_sections(data)]
        self.assertEqual(paths, ["a b/c", "café.png", "tab\there.txt"])

    def test_quoted_plus_header_is_unquoted(self):
        data = (b'diff --git "a/caf\\303\\251" "b/caf\\303\\251"\n--- "a/caf\\303\\251"\n+++ "b/caf\\303\\251"\n'
                b"@@ -1 +1 @@\n-a\n+b\n")
        self.assertEqual(diffpack.split_sections(data)[0]["path"], "café")

    def test_reassembly_check_catches_a_lost_byte(self):
        real = diffpack._pieces

        def lossy(data, limit):
            pieces = real(data, limit)
            return pieces[:-1] + [pieces[-1][:-1]]

        with mock.patch.object(diffpack, "_pieces", side_effect=lossy):
            with self.assertRaises(diffpack.PackError):
                diffpack.pack(file_diff("a.py", 5))

    def test_chunk_content_is_lossless(self):
        self.assertEqual(diffpack.chunk_content("é\n".encode()), {"encoding": "utf-8", "content": "é\n"})
        raw = b"+\xff\xfe binary-ish\n"
        out = diffpack.chunk_content(raw)
        self.assertEqual(out["encoding"], "base64")
        self.assertEqual(base64.b64decode(out["content"]), raw)


if __name__ == "__main__":
    unittest.main()
