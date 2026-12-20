"""
bootstrap.py — One-command setup for the job bot, run on your own computer.

Does everything that can be automated after the bot's Gmail / Sheets / lanes changes:

  1. Enables the Gmail and Google Sheets APIs in your Cloud project (if the
     gcloud CLI is installed and logged in; otherwise tells you what to click).
  2. Signs you in to Google (browser opens once) and saves token.json with
     Gmail read-only + Sheets scopes. An expired token is replaced automatically.
  3. Creates a "Job Pipeline" Google Sheet with an Applications tab
     (or uses --sheet-id / JOB_PIPELINE_SHEET_ID if you already have one).
  4. Reads your two resumes (--resume-a / --resume-b, or --resume-dir to pick
     both from a folder such as iCloud Drive: .pdf, .docx, .txt or .md).
  5. Saves the GitHub Actions secrets with the gh CLI:
       GMAIL_TOKEN_JSON, GMAIL_CREDENTIALS_JSON, JOB_PIPELINE_SHEET_ID,
       RESUME_LANE_A, RESUME_LANE_B
     Resume text goes into secrets, never into the (public) repo.
  6. Runs a local dry run: prints the digest and the application rows that
     would be logged. Nothing is posted to Telegram, nothing is written.
  7. Optionally re-enables the daily workflow (--enable-schedule).

Usage:
  python bootstrap.py --resume-a ~/cv_ai.pdf --resume-b ~/cv_finops.pdf
  python bootstrap.py --resume-dir "~/Library/Mobile Documents/com~apple~CloudDocs/Resume"
  python bootstrap.py --token-only      # weekly: re-sign-in + update GMAIL_TOKEN_JSON only
  python bootstrap.py --no-github       # do everything locally, set no secrets

Needs: pip install -r requirements.txt, credentials.json in this folder, and
the GitHub CLI (`gh auth login`) for the secrets step.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

WORKFLOW_FILE = "daily_job_alert.yml"
SHEET_TITLE = "Job Pipeline"
GOOGLE_APIS = ["gmail.googleapis.com", "sheets.googleapis.com"]


def info(msg: str) -> None:
    print(msg, flush=True)


def run(cmd: list[str], input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, input=input_text, text=True, capture_output=True, check=check)


# ─────────────────────────────────────────────────────────────────────────────
# GitHub (gh CLI)
# ─────────────────────────────────────────────────────────────────────────────

def gh_ready() -> bool:
    if not shutil.which("gh"):
        info("⚠️  GitHub CLI (gh) not found — install it from https://cli.github.com and run `gh auth login`.")
        return False
    if run(["gh", "auth", "status"], check=False).returncode != 0:
        info("⚠️  GitHub CLI is not logged in — run `gh auth login` first.")
        return False
    return True


def detect_repo() -> str | None:
    res = run(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], check=False)
    return res.stdout.strip() or None if res.returncode == 0 else None


def set_secret(repo: str, name: str, value: str) -> bool:
    """Set a GitHub Actions secret; the value goes through stdin, never the command line."""
    res = run(["gh", "secret", "set", name, "--repo", repo], input_text=value, check=False)
    if res.returncode == 0:
        info(f"   ✅ {name}")
        return True
    info(f"   ❌ {name}: {res.stderr.strip()}")
    return False


def workflow_state(repo: str) -> str:
    res = run(["gh", "api", f"repos/{repo}/actions/workflows/{WORKFLOW_FILE}", "--jq", ".state"], check=False)
    return res.stdout.strip() if res.returncode == 0 else "unknown"


def enable_workflow(repo: str) -> bool:
    res = run(["gh", "workflow", "enable", WORKFLOW_FILE, "--repo", repo], check=False)
    return res.returncode == 0


# ─────────────────────────────────────────────────────────────────────────────
# Google
# ─────────────────────────────────────────────────────────────────────────────

def enable_google_apis(credentials_path: str) -> None:
    """Best effort: enable Gmail + Sheets APIs in the OAuth client's project via gcloud."""
    project = None
    try:
        data = json.loads(Path(credentials_path).read_text(encoding="utf-8"))
        project = (data.get("installed") or data.get("web") or {}).get("project_id")
    except Exception:
        pass
    if not shutil.which("gcloud") or not project:
        info("ℹ️  Make sure the Gmail API and Google Sheets API are enabled in your Cloud project:\n"
             "   https://console.cloud.google.com/apis/library/sheets.googleapis.com")
        return
    res = run(["gcloud", "services", "enable", *GOOGLE_APIS, "--project", project], check=False)
    if res.returncode == 0:
        info(f"✅ Gmail + Sheets APIs enabled in project {project}")
    else:
        info(f"⚠️  Could not enable APIs with gcloud ({res.stderr.strip()[:200]}). "
             "Enable them in the Cloud Console instead.")


