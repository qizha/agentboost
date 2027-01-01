import unittest

from agentboost.read_groups import independent_groups


def script(text):
    return "cd /workspace && /usr/bin/python3 - <<'CODE'\n" + text + "\nCODE"


BOOK = """import openpyxl
w = openpyxl.load_workbook('input/budget.xlsx', data_only=True)
for sheet in w.worksheets:
    print(sheet.title, sheet.max_column)
"""
ARCHIVE = """import zipfile
z = zipfile.ZipFile('/workspace/input/inbox.zip', 'r')
print([item.filename for item in z.infolist()])
"""


class InspectionTests(unittest.TestCase):
    def test_consecutive_checks_and_write_barriers(self):
        version = ('ls -la /workspace/input/ && /opt/claw-tools/bin/python -c '
                   '"import openpyxl; print(openpyxl.__version__)"')
        source = [version, script(BOOK), script(BOOK + "print(w.sheetnames)"),
                  script(BOOK + "w.save('output/new.xlsx')"), script(ARCHIVE),
                  script(ARCHIVE + "print(len(z.namelist()))"), None, version]
        original = source.copy()
        self.assertEqual(independent_groups(source), [[1, 2, 3], [5, 6]])
        self.assertEqual(source, original)

    def test_ordered_grouping_and_singletons(self):
        check = "head -3 /workspace/input/data.csv"
        self.assertEqual(independent_groups([]), [])
        self.assertEqual(independent_groups([check, None, check]), [])
        self.assertEqual(independent_groups([check, "wc -l input/data.csv", check]), [[1, 2, 3]])
        with self.assertRaises(TypeError):
            independent_groups(check)

    def test_unknown_and_nonreading_commands_are_barriers(self):
        for candidate in (
            "ls -la /workspace/output/", "ls input/../output", "cat /dev/stdin",
            "ls input; cat input/log", "ls input | head", "ls input > log",
            "ls input && echo $(date)", "NAME=test ls input", "third_party.py",
            "python -c \"print('$(date)')\"", "python -c \"print('x')\" > result",
            "python -c \"print('\x60date\x60')\"", "python <<END\nprint('x')\nEND",
            script("print('ok')\nCODE\necho 'extra shell command'"),
            script("import os\nprint(os.getcwd())"), script("import zipfile as z\nprint(z)"),
            script("print(open('input/v', 'w'))"), script("print(input())"),
            script(BOOK.replace("input/", "output/")), script(BOOK.replace("input/", "input/../")),
            script(BOOK + "w['Totals']['A1'].value = 5"), script(BOOK + "f = print\nf(w)"),
            script(BOOK + "print = w.save\nprint('x')"), script(BOOK + "print(w.__dict__)"),
            script(ARCHIVE.replace("'r'", "'w'")), script(ARCHIVE + "z.extractall()"),
            script(ARCHIVE + "print(z.read('data'), file=z)"), script("print("),
            script("from collections import defaultdict\nprint(defaultdict(input)[1])"),
            script("# coding: utf-7\nprint('hello')"),
        ):
            with self.subTest(candidate=candidate):
                self.assertEqual(independent_groups([script(BOOK), candidate, script(BOOK)]), [])
