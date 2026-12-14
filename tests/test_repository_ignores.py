import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("git"), "Git is required to check repository ignore rules")
class RepositoryIgnoreTests(unittest.TestCase):
    def test_environment_variants_and_database_backups_are_ignored(self):
        root = Path(__file__).resolve().parents[1]
        files = (".env", ".env.local", ".env.production", "instance/retail.db", "retail.db.bak",
                 "retail.sqlite-wal", "retail.sqlite3.backup", "restore/retail.sqlite")
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "--quiet"], cwd=directory, check=True)
            shutil.copyfile(root / ".gitignore", Path(directory) / ".gitignore")
            result = subprocess.run(
                ["git", "-c", "core.excludesFile=", "check-ignore", "--", *files, ".env.example"],
                cwd=directory, check=True, capture_output=True, text=True,
            )
        self.assertEqual(result.stdout.splitlines(), list(files))
