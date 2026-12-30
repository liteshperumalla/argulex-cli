from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from backend import prepare_ci_repo as ci


class CIExportTests(TestCase):
    def test_fresh_copy_uses_only_explicit_files(self):
        with TemporaryDirectory() as temp:
            parent = Path(temp)
            root = parent / "original"
            root.mkdir()
            for name in (*ci.ADMIN, *(t + ".py" for t in ci.TESTS)):
                path = root / "backend" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("synthetic")
            for name in ci.CI_FILES:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("synthetic")
            (root / "backend/.env").write_text("SECRET=synthetic")
            (root / "backend/private.txt").write_text("private")
            (root / ".git").mkdir()
            def stage(dest, root):
                dest.mkdir()
                for name in ("Dockerfile", "requirements-cloud.txt", ".dockerignore"):
                    (dest / name).write_text("synthetic")
                (dest / "backend").mkdir()
                return 2, 3
            output = parent / "fresh"
            with patch.object(ci, "stage_context", side_effect=stage):
                self.assertEqual(ci.export(output, root), (2, 3))
                self.assertTrue((output / ".github/workflows/argulex-cloud.yml").is_file())
                self.assertTrue((output / "deploy/Dockerfile").is_file())
                self.assertFalse((output / ".git").exists())
                self.assertFalse((output / "backend/.env").exists())
                self.assertFalse((output / "backend/private.txt").exists())
                with self.assertRaises(ValueError):
                    ci.export(output, root)
                with self.assertRaises(ValueError):
                    ci.export(root / "nested", root)
