"""What the shell can complete from the configuration, the peer directory and the store.

Each completer is the ``shell_complete`` of a parameter in messnet.cli or messnet.cli_config.
They run while a command line is being typed, so they change nothing and whatever goes wrong
they say nothing.
"""

import logging
from collections.abc import Callable, Iterable, Iterator
from functools import wraps
from urllib.parse import unquote

import click
from click.shell_completion import CompletionItem

from messnet import claudehook, confedit, integrate_claude, peers, publish, store
from messnet.config import LOG_LEVELS, Config, load_config
from messnet.links import ENDPOINT_KINDS
from messnet.netdetect import DEFAULT_PROFILE
from messnet.schema import Schemas

Found = Iterable[tuple[str, str | None]]


def _config(ctx: click.Context) -> Config:
    """The configuration the command would get; click does not run the group itself to complete."""
    given = ctx.find_root().params
    return load_config(given.get("config_path"), **{k: given.get(k) for k in
                                                    ("node", "spool", "db", "state", "etc", "network")})


def _first_argument(ctx: click.Context, name: str) -> str | None:
    """The command's first argument, NAME, which click leaves unparsed while an option lacks its value."""
    return ctx.params.get(name) or next(iter(ctx.args), None)


def completer(find: Callable[[click.Context, str], Found]):
    """Make a ``shell_complete`` of a function that finds values, each with a help text (or None)."""

    @wraps(find)
    def shell_complete(ctx: click.Context, param: click.Parameter, incomplete: str) -> list[CompletionItem]:
        disabled = logging.root.manager.disable
        logging.disable()                    # the loaders warn of files they skip
        try:
            found = dict(find(ctx, incomplete))
            given = ctx.params.get(param.name) or () if param.multiple or param.nargs == -1 else ()
            return [CompletionItem(v, help=h) for v, h in sorted(found.items())
                    if v.startswith(incomplete) and v not in given and v.split() == [v]]
        except Exception:                    # a traceback would garble the command line being typed
            return []
        finally:
            logging.disable(disabled)

    return shell_complete


# --- events ---------------------------------------------------------------------------------

@completer
def complete_type(ctx, incomplete):
    """Types of the stored events."""
    return [(t, None) for t in store.known(_config(ctx).db, "type", incomplete)]


@completer
def complete_origin(ctx, incomplete):
    """Origins of the stored events."""
    return [(o, None) for o in store.known(_config(ctx).db, "origin", incomplete)]


@completer
def complete_schema_type(ctx, incomplete):
    """Types that have a schema."""
    return [(t, f"{source} schema") for t, source in Schemas(_config(ctx).etc).types().items()]


@completer
def complete_emit_type(ctx, incomplete):
    """Types that have a schema or were seen before."""
    cfg = _config(ctx)
    seen = {t: None for t in store.known(cfg.db, "type", incomplete)}
    return (seen | {t: f"{source} schema" for t, source in Schemas(cfg.etc).types().items()}).items()


@completer
def complete_subject(ctx, incomplete):
    """Latest subjects of the TYPE being emitted."""
    return [(s, None) for s in store.known_subjects(_config(ctx).db, _first_argument(ctx, "type"), incomplete)]


def _state_names(ctx, pattern: str) -> Found:
    return [(unquote(p.name), None) for p in _config(ctx).state.glob(pattern) if p.is_dir()]


@completer
def complete_state_type(ctx, incomplete):
    """Types that have state files."""
    return _state_names(ctx, "*")


@completer
def complete_state_origin(ctx, incomplete):
    """Origins that have state files."""
    return _state_names(ctx, "*/*")


@completer
def complete_publisher(ctx, incomplete):
    """Where this node publishes."""
    specs = [publish.check_publish(dict(s)) for s in _config(ctx).publish]
    return [(f"unix:{s['path']}" if s["kind"] == "unix" else s["addr"], "this node") for s in specs]


# --- peers and networks -----------------------------------------------------------------------

def _peers(cfg: Config) -> dict[str, str]:
    """Other nodes that have a peer file or a link in the config, with their link kinds."""
    kinds = {name: [k for k in ENDPOINT_KINDS if rec.get(k)] for name, rec in peers.load_peers(cfg.etc).items()}
    for spec in cfg.links:
        if spec.get("peer"):
            kinds.setdefault(spec["peer"], []).append(spec["kind"])
    return {name: ",".join(dict.fromkeys(ks)) for name, ks in kinds.items() if name != cfg.node}


def _networks(cfg: Config) -> dict[str, str]:
    """Network profiles, with the link kinds they allow."""
    nets = {p["name"]: p for p in [DEFAULT_PROFILE, *peers.load_networks(cfg.etc)]}
    return {name: ",".join(p.get("links", DEFAULT_PROFILE["links"])) for name, p in nets.items()}


