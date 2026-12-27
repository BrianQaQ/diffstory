"""Safe subprocess Git runner for extracting diffs, commits, and file revisions."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from diffstory.git.parser import parse_unified_diff
from diffstory.models import DiffBundle


class GitError(RuntimeError):
    """Raised when a Git repository operation fails."""


def _validate_ref_token(ref: str) -> str:
    """Reject leading-dash tokens to prevent Git CLI option injection."""
    cleaned = ref.strip()
    if not cleaned:
        raise GitError("Git ref must not be empty.")
    if cleaned.startswith("-"):
        raise GitError(f"Invalid Git ref '{cleaned}': refs must not start with '-'.")
    if any(ch in cleaned for ch in ("\n", "\r", "\x00")):
        raise GitError("Invalid Git ref containing control characters.")
    return cleaned


class GitRunner:
    """Wrapper over the local `git` CLI using argument lists only (never shell=True)."""

    def __init__(self, repo_path: str | Path = ".") -> None:
        self.cwd = Path(repo_path).resolve()
        self.repo_root = self._discover_repo_root()
        self.repo_name = self.repo_root.name

    def _run(
        self,
        args: list[str],
        *,
        check: bool = True,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        run_cwd = cwd or getattr(self, "repo_root", self.cwd)
        try:
            proc = subprocess.run(
                ["git", "-c", "core.quotepath=false", *args],
                cwd=str(run_cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except FileNotFoundError as exc:
            raise GitError("`git` executable not found in PATH.") from exc

        if check and proc.returncode != 0:
            stderr = proc.stderr.strip() or proc.stdout.strip()
            raise GitError(f"git {' '.join(args)} failed (code {proc.returncode}): {stderr}")
        return proc

    def _safe_worktree_path(self, rel_path: str) -> Path | None:
        """Resolve a repo-relative path safely, blocking symlinks and path traversal outside repo_root."""
        candidate = self.repo_root / rel_path
        if candidate.is_symlink():
            return None
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            return None
        if not resolved.is_file() or not resolved.is_relative_to(self.repo_root):
            return None
        # Also reject any symlinked parent component inside the repo
        cur = candidate.parent
        while cur != self.repo_root and cur != cur.parent:
            if cur.is_symlink():
                return None
            cur = cur.parent
        return resolved

    @staticmethod
    def _format_diff_path(prefix: str, rel: str) -> str:
        """Quote synthetic diff paths when they contain spaces, quotes, or control characters."""
        full = f"{prefix}/{rel}"
        if any(ch in full for ch in (' ', '"', "\\", "\t")):
            escaped = full.replace("\\", "\\\\").replace('"', '\\"')
            return f'"{escaped}"'
        return full

    def _discover_repo_root(self) -> Path:
        proc = self._run(["rev-parse", "--show-toplevel"], cwd=self.cwd)
        return Path(proc.stdout.strip()).resolve()

    def ref_exists(self, ref: str) -> bool:
        proc = self._run(["rev-parse", "--verify", "--quiet", ref], check=False)
        return proc.returncode == 0

    def _resolve_oid(self, ref: str) -> str | None:
        proc = self._run(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], check=False)
        return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None

    def _single_commit_range(self, rev: str) -> tuple[str, str, str]:
        """Resolve a single commit revision into `(base_ref, head_ref, diff_range)`."""
        empty_tree = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
        parent = f"{rev}^"
        if self.ref_exists(parent):
            return parent, rev, f"{parent}..{rev}"
        return empty_tree, rev, f"{empty_tree}..{rev}"

    def _collect_untracked_diffs(self, max_files: int = 20, max_bytes: int = 100_000) -> str:
        """Build synthetic unified diffs for small non-ignored untracked working-tree files."""
        proc = self._run(["ls-files", "--others", "--exclude-standard"], check=False)
        if proc.returncode != 0 or not proc.stdout.strip():
            return ""
        chunks: list[str] = []
        for rel in [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()][:max_files]:
            safe_path = self._safe_worktree_path(rel)
            if safe_path is None:
                continue
            try:
                raw_bytes = safe_path.read_bytes()
            except OSError:
                continue
            if len(raw_bytes) > max_bytes or b"\x00" in raw_bytes[:4096]:
                continue
            text = raw_bytes.decode("utf-8", errors="replace")
            lines = text.splitlines()
            body = "\n".join(f"+{ln}" for ln in lines)
            hunk_hdr = f"@@ -0,0 +1,{len(lines)} @@\n" if lines else ""
            a_tok = self._format_diff_path("a", rel)
            b_tok = self._format_diff_path("b", rel)
            chunks.append(
                f"diff --git {a_tok} {b_tok}\n"
                f"new file mode 100644\n"
                f"--- /dev/null\n"
                f"+++ {b_tok}\n"
                f"{hunk_hdr}{body}\n"
            )
        return "\n".join(chunks)

    def current_branch(self) -> str:
        proc = self._run(["rev-parse", "--abbrev-ref", "HEAD"], check=False)
        return proc.stdout.strip() or "HEAD"

    def detect_base_branch(self, preferred: str = "main") -> str:
        """Pick the most sensible base branch when none is explicitly provided."""
        current = self.current_branch()
        head_oid = self._resolve_oid("HEAD")
        on_default_branch = current in (preferred, "main", "master")
        for candidate in (preferred, "main", "master", f"origin/{preferred}", "origin/main", "origin/master"):
            if candidate == current or not self.ref_exists(candidate):
                continue
            # On default branch, ignore remote tracking refs pointing at the exact same commit as HEAD
            if on_default_branch and head_oid and self._resolve_oid(candidate) == head_oid:
                continue
            return candidate
        # Fallback to parent commit if on main/master with history
        if self.ref_exists("HEAD~1"):
            return "HEAD~1"
        return "HEAD"

    def _collect_worktree_diff_vs_head(self) -> str:
        raw_diff = self._run(["diff", "--find-renames", "--unified=3", "HEAD"], check=False).stdout
        untracked = self._collect_untracked_diffs()
        if untracked:
            return f"{raw_diff}\n{untracked}" if raw_diff else untracked
        return raw_diff

    def collect_diff(
        self,
        *,
        diff_spec: str | None = None,
        commit: str | None = None,
        staged: bool = False,
        unstaged: bool = False,
        pr_number: int | None = None,
        preferred_base: str = "main",
        ignore_patterns: list[str] | None = None,
    ) -> DiffBundle:
        """Acquire a unified diff and commit metadata into a `DiffBundle`."""
        base_ref: str | None = None
        head_ref: str | None = None
        commits: list[str] = []
        raw_diff = ""
        resolved_spec = ""

        if pr_number is not None:
            raw_diff, resolved_spec, base_ref, head_ref, commits = self._collect_github_pr(pr_number)
        elif commit is not None:
            safe_commit = _validate_ref_token(commit)
            base_ref, head_ref, diff_range = self._single_commit_range(safe_commit)
            resolved_spec = f"{safe_commit}^..{safe_commit}"
            raw_diff = self._run(["diff", "--find-renames", "--unified=3", diff_range, "--"]).stdout
            commits = self._list_commits(base_ref, head_ref)
        elif staged:
            resolved_spec = "--staged"
            base_ref = "HEAD" if self.ref_exists("HEAD") else None
            head_ref = ":0"  # git index
            raw_diff = self._run(["diff", "--cached", "--find-renames", "--unified=3"]).stdout
        elif unstaged:
            resolved_spec = "--unstaged"
            base_ref = ":0"
            head_ref = "WORKTREE"
            raw_diff = self._run(["diff", "--find-renames", "--unified=3"]).stdout
            untracked = self._collect_untracked_diffs()
            if untracked:
                raw_diff = f"{raw_diff}\n{untracked}" if raw_diff else untracked
        else:
            if diff_spec:
                safe_spec = _validate_ref_token(diff_spec)
                resolved_spec = safe_spec
                if "..." in safe_spec:
                    left, right = safe_spec.split("...", 1)
                    left = _validate_ref_token(left)
                    right_ref = _validate_ref_token(right) if right.strip() else "HEAD"
                    base_ref = self._merge_base(left, right_ref)
                    head_ref = right_ref
                    raw_diff = self._run(["diff", "--find-renames", "--unified=3", safe_spec, "--"]).stdout
                elif ".." in safe_spec:
                    left, right = safe_spec.split("..", 1)
                    base_ref = _validate_ref_token(left)
                    head_ref = _validate_ref_token(right) if right.strip() else "HEAD"
                    raw_diff = self._run(["diff", "--find-renames", "--unified=3", safe_spec, "--"]).stdout
                else:
                    # If single ref resolves to HEAD itself (e.g. `diffstory HEAD`), inspect that commit
                    head_oid = self._resolve_oid("HEAD")
                    spec_oid = self._resolve_oid(safe_spec)
                    if head_oid and spec_oid and head_oid == spec_oid:
                        base_ref, head_ref, diff_range = self._single_commit_range(safe_spec)
                        resolved_spec = f"{safe_spec}^..{safe_spec}"
                        raw_diff = self._run(["diff", "--find-renames", "--unified=3", diff_range, "--"]).stdout
                    else:
                        base_ref = safe_spec
                        head_ref = "HEAD"
                        resolved_spec = f"{base_ref}..{head_ref}"
                        raw_diff = self._run(
                            ["diff", "--find-renames", "--unified=3", f"{base_ref}..{head_ref}", "--"]
                        ).stdout
                commits = self._list_commits(base_ref, head_ref)
            else:
                base = self.detect_base_branch(preferred_base)
                current = self.current_branch()
                on_default = current in (preferred_base, "main", "master")
                # On default branch (when not reviewing unpushed branch commits), prefer active worktree changes
                worktree_diff = self._collect_worktree_diff_vs_head() if (on_default or base in (current, "HEAD")) else ""
                if (base == current or base == "HEAD") or (on_default and base == "HEAD~1" and worktree_diff.strip()):
                    raw_diff = worktree_diff
                    resolved_spec = "HEAD..WORKTREE"
                    base_ref = "HEAD"
                    head_ref = "WORKTREE"
                else:
                    base_ref = self._merge_base(base, "HEAD")
                    head_ref = "HEAD"
                    resolved_spec = f"{base}..{current}"
                    raw_diff = self._run(
                        ["diff", "--find-renames", "--unified=3", f"{base_ref}..{head_ref}"]
                    ).stdout
                    commits = self._list_commits(base_ref, head_ref)
                    # If branch has 0 commits vs base yet, surface uncommitted working-tree edits automatically
                    if not raw_diff.strip():
                        wt_fallback = self._collect_worktree_diff_vs_head()
                        if wt_fallback.strip():
                            raw_diff = wt_fallback
                            resolved_spec = "HEAD..WORKTREE"
                            base_ref = "HEAD"
                            head_ref = "WORKTREE"
                            commits = []

        files = parse_unified_diff(raw_diff, ignore_patterns=ignore_patterns)
        return DiffBundle(
            repo_root=str(self.repo_root),
            repo_name=self.repo_name,
            diff_spec=resolved_spec,
            base_ref=base_ref,
            head_ref=head_ref,
            commits=commits,
            files=files,
        )

    def _merge_base(self, left: str, right: str) -> str:
        proc = self._run(["merge-base", left, right], check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
        return left

    def _list_commits(self, base_ref: str | None, head_ref: str | None) -> list[str]:
        if not base_ref or not head_ref or head_ref in ("WORKTREE", ":0"):
            return []
        proc = self._run(["log", "--oneline", "-n", "50", f"{base_ref}..{head_ref}"], check=False)
        if proc.returncode != 0:
            return []
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def _collect_github_pr(
        self, pr_number: int
    ) -> tuple[str, str, str | None, str | None, list[str]]:
        try:
            proc = subprocess.run(
                ["gh", "pr", "diff", str(pr_number)],
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except FileNotFoundError as exc:
            raise GitError(
                "`gh` (GitHub CLI) is required for `--pr`. Install it or pass a git ref range instead."
            ) from exc

        if proc.returncode != 0:
            raise GitError(f"gh pr diff {pr_number} failed: {proc.stderr.strip()}")

        base_ref: str | None = None
        head_ref: str | None = None
        commits: list[str] = [f"GitHub Pull Request #{pr_number}"]

        meta_proc = subprocess.run(
            ["gh", "pr", "view", str(pr_number), "--json", "baseRefOid,headRefOid,commits"],
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if meta_proc.returncode == 0 and meta_proc.stdout.strip():
            try:
                meta = json.loads(meta_proc.stdout)
                if isinstance(meta, dict):
                    cand_base = meta.get("baseRefOid")
                    cand_head = meta.get("headRefOid")
                    if isinstance(cand_base, str) and self.ref_exists(cand_base):
                        base_ref = cand_base
                    if isinstance(cand_head, str) and self.ref_exists(cand_head):
                        head_ref = cand_head
                    raw_commits = meta.get("commits")
                    if isinstance(raw_commits, list) and raw_commits:
                        extracted = [
                            str(c.get("messageHeadline", "")).strip()
                            for c in raw_commits
                            if isinstance(c, dict) and c.get("messageHeadline")
                        ]
                        if extracted:
                            commits = extracted[:50]
            except ValueError:
                pass

        return proc.stdout, f"PR #{pr_number}", base_ref, head_ref, commits

    def read_file_at_ref(self, ref: str | None, file_path: str) -> str | None:
        """Read UTF-8 text of `file_path` at `ref` (or working tree / index)."""
        if not ref:
            return None
        if ref == "WORKTREE":
            safe_path = self._safe_worktree_path(file_path)
            if safe_path is not None:
                return safe_path.read_text(encoding="utf-8", errors="replace")
            return None
        if ref == ":0":
            proc = self._run(["show", f":0:{file_path}"], check=False)
            return proc.stdout if proc.returncode == 0 else None

        proc = self._run(["show", f"{ref}:{file_path}"], check=False)
        return proc.stdout if proc.returncode == 0 else None

    def read_files_batch(
        self,
        ref: str | None,
        file_paths: list[str],
        *,
        max_bytes: int = 250_000,
    ) -> dict[str, str]:
        """Batch-read many file blobs via ONE `git cat-file --batch` call (avoids N+1 fork overhead)."""
        if not ref or not file_paths:
            return {}
        unique_paths = list(dict.fromkeys(file_paths))

        if ref == "WORKTREE":
            results: dict[str, str] = {}
            for rel in unique_paths:
                safe_path = self._safe_worktree_path(rel)
                if safe_path is None:
                    continue
                try:
                    if safe_path.stat().st_size > max_bytes:
                        continue
                    results[rel] = safe_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
            return results

        prefix = ":0" if ref == ":0" else ref
        specs = "\n".join(f"{prefix}:{p}" for p in unique_paths) + "\n"
        try:
            proc = subprocess.run(
                ["git", "cat-file", "--batch"],
                cwd=str(self.repo_root),
                input=specs.encode("utf-8"),
                capture_output=True,
                check=False,
            )
        except FileNotFoundError:
            return {}
        if proc.returncode != 0:
            return {}

        buf = proc.stdout
        pos = 0
        total = len(buf)
        results = {}
        for rel in unique_paths:
            if pos >= total:
                break
            nl = buf.find(b"\n", pos)
            if nl == -1:
                break
            header = buf[pos:nl].decode("utf-8", errors="replace")
            pos = nl + 1
            if header.endswith(" missing") or header.endswith(" ambiguous"):
                continue
            parts = header.rsplit(" ", 2)
            if len(parts) != 3:
                break
            obj_type, size_str = parts[1], parts[2]
            try:
                size = int(size_str)
            except ValueError:
                break
            blob_end = pos + size
            if blob_end > total:
                break
            if obj_type == "blob" and size <= max_bytes:
                results[rel] = buf[pos:blob_end].decode("utf-8", errors="replace")
            # Consume trailing LF separator after object contents
            pos = blob_end + 1 if blob_end < total and buf[blob_end : blob_end + 1] == b"\n" else blob_end
        return results

    def grep_files(self, ref: str | None, symbols: list[str]) -> set[str] | None:
        """Use C-speed `git grep -l -w -F` to pre-filter files mentioning any watched symbol.

        Returns a set of matching repo-relative file paths, or `None` if `git grep` is unavailable.
        """
        if not ref:
            return None
        clean_syms = [s for s in dict.fromkeys(symbols) if s and not s.startswith("-")]
        if not clean_syms:
            return set()
        args = ["grep", "-l", "-w", "-F", "-I"]
        for sym in clean_syms[:40]:
            args.extend(["-e", sym])
        if ref and ref not in ("WORKTREE", ":0"):
            args.append(ref)
        elif ref == ":0":
            args.append("--cached")
        args.append("--")

        proc = self._run(args, check=False)
        if proc.returncode == 1:
            return set()
        if proc.returncode != 0:
            return None

        prefix = f"{ref}:" if (ref and ref not in ("WORKTREE", ":0")) else ""
        matched: set[str] = set()
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if prefix and line.startswith(prefix):
                line = line[len(prefix) :]
            matched.add(line)
        return matched

    def list_repo_files(self, ref: str | None = None) -> list[str]:
        """List tracked files in the repository for lightweight reference scanning."""
        if ref and ref not in ("WORKTREE", ":0"):
            proc = self._run(["ls-tree", "-r", "--name-only", ref], check=False)
            if proc.returncode == 0:
                return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        proc = self._run(["ls-files"], check=False)
        if proc.returncode == 0:
            return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        return []

    def list_branches(self, limit: int = 80) -> list[str]:
        """List local and remote branches (current branch first) for GUI selectors."""
        current = self.current_branch()
        proc = self._run(
            ["for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", "refs/heads", "refs/remotes"],
            check=False,
        )
        branches: list[str] = []
        if current and current != "HEAD":
            branches.append(current)
        if proc.returncode == 0:
            for raw in proc.stdout.splitlines():
                name = raw.strip()
                if not name or name.endswith("/HEAD"):
                    continue
                if name not in branches:
                    branches.append(name)
                if len(branches) >= limit:
                    break
        return branches

    def list_recent_commits(self, limit: int = 20) -> list[dict[str, str]]:
        """List recent commits for single-commit GUI selection."""
        proc = self._run(
            ["log", f"-n{limit}", "--format=%H%x1f%h%x1f%s"],
            check=False,
        )
        if proc.returncode != 0:
            return []
        commits: list[dict[str, str]] = []
        for raw in proc.stdout.splitlines():
            parts = raw.split("\x1f", 2)
            if len(parts) == 3:
                commits.append({"sha": parts[0].strip(), "short": parts[1].strip(), "subject": parts[2].strip()})
        return commits

    def working_tree_status(self) -> dict[str, bool]:
        """Detect whether staged or unstaged/untracked changes exist."""
        staged_proc = self._run(["diff", "--cached", "--quiet"], check=False)
        unstaged_proc = self._run(["diff", "--quiet"], check=False)
        untracked_proc = self._run(["ls-files", "--others", "--exclude-standard"], check=False)
        has_untracked = bool(untracked_proc.returncode == 0 and untracked_proc.stdout.strip())
        return {
            "has_staged": staged_proc.returncode == 1,
            "has_unstaged": unstaged_proc.returncode == 1 or has_untracked,
        }