def sheets_service(token_path: str):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from setup_gmail import SCOPES
    creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def create_pipeline_sheet(sheets, tab: str = "Applications") -> tuple[str, str]:
    """Create the pipeline spreadsheet with a header row. Returns (id, url)."""
    from applications import HEADER
    created = sheets.spreadsheets().create(
        body={"properties": {"title": SHEET_TITLE}, "sheets": [{"properties": {"title": tab}}]},
        fields="spreadsheetId,spreadsheetUrl",
    ).execute()
    sheet_id = created["spreadsheetId"]
    sheets.spreadsheets().values().update(
        spreadsheetId=sheet_id, range=f"'{tab}'!A1", valueInputOption="RAW", body={"values": [HEADER]},
    ).execute()
    return sheet_id, created.get("spreadsheetUrl", f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit")


# ─────────────────────────────────────────────────────────────────────────────
# Resumes
# ─────────────────────────────────────────────────────────────────────────────

RESUME_SUFFIXES = (".pdf", ".docx", ".txt", ".md")
ICLOUD_DRIVE = "~/Library/Mobile Documents/com~apple~CloudDocs"
# Words in a file name that point to a lane, for --resume-dir.
LANE_NAME_HINTS = {
    "A": ("ai", "genai", "gen-ai", "llm", "consult", "consultant", "finops", "cloud"),
    "B": ("da", "ba", "data", "business", "analyst", "analytics", "bi"),
}


def _docx_text(p: Path) -> str:
    """Plain text from a .docx (no extra dependency: it is a zip of XML)."""
    import zipfile
    from xml.etree import ElementTree as ET
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        with zipfile.ZipFile(p) as z:
            root = ET.fromstring(z.read("word/document.xml"))
    except (zipfile.BadZipFile, KeyError) as e:
        raise RuntimeError(f"Could not read {p} as a Word file: {e}")
    lines = []
    for para in root.iter(f"{ns}p"):
        parts = []
        for node in para.iter():
            if node.tag == f"{ns}t":
                parts.append(node.text or "")
            elif node.tag in (f"{ns}tab",):
                parts.append("\t")
            elif node.tag in (f"{ns}br", f"{ns}cr"):
                parts.append("\n")
        lines.append("".join(parts))
    return "\n".join(lines)


def read_resume(path: str) -> str:
    p = Path(path).expanduser()
    if not p.exists():
        placeholder = p.with_name(f".{p.name}.icloud")
        if placeholder.exists():
            raise FileNotFoundError(
                f"{p.name} is in iCloud but not downloaded to this Mac. In Finder, right-click it "
                f"and choose Download Now (or run: brctl download \"{p}\"), then run this again.")
        raise FileNotFoundError(f"Resume not found: {p}")
    suffix = p.suffix.lower()
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            raise RuntimeError("Reading PDFs needs pypdf: pip install pypdf (or pass a .txt export).")
        text = "\n".join((page.extract_text() or "") for page in PdfReader(str(p)).pages)
    elif suffix == ".docx":
        text = _docx_text(p)
    elif suffix in (".txt", ".md", ""):
        text = p.read_text(encoding="utf-8", errors="replace")
    else:
        raise RuntimeError(f"Unsupported resume format '{p.suffix}'. Use .pdf, .docx, .txt or .md "
                           "(export Pages / Google Docs files as PDF or Word).")
    text = "\n".join(line.rstrip() for line in text.splitlines() if line.strip())
    if len(text) < 200:
        raise RuntimeError(f"Very little text extracted from {p} — is it a scanned PDF? Try a .txt export.")
    return text


def _name_tokens(name: str) -> set[str]:
    return set(re.split(r"[^a-z0-9]+", name.lower()))


def pick_resumes(folder: str) -> dict[str, Path]:
    """Choose the Lane A and Lane B resumes in a folder by their file names.

    Returns {"A": path, "B": path} for the lanes it can tell apart. Raises with
    the list of files when a lane matches several files or none can be told apart.
    """
    d = Path(folder).expanduser()
    if not d.is_dir():
        raise FileNotFoundError(f"Resume folder not found: {d}")
    files = sorted(
        f for f in d.iterdir()
        if f.is_file() and f.suffix.lower() in RESUME_SUFFIXES and not f.name.startswith(".")
    )
    pending = sorted(f.name[1:-len(".icloud")] for f in d.iterdir() if f.name.endswith(".icloud"))
    picked: dict[str, Path] = {}
    for lane, hints in LANE_NAME_HINTS.items():
        matches = [f for f in files if _name_tokens(f.stem) & set(hints)]
        others = [f for f in matches if f not in picked.values()]
        if len(others) == 1:
            picked[lane] = others[0]
        elif len(others) > 1:
            names = ", ".join(f.name for f in others)
            raise RuntimeError(f"Several files in {d} look like Lane {lane} resumes ({names}). "
                               f"Pass --resume-{lane.lower()} with the one to use.")
    if not picked:
        listing = ", ".join(f.name for f in files) or "no .pdf/.docx/.txt/.md files"
        extra = f" Not downloaded from iCloud yet: {', '.join(pending)}." if pending else ""
        raise RuntimeError(f"Could not tell which resume is which in {d} ({listing}).{extra} "
                           "Pass --resume-a and --resume-b.")
    return picked


def update_env_file(key: str, value: str, env_path: str = ".env") -> None:
    """Set key=value in .env (created if missing) so local runs use it too."""
    path = Path(env_path)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = [l for l in lines if not l.startswith(f"{key}=")] + [f"{key}={value}"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def local_dry_run(env: dict) -> None:
    info("\n=== Local dry run (nothing is sent or written) ===")
    for args in (["--dry-run", "--limit", "20"], ["--applications-only", "--dry-run"]):
        subprocess.run([sys.executable, "main.py", *args], env={**os.environ, **env}, check=False)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="One-command setup for the job bot.")
    ap.add_argument("--resume-a", help="Lane A resume (AI consulting and FinOps): .pdf/.docx/.txt/.md")
    ap.add_argument("--resume-b", help="Lane B resume (Data / Business Analyst): .pdf/.docx/.txt/.md")
    ap.add_argument("--resume-dir", help="Folder holding both resumes, e.g. your iCloud Drive resume folder "
                                         f"({ICLOUD_DRIVE}/<folder>). Picked by file name "
                                         "(Lane A: 'AI'/'GenAI'/'consult'/'FinOps'; Lane B: 'DA'/'BA'/'data'/'analyst'); "
                                         "--resume-a/--resume-b override.")
    ap.add_argument("--sheet-id", help="Use this existing sheet instead of creating one")
    ap.add_argument("--repo", help="owner/name of the GitHub repo (default: detected by gh)")
    ap.add_argument("--credentials", default="credentials.json")
    ap.add_argument("--token", default="token.json")
    ap.add_argument("--token-only", action="store_true",
                    help="Only re-sign-in and update GMAIL_TOKEN_JSON (the weekly step in Testing mode)")
    ap.add_argument("--no-github", action="store_true", help="Don't set any GitHub secrets")
    ap.add_argument("--skip-dry-run", action="store_true")
    ap.add_argument("--enable-schedule", action="store_true",
                    help="Re-enable the daily workflow (it posts to Telegram every day from the default branch)")
    args = ap.parse_args(argv)

    from setup_gmail import setup_gmail_auth

    use_github = not args.no_github and gh_ready()
    repo = args.repo or (detect_repo() if use_github else None)
    if use_github and not repo:
        info("⚠️  Could not detect the GitHub repo — pass --repo owner/name. Secrets will be skipped.")
        use_github = False

    # 1-2. Google APIs + sign-in
    if not args.token_only:
        enable_google_apis(args.credentials)
    setup_gmail_auth(args.credentials, args.token)
    token_json = Path(args.token).read_text(encoding="utf-8")

    if args.token_only:
        if use_github:
            info("\n🔐 Updating GitHub secret:")
            return 0 if set_secret(repo, "GMAIL_TOKEN_JSON", token_json) else 1
        return 0

    # 3. Sheet
    sheet_id = args.sheet_id or os.environ.get("JOB_PIPELINE_SHEET_ID", "").strip()
    if sheet_id:
        info(f"📄 Using pipeline sheet {sheet_id}")
    else:
        sheet_id, url = create_pipeline_sheet(sheets_service(args.token))
        info(f"📄 Created pipeline sheet: {url}")
    update_env_file("JOB_PIPELINE_SHEET_ID", sheet_id)

    # 4. Resumes
    resumes = {}
    if args.resume_dir:
        picked = pick_resumes(args.resume_dir)
        args.resume_a = args.resume_a or (str(picked["A"]) if "A" in picked else None)
        args.resume_b = args.resume_b or (str(picked["B"]) if "B" in picked else None)
    for lane, path in (("A", args.resume_a), ("B", args.resume_b)):
        if path:
            resumes[f"RESUME_LANE_{lane}"] = read_resume(path)
            info(f"📝 Lane {lane} resume: {len(resumes[f'RESUME_LANE_{lane}'])} characters from {path}")
        else:
            info(f"ℹ️  No --resume-{lane.lower()} given: Lane {lane} uses the summary in config.yaml.")

    # 5. Secrets
    ok = True
    if use_github:
        info(f"\n🔐 Setting GitHub Actions secrets on {repo}:")
        secrets = {"GMAIL_TOKEN_JSON": token_json, "JOB_PIPELINE_SHEET_ID": sheet_id, **resumes}
        if Path(args.credentials).exists():
            secrets["GMAIL_CREDENTIALS_JSON"] = Path(args.credentials).read_text(encoding="utf-8")
        for name, value in secrets.items():
            ok = set_secret(repo, name, value) and ok

    # 6. Dry run
    if not args.skip_dry_run:
        local_dry_run({"JOB_PIPELINE_SHEET_ID": sheet_id, **resumes})

    # 7. Workflow
    if use_github:
        state = workflow_state(repo)
        if state == "active":
            info("\n✅ Daily workflow is enabled.")
        elif args.enable_schedule:
            info("\n✅ Daily workflow re-enabled." if enable_workflow(repo)
                 else "\n❌ Could not enable the workflow — enable it under the repo's Actions tab.")
        else:
            info(f"\n⚠️  The daily workflow is '{state}', so it won't run. When the PR is merged, "
                 "re-run with --enable-schedule (or enable it under the Actions tab).")

    info("\nDone." if ok else "\nDone, but some secrets failed — see above.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
