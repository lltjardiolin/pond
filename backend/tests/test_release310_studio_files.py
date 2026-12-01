"""Release 3.10 Task 6: the Studio image's files (deploy/release310/pond-studio) and install.sh's second image.

These read the files as text. Nothing here builds the image, runs Docker or reaches the network: the builder runs
smoke.sh inside a dev build, and the escape tests run it on the server (Task 13)."""
import json
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
STUDIO = REPO / "deploy" / "release310" / "pond-studio"
INSTALL = REPO / "deploy" / "release39" / "pond-sandbox" / "install.sh"
REMOTION = "4.0.547"


def _lines(text: str) -> list[str]:
    """Dockerfile instructions, continuation lines joined, comments dropped."""
    out, cur = [], ""
    for raw in text.splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("#"):
            continue
        cur = f"{cur} {ln}" if cur else ln
        if cur.endswith("\\"):
            cur = cur[:-1].rstrip()
            continue
        out.append(cur)
        cur = ""
    if cur:
        out.append(cur)
    return out


def test_dockerfile_pins_and_walls():
    text = (STUDIO / "Dockerfile").read_text()
    lines = _lines(text)
    words = [ln.split()[0].upper() for ln in lines]
    assert lines[0] == "ARG BASE" and lines[1] == "FROM ${BASE}"
    assert words.count("FROM") == 1 and "ADD" not in words
    assert 'LABEL org.opencontainers.image.base.name="${BASE}"' in lines
    assert '*@sha256:*) ;;' in text and '[ "$(node --version)" = "v24.22.1" ]' in text
    assert lines[-1] == "USER 10001:10001" and "ENTRYPOINT []" in lines and "WORKDIR /workspace" in lines
    for ln in lines:
        if ln.startswith("COPY"):
            parts = ln.split()[1:]
            assert not any(p.startswith("--from") for p in parts), ln
            for src in parts[:-1]:
                if src.startswith("--"):
                    continue
                assert not src.startswith(("/", "..")) and ".." not in src.split("/"), ln
                assert (STUDIO / src).exists(), ln
        if ln.startswith("ENV"):
            assert not re.search(r"KEY|TOKEN|SECRET|PASSWORD", ln, re.I), ln
    run = " ".join(ln for ln in lines if ln.startswith("RUN"))
    assert "npx remotion browser ensure" in run
    assert "--require-hashes" in run and "--only-binary :all:" in run
    assert "npm ci --omit=dev" in run
    assert "remotion@" not in run and "pptxgenjs@" not in run  # versions only in package.json and the lockfiles
    assert "npm install" not in run and "pip install" in run
    assert "gcc" not in text and "build-essential" not in text  # no compiler in the Studio (controller ruling)
    assert text.count("apt-get install") == 1 and "rm -rf /var/lib/apt/lists/*" in text
    apt = re.search(r"apt-get install -y --no-install-recommends ([^&]+)", run).group(1).split()
    for pkg in ("libnss3", "libdbus-1-3", "libatk1.0-0", "libgbm-dev", "libasound2", "libxrandr2", "libxkbcommon-dev",
                "libxfixes3", "libxcomposite1", "libxdamage1", "libatk-bridge2.0-0", "libpango-1.0-0", "libcairo2",
                "libcups2", "libreoffice-impress", "libreoffice-writer", "poppler-utils", "pandoc", "python3",
                "python3-venv", "fonts-inter", "fonts-roboto", "fonts-lato", "fonts-noto-core", "fonts-liberation",
                "fonts-dejavu", "git", "jq", "ripgrep", "zip", "unzip", "file", "sqlite3", "procps", "less"):
        assert pkg in apt, pkg
    assert "libreoffice" not in apt  # Impress and Writer only, no desktop metapackage
    assert "userdel node" in run and "--uid 10001 --gid 10001" in run
    assert "chown -R root:root /opt/studio" in run and "chmod -R a+rX,go-w /opt/studio" in run
    assert "/opt/studio/remotion/template/src" in run


