import argparse
import sys
from pathlib import Path
from typing import Any, cast

from deb2repo_client.config import get_client
from deb2repo_client.core import APIError, RepoClient
from deb2repo_client.exceptions import AmbiguousRepoError, RepoNotFoundError
from deb2repo_client.utils import confirm_action, print_success


def _format_cell(value: str, width: int, full: bool) -> str:
    if full or len(value) <= width:
        return value
    return f"{value[: width - 1]}..."


def _format_row(row: tuple[str, ...], output_format: str, widths: list[int]) -> str:
    package, last_tag, distro, source = row

    match output_format:
        case "table":
            return "  ".join(value.ljust(width) for value, width in zip(row, widths, strict=True))
        case "tsv":
            return f"{package}\t{last_tag}\t{distro}\t{source}"
        case "urls":
            return source
        case "csv":
            return f'"{package}","{last_tag}","{distro}","{source}"'
        case _:
            raise ValueError(f"Unknown output format: {output_format}")


def cmd_add(args: argparse.Namespace) -> None:
    client = get_client()
    try:
        result: dict[str, Any] = client.add_repo(args.url, args.distro, args.package)
        result_data = cast(dict[str, Any], result.get("data", {}))

        owner = result_data.get("owner")
        repo = result_data.get("repo_name")

        stderr_msg = f"Success: Added {owner}/{repo} to the build queue for '{args.distro}'"
        stdout_msg = str(args.url)

        # Print the added url to stdout for scripting
        print_success(args, stderr_msg, stdout_msg)

    except (ValueError, APIError) as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)


def cmd_remove(args: argparse.Namespace) -> None:
    client = get_client()
    try:
        try:
            repo, is_partial = client.resolve_repo(
                args.name,
                getattr(args, "distro", None),
                getattr(args, "host", None),
            )

            if is_partial:
                full_name = f"{repo.get('host')}/{repo.get('owner')}/{repo.get('repo_name')}"

                if args.no_confirm:
                    print(
                        f"Notice: Using partial match '{full_name}' (--no-prompt passed).",
                        file=sys.stderr,
                    )
                else:
                    if not confirm_action(
                        f"Exact match for '{args.name}' not found. Did you mean '{full_name}'?"
                    ):
                        print("Operation aborted", file=sys.stderr)
                        sys.exit(1)

            repo_id = cast(int, repo.get("id"))
            result: dict[str, Any] = client.remove_repo(int(repo_id))
            result_data = cast(dict[str, Any], result.get("data", {}))

            host = result_data.get("host")
            owner = result_data.get("owner")
            repo = result_data.get("repo_name")
            removed_count = result_data.get("removed_files_count", 0)

            stderr_msg = f"Success: Removed {host}/{owner}/{repo} from tracking. {removed_count} \
associated files were deleted."
            stdout_msg = f"https://{host}/{owner}/{repo}"

            print_success(args, stderr_msg, stdout_msg)

        except RepoNotFoundError as error:
            print(f"Error: {error}", file=sys.stderr)
            sys.exit(1)
        except AmbiguousRepoError as error:
            print(f"Error: {error}", file=sys.stderr)
            print(
                "Use --distro and/or --host to disambiguate. Available options:",
                file=sys.stderr,
            )

            for r in error.matches:
                print(
                    f"  ID {r.get('id')}: {r.get('host')}/{r.get('owner')}/{r.get('repo_name')} \
                            (distro: {r.get('distro')})",
                    file=sys.stderr,
                )
            sys.exit(1)

    except (ValueError, APIError) as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)


