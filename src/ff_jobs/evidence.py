"""Construtor e cache determinístico do grafo de evidências (`data/evidence_graph.json`)."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import tomllib
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ff_jobs.schemas import EvidenceGraph, EvidenceItem, normalize_term

DEFAULT_EVIDENCE_GRAPH_PATH = Path("data/evidence_graph.json")

_EXTENSION_TO_LANGUAGE: dict[str, str] = {
    ".py": "Python",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".kt": "Kotlin",
    ".kts": "Kotlin",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".c": "C",
    ".h": "C",
    ".cpp": "C++",
    ".cc": "C++",
    ".cxx": "C++",
    ".hpp": "C++",
    ".cs": "C#",
    ".rb": "Ruby",
    ".php": "PHP",
    ".scala": "Scala",
    ".ex": "Elixir",
    ".exs": "Elixir",
    ".swift": "Swift",
    ".sql": "SQL",
    ".sh": "Bash",
    ".bash": "Bash",
}

# Mapeamento explícito de pacotes PyPI cujo módulo top-level difere do nome de distribuição
_PYPI_TO_IMPORT_MODULES: dict[str, tuple[str, ...]] = {
    "pyyaml": ("yaml",),
    "pymupdf": ("fitz", "pymupdf"),
    "pillow": ("pil", "PIL"),
    "beautifulsoup4": ("bs4",),
    "scikit-learn": ("sklearn",),
    "python-dotenv": ("dotenv",),
    "psycopg2-binary": ("psycopg2",),
    "psycopg-binary": ("psycopg",),
    "python-dateutil": ("dateutil",),
    "opencv-python": ("cv2",),
    "opencv-python-headless": ("cv2",),
    "pyjwt": ("jwt",),
    "attrs": ("attr", "attrs"),
    "google-genai": ("google", "google.genai"),
}

_CANONICAL_DISPLAY_NAMES: dict[str, str] = {
    "python": "Python",
    "fastapi": "FastAPI",
    "pydantic": "Pydantic",
    "httpx": "httpx",
    "pytest": "pytest",
    "pyyaml": "PyYAML",
    "jinja2": "Jinja2",
    "typer": "Typer",
    "rich": "Rich",
    "pymupdf": "PyMuPDF",
    "sqlalchemy": "SQLAlchemy",
    "postgres": "PostgreSQL",
    "postgresql": "PostgreSQL",
    "psycopg": "PostgreSQL",
    "psycopg2": "PostgreSQL",
    "psycopg2-binary": "PostgreSQL",
    "asyncpg": "PostgreSQL",
    "aiopg": "PostgreSQL",
    "pgx": "PostgreSQL",
    "redis": "Redis",
    "kafka": "Kafka",
    "docker": "Docker",
    "kubernetes": "Kubernetes",
    "terraform": "Terraform",
    "aws": "AWS",
    "boto3": "AWS",
    "botocore": "AWS",
    "gcp": "GCP",
    "azure": "Azure",
    "go": "Go",
    "rust": "Rust",
    "typescript": "TypeScript",
    "javascript": "JavaScript",
    "nodejs": "Node.js",
    "react": "React",
    "nextjs": "Next.js",
    "next": "Next.js",
    "spring-boot": "Spring Boot",
    "spring-security": "Spring Security",
    "jpa": "JPA",
    "junit": "JUnit",
    "mockito": "Mockito",
    "mockk": "MockK",
    "testcontainers": "Testcontainers",
    "flyway": "Flyway",
    "resilience4j": "Resilience4j",
    "openapi": "OpenAPI",
    "wiremock": "WireMock",
    "archunit": "ArchUnit",
    "oauth2": "OAuth2",
    "jwt": "JWT",
    "jackson": "Jackson",
    "mapstruct": "MapStruct",
    "amazon-s3": "Amazon S3",
}

# Mapeamento determinístico de artefatos Maven/Gradle efetivamente importados para termos canônicos
_JVM_EXACT_CANONICAL_TERMS: dict[str, tuple[str, ...]] = {
    "spring-boot-starter-data-jpa": ("Spring Boot", "JPA"),
    "spring-boot-starter-security": ("Spring Boot", "Spring Security"),
    "spring-security-test": ("Spring Security",),
    "spring-boot-starter-oauth2-resource-server": ("Spring Boot", "Spring Security", "OAuth2"),
    "spring-boot-starter-oauth2-client": ("Spring Boot", "Spring Security", "OAuth2"),
    "spring-boot-testcontainers": ("Spring Boot", "Testcontainers"),
    "spring-boot-starter-data-redis": ("Spring Boot", "Redis"),
    "spring-kafka": ("Kafka",),
    "kafka-clients": ("Kafka",),
    "jedis": ("Redis",),
    "lettuce-core": ("Redis",),
    "flyway-database-postgresql": ("Flyway", "PostgreSQL"),
    "flyway-core": ("Flyway",),
    "postgresql": ("PostgreSQL",),
    "junit-jupiter": ("JUnit",),
    "junit-jupiter-api": ("JUnit",),
    "junit-jupiter-engine": ("JUnit",),
    "mockito-junit-jupiter": ("Mockito",),
    "mockito-core": ("Mockito",),
    "mockk": ("MockK",),
    "springmockk": ("MockK",),
    "wiremock-standalone": ("WireMock",),
    "wiremock": ("WireMock",),
    "archunit-junit5": ("ArchUnit",),
    "archunit": ("ArchUnit",),
    "jjwt-api": ("JWT",),
    "jjwt-jackson": ("JWT",),
    "jackson-module-kotlin": ("Jackson",),
    "jackson-databind": ("Jackson",),
    "mapstruct": ("MapStruct",),
    "jakarta.validation-api": ("Bean Validation",),
}

_JVM_PREFIX_CANONICAL_TERMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("spring-boot-", ("Spring Boot",)),
    ("resilience4j-", ("Resilience4j",)),
    ("springdoc-openapi", ("OpenAPI",)),
    ("testcontainers", ("Testcontainers",)),
    ("flyway-", ("Flyway",)),
    ("junit-", ("JUnit",)),
    ("mockito-", ("Mockito",)),
)

_DOCKER_BASE_IMAGE_TECH: dict[str, str] = {
    "python": "Python",
    "golang": "Go",
    "rust": "Rust",
    "node": "Node.js",
    "postgres": "PostgreSQL",
    "redis": "Redis",
    "nginx": "Nginx",
    "alpine": "",
    "ubuntu": "Linux",
    "debian": "Linux",
}

_TF_PROVIDER_TO_TECH: dict[str, str] = {
    "aws": "AWS",
    "google": "GCP",
    "google-beta": "GCP",
    "azurerm": "Azure",
    "kubernetes": "Kubernetes",
    "helm": "Helm",
    "docker": "Docker",
    "postgresql": "PostgreSQL",
    "kafka": "Kafka",
}

_PROSE_EXTENSIONS: frozenset[str] = frozenset({".md", ".markdown", ".rst", ".adoc"})


@dataclass(frozen=True, slots=True)
class EvidenceBuildResult:
    """Resultado da construção ou leitura em cache do grafo de evidências."""

    graph: EvidenceGraph
    output_path: Path
    cache_hit: bool


@dataclass(frozen=True, slots=True)
class _ManifestDependency:
    raw_name: str
    manifest_relpath: str
    ecosystem: str  # "python" | "js" | "go" | "jvm" | "rust" | "cmake"


def _canonical_term(raw: str) -> str:
    key = raw.strip().lower()
    if key in _CANONICAL_DISPLAY_NAMES:
        return _CANONICAL_DISPLAY_NAMES[key]
    norm = normalize_term(raw)
    if norm in _CANONICAL_DISPLAY_NAMES:
        return _CANONICAL_DISPLAY_NAMES[norm]
    return raw.strip()


def _slugify_id_part(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return cleaned or "item"


def _expand_user_path(raw_path: Path | str) -> Path:
    """Expande `~` e variáveis de ambiente (`$HOME`) antes de resolver o caminho."""
    return Path(os.path.expandvars(str(raw_path).strip())).expanduser()


def _strip_accents(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def _build_git_author_args(git_author: str) -> list[str]:
    """Constrói flags `--fixed-strings --author=...` decompondo `Nome <email>` e acentuação."""
    cleaned = git_author.strip()
    patterns: list[str] = [cleaned]

    angle_match = re.fullmatch(r"(.+?)\s*<([^<>]+)>", cleaned)
    if angle_match:
        name_part = angle_match.group(1).strip()
        email_part = angle_match.group(2).strip()
        if email_part:
            patterns.append(email_part)
        if name_part:
            patterns.append(name_part)
            ascii_name = _strip_accents(name_part)
            if ascii_name and ascii_name != name_part:
                patterns.append(ascii_name)
    else:
        ascii_cleaned = _strip_accents(cleaned)
        if ascii_cleaned and ascii_cleaned != cleaned:
            patterns.append(ascii_cleaned)

    deduped: list[str] = []
    for pat in patterns:
        if pat and pat not in deduped:
            deduped.append(pat)
    return ["--fixed-strings", *(f"--author={pat}" for pat in deduped)]


def _git_head_sha(repo_path: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.strip() or f"repositório inválido: {repo_path}"
        raise ValueError(f"Falha ao obter HEAD git em {repo_path}: {stderr}")
    return proc.stdout.strip()


def normalize_git_remote_url(raw_url: str) -> str | None:
    """Normaliza URLs SSH/HTTPS de remotes Git (ex.: GitHub) para link HTTPS navegável."""
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    ssh_scp_match = re.fullmatch(r"(?:[^@/\s]+@)?([^:/\s]+):(.+)", cleaned)
    if ssh_scp_match and "://" not in cleaned:
        host, path = ssh_scp_match.group(1), ssh_scp_match.group(2).lstrip("/")
        cleaned = f"https://{host}/{path}"
    elif cleaned.startswith("ssh://"):
        without_scheme = cleaned.removeprefix("ssh://")
        if "@" in without_scheme:
            without_scheme = without_scheme.split("@", 1)[1]
        cleaned = f"https://{without_scheme}"
    if not cleaned.startswith(("https://", "http://")):
        return None
    # Remove credenciais embutidas (https://user:token@host/...) se houver
    cleaned = re.sub(r"^(https?://)[^@/\s]+@", r"\1", cleaned)
    cleaned = cleaned.rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned


def _git_origin_url(repo_path: Path) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return normalize_git_remote_url(proc.stdout)


def _extract_authored_files(repo_path: Path, git_author: str) -> dict[str, str]:
    """Executa `git log --author=<git_author> --numstat --no-merges` e mapeia `arquivo -> sha`."""
    author_args = _build_git_author_args(git_author)
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_path),
            "log",
            *author_args,
            "--numstat",
            "--no-merges",
            "--pretty=format:COMMIT:%H",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    authored: dict[str, str] = {}
    current_sha: str | None = None
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("COMMIT:"):
            current_sha = line.removeprefix("COMMIT:").strip()
            continue
        if current_sha is None:
            continue
        parts = raw_line.split("\t", 2)
        if len(parts) != 3:
            continue
        added_raw, _deleted_raw, rel_path = parts
        if added_raw == "-":
            continue
        try:
            added = int(added_raw)
        except ValueError:
            continue
        if added <= 0:
            continue
        normalized_rel = _normalize_git_rename_path(rel_path.strip())
        candidate_file = repo_path / normalized_rel
        if candidate_file.is_file() and normalized_rel not in authored:
            authored[normalized_rel] = current_sha
    return authored


def _normalize_git_rename_path(raw_path: str) -> str:
    # Converte notação de rename `dir/{old.py => new.py}` ou `old.py => new.py`
    brace_match = re.search(r"\{[^{}]*=>\s*([^{}]+)\}", raw_path)
    if brace_match:
        replaced = re.sub(r"\{[^{}]*=>\s*([^{}]+)\}", r"\1", raw_path)
        return replaced.replace("//", "/")
    if " => " in raw_path:
        return raw_path.split(" => ", 1)[1].strip()
    return raw_path


def _parse_pep508_name(spec: str) -> str | None:
    cleaned = spec.split("#", 1)[0].split(";", 1)[0].strip()
    if not cleaned or cleaned.startswith("-"):
        return None
    match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", cleaned)
    return match.group(1).lower() if match else None


def _parse_pyproject_toml(path: Path, rel: str) -> list[_ManifestDependency]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    deps: list[_ManifestDependency] = []

    project = data.get("project", {})
    if isinstance(project, dict):
        for spec in project.get("dependencies", []) or []:
            if isinstance(spec, str) and (pkg := _parse_pep508_name(spec)):
                deps.append(_ManifestDependency(pkg, rel, "python"))
        opt = project.get("optional-dependencies", {})
        if isinstance(opt, dict):
            for group_specs in opt.values():
                if isinstance(group_specs, list):
                    for spec in group_specs:
                        if isinstance(spec, str) and (pkg := _parse_pep508_name(spec)):
                            deps.append(_ManifestDependency(pkg, rel, "python"))

    dep_groups = data.get("dependency-groups", {})
    if isinstance(dep_groups, dict):
        for group_specs in dep_groups.values():
            if isinstance(group_specs, list):
                for spec in group_specs:
                    if isinstance(spec, str) and (pkg := _parse_pep508_name(spec)):
                        deps.append(_ManifestDependency(pkg, rel, "python"))

    poetry = data.get("tool", {}).get("poetry", {}) if isinstance(data.get("tool"), dict) else {}
    if isinstance(poetry, dict):
        p_deps = poetry.get("dependencies", {})
        if isinstance(p_deps, dict):
            for pkg_name in p_deps:
                if pkg_name.lower() != "python":
                    deps.append(_ManifestDependency(pkg_name.lower(), rel, "python"))
        groups = poetry.get("group", {})
        if isinstance(groups, dict):
            for grp in groups.values():
                if isinstance(grp, dict) and isinstance(grp.get("dependencies"), dict):
                    for pkg_name in grp["dependencies"]:
                        if pkg_name.lower() != "python":
                            deps.append(_ManifestDependency(pkg_name.lower(), rel, "python"))
    return deps


def _parse_requirements_txt(path: Path, rel: str) -> list[_ManifestDependency]:
    deps: list[_ManifestDependency] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        pkg = _parse_pep508_name(line)
        if pkg:
            deps.append(_ManifestDependency(pkg, rel, "python"))
    return deps


def _parse_package_json(path: Path, rel: str) -> list[_ManifestDependency]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return []
    deps: list[_ManifestDependency] = []
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        sec_obj = data.get(section)
        if isinstance(sec_obj, dict):
            for pkg_name in sec_obj:
                deps.append(_ManifestDependency(str(pkg_name), rel, "js"))
    return deps


def _parse_go_mod(path: Path, rel: str) -> list[_ManifestDependency]:
    deps: list[_ManifestDependency] = []
    in_require = False
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        if line.startswith("require ("):
            in_require = True
            continue
        if in_require and line == ")":
            in_require = False
            continue
        if line.startswith("require "):
            tokens = line.removeprefix("require ").strip().split()
            if tokens:
                deps.append(_ManifestDependency(tokens[0], rel, "go"))
        elif in_require:
            tokens = line.split()
            if tokens:
                deps.append(_ManifestDependency(tokens[0], rel, "go"))
    return deps


def _parse_cargo_toml(path: Path, rel: str) -> list[_ManifestDependency]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    deps: list[_ManifestDependency] = []
    for section in ("dependencies", "dev-dependencies", "build-dependencies"):
        sec = data.get(section)
        if isinstance(sec, dict):
            for crate_key, crate_val in sec.items():
                actual_name = (
                    str(crate_val.get("package", crate_key))
                    if isinstance(crate_val, dict)
                    else str(crate_key)
                )
                deps.append(_ManifestDependency(actual_name, rel, "rust"))
    ws = data.get("workspace")
    if isinstance(ws, dict) and isinstance(ws.get("dependencies"), dict):
        for crate_key, crate_val in ws["dependencies"].items():
            actual_name = (
                str(crate_val.get("package", crate_key))
                if isinstance(crate_val, dict)
                else str(crate_key)
            )
            deps.append(_ManifestDependency(actual_name, rel, "rust"))
    return deps


def _parse_pom_xml(path: Path, rel: str) -> list[_ManifestDependency]:
    try:
        tree = ET.parse(path)
    except ET.ParseError:
        return []
    root = tree.getroot()
    deps: list[_ManifestDependency] = []
    for elem in root.iter():
        if elem.tag.endswith("dependency"):
            group_id = ""
            artifact_id = ""
            for child in elem:
                if child.tag.endswith("groupId") and child.text:
                    group_id = child.text.strip()
                elif child.tag.endswith("artifactId") and child.text:
                    artifact_id = child.text.strip()
            if group_id or artifact_id:
                coord = f"{group_id}:{artifact_id}".strip(":")
                deps.append(_ManifestDependency(coord, rel, "jvm"))
    return deps


def _parse_build_gradle(path: Path, rel: str) -> list[_ManifestDependency]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    deps: list[_ManifestDependency] = []
    pattern = re.compile(
        r"""(?:implementation|api|compileOnly|runtimeOnly|testImplementation)\s*\(?\s*['"]([^'":]+:[^'":]+)(?::[^'"]+)?['"]"""
    )
    for match in pattern.finditer(text):
        deps.append(_ManifestDependency(match.group(1), rel, "jvm"))
    return deps


def _parse_cmake_lists(path: Path, rel: str) -> list[_ManifestDependency]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    deps: list[_ManifestDependency] = []
    for match in re.finditer(r"find_package\s*\(\s*([A-Za-z0-9_+-]+)", text, flags=re.IGNORECASE):
        deps.append(_ManifestDependency(match.group(1), rel, "cmake"))
    for match in re.finditer(
        r"FetchContent_Declare\s*\(\s*([A-Za-z0-9_+-]+)", text, flags=re.IGNORECASE
    ):
        deps.append(_ManifestDependency(match.group(1), rel, "cmake"))
    return deps


def _collect_repo_manifests(repo_path: Path) -> list[_ManifestDependency]:
    """Varre manifestos estruturados do repositório (ignorando `.git`, `.venv`, `node_modules`)."""
    skip_dirs = {".git", ".venv", "venv", "node_modules", "target", "dist", "build", "__pycache__"}
    collected: list[_ManifestDependency] = []

    for file_path in sorted(repo_path.rglob("*")):
        if not file_path.is_file():
            continue
        rel_parts = file_path.relative_to(repo_path).parts
        if any(part in skip_dirs for part in rel_parts[:-1]):
            continue
        rel = file_path.relative_to(repo_path).as_posix()
        name = file_path.name

        if name == "pyproject.toml":
            collected.extend(_parse_pyproject_toml(file_path, rel))
        elif re.match(r"^requirements.*\.txt$", name):
            collected.extend(_parse_requirements_txt(file_path, rel))
        elif name == "package.json":
            collected.extend(_parse_package_json(file_path, rel))
        elif name == "go.mod":
            collected.extend(_parse_go_mod(file_path, rel))
        elif name == "Cargo.toml":
            collected.extend(_parse_cargo_toml(file_path, rel))
        elif name == "pom.xml":
            collected.extend(_parse_pom_xml(file_path, rel))
        elif name.startswith("build.gradle"):
            collected.extend(_parse_build_gradle(file_path, rel))
        elif name == "CMakeLists.txt":
            collected.extend(_parse_cmake_lists(file_path, rel))

    return collected


def _extract_python_imports(file_path: Path, rel_path: str) -> dict[str, str]:
    """Extrai módulos importados via AST em arquivo `.py` autoral (`modulo -> rel:linha`)."""
    try:
        source = file_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_path)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return {}

    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                ptr = f"{rel_path}:{node.lineno}"
                root = alias.name.split(".", 1)[0].lower()
                found.setdefault(root, ptr)
                found.setdefault(alias.name.lower(), ptr)
        elif isinstance(node, ast.ImportFrom) and node.module:
            ptr = f"{rel_path}:{node.lineno}"
            root = node.module.split(".", 1)[0].lower()
            found.setdefault(root, ptr)
            found.setdefault(node.module.lower(), ptr)
    return found


