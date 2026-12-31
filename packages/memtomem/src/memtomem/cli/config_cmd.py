"""CLI: memtomem config show / memtomem config set / memtomem config unset."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

import click

from memtomem._runtime_paths import scrub_text
from memtomem.config import (
    FIELD_CONSTRAINTS,
    MUTABLE_FIELDS,
    Mem2MemConfig,
    SaveReceipt,
    _EXTRA_MUTATION_FIELDS,
    coerce_and_validate,
)
from memtomem.inference_endpoints import InferenceEndpoint, remote_endpoints
from memtomem.secret_masking import mask_secrets


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------


def _one_line(value: object) -> str:
    """Render an untrusted string as one printable terminal line.

    Config-load diagnostics carry a filesystem path and a validation message
    assembled from the user's own file, so either can contain a newline (a
    forged second warning line) or an ANSI escape (cursor or screen control).
    :func:`~memtomem._runtime_paths.scrub_text` replaces every non-printable
    character with an escape that keeps the value readable and diagnosable
    without letting it act.

    Delegating rather than spelling it again (#2410): ``mm status`` renders
    the same diagnostic, and now neutralises it too, so both surfaces have to
    spell one ``config.d`` filename the same way — an operator pastes both.
    Keeping a second implementation would not have: this one escaped code
    points where ``scrub_text`` escapes filesystem bytes, which agree only
    below ``U+0080`` (``U+0085`` would have been ``\\x85`` here against
    ``\\xc2\\x85`` there).
    """
    return scrub_text(str(value))


# ``\b`` is Click's raw-paragraph marker: without it Click rewraps the epilog as
# prose and the examples collapse into one run-on paragraph, which is exactly
# what makes them useless to copy-paste (#1667).
CONFIG_EPILOG = """\
Examples:

\b
  mm config show --json
  mm config set search.default_top_k 20
  mm config unset search.default_top_k
"""


@click.group(epilog=CONFIG_EPILOG)
def config() -> None:
    """View or modify memtomem configuration."""


@config.command("show")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["table", "json"]),
    default="table",
    help="Output format: table (key = value lines under each section), json (one object keyed by section).",
)
@click.option("--json", "as_json", is_flag=True, help="Shortcut for --format json.")
def config_show(fmt: str, *, as_json: bool = False) -> None:
    """Show current configuration (API keys masked)."""
    from memtomem.config_signature import build_fresh_config

    # --json is an alias for --format json (CONTRIBUTING "CLI output
    # convention"); if both are passed, --json wins since it's the more
    # specific intent.
    if as_json:
        fmt = "json"

    # migrate=False: showing a file must not rewrite it. The legacy
    # auto_discover migration persists to config.json, so a file with no
    # ``indexing.auto_discover: false`` changed under the user who ran this
    # to look at it before editing (#2417).
    cfg = build_fresh_config(migrate=False, strict_overrides=False, validate_profile=False)
    data = mask_secrets(cfg.model_dump())

    # A section the loaders rejected is gone from this view with no trace —
    # what prints is whatever layer was accepted instead (#2385 item 3). Say
    # so on stderr: stdout stays the config document, so ``--json | jq`` and
    # the ``--json`` / ``--format json`` parity contract are untouched.
    for diagnostic in cfg.load_diagnostics:
        # The path is a filename off disk and the reason is a pydantic
        # message built from the file's own values, so both can carry a
        # newline or an escape sequence that would forge a second warning
        # line or reprogram the terminal. Neutralise them for this text
        # surface only; the JSON/status payloads keep the real bytes.
        if diagnostic.section is None:
            message = (
                f"warning: config file {_one_line(diagnostic.path)} "
                f"could not be used — {_one_line(diagnostic.error)}; "
                "the whole file was ignored"
            )
        else:
            message = (
                f"warning: config section [{_one_line(diagnostic.section)}] "
                f"in {_one_line(diagnostic.path)} "
                f"was rejected — {_one_line(diagnostic.error)}; "
                "that file's values for the section were ignored"
            )
        click.echo(click.style(message, fg="yellow"), err=True)

    if fmt == "json":
        click.echo(json.dumps(data, indent=2, default=str))
    else:
        for section, values in data.items():
            click.echo(click.style(f"\n[{_one_line(section)}]", bold=True))
            if isinstance(values, dict):
                for k, v in values.items():
                    click.echo(f"  {_one_line(k)} = {_one_line(v)}")
            else:
                click.echo(f"  {_one_line(values)}")


@config.command("set")
@click.argument("key")
@click.argument("value")
def config_set(key: str, value: str) -> None:
    """Set a config field (e.g., 'search.default_top_k 20'). Persists to ~/.memtomem/config.json."""
    from pydantic import ValidationError as PydanticValidationError

    from memtomem.config import (
        _migrate_auto_discover_once,
        _override_path,
        _read_config_file,
        assign_section_fields,
        rejected_sections,
        save_config_overrides,
        validation_error_message,
    )
    from memtomem.config_signature import build_fresh_config
    from memtomem.embedding.profiles import apply_e5_defaults

    parts = key.split(".", 1)
    if len(parts) != 2:
        click.echo(click.style("Key must be section.field (e.g., search.default_top_k)", fg="red"))
        raise SystemExit(1)

    section_name, field_name = parts
    allowed = MUTABLE_FIELDS.get(section_name, set())
    if field_name not in allowed:
        for line in _rejection_lines(key, section_name, field_name, allowed):
            click.echo(line)
        raise SystemExit(1)

    constraint = FIELD_CONSTRAINTS.get(key)
    try:
        coerced = coerce_and_validate(value, constraint)
    except ValueError as e:
        click.echo(click.style(f"{key}: {e}", fg="red"))
        raise SystemExit(1)

    # Inspect without writes or final profile validation: the requested edit
    # may be precisely what repairs an invalid late-selected profile.
    try:
        # One read for the build and the migration below, which checks that the
        # file is still the one the config came from.
        snapshot = _read_config_file(_override_path(), optional=True)
        cfg = build_fresh_config(
            migrate=False,
            strict_overrides=False,
            quiet=True,
            validate_profile=False,
            _override_snapshot=snapshot,
        )
        egress_before = _EgressSnapshot.of(cfg)
        proposal = cfg.model_copy(deep=True)
        assign_section_fields(getattr(proposal, section_name), {field_name: coerced})
        apply_e5_defaults(proposal)
    except ValueError as exc:
        message = (
            validation_error_message(exc) if isinstance(exc, PydanticValidationError) else str(exc)
        )
        click.echo(click.style(f"{key}: {message}", fg="red"))
        click.echo(f"{key} was not saved.")
        raise SystemExit(1) from None

    # Only an accepted proposal may trigger the legacy migration. Apply it to
    # the pre-edit config, preserving the old ordering (including an explicit
    # auto_discover edit), then apply the already-validated requested value.
    # A repair can still be refused below, and then the file must be unchanged.
    if section_name not in rejected_sections(cfg):
        _migrate_auto_discover_once(cfg, snapshot)
    section_obj = getattr(cfg, section_name)
    old_val = assign_section_fields(section_obj, {field_name: coerced})[field_name]

    try:
        receipt = save_config_overrides(cfg, changed={key}, repair=True)
    except ValueError as e:
        click.echo(click.style(f"{key}: {e}", fg="red"))
        raise SystemExit(1)
    except TimeoutError:
        click.echo(
            click.style(
                "Could not lock config.json: another process is writing it. Retry in a moment.",
                fg="red",
            )
        )
        raise SystemExit(1) from None

    # One measurement, shared by the report and the FTS rebuild below: two
    # separate loads could disagree if another process writes in between, and
    # then the index would be built for a tokenizer the user was never told
    # about.
    fresh = _fresh_effective_config()
    effective = getattr(getattr(fresh, section_name), field_name)

    click.echo(f"{key}: {_masked(key, old_val)} -> {_masked(key, coerced)}")
    for line in _effect_lines(key, section_name, field_name, coerced, receipt, effective):
        click.echo(line)
    for line in egress_before.new_egress_lines(_EgressSnapshot.of(fresh)):
        click.echo(click.style(line, fg="yellow"))

    # Even a repeated set can differ from what a running server loaded (#3103).
    if section_name == "rerank":
        turned_off = field_name == "enabled" and coerced is False
        note = _rerank_restart_note(cfg.rerank.provider if turned_off else None)
        click.echo(click.style(note, fg="yellow"))

    # Rebuild the FTS index on every ``search.tokenizer`` set — including one
    # that changes nothing, which is what makes re-running the command a
    # working retry after a failed rebuild (see ``_rebuild_fts``).
    if key == "search.tokenizer":
        assert isinstance(coerced, str)
        _rebuild_fts(cfg, requested=coerced, effective=str(effective))


def _rebuild_fts(
    cfg: Mem2MemConfig,
    *,
    requested: str,
    effective: str,
    during_init: bool = False,
    retry_command: str | None = None,
    fallback_step: str | None = None,
) -> None:
    """Rebuild the FTS index so stored terms match the tokenizer queries use.

    Two things this has to get right, both of which the previous version got
    wrong (issue #2112):

    * ``SqliteBackend.rebuild_fts`` is ``async``, and the backend needs
      ``initialize()`` before it has a connection. Calling it bare discarded a
      coroutine and printed its ``repr`` as the row count — the user was told
      the index had been rebuilt when nothing had run at all.
    * The index has to agree with *search*, and search tokenizes with the
      effective value, not the one that was just written. ``config.json`` is
      outranked by ``MEMTOMEM_SEARCH__TOKENIZER`` (#2108/#2111), so building
      the index for the requested value would guarantee the mismatch this
      rebuild exists to prevent. We always rebuild — the effective tokenizer
      is what the index must match either way, and an unconditional rebuild is
      what makes re-running the command a working retry after a failure.
    """
    from memtomem.errors import EmbeddingDimensionMismatchError
    from memtomem.storage.factory import create_storage

    storage = create_storage(cfg, preserve_embedding_policy=during_init)
    # ``cfg`` may carry the requested value while the environment outranks it
    # (see above); the index must be built for the effective one.
    storage.set_fts_tokenizer(effective)

    async def _run() -> int:
        # ``initialize`` is inside the try: it opens the connection partway
        # through its own work, so a failure there still leaves a handle for
        # ``close`` (which is written to tolerate a half-open backend) to
        # release.
        try:
            await storage.initialize()
            return await storage.rebuild_fts()
        finally:
            await storage.close()

    try:
        count = asyncio.run(_run())
    except Exception as e:  # noqa: BLE001 — the value is saved; report, don't traceback
        if during_init and isinstance(e, EmbeddingDimensionMismatchError):
            raise
        retry_cmd = retry_command or f"mm config set search.tokenizer {requested}"
        click.echo(
            click.style(
                f"error: search.tokenizer was saved, but the FTS index rebuild failed: "
                f"{scrub_text(str(e))}",
                fg="red",
            )
        )
        click.echo(
            click.style(
                f"Searches tokenize with {effective} against an index built the old way "
                f"until a rebuild succeeds. Re-run '{retry_cmd}' to retry.",
                fg="red",
            )
        )
        raise SystemExit(1) from None

    # ``set_fts_tokenizer`` is not the last word: tokenizing with kiwipiepy when
    # it is not installed silently falls back to unicode61 mid-rebuild, so the name
    # we asked for is not necessarily the name the rows were built under. Read
    # back what actually ran, and name *that* in the success line — announcing
    # the requested name and then retracting it two lines later is the same
    # class of false claim this whole fix is about.
    built = storage.fts_tokenizer_effective
    if built != effective:
        if fallback_step is not None:
            retry_step = fallback_step
        elif during_init:
            retry_step = (
                f"Install it and run 'mm config set search.tokenizer {effective}' "
                f"for a {effective} index."
            )
        else:
            retry_step = f"Install it and re-run this command for a {effective} index."
        click.echo(
            click.style(
                f"warning: FTS index rebuilt with {built} ({count} chunks) — {effective} "
                f"is unavailable (not installed), so the rebuild and every query in this "
                f"process fall back to {built}. {retry_step}",
                fg="yellow",
            )
        )
    elif effective != requested:
        click.echo(
            click.style(
                f"FTS index rebuilt with {effective} ({count} chunks) — the effective "
                f"tokenizer, not the requested {requested}.",
                fg="yellow",
            )
        )
    else:
        click.echo(f"FTS index rebuilt with {effective} ({count} chunks).")


def _rerank_restart_note(turned_off_provider: str | None) -> str:
    """What a ``rerank.*`` edit does not change: servers that are already running.

    *turned_off_provider* is the effective provider when the edit turned
    reranking off, else ``None``. The reranker factory ignores its case.
    """
    note = "Running MCP servers keep their current rerank settings until you restart them."
    if turned_off_provider is not None and turned_off_provider.lower() == "cohere":
        note += " They may still send search queries and candidate text to Cohere."
    return note


def _fresh_effective_config() -> Mem2MemConfig:
    """The config a fresh load would put in effect (file + env).

    ``migrate=False``: this is a read-only inspection pass, and the legacy
    ``auto_discover`` migration writes to disk — a reporting call must not
    mutate the file it is reporting on.
    """
    from memtomem.config_signature import build_fresh_config

    return build_fresh_config(
        migrate=False, strict_overrides=False, quiet=True, validate_profile=False
    )


def _effective_value(section_name: str, field_name: str) -> object:
    """The value a fresh load would put in effect for SECTION.FIELD."""
    return getattr(getattr(_fresh_effective_config(), section_name), field_name)


@dataclass(frozen=True)
class _EgressSnapshot:
    """Remote inference in effect: endpoints, plus features that feed them.

    ``rerank.enabled`` and ``indexing.auto_summarize`` are the settable keys
    that can start sending text off the machine: the first adds the Cohere
    endpoint, the second sends note text to an already configured remote LLM.
    Both are compared on the *effective* config, so a value saved but shadowed
    by an environment variable reports nothing new here (``_effect_lines``
    already says it is shadowed).
    """

    endpoints: tuple[InferenceEndpoint, ...]
    auto_summarize: bool

    @classmethod
    def of(cls, cfg: Mem2MemConfig) -> _EgressSnapshot:
        return cls(
            endpoints=tuple(remote_endpoints(cfg.embedding, cfg.llm, cfg.rerank)),
            auto_summarize=bool(cfg.indexing.auto_summarize),
        )

    def new_egress_lines(self, after: _EgressSnapshot) -> list[str]:
        """Lines for remote inference that *after* has and this snapshot did not."""
        lines = [
            f"Remote inference: {ep.describe()}."
            for ep in after.endpoints
            if ep not in self.endpoints
        ]
        if after.auto_summarize and not self.auto_summarize:
            lines += [
                f"Remote inference: indexing.auto_summarize sends note text to "
                f"llm provider {ep.provider} at {ep.host}."
                for ep in after.endpoints
                if ep.component == "llm"
            ]
        return lines


def _effect_lines(
    key: str,
    section_name: str,
    field_name: str,
    coerced: object,
    receipt: SaveReceipt,
    effective: object,
) -> list[str]:
    """Report what the write actually achieved (issue #2108).

    ``config set`` writes ``config.json``, which env vars outrank, and
    ``save_config_overrides`` prunes any value matching the lower layers on
    purpose (PR #256, so env-sourced values don't drag-pin into the file).
    Both behaviours are correct and both make a bare ``old -> new`` line a
    claim the command cannot back up. Say which one happened instead.

    Facts only: the before/after pins come from the save receipt (captured
    under the write lock), and ``effective`` is measured by a fresh load
    (``_effective_value``) rather than inferred from which layer we think
    supplied it. It is passed in rather than measured here so the caller's FTS
    rebuild acts on the same reading this report describes.
    """
    from memtomem.config import MISSING, env_bindings_for

    bindings = env_bindings_for(section_name, field_name)
    binding = bindings[0] if bindings else None
    env_var = binding.name if binding is not None else None
    pruned = receipt.pruned(section_name, field_name)
    pinned_before = receipt.pinned_before(section_name, field_name)

    lines: list[str] = []
    if effective != coerced and binding is not None:
        # Name the variable, never read it: the actionable part is which knob
        # to unset. Quoted values go through the same mask as `old -> new`.
        # The remedy is the whole reason this line exists, so it has to name
        # every binding standing between the file and the reader (issue
        # #2390). Both shapes can bind one field at once, and clearing only
        # the winner hands the field to the other one rather than to
        # config.json — advice that looks like it worked.
        if len(bindings) > 1:
            # "in any case spelling" is load-bearing here for the same reason
            # it is in the single-binding branches: each shape can be exported
            # under several spellings, and this line names one per shape.
            remedy = (
                f"it applies once neither {bindings[0].name} nor {bindings[1].name} "
                f"supplies {field_name}, in any case spelling — clearing one of them "
                "hands the field to the other, not to the file."
            )
        elif binding.whole_section:
            # One variable, several fields: say so, because unsetting it is
            # wider than the key being reported.
            remedy = (
                "it applies once no case spelling of that name carries the field — drop "
                f"{field_name} from that JSON, or unset the variable to release every "
                "field it carries."
            )
        else:
            remedy = "it applies once no case spelling of that name is set."
        supplies = (
            f"carries {key} in its JSON payload and takes precedence"
            if binding.whole_section
            else "is set and takes precedence"
        )
        lines.append(
            click.style(
                f"warning: {binding.name} {supplies} — the effective value is "
                f"still {_masked(key, effective)}. config.json holds your value and "
                f"{remedy}",
                fg="yellow",
            )
        )
    elif effective != coerced:
        # No higher-precedence layer to blame: the value did not survive a
        # reload. Report that, rather than inventing a source.
        lines.append(
            click.style(
                f"warning: a fresh load does not put {key} at "
                f"{_masked(key, coerced)} — the effective value is "
                f"{_masked(key, effective)}. Run 'mm config show' and check the "
                f"log for the reason.",
                fg="yellow",
            )
        )

    if receipt.pinned_after(section_name, field_name) is MISSING:
        # Nothing was stored. Whether or not a pin was displaced, the caller's
        # value now rests on a layer they did not set, and unsetting that layer
        # takes it away — so say it even on a clean file.
        lower = "a lower layer (default, embedding profile, or config.d)"
        where = f"{env_var} or {lower}" if env_var else lower
        displaced = (
            f" (it held {_masked(key, pinned_before)})" if pruned else " (it had no entry for it)"
        )
        lines.append(
            click.style(
                f"note: config.json does not pin {key}{displaced} — "
                f"{_masked(key, coerced)} already comes from {where}, so the "
                f"delta-only write had nothing to store. Use 'mm config unset {key}' "
                f"when removal is the goal.",
                fg="yellow",
            )
        )
    return lines


def _masked(key: str, value: object) -> str:
    """Mask secrets before escaping a value for the CLI's text-only reports."""
    return _one_line(mask_secrets(value, key))


def _unpinned_sources(keys: list[str]) -> dict[str, str]:
    """What actually supplies each key, now that ``config.json`` does not pin it.

    ``unset`` used to answer "already at default" for every key the file had no
    entry for. That is a claim about the *effective* value, and ``config.json``
    is only one of the layers that can set it: a ``config.d`` fragment or a
    ``MEMTOMEM_*`` variable supplies the field just as well, and the command
    then reported a default the stack was not using. Measure instead of
    assuming, the way ``mm config set`` already does (issue #2108).

    What is reported is bounded by what can be shown. An environment binding is
    named because :func:`memtomem.config.env_bindings_for` resolves it exactly
    and it outranks the file either way. Everything else gets the value and no
    provenance: a non-default value does not prove a fragment wrote it. Two
    measured counterexamples, in neither of which a ``config.d`` directory even
    existed — the E5 embedding profile derives ``indexing.max_chunk_tokens``,
    and a legacy ``rerank.top_k`` in ``config.json`` migrates into
    ``rerank.min_pool``, so there the file *is* the source of a key it holds no
    entry for. Naming a fragment in either case sends the reader to a file that
    is not there.

    One load answers every key, and the whole diagnosis is optional: it runs
    after the write, so a config the loaders cannot build must not turn a
    completed unset into a failure. Keys it cannot speak to are left out and
    the caller falls back to naming only what it saw itself.
    """
    from pydantic import ValidationError as PydanticValidationError

    from memtomem.config import env_bindings_for
    from memtomem.config_signature import build_fresh_config

    out: dict[str, str] = {}
    try:
        # The canonical load, not a hand-built stack: it ends with
        # ``apply_e5_defaults``, which fires on the *file* layers selecting an
        # E5 model. Rebuilding the steps by hand skipped it, and a config.json
        # naming ``intfloat/multilingual-e5-small`` then read
        # ``indexing.max_chunk_tokens`` as 512 while the app used 384 — so the
        # note said "already at default" about a value nothing resolves to,
        # which is the very bug this helper exists to end.
        #
        # ``strict_overrides=False`` is belt-and-braces rather than load
        # bearing: ``config_unset`` refuses a non-object ``config.json`` before
        # it ever gets here, so flipping the flag changes no observable output.
        # It stays off because this is a reporting path -- see below.
        cfg = build_fresh_config(migrate=False, strict_overrides=False)
    except Exception:  # noqa: BLE001 - reporting only; see the docstring
        return out

    for key in keys:
        section_name, _, field_name = key.partition(".")
        try:
            section = getattr(cfg, section_name)
            effective = getattr(section, field_name)
            # Compared against a newly constructed section's declared defaults.
            # The class is read off the live object rather than looked up by
            # name, so the two sides cannot be different models; the
            # construction itself reruns the field factories and validators.
            default = getattr(type(section)(), field_name)
        except (AttributeError, TypeError, PydanticValidationError):
            continue

        bindings = env_bindings_for(section_name, field_name)
        if bindings:
            carries = "carries it in its JSON payload" if bindings[0].whole_section else "is set"
            out[key] = (
                f"nothing to remove — {bindings[0].name} {carries} and supplies "
                f"{_masked(key, effective)}"
            )
        elif effective == default:
            out[key] = "already at default"
        else:
            # The value, not a layer: that it differs from the default does not
            # establish where it came from. See the docstring.
            out[key] = f"nothing to remove — a fresh load puts it at {_masked(key, effective)}"
    return out


def _canonical_unset_keys() -> set[str]:
    """Union of generic mutable fields and dedicated-endpoint fields.

    ``mm config set`` targets ``MUTABLE_FIELDS`` only (generic mutation
    bypasses the indexing/validation side-effects those endpoints carry).
    ``mm config unset`` additionally covers ``_EXTRA_MUTATION_FIELDS``
    (currently ``indexing.memory_dirs``) — removal is not a mutation and
    is precisely what resolves the machine-migration leftover case.
    """
    canonical = {f"{sec}.{f}" for sec, fs in MUTABLE_FIELDS.items() for f in fs}
    canonical |= {f"{sec}.{f}" for sec, fs in _EXTRA_MUTATION_FIELDS.items() for f in fs}
    return canonical


def _suggest_key(key: str, canonical: set[str]) -> str | None:
    import difflib

    # A field name that is an exact fragment of a canonical one beats edit
    # distance: 'search.top_k' lives inside 'search.default_top_k', while
    # difflib ranks the shorter 'search.rrf_k' higher (#1993).
    section, _, field = key.partition(".")
    if len(field) >= 3:
        contained = [
            c for c in canonical if c.startswith(f"{section}.") and field in c.split(".", 1)[1]
        ]
        # Only a unique fragment match is a suggestion. 'indexing.chunk_tokens'
        # sits inside min_/max_/target_chunk_tokens equally, so naming one would
        # be a confident guess at which the user meant — and falling through to
        # edit distance just launders the same guess. Say nothing instead; the
        # `config set` caller lists the section's fields either way.
        if contained:
            return contained[0] if len(contained) == 1 else None

    # ``canonical`` is a set, so sort before ranking — difflib keeps the first
    # of equally-close candidates, which would otherwise be a hash-order winner.
    match = difflib.get_close_matches(key, sorted(canonical), n=1, cutoff=0.7)
    return match[0] if match else None


# Non-mutable keys whose value a command actually *asks the user for*. That is
# a narrower bar than "the wizard writes this key": ``mm init`` also emits
# ``embedding.base_url``, ``storage.backend`` and ``rerank.provider``, but
# hardcodes them — telling someone to re-run the wizard to reach a value it
# will never prompt for is a wasted trip, and pointing at it for a key it
# never touches at all (``llm.api_key``) is worse. Everything else recognized
# but non-mutable gets the file-edit remedy instead of a slogan.
_DEDICATED_REMEDIES: dict[str, str] = {
    "embedding.provider": "re-run 'mm init'",
    "embedding.model": "re-run 'mm init'",
    "embedding.api_key": "re-run 'mm init'",
    "storage.sqlite_path": "re-run 'mm init'",
    "indexing.project_memory_dirs": "run 'mm mem init' in the project",
    "rerank.model": "re-run 'mm init'",
}

# Changing these after content is indexed strands the stored vectors, so the
# remedy is two steps, not one (docs/guides/embeddings.md). The membership is
# the union of every input the mismatch check reads: the stored
# dimension/provider/model metadata compared in the storage layer, plus
# ``embedding_policy_fingerprint`` (config.py:172), which is what puts
# ``max_sequence_tokens`` here even though no command writes it — so this set
# is not a subset of ``_DEDICATED_REMEDIES``.
_RESET_AFTER_CHANGE = {
    "embedding.provider",
    "embedding.model",
    "embedding.dimension",
    "embedding.max_sequence_tokens",
}

# A hand edit that moves only one of these lands a half-configured embedder
# (``provider=ollama`` with ``model=""``/``dimension=0``, or an ONNX model
# other than multilingual-e5-small with ``dimension=0`` — an ONNX config with
# no model now resolves to E5 and its 384 dimensions) that no gate calls a
# mismatch — ``mm embedding-reset`` compares DB against config and reports
# "in sync" because both are the broken tuple. The wizard sets all three from
# one model choice, which is why it stays the first remedy.
_COUPLED_EMBEDDING_FIELDS = {
    "embedding.provider",
    "embedding.model",
    "embedding.dimension",
}

# Non-mutable keys that a live, settable key has replaced. Sending someone to
# the config file for one of these is a dead end: the override loader only
# warns about the deprecated spelling, it does not carry the value over to the
# successor (measured — ``rerank.top_k: 42`` in config.json leaves
# ``min_pool`` at its default). Name the successor instead.
_DEPRECATED_REPLACEMENTS: dict[str, str] = {"rerank.top_k": "rerank.min_pool"}


def _is_config_model_field(section_name: str, field_name: str) -> bool:
    """True when SECTION.FIELD is a real config field that just isn't mutable.

    Distinguishes a restart-required field (``embedding.provider``) from a typo
    (``embedding.provdier``) so the caller can name the right remedy instead
    of a fuzzy guess.
    """
    from memtomem.config import Mem2MemConfig

    section_field = Mem2MemConfig.model_fields.get(section_name)
    if section_field is None:
        return False
    section_model = section_field.annotation
    model_fields = getattr(section_model, "model_fields", None)
    return isinstance(model_fields, dict) and field_name in model_fields


def _rejection_lines(key: str, section_name: str, field_name: str, allowed: set[str]) -> list[str]:
    """Build the ``config set`` rejection message for a non-mutable KEY.

    A bare "not a mutable field" is a dead end: the same value is spelled
    ``--top-k`` on ``mm init``, ``Top-K`` in ``mm status``, and
    ``search.default_top_k`` here (issue #1993). Name the near miss, the
    section's settable fields, and where to read current values.

    A field that exists on the model but is restart-required
    (``embedding.provider``, ``llm.api_key``) needs the opposite of a near
    miss: the key is spelled correctly and the user needs the path that *does*
    change it — a dedicated command where one exists, the config file
    otherwise (issue #2062).
    """
    lines = []
    if field_name in _EXTRA_MUTATION_FIELDS.get(section_name, set()):
        lines.append(
            click.style(
                f"{key}: not a mutable field — re-run 'mm init', set "
                f"MEMTOMEM_INDEXING__MEMORY_DIRS, or add the path from the Web UI "
                f"(Sources). 'mm config unset {key}' clears it.",
                fg="red",
            )
        )
        return lines

    replacement = _DEPRECATED_REPLACEMENTS.get(key)
    if replacement is not None:
        lines.append(
            click.style(
                f"{key}: deprecated and not settable — use "
                f"'mm config set {replacement} <value>' instead.",
                fg="red",
            )
        )
        return lines

    if _is_config_model_field(section_name, field_name):
        from memtomem.config import _override_path

        remedy = _DEDICATED_REMEDIES.get(key)
        edit = f"edit {_override_path()}"
        if key in _COUPLED_EMBEDDING_FIELDS:
            edit += " (provider, model and dimension must be set together)"
        detail = edit if remedy is None else f"{remedy}, or {edit}"
        detail += " and restart"
        if key in _RESET_AFTER_CHANGE:
            # Bare ``embedding-reset`` is ``--mode status`` — non-destructive
            # with respect to stored vectors (it does open the DB) — and
            # prints the destructive follow-up itself when there is a
            # mismatch — the safe entry point, so name it and stop there.
            detail += "; 'mm embedding-reset' then reports whether indexed content needs a reset"
        lines.append(click.style(f"{key}: not settable at runtime — {detail}.", fg="red"))
        if allowed:
            lines.append(f"Mutable fields in [{section_name}]: {', '.join(sorted(allowed))}")
        lines.append("Run 'mm config show' to see current values.")
        return lines

    settable = {f"{sec}.{f}" for sec, fs in MUTABLE_FIELDS.items() for f in fs}
    suggestion = _suggest_key(key, settable)
    if suggestion is not None:
        lines.append(
            click.style(f"{key}: not a mutable field (did you mean '{suggestion}'?)", fg="red")
        )
    else:
        lines.append(click.style(f"{key}: not a mutable field", fg="red"))

    if allowed:
        lines.append(f"Mutable fields in [{section_name}]: {', '.join(sorted(allowed))}")
    else:
        lines.append(f"Mutable sections: {', '.join(sorted(MUTABLE_FIELDS))}")
    lines.append("Run 'mm config show' to see current values.")
    return lines


@config.command("unset")
@click.argument("keys", nargs=-1, required=True)
def config_unset(keys: tuple[str, ...]) -> None:
    """Remove config.json overrides for the given KEYs (e.g., 'mmr.enabled').

    Targeted, idempotent removal: each KEY is ``section.field`` form.
    Canonical keys that aren't currently pinned exit 0 with an
    informational note; unknown keys exit 1 (with a suggestion when close
    to a canonical key). When every override is removed the config file
    itself is deleted. For a wholesale reset of wizard-untouched keys, use
    ``mm init --fresh``.
    """
    from memtomem.config import (
        UnusableConfigFileError,
        _atomic_write_json,
        _config_write_lock,
        _override_path,
        _relativize_config_paths_in_place,
    )

    canonical = _canonical_unset_keys()
    path = _override_path()

    lines: list[str] = []
    unpinned: list[tuple[int, str]] = []
    removed_extra_mutation = False
    removed_rerank: set[str] = set()
    any_skip = False

    # Hold the sidecar lock across read→merge→write (incl. the empty-file
    # removal) so a concurrent writer can't clobber our unset (issue #1567).
    try:
        with _config_write_lock(path):
            existing: dict = {}
            if path.exists():
                try:
                    existing = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    click.echo(
                        click.style(
                            f"Cannot read {path}: malformed JSON ({exc}). "
                            "Run 'mm init --fresh' or edit the file manually.",
                            fg="red",
                        )
                    )
                    raise SystemExit(1) from None
                if not isinstance(existing, dict):
                    click.echo(
                        click.style(
                            f"Cannot read {path}: malformed top-level value "
                            "(expected object). Run 'mm init --fresh' or edit the "
                            "file manually.",
                            fg="red",
                        )
                    )
                    raise SystemExit(1)

            for key in keys:
                if key not in canonical:
                    any_skip = True
                    suggestion = _suggest_key(key, canonical)
                    if suggestion is not None:
                        lines.append(
                            click.style(
                                f"Skipped {key}: not set (did you mean '{suggestion}'?)",
                                fg="yellow",
                            )
                        )
                    else:
                        lines.append(click.style(f"Skipped {key}: not set", fg="yellow"))
                    continue

                section, field = key.split(".", 1)
                section_data = existing.get(section)
                if isinstance(section_data, dict) and field in section_data:
                    section_data.pop(field)
                    if not section_data:
                        existing.pop(section, None)
                    lines.append(f"Removed: {key}")
                    if field in _EXTRA_MUTATION_FIELDS.get(section, set()):
                        removed_extra_mutation = True
                    if section == "rerank":
                        removed_rerank.add(field)
                else:
                    # Diagnosed after the lock: saying which layer supplies the
                    # value needs a config load, and that must not happen while
                    # holding the write lock.
                    unpinned.append((len(lines), key))
                    lines.append("")

            if existing:
                _relativize_config_paths_in_place(existing)
                _atomic_write_json(path, existing)
            elif path.exists():
                path.unlink()
                lines.append("Note: config.json now empty, file removed.")
    except UnusableConfigFileError as exc:
        click.echo(click.style(str(exc), fg="red"))
        raise SystemExit(1) from None
    except TimeoutError:
        click.echo(
            click.style(
                f"Could not lock {path}: another process is writing config. Retry in a moment.",
                fg="red",
            )
        )
        raise SystemExit(1) from None

    if unpinned:
        sources = _unpinned_sources([key for _, key in unpinned])
        for index, key in unpinned:
            lines[index] = f"Unset: {key} ({sources.get(key, 'nothing to remove')})"

    for line in lines:
        click.echo(line)

    if removed_extra_mutation:
        click.echo(
            click.style(
                "Warning: indexing.memory_dirs is normally managed via "
                "dedicated endpoints. Run 'mm status' and check 'User sources' "
                "to verify; run 'mm index' if the list changed materially.",
                fg="yellow",
            )
        )

    if removed_rerank:
        turned_off_provider = None
        if "enabled" in removed_rerank:
            # The key is already removed, so a config that does not load must
            # not turn the command into a failure.
            try:
                rerank = _fresh_effective_config().rerank
                turned_off_provider = None if rerank.enabled else rerank.provider
            except Exception:  # noqa: BLE001 - reporting only
                turned_off_provider = None
        click.echo(click.style(_rerank_restart_note(turned_off_provider), fg="yellow"))

    if any_skip:
        raise SystemExit(1)
