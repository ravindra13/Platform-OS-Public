"""Repository hygiene: secrets and generated files must not be committable."""
def test_gitignore_protects_secrets_and_generated_files():
    import pathlib
    import subprocess
    root = pathlib.Path(__file__).resolve().parent.parent
    ignore = (root / ".gitignore").read_text().splitlines()
    for must in (".env", "__pycache__/", "saved_texts/", "storage/exports/"):
        assert must in ignore, must
    assert "!.env.example" in ignore and (root / ".env.example").exists()
    example = (root / ".env.example").read_text()
    assert "POSTGRES_DSN" in example and "s3cret" not in example and "AIza" not in example      # placeholders only
    out = subprocess.run(["git", "check-ignore", ".env", ".env.local", "api/__pycache__/x.pyc"], cwd=root, capture_output=True, text=True)
    if out.returncode in (0, 1):                                       # only meaningful inside a git checkout
        assert set(out.stdout.split()) == {".env", ".env.local", "api/__pycache__/x.pyc"}
        assert subprocess.run(["git", "check-ignore", ".env.example"], cwd=root, capture_output=True).returncode == 1