def _extract_js_ts_imports(file_path: Path, rel_path: str) -> dict[str, str]:
    text = file_path.read_text(encoding="utf-8", errors="ignore")
    found: dict[str, str] = {}
    pattern = re.compile(
        r"""(?:from\s+['"]([^'"]+)['"]|require\s*\(\s*['"]([^'"]+)['"]\s*\)|import\s*\(\s*['"]([^'"]+)['"]\s*\))"""
    )
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in pattern.finditer(line):
            spec = match.group(1) or match.group(2) or match.group(3)
            if not spec or spec.startswith(".") or spec.startswith("/"):
                continue
            if spec.startswith("@"):
                parts = spec.split("/")
                pkg = "/".join(parts[:2]) if len(parts) >= 2 else spec
            else:
                pkg = spec.split("/", 1)[0]
            found.setdefault(pkg.lower(), f"{rel_path}:{lineno}")
    return found


def _extract_go_imports(file_path: Path, rel_path: str) -> dict[str, str]:
    text = file_path.read_text(encoding="utf-8", errors="ignore")
    found: dict[str, str] = {}
    in_block = False
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split("//", 1)[0].strip()
        if line.startswith("import ("):
            in_block = True
            continue
        if in_block and line == ")":
            in_block = False
            continue
        if line.startswith("import "):
            for match in re.finditer(r'"([^"]+)"', line):
                found.setdefault(match.group(1), f"{rel_path}:{lineno}")
        elif in_block:
            for match in re.finditer(r'"([^"]+)"', line):
                found.setdefault(match.group(1), f"{rel_path}:{lineno}")
    return found


