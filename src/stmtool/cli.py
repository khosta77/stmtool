"""Top-level Typer application that wires together the ``stmtool`` CLI commands."""

import os
import re
import subprocess
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from stmtool import __version__
from stmtool import sdk as sdk_module
from stmtool.artifacts import (
    ArtifactError,
    SdkIdentity,
    docker_prefix,
    resolve_flash_image,
    resolve_legacy_bin,
)
from stmtool.builder import (
    BuildMode,
    BuildOptions,
    BuildPlan,
    SelectionOptions,
    plan_build,
    run_build,
)
from stmtool.completions import complete_chip, complete_flash_tool, complete_template
from stmtool.config import (
    ManifestError,
    Selection,
    load_config,
    merged_config_text,
    saved_config_path,
    select_target,
)
from stmtool.i18n import t
from stmtool.kconfig import run_menuconfig
from stmtool.mcp import McpServer
from stmtool.project import (
    create_project,
    list_templates,
    resolve_sdk_root,
    sdk_revision,
    validate_chip_supported,
)
from stmtool.qemu import QemuError, QemuRunOptions, QemuSdk, QemuSelection, run_qemu

app = typer.Typer(name="stmtool", help=t("app_help"), no_args_is_help=True)
project_app = typer.Typer(help=t("project_help"))
app.add_typer(project_app, name="project")

sdk_app = typer.Typer(help=t("sdk_help"))
app.add_typer(sdk_app, name="sdk")

mcp_app = typer.Typer(help="Local MCP server")
app.add_typer(mcp_app, name="mcp")

console = Console()

DEFAULT_DOCKER_IMAGE = "ghcr.io/khosta77/stm32-sdk-build:latest"


def _docker_image() -> str:
    """Return the SDK build image, overridable via ``STMTOOL_DOCKER_IMAGE`` (CI/tests)."""
    return os.environ.get("STMTOOL_DOCKER_IMAGE", DEFAULT_DOCKER_IMAGE)


MIN_ARM_GCC_MAJOR = 14


def _parse_gcc_major(version_line: str) -> int | None:
    """Extract the GCC major version from a ``gcc --version`` first line."""
    match = re.search(r"\b(\d+)\.\d+\.\d+\b", version_line)
    return int(match.group(1)) if match else None


@project_app.command("create", help=t("project_create_help"))
def project_create(
    name: str = typer.Argument(..., help=t("project_name_help")),
    chip: str = typer.Option(..., "--chip", help=t("chip_help"), autocompletion=complete_chip),
    template: str = typer.Option(
        "blink", "--template", help=t("template_help"), autocompletion=complete_template
    ),
    with_claude: bool = typer.Option(False, "--with-claude", help=t("create_claude_help")),
) -> None:
    """Generate a new STM32 project directory from a template."""
    try:
        validate_chip_supported(resolve_sdk_root(), chip)
        with console.status(t("initializing_git")):
            path = create_project(name, chip, template, with_claude=with_claude)
        console.print(f"[bold green]{t('project_created', name=name, path=str(path))}[/bold green]")
        if with_claude:
            if (path / "CLAUDE.md").exists():
                console.print(f"[green]{t('create_claude_added')}[/green]")
            else:
                console.print(f"[yellow]{t('create_claude_missing', template=template)}[/yellow]")
    except (RuntimeError, ValueError, FileExistsError) as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e


@project_app.command("templates", help="Show available project templates")
def project_templates() -> None:
    """Print a table of all templates available in the SDK."""
    try:
        sdk_root = resolve_sdk_root()
    except RuntimeError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e

    templates = list_templates(sdk_root)
    if not templates:
        console.print("[yellow]No templates found[/yellow]")
        raise typer.Exit(code=1)

    table = Table(title="Available templates")
    table.add_column("Name", style="bold")
    table.add_column("Category")
    table.add_column("Description")

    for tpl in templates:
        table.add_row(tpl["name"], tpl["category"], tpl["description"])

    console.print(table)


def _parse_extra_args(args: list[str]) -> tuple[str | None, str | None, Path | None]:
    project: str | None = None
    app_name: str | None = None
    config: Path | None = None
    index = 0
    while index < len(args):
        token = args[index]
        key, _, inline = token.partition("=")
        if key not in ("--project", "--app", "--config"):
            raise ManifestError(f"unexpected option: {token}")
        if inline:
            value = inline
            index += 1
        else:
            if index + 1 >= len(args):
                raise ManifestError(f"option {key} requires a value")
            value = args[index + 1]
            index += 2
        if key == "--project":
            project = value
        elif key == "--app":
            app_name = value
        else:
            config = Path(value)
    return project, app_name, config


