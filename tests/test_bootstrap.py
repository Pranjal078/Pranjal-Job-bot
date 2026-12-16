"""
tests/test_bootstrap.py — the one-command setup script (gh, gcloud and Google APIs mocked).
"""

import json
import os
import subprocess
from unittest.mock import MagicMock, patch

import pytest

import bootstrap
from applications import HEADER

RESUME = "Experienced analyst. " * 20


def _ok(stdout=""):
    return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "credentials.json").write_text(json.dumps({"installed": {"project_id": "proj-1"}}))
    (tmp_path / "token.json").write_text(json.dumps({"token": "t", "scopes": []}))
    (tmp_path / "a.txt").write_text(RESUME)
    (tmp_path / "b.md").write_text(RESUME + " FinOps")
    monkeypatch.delenv("JOB_PIPELINE_SHEET_ID", raising=False)
    return tmp_path


class TestReadResume:
    def test_txt(self, workdir):
        assert bootstrap.read_resume("a.txt").startswith("Experienced analyst.")

    def test_rejects_pages(self, workdir):
        (workdir / "cv.pages").write_text("x")
        with pytest.raises(RuntimeError, match="Unsupported"):
            bootstrap.read_resume("cv.pages")

    def test_rejects_near_empty(self, workdir):
        (workdir / "empty.txt").write_text("hi")
        with pytest.raises(RuntimeError, match="Very little text"):
            bootstrap.read_resume("empty.txt")

    def test_missing(self, workdir):
        with pytest.raises(FileNotFoundError):
            bootstrap.read_resume("nope.pdf")


class TestHelpers:
    def test_secret_value_goes_through_stdin(self):
        with patch.object(bootstrap, "run", return_value=_ok()) as run:
            assert bootstrap.set_secret("me/repo", "RESUME_LANE_A", "secret text")
        cmd = run.call_args.args[0]
        assert cmd == ["gh", "secret", "set", "RESUME_LANE_A", "--repo", "me/repo"]
        assert "secret text" not in " ".join(cmd)
        assert run.call_args.kwargs["input_text"] == "secret text"

    def test_create_sheet_writes_header(self):
        sheets = MagicMock()
        sheets.spreadsheets.return_value.create.return_value.execute.return_value = {
            "spreadsheetId": "S1", "spreadsheetUrl": "https://docs.google.com/spreadsheets/d/S1/edit"}
        sheet_id, url = bootstrap.create_pipeline_sheet(sheets)
        assert sheet_id == "S1" and url.endswith("/S1/edit")
        body = sheets.spreadsheets.return_value.create.call_args.kwargs["body"]
        assert body["sheets"][0]["properties"]["title"] == "Applications"
        upd = sheets.spreadsheets.return_value.values.return_value.update.call_args.kwargs
        assert upd["body"]["values"] == [HEADER]

    def test_enable_apis_uses_project_from_credentials(self, workdir):
        with patch.object(bootstrap.shutil, "which", return_value="/usr/bin/gcloud"), \
             patch.object(bootstrap, "run", return_value=_ok()) as run:
            bootstrap.enable_google_apis("credentials.json")
        cmd = run.call_args.args[0]
        assert cmd[:3] == ["gcloud", "services", "enable"]
        assert "sheets.googleapis.com" in cmd and cmd[-2:] == ["--project", "proj-1"]

    def test_env_file_updated_in_place(self, workdir):
        (workdir / ".env").write_text("A=1\nJOB_PIPELINE_SHEET_ID=old\n")
        bootstrap.update_env_file("JOB_PIPELINE_SHEET_ID", "new")
        assert (workdir / ".env").read_text() == "A=1\nJOB_PIPELINE_SHEET_ID=new\n"