def _extract_jvm_imports(file_path: Path, rel_path: str) -> dict[str, str]:
    text = file_path.read_text(encoding="utf-8", errors="ignore")
    found: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        match = re.match(r"^\s*import\s+(?:static\s+)?([A-Za-z0-9_.]+)", raw_line)
        if match:
            found.setdefault(match.group(1).lower(), f"{rel_path}:{lineno}")
    return found


def _extract_rust_imports(file_path: Path, rel_path: str) -> dict[str, str]:
    text = file_path.read_text(encoding="utf-8", errors="ignore")
    found: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split("//", 1)[0]
        for match in re.finditer(r"\b(?:use|extern\s+crate)\s+([a-zA-Z0-9_]+)", line):
            found.setdefault(match.group(1).lower(), f"{rel_path}:{lineno}")
        for match in re.finditer(r"\b([a-zA-Z0-9_]+)::", line):
            found.setdefault(match.group(1).lower(), f"{rel_path}:{lineno}")
    return found


def _extract_c_cpp_includes(file_path: Path, rel_path: str) -> dict[str, str]:
    text = file_path.read_text(encoding="utf-8", errors="ignore")
    found: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        match = re.match(r'^\s*#\s*include\s*[<"]([^>"]+)[>"]', raw_line)
        if match:
            header = match.group(1).lower()
            root = header.split("/", 1)[0].split(".", 1)[0]
            found.setdefault(header, f"{rel_path}:{lineno}")
            found.setdefault(root, f"{rel_path}:{lineno}")
    return found


