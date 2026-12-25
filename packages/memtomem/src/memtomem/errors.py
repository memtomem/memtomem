"""Custom exceptions for memtomem."""

from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from memtomem.tools.memory_writer import RestoreOutcome


class Mem2MemError(Exception):
    """Base exception.

    ``public_message`` is the text a caller may be shown in place of
    ``str(exc)`` where an error crosses to a client: search's failed-leg
    notice, for one (#2675). It is opt-in and set at the raise site, from
    memtomem's own wording, config field names, the model name and integers
    only — never an endpoint, a path, or another exception's text, which can
    carry credentials. ``None`` means "nothing vetted", and a surface that
    honours the field then shows only the error's class.
    """

    def __init__(self, *args: object, public_message: str | None = None) -> None:
        super().__init__(*args)
        self.public_message = public_message

    @classmethod
    def vetted(cls, message: str) -> Self:
        """Build an error whose whole message is fit for callers to see.

        For classes constructed from a message alone; one whose ``__init__``
        takes other required arguments passes ``public_message`` itself.
        """
        return cls(message, public_message=message)


class StorageError(Mem2MemError):
    """Storage backend error."""


class ExhaustiveDenseSearchLimitError(StorageError):
    """The backend cannot scan every vector for deterministic evaluation."""


class NamespaceConflictError(StorageError):
    """A namespace operation was refused because it would collide.

    Raised by ``rename_namespace`` when the target namespace already
    exists (holds chunks or a metadata row) and the caller did not opt
    into ``merge=True``, when source and target are the same name, and by
    ``assign_namespace`` when selected chunks overlap without explicit merge
    consent.
    Distinct from the generic :class:`StorageError` so the web layer can
    answer 409 (a caller-resolvable conflict) instead of falling through
    to the generic 500 handler; MCP surfaces it as a plain ``Error: …``
    string via ``tool_handler``'s ``StorageError`` branch.

    The message states the *condition* only. What to do about it differs
    per surface — an MCP client can pass ``merge=True``, a web user can
    only pick another name — so each surface phrases its own remedy off
    :attr:`reason_code` rather than forwarding storage's wording to a
    caller who cannot act on it.
    """

    #: ``"target_exists"`` — *new* already holds chunks or a metadata row.
    #: ``"same_name"`` — source and target are the same namespace.
    #: ``"chunk_overlap"`` — selected chunks would collide in the target.
    def __init__(self, message: str, *, reason_code: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class TransactionOwnedError(StorageError):
    """The writer connection is held by another task's in-flight transaction.

    A routine condition, not a broken database: the owning task commits and the
    connection frees up. A distinct subclass so a caller reporting *health* can
    tell "busy right now" from "the store is damaged" without sniffing the
    message — ``check_sqlite_connectivity`` reported every ``StorageError`` as
    critical, turning a normal concurrent write into a database alarm (#2185).
    """


class QueryEmbeddingDimensionError(StorageError, ValueError):
    """A query embedding's width disagrees with the stored vector width.

    Subclasses ``ValueError`` so the pre-existing callers that catch one keep
    working, while callers that report an outcome to a human can recognize
    *this* condition specifically. Message-sniffing cannot: a provider is free
    to raise its own ``ValueError`` mentioning a dimension, and handing that
    caller the "re-index / check MEMTOMEM_EMBEDDING__*" remedy would send them
    after a problem they do not have.
    """


class StorageStartupError(StorageError):
    """Classified, path-safe storage initialization failure."""

    def __init__(
        self,
        *,
        reason_code: str,
        stage: str,
        retryable: bool = False,
        sqlite_code: int | None = None,
    ) -> None:
        self.reason_code = reason_code
        self.stage = stage
        self.retryable = retryable
        self.sqlite_code = sqlite_code
        super().__init__(
            f"Storage startup failed ({reason_code}, stage={stage}). "
            "Check the configured database directory and its SQLite WAL/SHM permissions."
        )


class EmbeddingDimensionMismatchError(StorageError):
    """Raised when stored embedding dimension is 0 but a real provider is configured.

    This happens when a DB was initialized with ``provider=none`` (NoopEmbedder,
    BM25-only) and the config was later switched to a real provider like
    ``onnx``/``ollama`` without running ``mm embedding-reset``. In that state
    ``chunks_vec`` was never created (it only exists when dimension > 0) but
    the runtime embedder produces real vectors, so every ``upsert_chunks``
    fails with ``no such table: chunks_vec``. Fail-fast at startup with a
    remediation message instead of letting the cascade happen.
    """


class EmbeddingPolicyChangedError(StorageError):
    """Raised instead of writing vectors under a stored policy this backend does not use.

    A backend builds vectors under the policy it read at open. When the stored
    row differs — another process (or another backend on the same file)
    restamped it after that, or it already differed at open — vectors from
    this backend would land under a row that does not describe them. The write
    is refused and the backend enters the policy-mismatch degraded mode an
    open-time mismatch does (#2620).
    """


class StaleQueryEmbeddingError(StorageError):
    """Raised instead of ranking stored vectors against another model's query.

    The store's embedding identity is not the one the query vector was made
    under, usually because another process reset the store to a new model while
    this one kept running (#4439). ``mismatch`` has the shape of
    ``SqliteBackend.embedding_mismatch``. Its ``changed_while_open`` is True
    when this backend had recorded no mismatch, when the stamp is not the one
    it last read at open or wrote itself, or when a refused write found it so
    earlier: that answer stays until the record is cleared (#4444).
    """

    mismatch: dict[str, Any]


class SchemaDowngradeError(StorageError):
    """Raised when the DB's stored schema version is newer than this binary's.

    A newer memtomem release ran migrations this binary does not know about.
    Migrations are additive/idempotent, so same-or-older versions always
    pass — this fence only blocks the downgrade direction, where an old
    binary could misread structures it has never seen. Fail-fast at open
    with an upgrade remediation instead of undefined behavior later.
    """


class SchemaMigrationBlockedError(SchemaDowngradeError):
    """Raised instead of migrating while an older server may still have the DB open.

    An older binary that keeps its connection past a migration cannot maintain
    the newer schema's invariants, and the open-time fence never runs again
    for it (#2564). Nothing is migrated: the DB is left for those servers to
    be stopped or restarted on this release first.
    """


class EvalCaseError(StorageError):
    """Raised when promoting or mutating a quality-lab evaluation case fails.

    Covers unpromotable runs (no feedback, unreplayable filters, project-scoped
    without a recorded root), name collisions, and conflicting per-hash labels
    (#1802). Subclasses :class:`StorageError` — the eval-case layer is storage.
    The web quality router maps by type: :class:`EvalCaseNotFoundError` -> 404,
    :class:`EvalCaseValidationError` (malformed input) -> 422, and every other
    :class:`EvalCaseError` (state conflicts) -> 409.
    """


class EvalCaseNotFoundError(EvalCaseError):
    """Raised when a referenced run or evaluation case does not exist.

    A distinct subclass so surfaces can map it to a not-found status (HTTP 404)
    without inspecting the message text — message-substring classification is
    unsafe because messages interpolate user-controlled names (a case literally
    named ``"baseline not found"`` would misclassify a name collision as 404).
    """


class EvalCaseValidationError(EvalCaseError):
    """Raised when eval-case input is malformed (bad name shape, secret-shaped
    label, …) — a request-validation failure, not a state conflict.

    A distinct subclass so the web surface can map it to HTTP 422 while genuine
    state conflicts (name collision, no feedback, unreplayable filters) stay
    409.
    """


class EmbeddingError(Mem2MemError):
    """Embedding provider error."""


class ChunkingError(Mem2MemError):
    """Chunking error."""


class IndexingError(Mem2MemError):
    """Indexing error."""


class LLMError(Mem2MemError):
    """LLM provider error."""


class ConfigError(Mem2MemError):
    """Configuration error."""


class ConfigPathAccessError(ConfigError):
    """A configuration input cannot be inspected to determine which settings apply."""


PROJECT_DIR_UNAVAILABLE_MESSAGE = (
    "An indexing.project_memory_dirs entry is a symbolic link loop, so which project "
    "memory belongs to cannot be judged. Repair the link, or remove the entry from "
    "indexing.project_memory_dirs."
)


class ProjectDirUnavailable(RuntimeError):
    """A registered project directory is a symbolic link loop (#3987).

    Raised where project scope is judged against ``project_memory_dirs``: the
    project-context lookup and the registration checks. Which project a broken
    link belonged to is not inferred, so the judgement refuses instead. The
    message names no path, since the entry may be another project's.

    A :class:`RuntimeError` on purpose, not a :class:`ConfigError`: the
    refusals that already catch Python 3.12's ``RuntimeError`` for a loop keep
    catching it, and handlers that remember a ``ConfigError`` and carry on
    (``PinnedContextStore``'s user-base check) do not swallow it.
    """

    def __init__(self) -> None:
        super().__init__(PROJECT_DIR_UNAVAILABLE_MESSAGE)


PROJECT_CONTEXT_UNRESOLVED_MESSAGE = (
    "The working directory cannot be resolved, so the project this call belongs to is "
    "unknown and a project-tier scope cannot be limited to it. Leave the project tiers out "
    'of scope (omit it, or pass "user"), or restart memtomem, or the client connected to '
    'it, from a directory that exists. On a stdio MCP server, mem_do(action="project_bind", '
    'params={"project_root": "<absolute path>"}) names the project instead.'
)


class ProjectContextUnresolved(RuntimeError):
    """A read names a project tier, and the caller's directory cannot be resolved (#4050).

    Raised by the project-context lookup, only for a ``scope`` that reaches a
    project tier. Its other answer for an unknown directory, ``None``, means
    "outside every registered project", and such a scope then reads every
    project's rows. The message names no path.

    A :class:`RuntimeError` for the reason :class:`ProjectDirUnavailable` is
    one, and a separate class because the remedy differs: the registrations
    are sound, the directory the caller runs in is not.
    """

    def __init__(self) -> None:
        super().__init__(PROJECT_CONTEXT_UNRESOLVED_MESSAGE)


# What could not be read may be the list itself, a record in it, a worktree it
# names or that worktree's ``.git`` file, so the remedy names all of them.
PROJECT_WORKTREES_UNREADABLE_REMEDY = (
    "the .git directory of every registered project, and each linked worktree it lists with "
    "the .git file in it, readable to memtomem and try again."
)

PROJECT_WORKTREES_UNREADABLE_MESSAGE = (
    "A registered project's list of git worktrees could not be read, so whether the working "
    "directory is one of that project's worktrees is unknown and a project-tier scope cannot "
    'be limited to it. Leave the project tiers out of scope (omit it, or pass "user"), or '
    "make " + PROJECT_WORKTREES_UNREADABLE_REMEDY
)


# Two registered roots that reach one git directory, by a bind mount for one.
PROJECT_WORKTREE_OWNER_AMBIGUOUS_REMEDY = (
    "Keep one of those projects in indexing.project_memory_dirs and try again."
)

PROJECT_WORKTREE_OWNER_AMBIGUOUS_MESSAGE = (
    "Two registered projects list the same git worktree, so which of them the working "
    "directory belongs to is unknown and a project-tier scope cannot be limited to it. Leave "
    'the project tiers out of scope (omit it, or pass "user"). '
    + PROJECT_WORKTREE_OWNER_AMBIGUOUS_REMEDY
)


class ProjectWorktreesUnreadable(ProjectContextUnresolved):
    """A read names a project tier, and a registered repository's worktrees cannot be read (#3948).

    Raised by the project-context lookup for a directory that no registered
    root contains, only for a ``scope`` that reaches a project tier: the
    directory may be a linked worktree of the project whose list is
    unreadable, and answering "outside every project" would read every
    project's rows. A subclass, so every surface that reports
    :class:`ProjectContextUnresolved` reports this with its own message; the
    remedy differs, the kind of refusal does not. The message names no path,
    since the repository may be another project's.

    ``ambiguous`` is the other way the owner is unknown: everything could be
    read, and two registered projects are confirmed for the same worktree.
    One class, because every caller treats the two alike; the flag picks the
    message, whose remedy differs.
    """

    def __init__(self, *, ambiguous: bool = False) -> None:
        self.ambiguous = ambiguous
        RuntimeError.__init__(
            self,
            PROJECT_WORKTREE_OWNER_AMBIGUOUS_MESSAGE
            if ambiguous
            else PROJECT_WORKTREES_UNREADABLE_MESSAGE,
        )


class FeedbackConflictError(ValueError):
    """Raised when relevance feedback would silently overwrite a different judgment.

    Subclasses :class:`ValueError` (not :class:`Mem2MemError`) on purpose:
    the MCP ``tool_handler`` already surfaces ``ValueError`` as a plain
    ``Error: ...`` string, while the Web layer can catch this specific type
    and answer 409 before the generic ``ValueError``→400 handler applies.
    """


class ProjectSharedConfirmationRequiredError(ValueError):
    """An ADR-0011 §5 Gate B refusal on a library surface that answers a value.

    Subclasses :class:`ValueError` (not :class:`Mem2MemError`) for the same
    reason :class:`FeedbackConflictError` does: existing callers catching
    ``ValueError`` keep working, and the MCP ``tool_handler`` still renders it
    verbatim.

    The subclass earns its place on the surfaces whose success value cannot
    carry a refusal. ``MemtomemStore.delete`` answers ``bool`` — ``False``
    already means "no such chunk, or not in your project" (ADR-0036) — so the
    refusal has to raise; and it parses its ``chunk_id`` first, which raises a
    plain ``ValueError`` of its own. Without a distinct type a caller cannot
    tell a malformed id from a withheld consent, and the two want opposite
    remedies: one is not retryable at all, the other is retryable the moment
    ``confirm_project_shared=True`` is passed.

    The MCP tools and web routes return their refusals as values and do not
    raise this. ``MemtomemBaseStore.__init__`` still raises a bare
    ``ValueError`` for its own Gate B — a surface this type would suit, and a
    one-line change on a day someone is touching that file.
    """


class RedactionBlockedError(ValueError):
    """The write guard refused text a storage method was asked to persist.

    Raised where the scan sits below every surface, so no single caller owns
    the refusal: ``set_namespace_meta`` scans a namespace description for
    every writer (web, MCP, CLI). Subclasses :class:`ValueError` for the same
    reason :class:`FeedbackConflictError` does: the MCP ``tool_handler`` and
    ``raise_cli_error`` already render it as a plain error, and the web app
    maps this type to the 403 ``redaction_blocked`` payload the SPA parses.

    ``hits`` is the pattern-match count and ``surface`` the surface the guard
    counted the refusal under. ``label_only`` says every hit came from the
    two unquoted label rules (``password:``, ``api_key=``), which also match
    prose that names a credential without holding one; the message then says
    what to reword. It does not say the text holds no credential: the same
    rules match ``password=<a real one>``. The message carries the count and
    fixed examples only, never the matched text.
    """

    #: Appended to the message when ``label_only``. Fixed text: the examples
    #: come from the rules, not from the refused input.
    LABEL_HINT = (
        "Every match is a credential label before ':' or '=' (such as 'password:' "
        "or 'api_key='); spaces before the ':' or '=' and a label inside a longer "
        "word match too. Reword it, for example 'password rotation' instead of "
        "'password: rotation'. A real credential does not belong in a description."
    )

    def __init__(self, what: str, *, hits: int, surface: str, label_only: bool = False) -> None:
        self.hits = hits
        self.surface = surface
        self.label_only = label_only
        message = f"{what} matches {hits} privacy pattern(s); not saved"
        if label_only:
            message = f"{message}. {self.LABEL_HINT}"
        super().__init__(message)


class RetryableError(Exception):
    """Error that can be resolved by retrying (e.g., network timeout, rate limit)."""


class SearchDeadlineExceeded(RetryableError):
    """A search's ``deadline_ms`` processing budget ran out; it returns no results.

    Raised where the search detects that the budget has run out: at a stage
    boundary, at a wait for a read connection, by an ONNX query embedding its
    worker picks up past the budget, or when the budget-capped reranker timeout
    fires. That timeout cancels the rerank coroutine; a local inference already
    running continues on its worker. A SQLite read or embedding slice already
    running is not interrupted.
    """


class NamespaceMutationBusyError(StorageError, RetryableError):
    """A namespace writer could not freeze one stable source-row snapshot.

    The coordinator or raw storage CAS raises this only before the operation
    commits. Callers may retry the same operation without duplicating it.
    """


class PermanentError(Exception):
    """Error that will not resolve with retries (e.g., invalid API key, malformed input)."""

    retryable = False


class NamespaceMutationLockError(Mem2MemError, PermanentError):
    """A source lock or path required for a namespace mutation failed permanently.

    Raised before anything is committed when inspecting a source's parent
    directory or establishing its detached or adjacent sidecar lock raises a
    non-contention ``OSError`` (such as ``EACCES``, ``ELOOP``, or a
    non-regular file at the sidecar path). Unlike
    :class:`NamespaceMutationBusyError`, retrying will not resolve it.
    """

    def __init__(self, message: str, *, path: str | None = None) -> None:
        super().__init__(message)
        self.path = path


class RetryableEmbeddingError(EmbeddingError, RetryableError):
    """Embedding provider failure classified as safe to retry."""

    retryable = True


class NamespaceResolutionError(IndexingError, RetryableError):
    """The namespace a file's chunks are stored under could not be read.

    Raised instead of falling back to rule resolution (issue #2005): a
    transient store failure must not become a silent namespace move.

    ``RetryableError`` is part of the type, not just the docstring — the MCP
    handler branches on it to label the message, and the watcher re-queues
    the file instead of dropping the event (the per-file event path returns
    the path for the next debounce window; the startup backfill re-walks the
    affected root with bounded backoff, issue #2021). A comment saying
    "treat this as retryable" would leave all of those to be remembered.

    ``restore_outcome`` is what a rollback did after this error, when the
    raiser attached it: ``tools/memory_mutation.mutate_source_and_reindex``
    does, on every path past its write, so the web edit route can say
    "nothing was changed" only after a restore (#4033). ``None`` means no
    outcome was attached, not that nothing was written: the MCP twin
    re-raises this type after a clean restore without setting it.
    """

    # Quoted whole: without ``from __future__ import annotations`` a class-body
    # annotation is evaluated, and the name is imported for type checking only.
    restore_outcome: "RestoreOutcome | None" = None


class ConfigFragmentError(Mem2MemError):
    """A ``config.d`` fragment could not be fully applied under strict loading.

    ``load_config_d`` normally logs and skips whatever it cannot apply, so a
    corrupted fragment yields a config quietly missing what that fragment
    declared. Callers that act on the *difference* between two loads — the MCP
    server reconciling its watched index roots (#2186) — cannot tell that
    apart from the user having removed those settings, so they load with
    ``strict=True`` and get this instead.
    """