def test_package_versions_pinned():
    studio = json.loads((STUDIO / "package.json").read_text())
    # last round (A4): the pptx skill renders react-icons with react-dom/server; NODE_PATH reaches only
    # /opt/studio/node_modules, so react and react-dom are the Studio's own (the version Remotion's template has)
    assert studio["dependencies"] == {"pptxgenjs": "4.0.1", "docx": "9.16.2", "sharp": "0.35.6",
                                      "react-icons": "5.7.0", "react": "19.3.1", "react-dom": "19.3.1"}
    remotion = json.loads((STUDIO / "remotion" / "package.json").read_text())
    deps = {**remotion.get("dependencies", {}), **remotion.get("devDependencies", {})}
    for pkg in (studio, remotion):
        for name, version in {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}.items():
            assert re.fullmatch(r"\d+\.\d+\.\d+", version), (name, version)
    assert deps["remotion"] == REMOTION and deps["@remotion/cli"] == REMOTION
    assert all(v == REMOTION for k, v in deps.items() if k.startswith("@remotion/"))
    assert deps["react"] == deps["react-dom"] == "19.3.1"  # Remotion 4.0.547's template
    for folder in (STUDIO, STUDIO / "remotion"):
        lock = json.loads((folder / "package-lock.json").read_text())
        assert lock["lockfileVersion"] == 3
        top = lock["packages"][""]
        assert top.get("dependencies") == json.loads((folder / "package.json").read_text()).get("dependencies")
        for name, version in top["dependencies"].items():
            assert lock["packages"][f"node_modules/{name}"]["version"] == version
        assert all(p.get("resolved", "").startswith("https://registry.npmjs.org/") and p.get("integrity")
                   for k, p in lock["packages"].items() if k and not p.get("link"))
    assert not (STUDIO / "node_modules").exists() and not (STUDIO / "remotion" / "node_modules").exists()


def test_requirements_pinned_with_hashes():
    text = (STUDIO / "requirements.txt").read_text()
    reqs = [ln for ln in text.replace("\\\n", " ").splitlines() if ln.strip() and not ln.startswith("#")]
    names = {}
    for ln in reqs:
        spec = ln.split()[0]
        name, _, version = spec.partition("==")
        assert re.fullmatch(r"\d+(\.\d+)+", version), ln
        assert re.search(r"--hash=sha256:[0-9a-f]{64}", ln), ln
        names[name.lower().replace("_", "-")] = version
    assert {"python-pptx", "python-docx", "pillow", "lxml", "defusedxml"} <= set(names)


def test_remotion_config_offline():
    text = (STUDIO / "remotion" / "remotion.config.ts").read_text()
    assert "Config.setCachingEnabled(false)" in text and "Config.setConcurrency(2)" in text
    m = re.search(r'Config\.setBrowserExecutable\("([^"]+)"\)', text)
    assert m and m.group(1).startswith("/opt/studio/remotion/node_modules/.remotion/")
    assert "http" not in text.replace("https://remotion.dev", "")
    src = STUDIO / "remotion" / "src"
    root = (src / "Root.tsx").read_text()
    for comp, size in (("Promo", (1920, 1080)), ("LeadClip", (1920, 1080)), ("Reel", (1080, 1920))):
        assert (src / f"{comp}.tsx").is_file()
        block = root[root.index(f'id="{comp}"'):]
        block = block[:block.index("/>")]
        assert f"width={{{size[0]}}}" in block and f"height={{{size[1]}}}" in block and "fps={30}" in block
    for f in src.iterdir():
        body = f.read_text()
        assert "http" not in body and "google-fonts" not in body and "@remotion/fonts" not in body, f.name
    assert "staticFile(logo)" in (src / "Promo.tsx").read_text()  # the logo is a file in the project, never a URL
    promo = (src / "Promo.tsx").read_text()
    for prop in ("title", "claims", "cta", "colors", "logo"):
        assert prop in promo


def test_smoke_script():
    path = STUDIO / "smoke.sh"
    subprocess.run(["bash", "-n", str(path)], check=True)
    text = path.read_text()
    for step in ("require('pptxgenjs'); require('docx')", "/opt/studio/py/bin/python -c \"import pptx, docx\"",
                 "/skills/pptx/scripts/office/validate.py", "--convert-to pdf", "pdftoppm", "pandoc --version",
                 "cp -r /opt/studio/remotion/template/. .", "ln -s /opt/studio/remotion/node_modules node_modules",
                 "npx remotion still Promo out/promo.png", "SMOKE OK",
                 # last round (A4): the pptx skill's icon path, react-icons through react-dom/server, then sharp
                 "require('react-dom/server')", "renderToStaticMarkup", "require('react-icons/fa')",
                 "require('sharp')"):
        assert step in text, step


def test_install_sh_writes_studio_image_optionally():
    subprocess.run(["bash", "-n", str(INSTALL)], check=True)
    text = INSTALL.read_text()
    assert "pond-studio:3.10.0" in text and "studio_image" in text
    assert "Studio image not built: the Studio stays off" in text
    assert "printf '{\"image\"" not in text and "/usr/bin/python3 -I -c" in text  # one JSON object, never printf
    studio = text[text.index("STUDIO_TAG"):]
    assert "node:24.22.1-bookworm-slim@sha256:*" in studio and "10001:10001" in studio
    assert "^sha256:[0-9a-f]{64}$" in studio
    assert "pond-studio:dev" not in text