def _inspect_authored_dockerfile(
    file_path: Path, rel_path: str, commit_sha: str, repo_name: str
) -> list[EvidenceItem]:
    items: list[EvidenceItem] = []
    for lineno, raw_line in enumerate(
        file_path.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^FROM\s+(?:--platform=\S+\s+)?([^\s:@]+)", line, flags=re.IGNORECASE)
        if match:
            image_ref = match.group(1).lower().rsplit("/", 1)[-1]
            ptr = f"commit:{commit_sha}|dockerfile:{rel_path}:{lineno}"
            items.append(
                EvidenceItem(
                    id=f"code:{_slugify_id_part(repo_name)}:docker",
                    term="Docker",
                    source_type="code_authored",
                    pointer=ptr,
                    repo=repo_name,
                    verified_import=True,
                )
            )
            mapped = _DOCKER_BASE_IMAGE_TECH.get(image_ref)
            if mapped:
                items.append(
                    EvidenceItem(
                        id=f"code:{_slugify_id_part(repo_name)}:{_slugify_id_part(mapped)}",
                        term=mapped,
                        source_type="code_authored",
                        pointer=ptr,
                        repo=repo_name,
                        verified_import=True,
                    )
                )
    return items


def _inspect_authored_terraform(
    file_path: Path, rel_path: str, commit_sha: str, repo_name: str
) -> list[EvidenceItem]:
    text = file_path.read_text(encoding="utf-8", errors="ignore")
    items: list[EvidenceItem] = []
    has_hcl_block = False
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split("#", 1)[0].split("//", 1)[0].strip()
        if not line:
            continue
        prov_match = re.match(r'^provider\s+"([A-Za-z0-9_-]+)"', line)
        res_match = re.match(r'^resource\s+"([A-Za-z0-9_-]+)_[^"]+"', line)
        mod_match = re.match(r'^(?:module|terraform|data)\b', line)
        provider_key: str | None = None
        if prov_match:
            has_hcl_block = True
            provider_key = prov_match.group(1).lower()
        elif res_match:
            has_hcl_block = True
            provider_key = res_match.group(1).lower()
        elif mod_match:
            has_hcl_block = True

        if provider_key and provider_key in _TF_PROVIDER_TO_TECH:
            tech = _TF_PROVIDER_TO_TECH[provider_key]
            items.append(
                EvidenceItem(
                    id=f"code:{_slugify_id_part(repo_name)}:{_slugify_id_part(tech)}",
                    term=tech,
                    source_type="code_authored",
                    pointer=f"commit:{commit_sha}|tf:{rel_path}:{lineno}",
                    repo=repo_name,
                    verified_import=True,
                )
            )

    if has_hcl_block:
        items.append(
            EvidenceItem(
                id=f"code:{_slugify_id_part(repo_name)}:terraform",
                term="Terraform",
                source_type="code_authored",
                pointer=f"commit:{commit_sha}|tf:{rel_path}",
                repo=repo_name,
                verified_import=True,
            )
        )
    return items


def _match_manifest_dep_to_import(
    dep: _ManifestDependency,
    *,
    py_imports: Mapping[str, str],
    js_imports: Mapping[str, str],
    go_imports: Mapping[str, str],
    jvm_imports: Mapping[str, str],
    rust_imports: Mapping[str, str],
    cpp_includes: Mapping[str, str],
) -> tuple[str, str] | None:
    """Confirma uso efetivo de `dep` nos imports autorais; retorna `(term, import_ptr)`."""
    if dep.ecosystem == "python":
        pkg = dep.raw_name.lower()
        candidates = [
            *_PYPI_TO_IMPORT_MODULES.get(pkg, ()),
            pkg.replace("-", "_"),
            pkg.replace(".", "_"),
        ]
        for mod in candidates:
            if mod.lower() in py_imports:
                return _canonical_term(pkg), py_imports[mod.lower()]
        return None

    if dep.ecosystem == "js":
        pkg_lower = dep.raw_name.lower()
        if pkg_lower in js_imports:
            clean_name = dep.raw_name.rsplit("/", 1)[-1]
            return _canonical_term(clean_name), js_imports[pkg_lower]
        return None

    if dep.ecosystem == "go":
        mod_path = dep.raw_name
        for imp_path, ptr in go_imports.items():
            if imp_path == mod_path or imp_path.startswith(f"{mod_path}/"):
                segments = [s for s in mod_path.split("/") if not re.match(r"^v\d+$", s)]
                short_name = segments[-1] if segments else mod_path
                return _canonical_term(short_name), ptr
        return None

    if dep.ecosystem == "jvm":
        parts = dep.raw_name.lower().split(":")
        group_id = parts[0] if parts else ""
        artifact_id = parts[1] if len(parts) > 1 else parts[0]
        tokens = [t for t in re.split(r"[.-]+", f"{group_id}.{artifact_id}") if len(t) >= 3]
        for imp_fqcn, ptr in jvm_imports.items():
            if group_id and imp_fqcn.startswith(group_id):
                return _canonical_term(artifact_id), ptr
            if any(f".{tok}." in f".{imp_fqcn}." for tok in tokens if tok not in {"org", "com"}):
                return _canonical_term(artifact_id), ptr
        return None

    if dep.ecosystem == "rust":
        crate_mod = dep.raw_name.lower().replace("-", "_")
        if crate_mod in rust_imports:
            return _canonical_term(dep.raw_name), rust_imports[crate_mod]
        return None

    if dep.ecosystem == "cmake":
        pkg_low = dep.raw_name.lower()
        if pkg_low in cpp_includes:
            return _canonical_term(dep.raw_name), cpp_includes[pkg_low]
        return None

    return None


def _expand_manifest_canonical_terms(
    dep: _ManifestDependency,
    matched_term: str,
) -> tuple[str, ...]:
    """Expande artefatos verificados (ex.: Maven/Gradle) em termos canônicos estritos."""
    if dep.ecosystem != "jvm":
        return (matched_term,)

    parts = dep.raw_name.lower().split(":")
    group_id = parts[0] if parts else ""
    artifact_id = parts[1] if len(parts) > 1 else parts[0]

    if group_id.startswith("software.amazon.awssdk") or group_id.startswith("com.amazonaws"):
        if artifact_id == "s3" or artifact_id == "aws-java-sdk-s3":
            return ("AWS", "Amazon S3")
        return ("AWS",)

    if artifact_id in _JVM_EXACT_CANONICAL_TERMS:
        return _JVM_EXACT_CANONICAL_TERMS[artifact_id]

    for prefix, canonicals in _JVM_PREFIX_CANONICAL_TERMS:
        if artifact_id.startswith(prefix):
            return canonicals

    return (matched_term,)


def _index_single_repo(repo_path: Path, git_author: str) -> dict[str, EvidenceItem]:
    repo_name = repo_path.name
    repo_slug = _slugify_id_part(repo_name)
    authored_files = _extract_authored_files(repo_path, git_author)
    if not authored_files:
        return {}

    items_by_id: dict[str, EvidenceItem] = {}
    py_imports: dict[str, str] = {}
    js_imports: dict[str, str] = {}
    go_imports: dict[str, str] = {}
    jvm_imports: dict[str, str] = {}
    rust_imports: dict[str, str] = {}
    cpp_includes: dict[str, str] = {}
    file_commit: dict[str, str] = {}

    for rel_path, commit_sha in sorted(authored_files.items()):
        abs_path = repo_path / rel_path
        suffix = abs_path.suffix.lower()
        if suffix in _PROSE_EXTENSIONS:
            continue

        file_commit[rel_path] = commit_sha
        name = abs_path.name

        if name == "Dockerfile" or name.startswith("Dockerfile.") or name.endswith(".Dockerfile"):
            for item in _inspect_authored_dockerfile(abs_path, rel_path, commit_sha, repo_name):
                items_by_id.setdefault(item.id, item)
            continue

        if suffix == ".tf":
            for item in _inspect_authored_terraform(abs_path, rel_path, commit_sha, repo_name):
                items_by_id.setdefault(item.id, item)
            continue

        lang = _EXTENSION_TO_LANGUAGE.get(suffix)
        if lang:
            lang_id = f"code:{repo_slug}:{_slugify_id_part(lang)}"
            items_by_id.setdefault(
                lang_id,
                EvidenceItem(
                    id=lang_id,
                    term=lang,
                    source_type="code_authored",
                    pointer=f"commit:{commit_sha}|file:{rel_path}",
                    repo=repo_name,
                    verified_import=True,
                ),
            )

        if suffix == ".py":
            for mod, ptr in _extract_python_imports(abs_path, rel_path).items():
                py_imports.setdefault(mod, f"commit:{commit_sha}|import:{ptr}")
        elif suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}:
            for mod, ptr in _extract_js_ts_imports(abs_path, rel_path).items():
                js_imports.setdefault(mod, f"commit:{commit_sha}|import:{ptr}")
        elif suffix == ".go":
            for mod, ptr in _extract_go_imports(abs_path, rel_path).items():
                go_imports.setdefault(mod, f"commit:{commit_sha}|import:{ptr}")
        elif suffix in {".java", ".kt", ".kts"}:
            for mod, ptr in _extract_jvm_imports(abs_path, rel_path).items():
                jvm_imports.setdefault(mod, f"commit:{commit_sha}|import:{ptr}")
        elif suffix == ".rs":
            for mod, ptr in _extract_rust_imports(abs_path, rel_path).items():
                rust_imports.setdefault(mod, f"commit:{commit_sha}|import:{ptr}")
        elif suffix in {".c", ".h", ".cpp", ".cc", ".cxx", ".hpp"}:
            for mod, ptr in _extract_c_cpp_includes(abs_path, rel_path).items():
                cpp_includes.setdefault(mod, f"commit:{commit_sha}|include:{ptr}")

    manifests = _collect_repo_manifests(repo_path)
    for dep in manifests:
        matched = _match_manifest_dep_to_import(
            dep,
            py_imports=py_imports,
            js_imports=js_imports,
            go_imports=go_imports,
            jvm_imports=jvm_imports,
            rust_imports=rust_imports,
            cpp_includes=cpp_includes,
        )
        if matched is None:
            continue
        term, import_ptr = matched
        for canonical_term in _expand_manifest_canonical_terms(dep, term):
            ev_id = f"code:{repo_slug}:{_slugify_id_part(canonical_term)}"
            items_by_id.setdefault(
                ev_id,
                EvidenceItem(
                    id=ev_id,
                    term=canonical_term,
                    source_type="code_authored",
                    pointer=f"{import_ptr}|manifest:{dep.manifest_relpath}",
                    repo=repo_name,
                    verified_import=True,
                ),
            )

    return items_by_id