def _preliminary_selection(
    project: str | None, app_name: str | None, chip: str | None
) -> Selection | None:
    try:
        return select_target(Path.cwd(), project_name=project, app_name=app_name)
    except ManifestError:
        if chip is None:
            raise
        return None


def _print_plan_header(plan: BuildPlan) -> None:
    if plan.legacy:
        msg = t(
            "building",
            chip=plan.chip,
            build_type=plan.build_type,
            mode=t("mode_docker"),
        )
        console.print(f"[bold green]{msg}[/bold green]")
        return
    sel = plan.selection
    prefix = f"{sel.group_project}/" if sel is not None and sel.group is not None else ""
    app_label = sel.app_name if sel is not None and sel.app_name else ""
    msg = f"Building {prefix}{app_label} ({plan.chip}, {plan.build_type}) in Docker..."
    console.print(f"[bold green]{msg}[/bold green]")


def _execute_build(options: BuildOptions, sdk_root: Path) -> int:
    sdk = SdkIdentity(
        root=sdk_root,
        version=options.sdk_version,
        sha=sdk_revision(sdk_root),
        docker_image=_docker_image(),
    )
    plan = plan_build(Path.cwd(), options, sdk)
    if options.mode.verbose:
        for source in plan.config_sources:
            console.print(f"[dim]config source: {source}[/dim]")
    _print_plan_header(plan)
    code = run_build(plan, _docker_image())
    if code == 0 and plan.publish_dir is not None:
        console.print(f"[green]Published firmware to {plan.publish_dir}[/green]")
    return code


