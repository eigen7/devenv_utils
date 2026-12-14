"""SetupWizardTool: orchestrates the generic, interactive first-time setup.

Projects subclass this to add project-specific steps (e.g. fetching data
files) and drive the steps from their own setup script. Every generic step is
a method here; project state that flows between steps (notably the chosen mount
directory) is held on the instance.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import ClassVar

import tomllib

from . import github_access, shared_mount
from .config import DEVENV_UTILS_REPO_URL, DevenvConfig
from .console import SetupException, print_green, print_red, print_rule, yes_no
from .docker_ops import (
    MIN_DOCKER_VERSION,
    build_image,
    docker_server_version,
    is_container_running,
    is_version_ok,
    major_version,
)
from .gateway_service import wizard_setup as gateway_wizard_setup
from .nvidia import setup_cdi, validate_nvidia_driver, validate_nvidia_installation
from .state import get_env_json, is_subpath, update_env_json
from .vscode_attach import (
    attach_config_is_current,
    vscode_attach_config_paths,
    write_vscode_attach_config,
)


class SetupWizardTool:
    def __init__(self, config: DevenvConfig):
        self.config = config
        self.mount_dir: Path | None = None

    # ---- Step: mount dir ------------------------------------------------

    def setup_mount_dir(self) -> Path:
        """Choose the mount dir and record it in .env.json as MOUNT_DIR.

        Returns, and keeps as self.mount_dir, the project's own data dir in
        it: the mount dir itself, or <root>/<name> for a shared_mount project.
        """
        c = self.config
        assert c.container_mount_path is not None, (
            f"{c.name} has no container_mount_path; skip the mount-dir step."
        )
        mount_dir = self._choose_shared_root() if c.shared_mount else self._choose_own_mount()
        update_env_json(c.env_json_path, {"MOUNT_DIR": str(mount_dir)})
        print_green(f"Mount dir: {mount_dir}")
        self.mount_dir = c.project_mount_dir(mount_dir)
        self.mount_dir.mkdir(exist_ok=True)
        return self.mount_dir

    def _choose_own_mount(self) -> Path:
        c = self.config
        print(f"{c.name} needs a persistent directory on the host that gets")
        print(f"bind-mounted into the Docker container at {c.container_mount_path}.")
        print("It holds data that must outlive any single container, and it MUST")
        print("live outside this repo.")
        print()
        default = get_env_json(c.env_json_path).get("MOUNT_DIR", str(c.default_mount_dir))
        return self._prompt_dir("Mount directory", default, _mkdir_problem)

    def _choose_shared_root(self) -> Path:
        """Choose the shared mount root, migrating a pre-shared MOUNT_DIR into it."""
        c = self.config
        recorded = get_env_json(c.env_json_path).get("MOUNT_DIR")
        old = _premigration_mount(recorded)
        print(f"{c.name} shares one persistent host directory -- the shared mount")
        print("root -- with its sibling projects. Every container of the family")
        print(f"bind-mounts it whole at {c.container_mount_path}, and each project keeps")
        print(f"its own data in a subdirectory named after it (here, {c.name}/), so")
        print("each can read what the others write. It MUST live outside this repo.")
        print()
        if old is not None:
            print_red(f"Your mount dir {old} predates the shared mount layout and must")
            print_red(f"be migrated: its contents move into <root>/{c.name}/.")
            print()
            self._require_container_stopped(old)
        default = recorded if old is None and recorded else str(c.default_mount_dir)
        root = self._prompt_dir(
            "Shared mount root", default, lambda target: _shared_root_problem(target, old)
        )
        if not shared_mount.is_current(root):
            shared_mount.init_root(root)
        if old is not None:
            self._migrate_mount(old, root)
        return root

    def _prompt_dir(self, label: str, default: str, problem) -> Path:
        """Prompt until the user names a directory outside the repo for which
        `problem(path)` returns None (else the reason it is unusable)."""
        while True:
            ans = input(f"{label} [{default}]: ").strip() or default
            target = Path(os.path.abspath(os.path.expanduser(ans)))
            if is_subpath(target, self.config.repo_root):
                print_red(f"{label} cannot live inside the repo ({self.config.repo_root}).")
                continue
            reason = problem(target)
            if reason is None:
                return target
            print_red(reason)

    def _require_container_stopped(self, old: Path):
        name = self.config.instance_name
        if is_container_running(name):
            raise SetupException(
                f"Container {name} is running with {old} mounted.",
                "Exit it (or `docker stop` it), then re-run the wizard to migrate.",
            )

    def _migrate_mount(self, old: Path, root: Path):
        """Move the pre-shared mount `old` whole into the project's dir under `root`."""
        c = self.config
        dest = c.project_mount_dir(root)
        if not yes_no(f"Move {old} to {dest}?"):
            raise SetupException("Mount migration declined; it is required to continue.")
        move = shared_mount.MountMove(
            host_old=str(old),
            host_new=str(dest),
            container_old=c.container_mount_path,
            container_new=str(c.project_mount_path),
        )
        git_dirs = [_git_common_dir(c.repo_root), dest / "devenv_utils" / ".git"]
        shared_mount.migrate_into(move, git_dirs)
        print_green(f"Migrated {old} -> {dest}")

    # ---- Step: git config -----------------------------------------------

    # Git hooks installed into the repo's shared hooks directory:
    # hook name -> ordered (devenv_utils script, extra args) entries, run in
    # sequence; a failing entry aborts the hook and skips the rest.
    # subtree_guard.py blocks direct edits to the read-only vendored subtrees;
    # prepush_guard.py keeps in-container pushes off origin's main;
    # rebase_guard.py refuses rebases that would replay subtree commits (see
    # each script's docstring).
    GIT_HOOKS: ClassVar[dict] = {
        "pre-push": [("prepush_guard.py", ' "$@"')],
        "pre-commit": [("subtree_guard.py", "")],
        "pre-rebase": [("rebase_guard.py", ' "$@"')],
    }

    # Hook names an earlier revision of the workflow installed; removed on
    # re-install so a migrated checkout stops invoking machinery that no
    # longer exists.
    LEGACY_HOOKS = ("post-commit", "post-merge", "post-checkout")

    def setup_git_config(self):
        """Install the GIT_HOOKS guards, clearing core.hooksPath so git uses
        the repo's default hooks directory, where they are written."""
        repo_root = self.config.repo_root
        subprocess.run(["git", "config", "--unset", "core.hooksPath"], cwd=repo_root, check=False)
        self._install_git_hooks(repo_root)
        print_green("Installed the workflow git hooks.")

    @classmethod
    def _install_git_hooks(cls, repo_root: Path, tools_dir: str = "subtrees/devenv_utils"):
        """Write each GIT_HOOKS entry into the repo's shared hooks directory.

        `tools_dir` locates the hook scripts relative to a checkout root: the
        vendored subtree in a consumer repo, "." in devenv_utils' own working
        clone. The hooks directory is shared by every worktree, and each hook
        resolves the script through its own worktree's checkout -- so a
        worktree whose vendored copy predates a given script must be
        tolerated: the hook no-ops when the script doesn't exist there.
        """
        hooks_dir = _git_common_dir(repo_root) / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        for name, entries in cls.GIT_HOOKS.items():
            lines = ["#!/bin/sh", 'top="$(git rev-parse --show-toplevel)"']
            for script, args in entries:
                lines.append(f'tool="$top/{tools_dir}/{script}"')
                lines.append(f'[ ! -x "$tool" ] || "$tool"{args} || exit $?')
            _write_hook(hooks_dir / name, "\n".join(lines) + "\n")
        for name in cls.LEGACY_HOOKS:
            (hooks_dir / name).unlink(missing_ok=True)

    # ---- Step: GitHub access -------------------------------------------

    def setup_github_access(self):
        """Provision the GitHub token the dev container uses to push feature
        branches and open PRs (see github_access.py). Optional -- skippable by
        users who only build and run. Quiet on re-runs while the stored token
        still authenticates."""
        github_access.wizard_setup(self.config)

    # ---- Step: devenv_utils working clone ------------------------------

    def setup_devenv_clone(self):
        """Ensure the devenv_utils working clone at <project mount>/devenv_utils.

        Consumers vendor devenv_utils as a read-only subtree; changes to it
        are authored in this clone and land through its own GitHub PRs (see
        SUBTREES.md). It lives under the mount so the container can reach it
        and in-progress work survives relaunches. Call after setup_mount_dir.
        """
        mount_dir = get_env_json(self.config.env_json_path).get("MOUNT_DIR")
        assert mount_dir, "setup_devenv_clone requires setup_mount_dir to have run."
        clone = self.config.project_mount_dir(mount_dir) / "devenv_utils"
        if clone.exists():
            print_green(f"devenv_utils working clone already present: {clone}")
            _trust_foreign_clone(clone)
        else:
            subprocess.run(["git", "clone", DEVENV_UTILS_REPO_URL, str(clone)], check=True)
        self._install_git_hooks(clone, tools_dir=".")

    # ---- Step: gateway service -----------------------------------------

    def setup_gateway_service(self):
        """Provision (or adopt) the machine-wide gateway (reverse-proxy) service
        container that routes each project's
        http://<project>-<service>.localhost dev URLs to its container ports.
        See GATEWAY.md.

        The published port is asked for only when this host has no gateway
        yet; `gateway_service.py reconfigure` changes it.
        """
        gateway_wizard_setup(self.config)

    # ---- Step: docker permissions --------------------------------------

    def validate_docker_permissions(self):
        print("Checking that you can run `docker` without sudo...")
        result = subprocess.run(
            ["docker", "ps"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            print_green("Docker is usable without sudo.")
            return

        if "permission denied" in result.stderr.lower():
            print_red("You can't run docker without sudo. Add yourself to the docker group:")
            print("    sudo usermod -aG docker $USER")
            print("Then log out and back in.")
        else:
            print_red("`docker ps` failed:")
            print(result.stderr)
        raise SetupException()

    def validate_docker_version(self):
        """Require a Docker daemon new enough to enable CDI by default.

        CDI grants the GPU to the container via the generated
        /etc/cdi/nvidia.yaml spec; Docker enables it by default only from
        MIN_DOCKER_VERSION onward. On older daemons CDI is off, so
        `--device nvidia.com/gpu=all` fails to resolve and GPU access breaks.
        """
        print(f"Checking Docker daemon version (need >= {MIN_DOCKER_VERSION})...")
        version = docker_server_version()
        if is_version_ok(version, MIN_DOCKER_VERSION):
            print_green(f"Docker daemon version {version} is new enough.")
            return
        print_red(
            f"Docker daemon version {version or 'unknown'} is too old; "
            f"need >= {MIN_DOCKER_VERSION}."
        )
        print("CDI (used to grant the GPU to the container) is enabled by default")
        print("only from Docker 28.3.0. Upgrade Docker Engine and re-run:")
        print("    https://docs.docker.com/engine/install/")
        raise SetupException()

    # ---- Step: VS Code attach config -----------------------------------

    def setup_vscode_attach_config(self):
        """Point VS Code's "Attach to Running Container" at the right remote user.

        Only the configs that would actually change are proposed: the wizard is
        re-run for all sorts of reasons, and a step that explains itself and asks
        for confirmation every time trains the reader to stop reading it.
        """
        c = self.config
        paths = vscode_attach_config_paths(c.instance_name)
        if not paths:
            print("No VS Code user-data directory found for any flavor")
            print("(Code / Code - Insiders / VSCodium). Skipping VS Code attach")
            print("config. If you install VS Code later, re-run this wizard, or")
            print("manually use 'Dev Containers: Open Named Container Configuration")
            print(f'File\' and set "remoteUser": "{c.remote_user}".')
            return

        stale = [
            p
            for p in paths
            if not attach_config_is_current(
                p, c.instance_name, c.remote_user, c.container_repo_path
            )
        ]
        if not stale:
            print_green(f"VS Code attach config already set up for {c.instance_name}.")
            return

        print("VS Code's 'Attach to Running Container' command does NOT read")
        print("this repo's .devcontainer/devcontainer.json. It reads a per-container")
        print("config under the VS Code user-data dir. Without it, vscode-server")
        print("runs as root inside the container.")
        print()
        print("Proposing to write/merge:")
        for p in stale:
            print(f"  {p}")
        print()
        if not yes_no(f"Configure VS Code attach to run as {c.remote_user}?"):
            print("Skipping VS Code attach config.")
            return

        for p in stale:
            try:
                status = write_vscode_attach_config(
                    p, c.instance_name, c.remote_user, c.container_repo_path
                )
            except RuntimeError as e:
                print_red(str(e))
                continue
            if status == "created":
                print_green(f"Wrote {p}")
            else:
                print_green(f"Updated {p} (merged in remoteUser/workspaceFolder/containerName)")

    # ---- Step: Claude trust --------------------------------------------

    def setup_claude_trust(self):
        """Pre-trust the container workspace paths in the host Claude config.

        The host ~/.claude.json is bind-mounted into the container, so writing
        trust here avoids an interactive trust prompt when Claude starts inside
        /workspace and /workspace/repo.
        """
        claude_config_path = Path.home() / ".claude.json"
        try:
            if claude_config_path.exists():
                raw = claude_config_path.read_text(encoding="utf-8").strip()
                cfg = json.loads(raw) if raw else {}
                if not isinstance(cfg, dict):
                    raise ValueError("top-level JSON must be an object")
            else:
                cfg = {}
        except (OSError, ValueError, json.JSONDecodeError) as e:
            print_red(f"Could not update {claude_config_path}: {e}")
            return

        projects = cfg.setdefault("projects", {})
        if not isinstance(projects, dict):
            print_red(f"Could not update {claude_config_path}: 'projects' is not an object")
            return

        changed = False
        for trusted_path in ("/workspace", "/workspace/repo"):
            project_cfg = projects.setdefault(trusted_path, {})
            if not isinstance(project_cfg, dict):
                project_cfg = {}
                projects[trusted_path] = project_cfg
            if project_cfg.get("hasTrustDialogAccepted") is not True:
                project_cfg["hasTrustDialogAccepted"] = True
                changed = True

        if not changed:
            print_green("Claude trust already configured for /workspace paths.")
            return

        try:
            claude_config_path.write_text(
                json.dumps(cfg, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except OSError as e:
            print_red(f"Could not write {claude_config_path}: {e}")
            return

        print_green("Configured Claude workspace trust for /workspace and /workspace/repo.")

    # ---- Step: codex auth store ----------------------------------------

    CODEX_STORE_EXPLANATION: ClassVar[str] = (
        'Codex\'s default credential store ("auto") prefers the OS keyring, so\n'
        "a host-side `codex login` leaves nothing in ~/.codex for docker_ops\n"
        "to mount into containers, and codex inside them asks to log in\n"
        'again. With cli_auth_credentials_store = "file" in\n'
        "~/.codex/config.toml, login writes ~/.codex/auth.json instead, and\n"
        "one host login authenticates every container. The tokens then live\n"
        "on disk rather than in the keyring, and the current keyring-held\n"
        "login must be redone (`codex login`)."
    )

    CODEX_SKIP_EXPLANATION: ClassVar[str] = (
        "Records CODEX_AUTH_STORE_DECLINED in .env.json so the wizard stops\n"
        "suggesting this. Delete that entry to be asked again."
    )

    def setup_codex_auth_store(self):
        """Steer an installed codex CLI toward file-based auth credentials.

        The ~/.codex convenience mount (docker_ops._convenience_mounts) only
        delivers credentials that exist as ~/.codex/auth.json; the keyring the
        default store prefers is invisible to containers. Detect the pitfall,
        offer the config fix, and remember a declined offer in .env.json.
        Detection is by `codex` on PATH — ~/.codex existing proves nothing,
        since the mount machinery creates it on every host.

        A snap-installed codex is warned about instead of configured: snap
        confinement gives it its own home, so neither the real
        ~/.codex/config.toml nor any host login it performs ever reaches the
        directory the containers mount.
        """
        codex_bin = shutil.which("codex")
        if codex_bin is None:
            return
        if codex_bin.startswith("/snap/"):
            print_red(f"Codex is installed as a snap ({codex_bin}).")
            print("Snap confinement keeps its config and credentials in its own")
            print("home (~/snap/...), which never reaches ~/.codex — so a host")
            print("`codex login` cannot authenticate devenv containers. Either")
            print("reinstall it unconfined (npm install -g @openai/codex) and")
            print("re-run this wizard, or log in inside any container instead:")
            print("    codex login --device-auth")
            return
        codex_home = Path.home() / ".codex"
        config_path = codex_home / "config.toml"
        if self._codex_uses_file_store(config_path):
            print_green("Codex is set to file-based auth credentials.")
            return
        if get_env_json(self.config.env_json_path).get("CODEX_AUTH_STORE_DECLINED"):
            return
        if yes_no(
            "Codex installation detected. Switch to file-based auth "
            "credentials (codex re-login required)?",
            explanation=self.CODEX_STORE_EXPLANATION,
        ):
            self._write_codex_file_store(config_path)
            print_green(f'Set cli_auth_credentials_store = "file" in {config_path}.')
            print("Run `codex login` on the host to write ~/.codex/auth.json.")
            return
        if yes_no(
            "Save this response to skip this suggestion on next run?",
            explanation=self.CODEX_SKIP_EXPLANATION,
        ):
            update_env_json(self.config.env_json_path, {"CODEX_AUTH_STORE_DECLINED": True})
            print(f"Saved. Edit {self.config.env_json_path} manually if you change your mind.")

    @staticmethod
    def _codex_uses_file_store(config_path: Path) -> bool:
        if not config_path.is_file():
            return False
        with config_path.open("rb") as f:
            settings = tomllib.load(f)
        return settings.get("cli_auth_credentials_store") == "file"

    @staticmethod
    def _write_codex_file_store(config_path: Path):
        """Set cli_auth_credentials_store = "file" in `config_path`, replacing
        an existing assignment or appending a commented one."""
        addition = (
            "# Store login credentials in ~/.codex/auth.json rather than the OS\n"
            "# keyring, so devenv containers (which bind-mount this dir and have\n"
            "# no keyring) share the host's login.\n"
            'cli_auth_credentials_store = "file"\n'
        )
        text = config_path.read_text() if config_path.is_file() else ""
        pattern = r"(?m)^\s*cli_auth_credentials_store\s*=.*$"
        if re.search(pattern, text):
            text = re.sub(pattern, 'cli_auth_credentials_store = "file"', text)
        else:
            if text:
                text = text.rstrip("\n") + "\n\n"
            text += addition
        config_path.parent.mkdir(exist_ok=True)
        config_path.write_text(text)

    # ---- Step: build image ---------------------------------------------

    def build_docker_image(self, context: os.PathLike | None = None):
        c = self.config
        build_image(c.image, context or c.docker_context, claude_code_version=c.claude_code_version)

    # ---- Step: NVIDIA --------------------------------------------------

    def validate_nvidia_driver(self):
        validate_nvidia_driver()

    def validate_nvidia_installation(self, image: str | None = None):
        validate_nvidia_installation(image or self.config.image)

    def setup_cdi(self):
        setup_cdi()

    # ---- Setup version --------------------------------------------------

    def rm_target_on_major_bump(self):
        """Remove the build output directory when setup_version's major has
        increased since the last recorded setup, discarding builds made against
        an incompatible contract. Reads the previously committed version, so call
        it before commit() writes the new one."""
        c = self.config
        stored = get_env_json(c.env_json_path).get("SETUP_VERSION")
        if major_version(c.setup_version) <= major_version(stored or ""):
            return
        if c.target_dir.exists():
            print(
                f"Setup version major increased ({stored or 'none'} -> "
                f"{c.setup_version}); removing {c.target_dir} to invalidate "
                f"existing builds."
            )
            shutil.rmtree(c.target_dir)

    def commit(self):
        """Stamp setup_version into .env.json, recording a completed setup.

        Call last, after every step has succeeded: entrypoints can gate on this
        stamp, and rm_target_on_major_bump() compares against it on the next run."""
        update_env_json(self.config.env_json_path, {"SETUP_VERSION": self.config.setup_version})

    # ---- Convenience ----------------------------------------------------

    def rule(self):
        print_rule()


def _git_common_dir(repo_root: Path) -> Path:
    """The git dir shared by every worktree of the repo at `repo_root`."""
    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise SetupException(
            f"git could not read the repo at {repo_root}:\n{result.stderr.strip()}"
        )
    return Path(result.stdout.strip())


def _trust_foreign_clone(clone: Path):
    """Let git open `clone` when another user created it.

    The working clone lives in the project mount, which several users of one
    host can share (a group-writable directory). Whoever ran the wizard first
    owns the clone, and git refuses every other user's commands there
    ("dubious ownership") until the path is listed in their global
    safe.directory. Adds that entry, once, for this path only.
    """
    if clone.stat().st_uid == os.getuid():
        return
    listed = subprocess.run(
        ["git", "config", "--global", "--get-all", "safe.directory"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.splitlines()
    if str(clone) in listed or "*" in listed:
        return
    subprocess.run(["git", "config", "--global", "--add", "safe.directory", str(clone)], check=True)
    print_green(f"{clone} is owned by another user; added it to git's global safe.directory.")


def _write_hook(hook: Path, content: str):
    """Write an executable hook, leaving it alone if it already matches.

    The file is written beside the hook and renamed over it, so a hook another
    user installed is replaced through the (group-writable) hooks directory
    even when the file itself isn't writable to us. Group-writable, so the
    next group member to run the wizard can do the same in place.
    """
    if hook.is_file() and os.access(hook, os.X_OK) and hook.read_text() == content:
        return
    tmp = hook.with_name(f".{hook.name}.{os.getpid()}.tmp")
    tmp.write_text(content)
    tmp.chmod(0o775)
    os.replace(tmp, hook)


def _mkdir_problem(target: Path) -> str | None:
    """Create `target`, returning why that failed (None on success)."""
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return f"Could not create {target}: {e}"
    return None


def _premigration_mount(recorded: str | None) -> Path | None:
    """The recorded MOUNT_DIR if it is a pre-shared mount needing migration,
    else None (no mount recorded, nothing on disk, or already a shared root)."""
    if not recorded or not Path(recorded).is_dir():
        return None
    version = shared_mount.read_version(Path(recorded))
    if version == shared_mount.SHARED_MOUNT_VERSION:
        return None
    if version is not None:
        raise SetupException(
            f"{recorded} is a shared mount at layout version {version}; this wizard "
            f"knows only version {shared_mount.SHARED_MOUNT_VERSION}."
        )
    return Path(recorded)


def _shared_root_problem(target: Path, old: Path | None) -> str | None:
    """Why `target` can't be the shared root, given the mount `old` being
    migrated into it (if any); None if it can."""
    if old is not None and is_subpath(target, old):
        return f"The shared mount root cannot live inside {old}, the mount being migrated."
    return shared_mount.root_problem(target)


def check_setup_version(config: DevenvConfig) -> None:
    """Exit with guidance to re-run the setup wizard when .env.json's stamp is
    missing or older than config.setup_version.

    Entrypoints call this before doing any real work, so a checkout whose setup
    predates a contract change fails fast with a clear instruction instead of a
    confusing downstream error. SetupWizardTool.commit() writes the stamp this
    reads.
    """
    required = config.setup_version
    stored = get_env_json(config.env_json_path).get("SETUP_VERSION")
    if is_version_ok(stored or "", required):
        return
    reason = (
        "No completed setup was found"
        if not stored
        else f"The recorded setup version {stored} is older than the required {required}"
    )
    print(
        f"\n{'*' * 78}\n"
        f"{reason}.\n"
        f"Please (re-)run the setup wizard on the host, then try again:\n"
        f"    ./setup_wizard.py\n"
        f"{'*' * 78}",
        file=sys.stderr,
    )
    sys.exit(1)