def _load_declared_metrics(metrics_path: Path) -> list[EvidenceItem]:
    raw_text = metrics_path.read_text(encoding="utf-8")
    if metrics_path.suffix.lower() == ".json":
        parsed: Any = json.loads(raw_text)
    else:
        parsed = yaml.safe_load(raw_text)

    if parsed is None:
        return []

    raw_entries: list[tuple[str, Any]] = []
    if isinstance(parsed, list):
        for idx, elem in enumerate(parsed):
            raw_entries.append((f"{metrics_path.name}[{idx}]", elem))
    elif isinstance(parsed, dict):
        for key in ("metrics", "declared_metrics", "items", "facts"):
            seq = parsed.get(key)
            if isinstance(seq, list):
                for idx, elem in enumerate(seq):
                    raw_entries.append((f"{metrics_path.name}:{key}[{idx}]", elem))
        experiences = parsed.get("experiences")
        if isinstance(experiences, list):
            for exp_idx, exp in enumerate(experiences):
                if isinstance(exp, dict) and isinstance(exp.get("metrics"), list):
                    for m_idx, elem in enumerate(exp["metrics"]):
                        ptr = f"{metrics_path.name}:experiences[{exp_idx}].metrics[{m_idx}]"
                        raw_entries.append((ptr, elem))
    else:
        raise ValueError(f"Estrutura inválida em {metrics_path}: esperado objeto ou lista.")

    items: list[EvidenceItem] = []
    seen_ids: set[str] = set()
    for default_ptr, entry in raw_entries:
        if isinstance(entry, str) and entry.strip():
            term = entry.strip()
            base_id = f"metric:{_slugify_id_part(term)[:48]}"
            ev_id = base_id
            suffix_num = 2
            while ev_id in seen_ids:
                ev_id = f"{base_id}-{suffix_num}"
                suffix_num += 1
            seen_ids.add(ev_id)
            items.append(
                EvidenceItem(
                    id=ev_id,
                    term=term,
                    source_type="declared_metric",
                    pointer=default_ptr,
                    repo=None,
                    verified_import=False,
                )
            )
        elif isinstance(entry, dict):
            raw_term = entry.get("term") or entry.get("metric") or entry.get("value")
            if not isinstance(raw_term, str) or not raw_term.strip():
                continue
            term = raw_term.strip()
            explicit_id = entry.get("id")
            if isinstance(explicit_id, str) and explicit_id.strip():
                ev_id = explicit_id.strip()
            else:
                base_id = f"metric:{_slugify_id_part(term)[:48]}"
                ev_id = base_id
                suffix_num = 2
                while ev_id in seen_ids:
                    ev_id = f"{base_id}-{suffix_num}"
                    suffix_num += 1
            seen_ids.add(ev_id)
            pointer = (
                str(entry["pointer"]).strip()
                if isinstance(entry.get("pointer"), str) and str(entry["pointer"]).strip()
                else default_ptr
            )
            items.append(
                EvidenceItem(
                    id=ev_id,
                    term=term,
                    source_type="declared_metric",
                    pointer=pointer,
                    repo=None,
                    verified_import=False,
                )
            )
    return items


