import hashlib
import shlex
import unittest
from agentboost import load
from agentboost.parallel import _digest


class VerifiedSetup(unittest.TestCase):
    def build(self, exe="/work/pack/bin/custom-v2"):
        argv = [exe, "--output", "private-names", "data"]
        proof = dict(kind="verified_parallel", immutable_inputs=True, bash=True, cwd="/work",
                     scope_sha256="a"*64, proof_sha256="b"*64, sha256="c"*64, help_sha256="d"*64,
                     argv_sha256=_digest(argv),
                     command_sha256=hashlib.sha256(shlex.join(argv).encode()).hexdigest())
        return dict(tools={exe:proof}, scope="a"*64, argv=argv, public_task=f"Use {exe} as instructed")

    def setUp(self):
        self.s = load(["verified_setup"])

    def test_public_program_only(self):
        c = self.build()
        self.assertEqual(load().setup_hint(**c), "")
        v = self.s.setup_hint(**c)
        self.assertIn("Verified setup", v)
        self.assertIn(c['argv'][0], v)
        self.assertIn('unless', v)
        self.assertLess(len(v.encode()), 380)
        for hidden in ("--output", "private-names", "a"*64, "data", "Use "):
            self.assertNotIn(hidden, v)

    def test_stale_and_incomplete_registration(self):
        c = self.build()
        for k,v in dict(argv=c["argv"]+["x"], scope="b"*64, tools={}, public_task="unrelated").items():
            self.assertFalse(self.s.setup_hint(**{**c, k:v}))
        for key in next(iter(c["tools"].values())):
            d = self.build()
            del d["tools"][d["argv"][0]][key]
            self.assertFalse(self.s.setup_hint(**d), key)

    def test_path_and_boundary(self):
        for bad in ('/work/../other', '/work/x\ny', '/work/A;B', '/work//foo', '/work/'+'x'*96):
            self.assertFalse(self.s.setup_hint(**self.build(bad)))
        for task in ('/other/work/tool','/work/tool.ex','/work/tool/y','/work/tool2'):
            c=self.build('/work/tool')
            self.assertFalse(self.s.setup_hint(**{**c,'public_task':task}))