def _comma_list(names: dict[str, str], incomplete: str) -> Found:
    """Complete the last term of a comma list with one of NAMES not yet in it."""
    before, comma, _ = incomplete.rpartition(",")
    return [(before + comma + n, text) for n, text in names.items() if n not in before.split(",")]


@completer
def complete_peer(ctx, incomplete):
    """Other nodes."""
    return _peers(_config(ctx)).items()


@completer
def complete_linked_peer(ctx, incomplete):
    """Nodes that the config has links to, of KIND if it is given."""
    kind = _first_argument(ctx, "kind")
    return [(s["peer"], "linked") for s in _config(ctx).links if s.get("peer") and kind in (None, s["kind"])]


@completer
def complete_network(ctx, incomplete):
    """Network profiles."""
    return _networks(_config(ctx)).items()


@completer
def complete_networks(ctx, incomplete):
    """A comma list of network profiles."""
    return _comma_list(_networks(_config(ctx)), incomplete)


def _endpoints(ctx, kind: str) -> Iterator[tuple[str, dict]]:
    """(node, endpoint) for each known way to reach another node by KIND; for 'config add', only
    those of its --host (without it the endpoint is a new one of this node)."""
    cfg = _config(ctx)
    adding = ctx.parent.command.name == "add"
    host = ctx.parent.params.get("host")
    found = [(name, {"id": rec.get("id"), **ep})
             for name, rec in peers.load_peers(cfg.etc).items() for ep in rec.get(kind, [])]
    found += [(s.get("peer") or "configured link", s) for s in cfg.links if s.get("kind") == kind]
    for name, ep in found:
        if name != cfg.node and (name == host or not adding):
            yield name, ep


def complete_endpoint(kind: str, field: str):
    """Values of FIELD in the known endpoints of KIND."""

    @completer
    def complete(ctx, incomplete):
        # The ID given to 'connect iroh', if completing its options.
        node_id = _first_argument(ctx, "id") if ctx.command.name == "iroh" else None
        for name, ep in _endpoints(ctx, kind):
            if node_id in (None, ep.get("id")):
                value = ep.get(field) or []
                for v in value if isinstance(value, list) else [value]:
                    yield v, name

    return complete


@completer
def complete_secret(ctx, incomplete):
    """Names (only) of the files in the secrets directory."""
    return [(p.name, None) for p in _config(ctx).secrets.iterdir() if p.is_file() and not p.name.startswith(".")]


# --- editing the config -------------------------------------------------------------------------

def _where(ep: dict) -> str | None:
    """The gist of an endpoint.  Of a command only the program, as its arguments may be secret."""
    if argv := ep.get("argv"):
        return (argv.split() if isinstance(argv, str) else argv)[0]
    return ep.get("target") or ep.get("addr") or " ".join(ep.get("addrs", [])) or ep.get("mode")


@completer
def complete_method(ctx, incomplete):
    """Numbers of the methods of KIND that 'config remove' can remove."""
    if ctx.params.get("remove_all"):
        return []
    cfg = _config(ctx)
    host = ctx.params.get("host") or cfg.node
    methods = (confedit.own_methods({"advertise": cfg.advertise}) if host == cfg.node
               else confedit.links_to({"links": cfg.links}, host))
    return [(str(i), _where(ep)) for i, ep in enumerate(methods.get(ctx.params["kind"], []), 1)]


@completer
def _complete_setting(ctx, incomplete):
    key = ctx.params["key"]
    if key == "log_level":
        return [(level, None) for level in LOG_LEVELS]
    if key == "network":
        return _networks(_config(ctx)).items()
    if key == "peers":
        return _comma_list(_peers(_config(ctx)), incomplete)
    if confedit.SCALARS[key] is bool:
        return [("true", None), ("false", None)]
    return []


def complete_setting(ctx, param, incomplete):
    """The VALUE of 'config set KEY'."""
    key = ctx.params.get("key")
    if confedit.SCALARS.get(key) == "dir":
        return [CompletionItem(incomplete, type="dir")]
    if key in ("db", "key", "log", "latest", "gonc_bin"):
        return [CompletionItem(incomplete, type="file")]
    return _complete_setting(ctx, param, incomplete)


def _hooks(ctx, announced: bool) -> Found:
    """Claude Code hooks that the config has announced, or not."""
    wanted = integrate_claude.wanted_events(_config(ctx).integrate.get("claude", {}))
    return [(name, None) for name in claudehook.EVENTS if (name in wanted) == announced]


@completer
def complete_enable(ctx, incomplete):
    """Hooks not announced yet."""
    return _hooks(ctx, False)


@completer
def complete_disable(ctx, incomplete):
    """Hooks that are announced."""
    return _hooks(ctx, True)
