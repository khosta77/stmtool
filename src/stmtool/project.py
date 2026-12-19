"""Project scaffolding and SDK-cache helpers used by the stmtool CLI."""

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from stmtool.i18n import t

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_CHIP_RE = re.compile(r"^STM32[A-Z0-9]{4}[A-Z]{2}$")
_DEFAULT_REPO = "https://github.com/khosta77/stm32-sdk.git"


def chip_family(chip: str) -> str:
    """Return the SDK family id for a chip name (STM32F407VG -> stm32f4)."""
    return f"stm32{chip[5:7].lower()}"


def _sdk_repo() -> str:
    """Return the SDK git URL to clone, overridable via ``STMTOOL_SDK_REPO``.

    stmtool ships without any SDK content; the SDK it manages lives in a
    separate repository (default: the upstream stm32-sdk). Mirrors
    ``_docker_image()`` so a fork or a local mirror can be pointed at.
    """
    return os.environ.get("STMTOOL_SDK_REPO", _DEFAULT_REPO)


_GITIGNORE = """\
build/
out/
*.o
*.d
*.elf
*.hex
*.bin
*.map
__pycache__/
.DS_Store
"""

_CLAUDE_IMPORT = "@AGENTS.md\n"

_DEFAULT_AGENTS = """\
# @PROJECT_NAME@

STM32 @STM32_CHIP@ project on stm32-sdk @SDK_VERSION@.

## Build and test

```bash
stmtool build
stmtool test
```
"""


_SDK_CACHE_DIR = Path.home() / ".stmtool" / "stm32-sdk"
_DEFAULT_SNAPSHOT_DIR = Path.home() / ".stmtool" / "snapshots"


@dataclass(frozen=True)
class SdkCheckout:
    """Resolved SDK checkout with its pinned commit and source label."""

    path: Path
    sha: str | None
    source: str


def _is_sdk_root(p: Path) -> bool:
    """Return ``True`` if ``p`` contains both ``sdk/`` and ``templates/``."""
    return (p / "sdk").is_dir() and (p / "templates").is_dir()


def _clone_sdk_cache() -> Path:
    """Clone the SDK repository into the user-level cache directory."""
    print(t("sdk_cloning"), file=sys.stderr)
    _SDK_CACHE_DIR.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["git", "clone", _sdk_repo(), str(_SDK_CACHE_DIR)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(t("sdk_not_found"))
    return _SDK_CACHE_DIR


def _checkout_version(repo_dir: Path, version: str) -> None:
    """Check out ``develop`` or a release tag in the cached SDK repository."""
    if version == "develop":
        subprocess.run(
            ["git", "-C", str(repo_dir), "fetch", "origin", "develop"],
            capture_output=True,
            check=False,
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "checkout", "develop"],
            capture_output=True,
            check=False,
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "pull", "--ff-only"],
            capture_output=True,
            check=False,
        )
    else:
        tag = f"v{version}"
        subprocess.run(
            ["git", "-C", str(repo_dir), "fetch", "origin", "tag", tag],
            capture_output=True,
            check=False,
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "checkout", tag],
            capture_output=True,
            check=False,
        )