@app.command(
    help=t("build_help"),
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def build(
    ctx: typer.Context,
    release: bool = typer.Option(False, "--release", help=t("build_release")),
    verbose: bool = typer.Option(False, "--verbose", "-v", help=t("build_verbose")),
    chip: str = typer.Option(None, "--chip", help=t("build_chip"), autocompletion=complete_chip),
    clean: bool = typer.Option(False, "--clean", help=t("build_clean")),
) -> None:
    """Configure and build one project/app inside the SDK Docker image."""
    try:
        project, app_name, config = _parse_extra_args(list(ctx.args))
        selection = _preliminary_selection(project, app_name, chip)
    except ManifestError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    sdk_version = selection.project.sdk_version if selection is not None else "develop"
    try:
        sdk_root = resolve_sdk_root(version=sdk_version)
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    options = BuildOptions(
        selection=SelectionOptions(project=project, app=app_name, explicit_config=config),
        mode=BuildMode(
            chip_override=chip,
            build_type="Release" if release else "Debug",
            verbose=verbose,
            clean=clean,
        ),
        sdk_version=sdk_version,
    )
    try:
        code = _execute_build(options, sdk_root)
    except (ManifestError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    raise typer.Exit(code=code)


def _show_resolved_config(rendered: str, layers: list[Path]) -> None:
    for source in layers:
        print(f"# source: {source}")
    print(rendered, end="")


def _open_menuconfig(selection: Selection, chip: str | None, rendered: str) -> int:
    try:
        sdk_root = resolve_sdk_root(version=selection.project.sdk_version)
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    target_chip = chip or selection.project.chip
    dotconfig = saved_config_path(selection)
    try:
        cached_values = dotconfig.read_text() if dotconfig.is_file() else rendered
        dotconfig.parent.mkdir(parents=True, exist_ok=True)
        dotconfig.write_text(cached_values)
        return run_menuconfig(sdk_root, target_chip, selection.project_root, dotconfig=dotconfig)
    except (RuntimeError, OSError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc


@app.command(name="config", help=t("config_help"))
def config_cmd(
    chip: str = typer.Option(None, "--chip", help=t("build_chip"), autocompletion=complete_chip),
    project: str = typer.Option(None, "--project", help="Project name inside a group"),
    app_name: str = typer.Option(None, "--app", help="Application name inside a project"),
    config: Path = typer.Option(None, "--config", help="Explicit final .config file"),
    show: bool = typer.Option(False, "--show", help="Print resolved config with sources"),
) -> None:
    """Open Kconfig menuconfig for the selected app or show resolved config."""
    try:
        selection = select_target(Path.cwd(), project_name=project, app_name=app_name)
        rendered, layers = merged_config_text(selection, config)
    except ManifestError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    if show:
        _show_resolved_config(rendered, layers)
        raise typer.Exit(code=0)
    rc = _open_menuconfig(selection, chip, rendered)
    if rc != 0:
        console.print(f"[red]{t('config_failed')}[/red]")
    raise typer.Exit(code=rc)


@app.command(name="qemu", help="Build and run the selected app under a QEMU profile")
def qemu_cmd(
    project: str = typer.Option(None, "--project", help="Project name inside a group"),
    app_name: str = typer.Option(None, "--app", help="Application name inside a project"),
    model: str = typer.Option(None, "--model", "--profile", help="QEMU profile name"),
    no_build: bool = typer.Option(False, "--no-build", help="Reuse a published QEMU ELF"),
) -> None:
    """Build the app for its QEMU profile, publish it and run the scenario."""
    try:
        selection = select_target(Path.cwd(), project_name=project, app_name=app_name)
    except ManifestError as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(code=3) from exc
    try:
        sdk_root = resolve_sdk_root(version=selection.project.sdk_version)
    except RuntimeError as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(code=3) from exc
    options = QemuRunOptions(
        sdk=QemuSdk(
            root=sdk_root,
            version=selection.project.sdk_version,
            sha=sdk_revision(sdk_root),
            docker_image=_docker_image(),
        ),
        selection=QemuSelection(project=project, app_name=app_name, model=model),
        no_build=no_build,
    )
    try:
        result = run_qemu(Path.cwd(), options)
    except (QemuError, ManifestError) as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(code=3) from exc
    color = "green" if result.status == "pass" else "red"
    console.print(f"[{color}]QEMU {result.status}: {result.result_json}[/{color}]")
    raise typer.Exit(code={"pass": 0, "fail": 1, "timeout": 2}.get(result.status, 3))


@app.command(name="test", help=t("test_help"))
def run_host_tests(
    verbose: bool = typer.Option(False, "--verbose", "-v", help=t("build_verbose")),
) -> None:
    """Build and run the SDK host unit tests (tests/host) inside the Docker image."""
    try:
        sdk_root = resolve_sdk_root()
    except RuntimeError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e

    verbose_flag = "--verbose" if verbose else ""
    cmake_cmd = (
        "cmake -G Ninja -S /sdk-repo/tests/host -B /workspace/out/host "
        f"&& cmake --build /workspace/out/host {verbose_flag} "
        "&& ctest --test-dir /workspace/out/host --output-on-failure"
    )
    docker_cmd = docker_prefix(Path.cwd(), sdk_root, _docker_image())
    docker_cmd.extend(["bash", "-c", cmake_cmd])
    console.print(f"[bold green]{t('testing_msg')}[/bold green]")
    result = subprocess.run(docker_cmd, check=False)
    raise typer.Exit(code=result.returncode)


@app.command(help=t("flash_help"))
def flash(
    tool: str = typer.Option(
        None, "--tool", help=t("flash_tool"), autocompletion=complete_flash_tool
    ),
    verify: bool = typer.Option(False, "--verify", help=t("flash_verify")),
    erase: bool = typer.Option(False, "--erase", help=t("flash_erase")),
    project: str = typer.Option(None, "--project", help="Project name inside a group"),
    app_name: str = typer.Option(None, "--app", help="Application name inside a project"),
) -> None:
    """Flash the selected project/app firmware or the legacy ``out/*.bin``."""
    config: dict[str, object] = {}
    config_path = Path("stmproject.toml")
    if config_path.exists():
        config = load_config(config_path)

    try:
        selection = select_target(Path.cwd(), project_name=project, app_name=app_name)
    except ManifestError as exc:
        if project is not None or app_name is not None:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1) from exc
        selection = None

    if selection is None or selection.legacy:
        flash_section = config.get("flash")
        configured_tool = (
            flash_section.get("tool", "stlink") if isinstance(flash_section, dict) else "stlink"
        )
        flash_tool = tool or configured_tool
        try:
            image = resolve_legacy_bin(Path.cwd())
        except ArtifactError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1) from exc
    else:
        flash_tool = tool or selection.project.flash_tool
        try:
            image = resolve_flash_image(selection.root, selection)
        except ArtifactError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1) from exc

    if flash_tool != "stlink":
        console.print(f"[yellow]{t('not_implemented')}[/yellow]")
        raise typer.Exit(code=1)

    cmd = ["st-flash"]
    if erase:
        subprocess.run(["st-flash", "erase"], check=False)
    cmd.extend(["--reset", "write", str(image.bin_path), image.address])
    if verify:
        console.print(f"[dim]{t('flash_verify_implicit')}[/dim]")
    console.print(f"[bold green]{t('flashing', name=image.bin_path.name)}[/bold green]")
    result = subprocess.run(cmd, check=False)
    raise typer.Exit(code=result.returncode)


