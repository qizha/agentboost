"""Standalone command equivalence and worker observations on a Linux guest."""
import importlib.util
import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import zipfile

import agentboost
from agentboost.py_map import rewrite


WORDS = """import collections, os
root = 'parts'
totals = collections.Counter()
jobs = sorted(os.listdir(root))
for key in jobs:
    path = os.path.join(root, key)
    with open(path, encoding='utf-8', errors='strict') as handle:
        block = handle.read()
    terms = block.split()
    totals.update(terms)
with open('out', 'w', encoding='utf-8') as handle:
    handle.write(repr(list(totals.items())))
print(sum(totals.values()))
"""

PICTURES = """import io, zipfile
from PIL import Image
filename = 'tiles.zip'
archive = zipfile.ZipFile(filename)
entries = sorted(archive.namelist())
assert len(entries) == 8, len(entries)
output = {}
for entry in entries:
    tile = Image.open(io.BytesIO(archive.read(entry)))
    tile = tile.convert('RGB')
    tile = tile.transpose(Image.Transpose.ROTATE_90)
    stream = io.BytesIO()
    tile.save(stream, format='PNG')
    output[entry] = stream.getvalue()
with zipfile.ZipFile('results.zip', 'w') as result:
    for entry in entries:
        result.writestr(entry, output[entry])
archive.close()
"""


