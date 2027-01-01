import hashlib
import json
import shlex
import unittest

from agentboost.step_flow import compile_steps


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def bind_task(job, task):
    job["task"] = task
    job["approved"]["task_sha256"] = digest(task)


def fixture(scripted=False):
    root = "/data/atlas" if scripted else "/jobs/inventory"
    exe = root + ("/bin/glyph-trace" if scripted else "/tools/column-pack")
    argv = [exe, "--input", root + "/raw/source.txt", "--label", "blue group"]
    scope = digest(root)
    rule = dict(kind="verified_parallel", immutable_inputs=True, bash=True, cwd=root,
                scope_sha256=scope, sha256=digest("program"), help_sha256=digest("help"),
                proof_sha256=digest("proof"), path_wrapper=scripted,
                argv_sha256=digest(json.dumps(argv, separators=(",", ":"))),
                command_sha256=digest(shlex.join(argv)))
    job = dict(approved={}, tools={exe: rule}, scope=scope, argv=argv)
    if scripted:
        job["script"] = root + "/jobs/render.sh"
        job["approved"].update(archive=root + "/imports/letters.tgz", output_dir=root + "/export")
        bind_task(job, 'For "maps", unpack /data/atlas/imports/letters.tgz.\n'
                  'Run `bash /data/atlas/jobs/render.sh` and count /data/atlas/export.')
    else:
        bind_task(job, "Run " + shlex.join(argv) + ".")
    return job


class StepFlowTests(unittest.TestCase):
    def test_direct_binary_preserves_arguments_and_only_runs_requested_step(self):
        job = fixture()
        job["argv"] = tuple(job["argv"])
        plan = compile_steps(**job)
        self.assertEqual(plan["version"], 1)
        self.assertEqual(plan["scope"], job["scope"])
        self.assertEqual(plan["cwd"], "/jobs/inventory")
        self.assertEqual(plan["steps"], [dict(kind="execute", command=shlex.join(job["argv"]))])
        self.assertEqual(len(plan["markers"]), 1)

    def test_script_with_archive_and_output_count(self):
        job = fixture(True)
        plan = compile_steps(**job)
        run = "bash /data/atlas/jobs/render.sh"
        self.assertEqual(plan["steps"], [
            dict(kind="extract", command="tar -xzf /data/atlas/imports/letters.tgz -C /data/atlas"),
            dict(kind="execute", command=run),
            dict(kind="count", command="find /data/atlas/export -type f | wc -l"),
        ])
        texts = [job["task"], json.dumps(job["task"], ensure_ascii=False)[1:-1]]
        self.assertEqual(plan["markers"], [
            dict(offset=t.index(run), length=len(t), sha256=digest(t)) for t in texts
        ])
        self.assertNotIn("glyph-trace", json.dumps(plan))
        self.assertNotIn("blue group", json.dumps(plan))

    def test_optional_stages_require_explicit_approval(self):
        for field, expected in (("archive", ["execute", "count"]),
                                ("output_dir", ["extract", "execute"])):
            with self.subTest(field=field):
                job = fixture(True)
                del job["approved"][field]
                self.assertEqual([s["kind"] for s in compile_steps(**job)["steps"]], expected)

    def test_stale_task_scope_and_tool_evidence(self):
        job = fixture(True)
        self.assertIsNone(compile_steps(**dict(job, task=job["task"] + " More work.")))
        self.assertIsNone(compile_steps(**dict(job, scope=digest("other scope"))))
        self.assertIsNone(compile_steps(**dict(job, tools={})))
        for key, value in (("sha256", ""), ("proof_sha256", "0" * 63), ("help_sha256", None),
                           ("argv_sha256", digest("old argv")), ("command_sha256", digest("old command")),
                           ("kind", "unknown"), ("immutable_inputs", False), ("bash", False),
                           ("bash_relocatable", True), ("path_wrapper", False), ("cwd", "/data/atlas2")):
            with self.subTest(field=key):
                job = fixture(True)
                job["tools"][job["argv"][0]][key] = value
                self.assertIsNone(compile_steps(**job))

    def test_changed_arguments_rejected_even_if_task_is_reapproved(self):
        job = fixture()
        job["argv"][-1] = "different label"
        bind_task(job, "Run " + shlex.join(job["argv"]))
        self.assertIsNone(compile_steps(**job))

    def test_paths_must_be_explicit_and_below_work_directory(self):
        for key, path in (("archive", "/data/atlas/../letters.tar.gz"),
                          ("archive", "/data/atlas/imports/letters.zip"),
                          ("script", "/data/atlas2/jobs/render.sh"),
                          ("script", "/data/atlas//render.sh"),
                          ("output_dir", "/data/atlas"), ("output_dir", "/data/atlas/export;exit")):
            with self.subTest(path=path):
                job = fixture(True)
                owner = job if key == "script" else job["approved"]
                old, owner[key] = owner[key], path
                bind_task(job, job["task"].replace(old, path))
                self.assertIsNone(compile_steps(**job))

    def test_partial_matches_and_unapproved_fields(self):
        for path in ("archive", "script", "output_dir"):
            with self.subTest(path=path):
                job = fixture(True)
                name = job["script"] if path == "script" else job["approved"][path]
                bind_task(job, job["task"].replace(name, name + ".other"))
                self.assertIsNone(compile_steps(**job))
        job = fixture(True)
        job["approved"]["expected_count"] = 10
        self.assertIsNone(compile_steps(**job))


if __name__ == "__main__":
    unittest.main()
