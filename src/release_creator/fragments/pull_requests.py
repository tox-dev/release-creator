"""Read the pull requests associated with fragment commits."""

# ruff: file-ignore[lazy-import-immediately-resolved]  # The shared regex and dataclass decorators resolve during module load.
from __future__ import annotations

lazy import json
lazy import re
lazy from dataclasses import dataclass
lazy from typing import Final, TypeGuard

lazy from release_creator.explain import explain
lazy from release_creator.process import run_text

_RE_AI_ASSISTANT_EMAIL: Final = re.compile(
    r"""
    @anthropic\.com$                                # Claude
    | @openai\.com$                                 # Codex
    | @commandcode\.ai$                             # Command Code
    | @zo\.computer$                                # Zo
    | ^\d+\+Copilot@users\.noreply\.github\.com$     # GitHub Copilot
    """,
    re.VERBOSE | re.IGNORECASE,
)
_RE_GITHUB_NOREPLY: Final = re.compile(
    r"""
    ^(?:\d+\+)?                     # Optional numeric account ID
    (?P<login>[^@]+)                # GitHub login
    @users\.noreply\.github\.com$   # GitHub's private commit email domain
    """,
    re.VERBOSE | re.IGNORECASE,
)
AI_ASSISTANT_LOGINS: Final = frozenset(
    login.casefold()
    for login in (
        "claude",
        "codex",
        "CommandCodeBot",
        "Copilot",
    )
)


def fragment_pull_requests(repository: str, commits: dict[str, str]) -> dict[str, PullRequest]:
    """Resolve each fragment through GitHub's commit-to-pull-request API.

    When GitHub associates no squash-merged pull request with a commit, the ``(#N)`` that ends its subject names the
    candidate, used only when that pull request merged as this commit.

    :param repository: GitHub owner and repository.
    :param commits: Fragment names mapped to introducing commit hashes.
    :returns: Fragment names mapped to the merged pull request and its author; a fragment whose commit has no
        squash-merged pull request is left out.
    """
    by_commit = _pulls(repository, list(dict.fromkeys(commits.values())))
    return {name: pull for name, sha in commits.items() if (pull := by_commit[sha]) is not None}


def _pulls(repository: str, shas: list[str]) -> dict[str, PullRequest | None]:
    if not shas:
        return {}
    owner, name = repository.split("/", 1)
    pull_fields = (
        "number mergedAt author { login __typename } mergeCommit { oid authors(first: 100) "
        "{ nodes { name email user { login __typename } } } }"
    )
    response = _query(
        owner,
        name,
        {
            f"c{index}": (
                f'object(oid: "{sha}") {{ ... on Commit {{ messageHeadline associatedPullRequests(first: 100) '
                f"{{ nodes {{ {pull_fields} }} }} }} }}"
            )
            for index, sha in enumerate(shas)
        },
    )
    pulls: dict[str, PullRequest | None] = {}
    referenced: dict[str, int] = {}
    for index, sha in enumerate(shas):
        pulls[sha], number = _read_alias(response, f"c{index}", sha)
        if number is not None:
            referenced[sha] = number
    candidates = _query(
        owner,
        name,
        {
            f"p{index}": f"issueOrPullRequest(number: {number}) {{ ... on PullRequest {{ {pull_fields} }} }}"
            for index, number in enumerate(referenced.values())
        },
    )
    for index, (sha, number) in enumerate(referenced.items()):
        if (candidate := candidates.get(f"p{index}")) is None:
            explain(
                f"Ignored #{number} in the subject of commit {sha[:7]}: GitHub has no issue or pull request #{number}"
            )
        elif _is_squash_pull(candidate, sha):
            explain(f"Read #{number} from the subject of commit {sha[:7]}: GitHub associates no pull request with it")
            pulls[sha] = _pull_request(candidate, f"commit {sha}")
        else:
            explain(f"Ignored #{number} in the subject of commit {sha[:7]}: it did not merge as that commit")
    return pulls


def _query(owner: str, name: str, expressions: dict[str, str]) -> dict[str, object]:
    found: dict[str, object] = {}
    aliases = list(expressions)
    batch_size: Final = 40
    for offset in range(0, len(aliases), batch_size):
        fields = " ".join(f"{alias}: {expressions[alias]}" for alias in aliases[offset : offset + batch_size])
        query = f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {fields} }} }}"
        result = run_text(["gh", "api", "graphql", "-F", "query=@-"], stdin=query)
        # GitHub hides the pull requests of a removed account, so a subject can cite a number that reads as null.
        if result.returncode and not _only_not_found(result.stdout):
            msg = result.stderr.strip() or "could not read GitHub pull requests"
            raise ValueError(msg)
        try:
            response = json.loads(result.stdout)["data"]["repository"]
        except (KeyError, TypeError, json.JSONDecodeError) as error:
            msg = "invalid GitHub associated pull requests response"
            raise ValueError(msg) from error
        if not isinstance(response, dict):
            msg = "invalid pull request response from GitHub"
            raise TypeError(msg)
        found |= response
    return found


def _only_not_found(output: str) -> bool:
    try:
        errors = json.loads(output).get("errors")
    except AttributeError, json.JSONDecodeError:
        return False
    return (
        isinstance(errors, list)
        and bool(errors)
        and all(isinstance(error, dict) and error.get("type") == "NOT_FOUND" for error in errors)
    )