class TestMain:
    def _patches(self, secrets_log, state="disabled_inactivity"):
        sheets = MagicMock()
        sheets.spreadsheets.return_value.create.return_value.execute.return_value = {"spreadsheetId": "NEW"}
        return [
            patch("setup_gmail.setup_gmail_auth"),
            patch.object(bootstrap, "gh_ready", return_value=True),
            patch.object(bootstrap, "detect_repo", return_value="me/repo"),
            patch.object(bootstrap, "enable_google_apis"),
            patch.object(bootstrap, "sheets_service", return_value=sheets),
            patch.object(bootstrap, "set_secret", side_effect=lambda r, n, v: secrets_log.update({n: v}) or True),
            patch.object(bootstrap, "local_dry_run"),
            patch.object(bootstrap, "workflow_state", return_value=state),
            patch.object(bootstrap, "enable_workflow", return_value=True),
        ]

    def _run(self, argv, secrets_log, **kw):
        ps = self._patches(secrets_log, **kw)
        mocks = [p.start() for p in ps]
        try:
            code = bootstrap.main(argv)
        finally:
            for p in ps:
                p.stop()
        return code, dict(zip(["auth", "gh", "repo", "apis", "sheets", "secret", "dry", "state", "enable"], mocks))

    def test_full_setup(self, workdir):
        secrets = {}
        code, m = self._run(["--resume-a", "a.txt", "--resume-b", "b.md"], secrets)
        assert code == 0
        assert set(secrets) == {"GMAIL_TOKEN_JSON", "GMAIL_CREDENTIALS_JSON", "JOB_PIPELINE_SHEET_ID",
                                "RESUME_LANE_A", "RESUME_LANE_B"}
        assert secrets["JOB_PIPELINE_SHEET_ID"] == "NEW"
        assert secrets["RESUME_LANE_B"].endswith("FinOps")
        dry_env = m["dry"].call_args.args[0]
        assert dry_env["JOB_PIPELINE_SHEET_ID"] == "NEW" and "RESUME_LANE_A" in dry_env
        assert "JOB_PIPELINE_SHEET_ID=NEW" in (workdir / ".env").read_text()
        m["enable"].assert_not_called()  # schedule stays off unless asked

    def test_existing_sheet_not_recreated(self, workdir):
        secrets = {}
        code, m = self._run(["--sheet-id", "OLD"], secrets)
        assert secrets["JOB_PIPELINE_SHEET_ID"] == "OLD"
        m["sheets"].assert_not_called()
        assert "RESUME_LANE_A" not in secrets

    def test_token_only(self, workdir):
        secrets = {}
        code, m = self._run(["--token-only"], secrets)
        assert code == 0
        assert list(secrets) == ["GMAIL_TOKEN_JSON"]
        m["dry"].assert_not_called()
        m["sheets"].assert_not_called()

    def test_enable_schedule_flag(self, workdir):
        code, m = self._run(["--sheet-id", "X", "--enable-schedule", "--skip-dry-run"], {})
        m["enable"].assert_called_once_with("me/repo")
        m["dry"].assert_not_called()

    def test_no_github(self, workdir):
        secrets = {}
        code, m = self._run(["--sheet-id", "X", "--no-github"], secrets)
        assert code == 0 and secrets == {}


class TestResumeSecretsReachScoring:
    def test_env_resume_replaces_summary(self):
        from score import get_lanes, _build_prompt
        with patch.dict(os.environ, {"RESUME_LANE_A": "MY REAL AI RESUME " * 400}):
            lanes = get_lanes({})
        assert lanes["A"]["summary"].startswith("MY REAL AI RESUME")
        assert len(lanes["A"]["summary"]) == 4000
        assert "MY REAL AI RESUME" in _build_prompt({"title": "AI Consultant"}, lanes)
        env = {k: v for k, v in os.environ.items() if not k.startswith("RESUME_LANE")}
        with patch.dict(os.environ, env, clear=True):
            assert get_lanes({})["B"]["summary"].startswith("Target roles")


# --- .docx resumes and --resume-dir (e.g. an iCloud Drive folder) ---

def _write_docx(path, paragraphs):
    import zipfile
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", f"<w:document {ns}><w:body>{body}</w:body></w:document>")


class TestResumeFiles:
    def test_reads_docx(self, tmp_path):
        f = tmp_path / "cv.docx"
        _write_docx(f, ["Pranjal Sharma", "GenAI consultant. " * 20])
        text = bootstrap.read_resume(str(f))
        assert text.startswith("Pranjal Sharma\nGenAI consultant.")

    def test_bad_docx(self, tmp_path):
        f = tmp_path / "cv.docx"
        f.write_text("not a zip")
        with pytest.raises(RuntimeError, match="Word file"):
            bootstrap.read_resume(str(f))

    def test_icloud_placeholder_explained(self, tmp_path):
        (tmp_path / ".cv.pdf.icloud").write_bytes(b"")
        with pytest.raises(FileNotFoundError, match="not downloaded"):
            bootstrap.read_resume(str(tmp_path / "cv.pdf"))

    def test_pick_resumes_by_name(self, tmp_path):
        for n in ("Pranjal_Sharma_Resume_AI.docx", "Pranjal_Sharma_DA_Immediate_Joiner.pdf", "notes.key"):
            (tmp_path / n).write_text("x")
        picked = bootstrap.pick_resumes(str(tmp_path))
        assert picked["A"].name == "Pranjal_Sharma_Resume_AI.docx"
        assert picked["B"].name == "Pranjal_Sharma_DA_Immediate_Joiner.pdf"

    def test_pick_resumes_ambiguous(self, tmp_path):
        for n in ("Resume_AI_v1.pdf", "Resume_AI_v2.pdf"):
            (tmp_path / n).write_text("x")
        with pytest.raises(RuntimeError, match="--resume-a"):
            bootstrap.pick_resumes(str(tmp_path))

    def test_pick_resumes_nothing_matches(self, tmp_path):
        (tmp_path / "cv.pdf").write_text("x")
        (tmp_path / ".old.pdf.icloud").write_text("")
        with pytest.raises(RuntimeError, match="Not downloaded from iCloud yet: old.pdf"):
            bootstrap.pick_resumes(str(tmp_path))