def _git(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _ref_candidates(version: str) -> list[str]:
    if version == "develop":
        return ["develop", "refs/remotes/origin/develop", "HEAD"]
    return [f"v{version}", version, f"refs/tags/v{version}"]


def _resolve_local_ref(path: Path, version: str) -> str | None:
    if not (path / ".git").exists():
        if version == "develop":
            return None
        raise RuntimeError(
            f"SDK ref '{version}' cannot be resolved: {path} is not a git repository"
        )
    for ref in _ref_candidates(version):
        result = _git(["-C", str(path), "rev-parse", "--verify", f"{ref}^{{commit}}"])
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    raise RuntimeError(f"SDK ref '{version}' not found in {path}")


def _snapshot_root() -> Path:
    override = os.environ.get("STMTOOL_SNAPSHOT_DIR")
    if override:
        return Path(override)
    return _DEFAULT_SNAPSHOT_DIR


def _snapshot_for(cache: Path, sha: str) -> Path:
    snapshots = _snapshot_root()
    target = snapshots / sha
    if _is_sdk_root(target) and sdk_revision(target) == sha:
        return target
    snapshots.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.rmtree(target)
    result = _git(["-C", str(cache), "worktree", "add", "--detach", str(target), sha])
    if result.returncode != 0:
        raise RuntimeError(f"failed to create SDK snapshot {sha}: {result.stderr.strip()}")
    if not _is_sdk_root(target):
        raise RuntimeError(f"SDK snapshot {sha} is incomplete: {target}")
    actual = sdk_revision(target)
    if actual != sha:
        raise RuntimeError(f"SDK snapshot {target} is at {actual}, expected {sha}")
    return target


def _local_checkout(path: Path, version: str, source: str) -> SdkCheckout:
    if version != "develop":
        _resolve_local_ref(path, version)
    actual = sdk_revision(path)
    if actual is None:
        if version != "develop":
            raise RuntimeError(
                f"SDK ref '{version}' cannot be resolved: {path} is not a git repository"
            )
        return SdkCheckout(path=path, sha=None, source=source)
    return SdkCheckout(path=path, sha=actual, source=source)


def resolve_sdk_checkout(version: str = "develop") -> SdkCheckout:
    """Resolve ``version`` to a checkout whose ``sha`` matches its working tree.

    Priority: ``STMSDK_PATH`` (local checkout, kept as-is) wins over the
    cached SDK clone; a cache hit is pinned by SHA into a per-SHA snapshot
    directory so concurrent builds of different refs never share a checkout.
    Local checkouts are never switched: their actual ``HEAD`` is returned as
    ``sha`` so manifests record the revision that was really compiled.
    """
    env_path = os.environ.get("STMSDK_PATH")
    if env_path:
        p = Path(env_path)
        if _is_sdk_root(p):
            return _local_checkout(p, version, "STMSDK_PATH")

    current = Path(__file__).resolve()
    for parent in current.parents:
        if _is_sdk_root(parent):
            return _local_checkout(parent, version, "ancestor")

    cache = _SDK_CACHE_DIR
    if not _is_sdk_root(cache):
        cache = _clone_sdk_cache()
    sha = _resolve_local_ref(cache, version)
    if sha is None:
        sha = _resolve_local_ref(cache, "develop")
    if sha is None:
        raise RuntimeError(f"SDK ref '{version}' cannot be resolved in {cache}")
    snapshot = _snapshot_for(cache, sha)
    return SdkCheckout(path=snapshot, sha=sha, source="cache")


def resolve_sdk_root(version: str = "develop") -> Path:
    """Locate the SDK root via ``STMSDK_PATH``, project ancestors, or cache."""
    return resolve_sdk_checkout(version).path


def sdk_revision(path: Path) -> str | None:
    """Return the commit SHA of an SDK checkout, or ``None`` if not a repository."""
    if not (path / ".git").exists():
        return None
    result = _git(["-C", str(path), "rev-parse", "HEAD"])
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _load_json(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        return None
    return dict(data)


def load_chip_catalog(sdk_root: Path) -> list[str]:
    """Return supported chip ids from ``sdk/chips.json`` (empty for old SDKs)."""
    path = sdk_root / "sdk" / "chips.json"
    if not path.is_file():
        return []
    data = _load_json(path) or {}
    families = data.get("families")
    if not isinstance(families, dict):
        return []
    chips: list[str] = []
    for entry in families.values():
        if not isinstance(entry, dict) or not entry.get("supported"):
            continue
        listed = entry.get("chips", [])
        if isinstance(listed, list):
            chips.extend(str(chip) for chip in listed)
    return sorted(set(chips))


def load_board_catalog(sdk_root: Path) -> dict[str, dict[str, object]]:
    """Return board profiles from ``sdk/boards.json`` (empty for old SDKs)."""
    path = sdk_root / "sdk" / "boards.json"
    if not path.is_file():
        return {}
    data = _load_json(path) or {}
    boards = data.get("boards")
    if not isinstance(boards, dict):
        return {}
    result: dict[str, dict[str, object]] = {}
    for name, entry in boards.items():
        if isinstance(entry, dict):
            result[str(name)] = dict(entry)
    return result


def validate_chip_supported(sdk_root: Path, chip: str) -> None:
    """Reject a chip absent from the SDK catalog, if the SDK ships one."""
    catalog = load_chip_catalog(sdk_root)
    if catalog and chip.upper() not in catalog:
        raise ValueError(
            f"chip {chip.upper()} is not supported by SDK at {sdk_root} "
            f"(supported: {', '.join(catalog)})"
        )


def validate_sdk_compat(sdk_root: Path, *, needs_kconfig: bool = True) -> None:
    """Early compatibility check for the manifest/project model."""
    if needs_kconfig and not (sdk_root / "sdk" / "Kconfig").is_file():
        raise RuntimeError(
            f"SDK at {sdk_root} ships no Kconfig tree (sdk/Kconfig); need SDK >= v0.2.2"
        )


_FAMILY_DIRS = {"f4": "stm32f4", "g0": "stm32g0"}


@dataclass(frozen=True)
class _TemplateEntry:
    name: str
    description: str
    category: str
    family: str
    path: Path
    families: tuple[str, ...]
    dir_family: str | None


def _scan_templates(sdk_root: Path) -> list[_TemplateEntry]:
    templates_dir = sdk_root / "templates"
    entries: list[_TemplateEntry] = []
    for category_dir in sorted(templates_dir.iterdir()):
        if not category_dir.is_dir():
            continue
        dir_family = _FAMILY_DIRS.get(category_dir.name)
        for tpl_dir in sorted(category_dir.iterdir()):
            if not tpl_dir.is_dir():
                continue
            meta_path = tpl_dir / "template.toml"
            if not meta_path.exists():
                continue
            with open(meta_path, "rb") as f:
                meta = tomllib.load(f)
            tpl = meta.get("template", {})
            if not isinstance(tpl, dict):
                continue
            raw_families = tpl.get("families", [])
            families = (
                tuple(str(item) for item in raw_families) if isinstance(raw_families, list) else ()
            )
            if dir_family is not None:
                family = dir_family
            elif len(families) == 1 and families[0] != "*":
                family = families[0]
            else:
                family = "*"
            entries.append(
                _TemplateEntry(
                    name=str(tpl.get("name", "")),
                    description=str(tpl.get("description", "")),
                    category=str(tpl.get("category", "")),
                    family=family,
                    path=tpl_dir,
                    families=families,
                    dir_family=dir_family,
                )
            )
    return entries


def list_templates(sdk_root: Path) -> list[dict[str, str]]:
    """Enumerate all templates under ``sdk_root/templates`` with metadata."""
    return [
        {
            "name": entry.name,
            "description": entry.description,
            "category": entry.category,
            "family": entry.family,
        }
        for entry in _scan_templates(sdk_root)
    ]


def template_names(
    sdk_root: Path,
    incomplete: str = "",
    chip: str | None = None,
) -> list[str]:
    """Return matching template names, optionally filtered by chip family."""
    family: str | None = None
    if chip:
        normalized = chip.upper()
        if _CHIP_RE.match(normalized):
            family = chip_family(normalized)
    names: list[str] = []
    for entry in _scan_templates(sdk_root):
        if family is not None:
            if entry.dir_family is not None:
                if entry.dir_family != family:
                    continue
            elif entry.families and "*" not in entry.families and family not in entry.families:
                continue
        if entry.name and entry.name.startswith(incomplete) and entry.name not in names:
            names.append(entry.name)
    return names


def discover_template(sdk_root: Path, template_name: str, family: str | None = None) -> Path:
    """Resolve ``template_name`` to its directory under ``sdk_root/templates``."""
    entries = _scan_templates(sdk_root)
    has_family_dirs = any(entry.dir_family is not None for entry in entries)
    if family is not None and has_family_dirs:
        candidates = [entry for entry in entries if entry.dir_family == family]
        for entry in candidates:
            if entry.name == template_name:
                return entry.path
        others = sorted(
            {entry.dir_family or entry.family for entry in entries if entry.name == template_name}
        )
        available = ", ".join(sorted({entry.name for entry in candidates}))
        if others:
            raise RuntimeError(
                t(
                    "template_family_unavailable",
                    name=template_name,
                    family=family,
                    available=available,
                    other=", ".join(others),
                )
            )
        raise RuntimeError(t("template_not_found", name=template_name, available=available))

    available_names: list[str] = []
    for entry in entries:
        available_names.append(entry.name)
        if entry.name == template_name:
            return entry.path
    raise RuntimeError(
        t("template_not_found", name=template_name, available=", ".join(available_names))
    )


def _render_template(
    path: Path,
    *,
    name: str,
    chip: str,
    sdk_version: str,
) -> str:
    content = path.read_text()
    content = content.replace("@PROJECT_NAME@", name)
    content = content.replace("@STM32_CHIP@", chip)
    content = content.replace("@SDK_VERSION@", sdk_version)
    return content


def _instruction_template(tpl_dir: Path) -> Path | None:
    agents = tpl_dir / "AGENTS.md.template"
    if agents.is_file():
        return agents
    legacy = tpl_dir / "CLAUDE.md.template"
    if legacy.is_file():
        return legacy
    return None


def _write_instructions(
    target: Path,
    tpl_dir: Path,
    *,
    name: str,
    chip: str,
    sdk_version: str,
) -> None:
    source = _instruction_template(tpl_dir)
    if source is None:
        content = _DEFAULT_AGENTS.replace("@PROJECT_NAME@", name)
        content = content.replace("@STM32_CHIP@", chip)
        content = content.replace("@SDK_VERSION@", sdk_version)
    else:
        content = _render_template(source, name=name, chip=chip, sdk_version=sdk_version)
    (target / "AGENTS.md").write_text(content)
    (target / "CLAUDE.md").write_text(_CLAUDE_IMPORT)


def _copy_template(
    tpl_dir: Path,
    target: Path,
    *,
    name: str,
    chip: str,
    sdk_version: str,
) -> None:
    for item in sorted(tpl_dir.iterdir()):
        if item.name == "template.toml":
            continue
        if item.name in {"AGENTS.md.template", "CLAUDE.md.template"}:
            continue
        # The template defconfig becomes the project's .config (Kconfig is
        # the single source of truth for firmware content since SDK v0.2.2).
        if item.name == "defconfig":
            (target / ".config").write_text(item.read_text())
            continue

        if item.suffix == ".template":
            dest = target / item.stem
            dest.write_text(_render_template(item, name=name, chip=chip, sdk_version=sdk_version))
        elif item.name.endswith((".cpp", ".c", ".h")):
            shutil.copy2(item, target / "src" / item.name)
        elif item.is_dir():
            shutil.copytree(item, target / item.name)
        else:
            shutil.copy2(item, target / item.name)


def create_project(
    name: str,
    chip: str,
    template_name: str,
    *,
    with_claude: bool = False,
    sdk_version: str = "develop",
) -> Path:
    """Create a new STM32 project directory from a template under the cwd.

    ``with_claude`` is kept for compatibility; ``AGENTS.md`` and the
    ``CLAUDE.md`` import are always generated.
    """
    del with_claude
    sdk_root = resolve_sdk_root()

    chip = chip.upper()
    if not _CHIP_RE.match(chip):
        raise ValueError(t("invalid_chip", chip=chip))
    tpl_dir = discover_template(sdk_root, template_name, chip_family(chip))

    with open(tpl_dir / "template.toml", "rb") as f:
        meta = tomllib.load(f)
    families = meta.get("template", {}).get("families", [])
    if families and "*" not in families and chip_family(chip) not in families:
        raise ValueError(
            t(
                "template_family_mismatch",
                template=template_name,
                chip=chip,
                families=", ".join(families),
            )
        )

    target = Path.cwd() / name
    if target.exists():
        raise FileExistsError(t("project_exists", name=name))

    target.mkdir()
    (target / "src").mkdir()

    _copy_template(tpl_dir, target, name=name, chip=chip, sdk_version=sdk_version)
    _write_instructions(target, tpl_dir, name=name, chip=chip, sdk_version=sdk_version)

    (target / ".gitignore").write_text(_GITIGNORE)
    (target / "README.md").write_text(f"# {name}\n")

    subprocess.run(["git", "init"], cwd=target, capture_output=True, check=False)

    return target