@mcp_app.command("serve")
def mcp_serve(
    root: Path = typer.Option(Path.cwd(), "--root", help="Project or group root"),
    allow_write: bool = typer.Option(False, "--allow-write", help="Enable build/flash tools"),
) -> None:
    """Serve MCP over stdio; stdout carries protocol messages only."""
    try:
        server = McpServer(root=Path(root), allow_write=allow_write)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise typer.Exit(code=1) from exc
    raise typer.Exit(code=server.serve(sys.stdin, sys.stdout))


@sdk_app.command("update", help=t("sdk_update_help"))
def sdk_update(
    target: str = typer.Option(None, "--version", help=t("sdk_update_version_help")),
) -> None:
    """Update the cached SDK to a release tag or ``develop``."""
    target_version = target or sdk_module.project_sdk_version() or "develop"
    try:
        with console.status(t("sdk_updating", version=target_version)):
            sdk_root = sdk_module.update_cache(target_version)
    except RuntimeError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e
    console.print(
        f"[bold green]{t('sdk_updated', version=target_version, path=str(sdk_root))}[/bold green]"
    )


@sdk_app.command("list-versions", help=t("sdk_list_versions_help"))
def sdk_list_versions() -> None:
    """Print every release tag known to the cached SDK repository."""
    versions = sdk_module.list_versions()
    if not versions:
        console.print(f"[yellow]{t('sdk_no_tags_found')}[/yellow]")
        raise typer.Exit(code=1)
    current = sdk_module.current_version()
    for v in versions:
        marker = " *" if current and (current == v or current.startswith(v + "-")) else ""
        print(f"{v}{marker}")


@sdk_app.command("path", help=t("sdk_path_help"))
def sdk_path_cmd() -> None:
    """Print the resolved SDK root path."""
    try:
        print(sdk_module.resolve_path())
    except RuntimeError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e


@app.command(help=t("doctor_help"))
def doctor() -> None:
    """Probe the host environment for required build/flash tools."""
    table = Table(title="stmtool doctor")
    table.add_column("Component", style="bold")
    table.add_column("Status")
    table.add_column("Details")

    checks = [
        ("Docker", ["docker", "--version"]),
        ("arm-none-eabi-gcc", ["arm-none-eabi-gcc", "--version"]),
        ("CMake", ["cmake", "--version"]),
        ("st-flash", ["st-flash", "--version"]),
    ]

    for name, cmd in checks:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
            version_line = (
                result.stdout.split("\n")[0].strip()
                if result.returncode == 0
                else result.stderr.split("\n")[0].strip()
            )
            if result.returncode != 0:
                table.add_row(name, "[red]ERROR[/red]", version_line)
            elif name == "arm-none-eabi-gcc":
                major = _parse_gcc_major(version_line)
                if major is not None and major < MIN_ARM_GCC_MAJOR:
                    table.add_row(
                        name,
                        "[red]ERROR[/red]",
                        f"{version_line} (need GCC >= {MIN_ARM_GCC_MAJOR} for C++20 modules)",
                    )
                else:
                    table.add_row(name, "[green]OK[/green]", version_line)
            else:
                table.add_row(name, "[green]OK[/green]", version_line)
        except FileNotFoundError:
            table.add_row(name, "[red]NOT FOUND[/red]", f"Install {name}")
        except subprocess.TimeoutExpired:
            table.add_row(name, "[yellow]TIMEOUT[/yellow]", "")

    image = _docker_image()
    try:
        inspect = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if inspect.returncode == 0:
            table.add_row("SDK image", "[green]OK[/green]", image)
        else:
            table.add_row(
                "SDK image", "[yellow]MISSING[/yellow]", f"pulled on first build: {image}"
            )
    except FileNotFoundError:
        table.add_row("SDK image", "[red]NOT FOUND[/red]", "Install Docker")
    except subprocess.TimeoutExpired:
        table.add_row("SDK image", "[yellow]TIMEOUT[/yellow]", "")

    console.print(table)


@app.command(help=t("completion_help"))
def completion(
    shell: str = typer.Argument("zsh", help=t("completion_shell_help")),
) -> None:
    """Print the shell completion script for ``bash``, ``zsh``, or ``fish``."""
    env = os.environ.copy()
    env["_STMTOOL_COMPLETE"] = f"source_{shell}"
    result = subprocess.run(
        ["stmtool"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0 and result.stdout.strip():
        console.print(f"[dim]# {t('completion_hint')}[/dim]")
        print(result.stdout)
    else:
        console.print(f"[red]{result.stdout or result.stderr}[/red]")
        raise typer.Exit(code=1)


@app.command(help=t("version_help"))
def show_version() -> None:
    """Print the installed stmtool version."""
    console.print(f"stmtool {__version__}")


if __name__ == "__main__":
    app()
