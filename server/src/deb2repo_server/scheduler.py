import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from deb2repo_server import poller, repo_builder
from deb2repo_server.config import settings
from deb2repo_server.database import RepoArtifact, SessionLocal, TargetRepo
from deb2repo_server.pruner import prune_obsolete_pkgs
from deb2repo_server.utils import extract_package_name

_POLL_LOCK = threading.Lock()


@dataclass(frozen=True)
class RepoSnapshot:
    id: int
    host: str
    owner: str
    repo_name: str
    distro: str
    package_name: str | None
    last_tag: str | None
    last_release_hash: str | None


@dataclass(frozen=True)
class PollResult:
    repo: RepoSnapshot
    tag: str | None = None
    release_hash: str | None = None
    downloaded_files: tuple[Path, ...] = ()
    error: str | None = None


def _relative_artifact_path(filepath: Path) -> str:
    repo_root = Path(settings.repo_path).resolve()
    return str(filepath.resolve().relative_to(repo_root))


def _record_downloaded_artifacts(
    db: Session, repo: TargetRepo, release_tag: str, downloaded_files: list[Path]
) -> None:

    artifacts_by_path = {
        artifact.relative_path: artifact
        for artifact in db.query(RepoArtifact).filter_by(target_repo_id=repo.id).all()
    }

    for filepath in downloaded_files:
        if not filepath.is_file():
            continue

        relative_path = _relative_artifact_path(filepath)
        package_name = extract_package_name(filepath)

        artifact = artifacts_by_path.get(relative_path)

        if artifact is not None:
            artifact.package_name = package_name
            artifact.release_tag = release_tag
            continue

        artifact = RepoArtifact(
            target_repo_id=repo.id,
            package_name=package_name,
            release_tag=release_tag,
            relative_path=relative_path,
        )

        db.add(artifact)

        artifacts_by_path[relative_path] = artifact


def _remove_missing_artifact_records(db: Session, distro: str) -> None:
    repo_root = Path(settings.repo_path).resolve()

    if not repo_root.is_dir():
        return

    artifacts = db.query(RepoArtifact).join(TargetRepo).filter(TargetRepo.distro == distro).all()

    for artifact in artifacts:
        artifact_path = repo_root / artifact.relative_path
        if not artifact_path.is_file():
            db.delete(artifact)


def _rebuild_distro(distro: str) -> None:
    print(f"Rebuilding index for {distro}...")

    try:
        repo_builder.generate_compressed_index(settings.repo_path, distro)
        repo_builder.generate_and_sign_release(
            settings.repo_path, settings.gpg_key_id, distro, settings.repo_origin
        )
        print(f"Successfully finalized repository update for {distro}")
    except RuntimeError as error:
        print(f"CRITICAL ERROR: Failed to rebuild repo for {distro}: {error}")
    except Exception as error:
        print(f"Unexpected error during repo rebuild for {distro}: {error}")


def rebuild_distro(distro: str) -> None:
    """Rebuild one distro even if it no longer has a tracked upstream repository"""
    with _POLL_LOCK:
        _rebuild_distro(distro)


def _poll_one_repo(repo: RepoSnapshot) -> PollResult:
    """Runs in a worker thread. It must not use the SQLAlchemy session"""
    try:
        upstream_tag, release_hash = poller.get_latest_tag(repo.host, repo.owner, repo.repo_name)
        if upstream_tag is None:
            return PollResult(repo=repo)

        stored_tag = upstream_tag.replace("+", "-")

        if stored_tag == repo.last_tag and release_hash == repo.last_release_hash:
            return PollResult(repo=repo, tag=stored_tag, release_hash=release_hash)

        downloaded_files = poller.get_latest_deb(
            host=repo.host,
            owner=repo.owner,
            repo_name=repo.repo_name,
            distro=repo.distro,
            package_name=repo.package_name,
            upstream_tag=upstream_tag,
        )

        return PollResult(
            repo=repo,
            tag=stored_tag,
            release_hash=release_hash,
            downloaded_files=tuple(downloaded_files or ()),
        )
    except Exception as error:
        return PollResult(repo=repo, error=str(error))


def run_polling_cycle(rebuild: bool = False, repo_id: int | None = None):

    if not _POLL_LOCK.acquire(blocking=False):
        print("Warning: Polling cycle already in progress. Skipping duplicate trigger.")
        return

    try:
        print("Starting background polling cycle...")
        db = SessionLocal()

        try:
            query = db.query(TargetRepo)
            if repo_id is not None:
                query = query.filter_by(id=repo_id)

            repos = query.all()
            if not repos:
                print("Error: No repositories found")
                return

            snapshots = [
                RepoSnapshot(
                    id=repo.id,
                    host=repo.host,
                    owner=repo.owner,
                    repo_name=repo.repo_name,
                    distro=repo.distro,
                    package_name=repo.package_name,
                    last_tag=repo.last_tag,
                    last_release_hash=repo.last_release_hash,
                )
                for repo in repos
            ]
            active_distros = {repo.distro for repo in snapshots}

            worker_count = min(settings.poll_workers, len(snapshots))
            results: list[PollResult] = []

            with ThreadPoolExecutor(
                max_workers=worker_count, thread_name_prefix="repo-poll"
            ) as executor:
                futures = {executor.submit(_poll_one_repo, repo): repo for repo in snapshots}

                for future in as_completed(futures):
                    result = future.result()
                    results.append(result)

                    if result.error:
                        repo = result.repo
                        print(
                            f"Error polling {repo.host}/{repo.owner}/{repo.repo_name}: "
                            f"{result.error}"
                        )

            changed_distros: set[str] = set()

            for result in results:
                if result.error or not result.tag:
                    continue

                if not result.downloaded_files:
                    continue

                repo = db.get(TargetRepo, result.repo.id)
                if repo is None:
                    continue

                _record_downloaded_artifacts(db, repo, result.tag, list(result.downloaded_files))

                repo.last_tag = result.tag
                repo.last_release_hash = result.release_hash
                changed_distros.add(repo.distro)

                # prune once per changed distro, only after every worked has finished
                # dont let concurrent download workers prune the same pool directory
            for distro in changed_distros:
                pool_dir = Path(settings.repo_path) / "pool" / distro / "main"
                prune_obsolete_pkgs(str(pool_dir), settings.keep_count)
                _remove_missing_artifact_records(db, distro)

            db.commit()

            # rebuild exactly once per changed distro
            for distro in active_distros:
                if rebuild or distro in changed_distros:
                    _rebuild_distro(distro)
                else:
                    print(f"No changes detected. Skipping rebuild for {distro}")

        except SQLAlchemyError as error:
            db.rollback()
            print(f"Database error during polling cycle: {error}")
        finally:
            db.close()

    finally:
        _POLL_LOCK.release()
        print("Polling cycle completed.")