def _read_alias(response: dict[str, object], alias: str, identifier: str) -> tuple[PullRequest | None, int | None]:
    if (commit := response.get(alias)) is None:
        msg = f"missing pull request response for {identifier}"
        raise ValueError(msg)
    if not isinstance(commit, dict):
        msg = f"invalid pull request response for {identifier}"
        raise TypeError(msg)
    associated = commit.get("associatedPullRequests")
    if not isinstance(associated, dict) or not isinstance(nodes := associated.get("nodes"), list):
        msg = f"invalid pull request response for commit {identifier}"
        raise TypeError(msg)
    if merged := [item for item in nodes if _is_squash_pull(item, identifier)]:
        return _pull_request(merged[0], f"commit {identifier}"), None
    if isinstance(subject := commit.get("messageHeadline"), str) and (
        match := re.search(
            r"""
            \(\#(?P<number>\d+)\)$  # Pull request number GitHub appends to a squash merge subject
            """,
            subject,
            flags=re.VERBOSE,
        )
    ):
        return None, int(match["number"])
    return None, None


def _is_squash_pull(pull: object, sha: str) -> TypeGuard[dict[str, object]]:
    if not isinstance(pull, dict) or pull.get("mergedAt") is None:
        return False
    return bool(isinstance(commit := pull.get("mergeCommit"), dict) and commit.get("oid") == sha)


def _pull_request(response: dict[str, object], source: str) -> PullRequest:
    number, author = response.get("number"), response.get("author")
    if not isinstance(number, int) or isinstance(number, bool) or not isinstance(author, dict | None):
        msg = f"invalid pull request response for {source}"
        raise TypeError(msg)
    if number < 1:
        msg = f"invalid pull request number for {source}: {number}"
        raise ValueError(msg)
    account = github_account(author, number)
    return PullRequest(number=str(number), credits=_credits(account, response.get("mergeCommit"), number))


def github_account(account: dict[str, object] | None, number: int) -> PullRequestAuthor:
    """Classify a GitHub actor the way pull request credits do.

    :param account: GraphQL actor with ``login`` and ``__typename``; ``None`` for a deleted account.
    :param number: Pull request number used in errors.
    :returns: The handle, with any ``[bot]`` suffix removed, and whether it is a bot.
    :raises ValueError: The actor has no login or an unsupported account type.
    """
    login, account_type = (
        ("ghost", "User")
        if account is None or account.get("__typename") == "Mannequin"
        else (account.get("login"), account.get("__typename"))
    )
    if not isinstance(login, str) or account_type not in {"User", "Bot"}:
        msg = f"invalid GitHub author for pull request #{number}"
        raise ValueError(msg)
    bot = account_type == "Bot" or login.endswith("[bot]")
    return PullRequestAuthor(handle=login.removesuffix("[bot]") if bot else login, is_bot=bot)


def _credits(author: PullRequestAuthor, commit: object, number: int) -> tuple[PullRequestCredit, ...]:
    authors = commit.get("authors") if isinstance(commit, dict) else None
    if not isinstance(authors, dict) or not isinstance(nodes := authors.get("nodes"), list):
        msg = f"invalid merge commit authors for pull request #{number}"
        raise TypeError(msg)
    entries: dict[tuple[bool, str], tuple[PullRequestCredit, bool]] = {}
    if author.handle.casefold() not in AI_ASSISTANT_LOGINS:
        entries[True, author.handle.casefold()] = (PullRequestCredit(name=author.handle, linked=True), author.is_bot)
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(user := node.get("user"), dict | None):
            msg = f"invalid merge commit author for pull request #{number}"
            raise TypeError(msg)
        if isinstance(email := node.get("email"), str) and _RE_AI_ASSISTANT_EMAIL.search(email):
            continue
        if user is None:
            if isinstance(name := node.get("name"), str) and name.strip():
                entries.setdefault((False, name.casefold()), (PullRequestCredit(name=name, linked=False), False))
            continue
        if (account := github_account(user, number)).handle.casefold() in AI_ASSISTANT_LOGINS:
            continue
        entries.setdefault(
            (True, account.handle.casefold()), (PullRequestCredit(name=account.handle, linked=True), account.is_bot)
        )
    humans = tuple(credit for credit, bot in entries.values() if not bot)
    return humans or tuple(credit for credit, _ in entries.values())


def commit_author_credits(name: str, email: str) -> tuple[PullRequestCredit, ...]:
    """Credit a Git commit author by the rules pull request credits use.

    :param name: Commit author name, after mailmap.
    :param email: Commit author email, after mailmap; a GitHub noreply address names the GitHub login.
    :returns: The author's credit, or nothing for an AI assistant or an unnamed author.
    """
    if _RE_AI_ASSISTANT_EMAIL.search(email):
        return ()
    if (match := _RE_GITHUB_NOREPLY.match(email)) is None:
        return (PullRequestCredit(name=name, linked=False),) if name.strip() else ()
    login = match["login"]
    handle = login.removesuffix("[bot]")
    return () if handle.casefold() in AI_ASSISTANT_LOGINS else (PullRequestCredit(name=handle, linked=True),)


@dataclass(frozen=True, kw_only=True)
class PullRequestAuthor:
    """GitHub account attached to a merged pull request."""

    handle: str
    is_bot: bool


@dataclass(frozen=True, kw_only=True)
class PullRequestCredit:
    """Account or commit trailer name the linker credits for a merged pull request."""

    name: str
    linked: bool


@dataclass(frozen=True, kw_only=True)
class PullRequest:
    """Merged pull request associated with a fragment."""

    number: str
    credits: tuple[PullRequestCredit, ...]


__all__ = [
    "AI_ASSISTANT_LOGINS",
    "PullRequest",
    "PullRequestAuthor",
    "PullRequestCredit",
    "commit_author_credits",
    "fragment_pull_requests",
    "github_account",
]