def cmd_list(args: argparse.Namespace) -> None:
    if args.scripting:
        args.format = "tsv"
        args.full = True
    elif args.format is None:
        args.format = "table"

    if args.export:
        args.format = "urls"
        args.full = True

    def _print_table(
        headers: tuple[str, ...], rows: list[tuple[str, ...]], widths: list[int]
    ) -> None:
        if args.format == "table":
            print(_format_row(headers, args.format, widths), file=sys.stdout)
            print("  ".join("-" * width for width in widths), file=sys.stdout)

        for row in rows:
            print(_format_row(row, args.format, widths), file=sys.stdout)

    client = get_client()
    full = args.format != "table" or args.full
    try:
        repos = client.list_repos()
        if not repos:
            print("No packages are currently being tracked", file=sys.stderr)
            return
        headers = ("PACKAGE", "LAST TAG", "DISTRO", "SOURCE")
        rows: list[tuple[str, str, str, str]] = []

        if args.distro:
            repos = [repo for repo in repos if repo.get("distro") == args.distro]

        for tracked_repo in repos:
            distro = tracked_repo.get("distro") or "N/A"

            last_tag = _format_cell(
                tracked_repo.get("last_tag") or "N/A",
                20,
                full=full,
            )
            source = _format_cell(
                "/".join(
                    str(tracked_repo.get(part) or "unknown")
                    for part in ("host", "owner", "repo_name")
                ),
                width=50,
                full=full,
            )

            for package in tracked_repo.get("packages") or ["Pending first sync"]:
                rows.append((str(package), last_tag, distro, source))

        widths = [
            max(len(header), *(len(row[index]) for row in rows))
            for index, header in enumerate(headers)
        ]

        _print_table(headers, rows, widths=widths)

    except APIError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_sync(args: argparse.Namespace) -> None:
    client = get_client()
    try:
        if args.name:
            try:
                repo, is_partial = client.resolve_repo(
                    args.name,
                    getattr(args, "distro", None),
                    getattr(args, "host", None),
                )

                if is_partial:
                    full_name = f"{repo.get('host')}/{repo.get('owner')}/{repo.get('repo_name')}"

                    if args.no_confirm:
                        print(
                            f"Notice: Using partial match '{full_name}' (--no-prompt passed).",
                            file=sys.stderr,
                        )
                    else:
                        if not confirm_action(
                            f"Exact match for '{args.name}' not found. Did you mean '{full_name}'?"
                        ):
                            print("Operation aborted", file=sys.stderr)
                            sys.exit(1)

                repo_id = cast(int, repo.get("id"))
                client.sync_repo(int(repo_id))

                stderr_msg = f"Sync triggered for {args.name}"
                stdout_msg = f"{args.name}"

                print_success(args, stderr_msg, stdout_msg)

            except RepoNotFoundError as error:
                print(f"Error: {error}", file=sys.stderr)
                sys.exit(1)
            except AmbiguousRepoError as error:
                print(f"Error: {error}", file=sys.stderr)
                print(
                    "Use --distro and/or --host to disambiguate. Available options:",
                    file=sys.stderr,
                )

                for r in error.matches:
                    print(
                        f"  ID {r.get('id')}: {r.get('host')}/{r.get('owner')}/{r.get('repo_name')} (distro: {r.get('distro')})",
                        file=sys.stderr,
                    )
                sys.exit(1)

        else:
            client.sync_all()
            print("Sync triggered for all repos", file=sys.stderr)

    except (ValueError, APIError) as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)


def cmd_import(args: argparse.Namespace) -> None:
    client: RepoClient = get_client()
    filepath = Path(args.file)

    if not filepath.exists() or not filepath.is_file():
        print(f"Fatal: Cannot read file '{filepath}'", file=sys.stderr)
        sys.exit(1)

    with open(filepath, "r", encoding="utf-8") as f:
        lines = [line.strip() for line in f if line.strip()]

    if not lines:
        print("Fatal: The provided file is empty.", file=sys.stderr)
        sys.exit(1)

    print(
        f"Starting import of {len(lines)} repositories for '{args.distro}'...",
        file=sys.stderr,
    )

    try:
        result = client.import_repos(lines, args.distro)

    except (ValueError, APIError) as error:
        print(f"Import failed: {error}", file=sys.stderr)
        sys.exit(1)

    added = cast(list[dict[str, Any]], result.get("data", []))
    skipped = cast(list[dict[str, Any]], result.get("skipped", []))

    for repo in added:
        print(
            f"Queued {repo.get('owner', 'unknown')}/{repo.get('repo_name', 'unknown')}",
            file=sys.stderr,
        )

    for repo in skipped:
        print(
            f"Skipped {repo.get('owner', 'unknown')} for "
            f"{repo.get('distro', 'unknown')}: "
            f"{repo.get('reason', 'unknown reason')}",
            file=sys.stderr,
        )

    stderr_msg = f"\nImport complete. Successfully queued {len(added)}/{len(lines)} repositories in one poll."
    stdout_msg = f"{len(added)}/{len(lines)}"

    print_success(args, stderr_msg, stdout_msg)