class MapTest(unittest.TestCase):
    def test_plugin_selects_policy_without_prompt_or_case_id(self):
        suite = agentboost.load(["parallel", "adaptive"])
        self.assertEqual(suite.prompt(), "")
        py = sys.executable
        tools = {py: dict(kind="python_map", default_parallelism="single", version="3.12.0",
                          max_workers=6, worker_bytes=100, reserve_bytes=0,
                          immutable_inputs=True, allow_equivalent_output=True,
                          sha256=hashlib.sha256(Path(py).read_bytes()).hexdigest())}
        sample = dict(affinity=4, quota_millis=3500, memory_available_bytes=800)
        text = py + " - <<'PY'\n" + WORDS + "PY"
        run = lambda i, c: c
        opts = dict(tools=tools, guest=lambda: sample, immutable_snapshot=True, max_workers=2)
        ans, events = suite.execute_plan([text], run, **opts)
        dec = events[0]["decision"]
        self.assertEqual((dec["workers"], dec["reason"]), (2, "python_processes"))
        self.assertEqual(tools[py]["max_workers"], 6)
        self.assertNotIn("parts", str(events))
        self.assertEqual(dec["effective_sha256"], hashlib.sha256(ans[0].encode()).hexdigest())
        argv, row = suite.dispatch_process([py, "-c", WORDS], tuple, tools=tools, guest=sample)
        self.assertEqual(row["workers"], 3)
        self.assertNotEqual(argv[2], WORDS)
        for command in [text + " && echo later", text.replace("'PY'", "PY"),
                        text.replace("parts", "other") + "\nPY", text.replace("root", "any")]:
            output, _ = suite.execute_plan([command], run, **dict(opts, guest=self.fail))
            self.assertEqual(output, [command])
        for flag in [{"max_workers": 1}, {"immutable_snapshot": False}, {"tools": {}}]:
            output, _ = suite.execute_plan([text], run, **dict(opts, guest=self.fail, **flag))
            self.assertEqual(output, [text])
        with self.assertRaises(TypeError):
            suite.execute_plan("pwd", self.fail)
        with self.assertRaises(ValueError):
            suite.execute_plan([text], self.fail, max_workers=0)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def run_program(self, program, *, check=True):
        return subprocess.run([sys.executable, '-I', '-c', program], check=check, cwd=self.root,
                              timeout=20, capture_output=True)

    def test_closed_patterns_without_filename_dependency(self):
        for mode, body in (('threads', PICTURES), ('processes', WORDS)):
            changed, result = rewrite(body.replace("parts", "other").replace("tiles", "more"), 3)
            self.assertEqual(result, mode)
            self.assertNotIn('import agentboost', changed)
            self.assertEqual(rewrite(changed, 3), (changed, 'skip'))
            for n in (0, 1, 1.5, 65, None, True):
                self.assertEqual(rewrite(body, n), (body, 'skip'))

    def test_unknown_effects_and_live_state_pass_through(self):
        for body in (
                WORDS + 'print(terms)',
                WORDS.replace('block = handle.read()', 'block = handle.read() + key'),
                WORDS.replace('totals.update(terms)', 'print(key); totals.update(terms)'),
                WORDS.replace('totals.update(terms)', 'totals.update(terms + list(totals))'),
                WORDS.replace('encoding=', '"w", encoding=', 1),
                WORDS.replace('sorted(os.listdir(root))', 'next_batch()'),
                WORDS.replace('for key', 'import multiprocessing\nfor key'),
                PICTURES.replace('output[entry]', 'output["shared"]'),
                PICTURES.replace('tile.save(stream', 'tile.save("shared"'),
                PICTURES.replace('archive.read(entry)', 'fetch(entry)'),
                PICTURES.replace('tile.convert', 'image_filter'),
                PICTURES + 'print(tile)',
                PICTURES + 'print(globals())',
                'for item in items:'):
            with self.subTest(text=body[:20]):
                self.assertEqual(rewrite(body, 4), (body, 'skip'))

    def test_physical_lines_preserve_prefix_and_all_following_statements(self):
        for end in ('\n', '\r\n'):
            source = WORDS.replace("root = 'parts'", "note = 'a\u2028b'; root = 'parts'")
            source = source.replace('print(sum(totals.values()))', 'print(totals); print(7)')
            source = source.replace('\n', end)
            result, mode = rewrite(source, 3)
            self.assertEqual(mode, 'processes')
            self.assertTrue(result.startswith(source[:source.index('for key')]))
            self.assertTrue(result.endswith(source[source.index("with open('out'"):]))
        side_effect = WORDS.replace('totals.update(terms)', 'totals.update(terms); print(key)')
        self.assertEqual(rewrite(side_effect, 2), (side_effect, 'skip'))

    @unittest.skipUnless(hasattr(os, 'fork'), 'POSIX only')
    def test_workers_observed_and_large_pipe_order_preserved(self):
        folder = self.root / 'parts'
        folder.mkdir()
        for i in range(11):
            content = '复用 白\tspace\n' + ' '.join(f'{i}-{j}' for j in range(4000))
            (folder / str(i)).write_text(content, encoding='utf-8')
        baseline = self.run_program(WORDS)
        output = self.root / 'out'
        expected = output.read_bytes()
        output.unlink()
        effective, mode = rewrite(WORDS, 4)
        self.assertEqual(mode, 'processes')
        # An audit hook observes actual child creation in the guest, not a
        # planner's requested degree of parallelism.
        audit = ("import sys\nsys.addaudithook(lambda event, args: "
                 "print('fork', file=sys.stderr) if event=='os.fork' else None)\n")
        parallel = self.run_program(audit + effective)
        self.assertEqual(parallel.stderr.splitlines().count(b'fork'), 4)
        self.assertEqual(parallel.stdout, baseline.stdout)
        self.assertEqual(output.read_bytes(), expected)

    @unittest.skipUnless(hasattr(os, 'fork'), 'POSIX only')
    def test_child_failure_cannot_publish_a_partial_table(self):
        folder = self.root / 'parts'
        folder.mkdir()
        (folder / '1').write_bytes(b'\xff')
        (folder / '2').write_bytes(b'word ' * 10000)
        result = self.run_program(rewrite(WORDS, 2)[0], check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'UnicodeDecodeError', result.stderr)
        self.assertFalse((self.root / 'out').exists())

    @unittest.skipUnless(importlib.util.find_spec('PIL'), 'Pillow not installed')
    def test_images_preserve_order_and_encoded_bytes(self):
        from PIL import Image
        with zipfile.ZipFile(self.root / 'tiles.zip', 'w') as z:
            for n in reversed(range(8)):
                buf = io.BytesIO()
                Image.new('L', (128, 96), n).save(buf, format='PNG')
                z.writestr(f'{n}.png', buf.getvalue())

        def entries(cmd):
            self.run_program(cmd)
            with zipfile.ZipFile(self.root / 'results.zip') as result:
                return [(p, result.read(p)) for p in result.namelist()]

        original = PICTURES
        if not hasattr(Image, 'Transpose'):
            original = original.replace('Image.Transpose.', 'Image.')
        changed, result = rewrite(original, 3)
        self.assertEqual(result, 'threads')
        self.assertEqual(entries(original), entries(changed))
