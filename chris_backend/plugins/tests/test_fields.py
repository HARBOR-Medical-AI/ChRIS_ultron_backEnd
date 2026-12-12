import subprocess
import sys

from django.conf import settings
from django.test import SimpleTestCase

from plugins.fields import CPUInt, MemoryInt


class MemoryIntTests(SimpleTestCase):
    def test_mebibytes_and_gibibytes_become_mebibytes(self):
        self.assertEqual(MemoryInt("128Mi"), 128)
        self.assertEqual(MemoryInt("1Gi"), 1024)
        self.assertEqual(MemoryInt(512), 512)

    def test_a_value_out_of_format_or_not_positive_is_refused(self):
        for value in ("0Mi", "0Gi", "-1Mi", "12", "Mi", "", "1Ti", "xGi"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                MemoryInt(value)


class CPUIntTests(SimpleTestCase):
    def test_millicores_become_an_integer(self):
        self.assertEqual(CPUInt("2000m"), 2000)
        self.assertEqual(CPUInt(1000), 1000)

    def test_a_value_out_of_format_or_not_positive_is_refused(self):
        for value in ("0m", "-5m", "5", "m", "", "2000x"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                CPUInt(value)

    def test_the_checks_hold_when_python_strips_asserts(self):
        # python -O removes assert statements, which these checks once were
        program = (
            "from plugins.fields import CPUInt, MemoryInt\n"
            "for parse, value in ((MemoryInt, '0Mi'), (CPUInt, '5x'), (CPUInt, '0m')):\n"
            "    try:\n"
            "        parse(value)\n"
            "    except ValueError:\n"
            "        continue\n"
            "    raise SystemExit(f'{value} was accepted')\n"
        )
        process = subprocess.run(  # nosemgrep - a literal program
            [sys.executable, "-O", "-c", program],
            text=True,
            capture_output=True,
            cwd=settings.BASE_DIR,
            timeout=60,
            check=False,
        )

        self.assertEqual(process.returncode, 0, process.stderr)