def build_evidence_graph_with_status(
    *,
    git_author: str,
    repos: Sequence[Path | str],
    business_metrics_path: Path | str | None = None,
    output_path: Path | str = DEFAULT_EVIDENCE_GRAPH_PATH,
    force: bool = False,
) -> EvidenceBuildResult:
    """Constrói ou reutiliza do cache `data/evidence_graph.json` retornando status do cache."""
    clean_author = git_author.strip()
    if not clean_author:
        raise ValueError("O parâmetro 'git_author' não pode ser vazio.")

    resolved_repos = [_expand_user_path(r).resolve() for r in repos]
    repos_head_sha: dict[str, str] = {}
    repos_urls: dict[str, str] = {}
    for repo_path in sorted(resolved_repos, key=lambda p: p.as_posix()):
        if not repo_path.is_dir():
            raise FileNotFoundError(f"Repositório configurado não encontrado: {repo_path}")
        repos_head_sha[repo_path.as_posix()] = _git_head_sha(repo_path)
        remote_url = _git_origin_url(repo_path)
        if remote_url:
            repos_urls[repo_path.name] = remote_url

    metrics_file: Path | None = None
    metrics_sha256: str | None = None
    if business_metrics_path is not None and str(business_metrics_path).strip():
        metrics_file = _expand_user_path(business_metrics_path).resolve()
        if not metrics_file.is_file():
            raise FileNotFoundError(
                f"Arquivo business_metrics_path não encontrado: {metrics_file}"
            )
        metrics_sha256 = hashlib.sha256(metrics_file.read_bytes()).hexdigest()

    resolved_output = _expand_user_path(output_path)
    if not force and resolved_output.is_file():
        try:
            cached = EvidenceGraph.model_validate_json(
                resolved_output.read_text(encoding="utf-8")
            )
            if (
                cached.repos_head_sha == repos_head_sha
                and cached.repos_urls == repos_urls
                and cached.metrics_sha256 == metrics_sha256
                and cached.git_author == clean_author
            ):
                return EvidenceBuildResult(
                    graph=cached,
                    output_path=resolved_output,
                    cache_hit=True,
                )
        except Exception:
            # Em caso de cache corrompido ou incompatível com o schema atual, reconstrói
            pass

    merged_items: dict[str, EvidenceItem] = {}
    for repo_path in sorted(resolved_repos, key=lambda p: p.as_posix()):
        for ev_id, item in _index_single_repo(repo_path, clean_author).items():
            merged_items[ev_id] = item

    if metrics_file is not None:
        for metric_item in _load_declared_metrics(metrics_file):
            if metric_item.id in merged_items:
                raise ValueError(
                    f"Colisão de ID de evidência entre código e métricas: {metric_item.id!r}"
                )
            merged_items[metric_item.id] = metric_item

    sorted_items = [merged_items[key] for key in sorted(merged_items)]
    graph = EvidenceGraph(
        repos_head_sha=repos_head_sha,
        repos_urls=repos_urls,
        metrics_sha256=metrics_sha256,
        git_author=clean_author,
        items=sorted_items,
    )

    resolved_output.parent.mkdir(parents=True, exist_ok=True)
    resolved_output.write_text(
        json.dumps(graph.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return EvidenceBuildResult(
        graph=graph,
        output_path=resolved_output,
        cache_hit=False,
    )


def build_evidence_graph(
    *,
    git_author: str,
    repos: Sequence[Path | str],
    business_metrics_path: Path | str | None = None,
    output_path: Path | str = DEFAULT_EVIDENCE_GRAPH_PATH,
    force: bool = False,
) -> EvidenceGraph:
    """Constrói (ou carrega do cache por SHA) e grava `data/evidence_graph.json`."""
    result = build_evidence_graph_with_status(
        git_author=git_author,
        repos=repos,
        business_metrics_path=business_metrics_path,
        output_path=output_path,
        force=force,
    )
    return result.graph
