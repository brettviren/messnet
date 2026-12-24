"""messnet command line interface (Click commands only; logic lives in library modules)."""

import asyncio
import contextlib
import json
import logging
import signal
import sqlite3
import sys
from pathlib import Path

import click

from messnet import claudehook, completers, daemon, daemonize, install, integrate, integrate_claude, lock, logsetup, manager, netdetect, peers, sdnotify, state, subscribe
from messnet.cli_config import config_grp
from messnet.completions import add_completions
from messnet.config import config_file, load_config
from messnet.event import EventError, default_source, dumps, parse_assignments
from messnet.filters import parse_since
from messnet.links import check_spec, keep_link, link_label, run_link, serve_tcp
from messnet.node import Node
from messnet.replicate import LINK_EVENT, LINK_SCOPES
from messnet.schema import SchemaError, check_file

CONTEXT = {"help_option_names": ["-h", "--help"]}


def _node(ctx: click.Context) -> Node:
    try:
        node = Node(ctx.obj)
    except (OSError, sqlite3.Error) as err:
        raise click.ClickException(f"cannot open the event store {ctx.obj.db}: {err}") from err
    ctx.call_on_close(node.close)
    return node


def _run_async(coro) -> None:
    """Run CORO; SIGTERM / SIGINT cancel it so sessions shut down cleanly."""
    async def main():
        task = asyncio.ensure_future(coro)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, task.cancel)
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(main())


def _format_text(ev: dict) -> str:
    data = json.dumps(ev.get("data"), ensure_ascii=False) if "data" in ev else ""
    return f"{ev['time']} {ev['origin']} {ev['type']} {ev.get('subject') or '-'} {data}".rstrip()


def _echo_events(events, fmt: str) -> None:
    for ev in events:
        click.echo(dumps(ev) if fmt == "json" else _format_text(ev))


@click.group(context_settings=CONTEXT, invoke_without_command=True)
@click.option("-c", "--config", "config_path", type=click.Path(dir_okay=False),
              help="Config file (default $MESSNET_CONFIG or ~/.config/messnet/config.toml).")
@click.option("--node", help="Node name (default HOST.USER).")
@click.option("--spool", type=click.Path(file_okay=False), help="Shared ('all' scope) spool directory.")
@click.option("--db", type=click.Path(dir_okay=False), help="Local SQLite store.")
@click.option("--state", type=click.Path(file_okay=False), help="Materialized state directory.")
@click.option("--etc", type=click.Path(file_okay=False), help="Shared peers/networks directory.")
@click.option("-n", "--network", shell_complete=completers.complete_network,
              help="Force a network profile instead of detecting one.")
@click.option("-v", "--verbose", count=True, help="More logging to stderr (repeatable).")
@click.pass_context
def cli(ctx, config_path, node, spool, db, state, etc, network, verbose):
    """Multi-host event notification network."""
    logging.basicConfig(stream=sys.stderr, format="messnet: %(levelname)s %(message)s",
                        level=[logging.WARNING, logging.INFO, logging.DEBUG][min(verbose, 2)])
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())
        ctx.exit()
    if ctx.invoked_subcommand == "completions":
        return  # needs no config, so works even when the config is broken
    ctx.meta["config_file"] = config_file(config_path)
    ctx.meta["global_opts"] = dict(config_path=config_path, node=node, spool=spool, db=db, state=state,
                                   etc=etc, network=network)
    try:
        ctx.obj = load_config(config_path, must_exist=ctx.invoked_subcommand not in ("config", "uninstall"),
                              node=node, spool=spool, db=db, state=state, etc=etc, network=network)
    except (OSError, ValueError) as err:
        raise click.ClickException(str(err)) from err


@cli.command(context_settings=CONTEXT, no_args_is_help=True)
@click.argument("type", required=False, shell_complete=completers.complete_emit_type)
@click.argument("assignments", nargs=-1)
@click.option("-s", "--subject", shell_complete=completers.complete_subject,
              help="Event subject (what within the source it is about).")
@click.option("--scope", type=click.Choice(["host", "lan", "all"]), default="all", show_default=True,
              help="How far the event may travel.")
@click.option("-P", "--producer", default="cli", show_default=True, help="Producer name used in the default source.")
@click.option("--source", help="Explicit CloudEvents source URI.")
@click.option("-d", "--data", "data_json", help="Event data as a JSON value ('-' reads stdin).")
@click.option("--stdin", "from_stdin", is_flag=True,
              help="Read JSON lines, each a partial event with at least \"type\".")
@click.option("-p", "--print", "echo", is_flag=True, help="Print the emitted event(s).")
@click.option("--validate/--no-validate", default=True, show_default=True,
              help="Check data against the type's schema, if it has one.")
@click.pass_context
def emit(ctx, type, assignments, subject, scope, producer, source, data_json, from_stdin, echo, validate):
    """Emit an event of TYPE with data from key=value / key:=json ASSIGNMENTS.

    \b
    messnet emit backup.run.v1 -s push phase=push result=ok
    messnet emit host.load.v1 load:=0.42
    producer | messnet emit --stdin
    """
    node = _node(ctx)
    try:
        if from_stdin:
            events = [node.emit_object(json.loads(line), validate) for line in sys.stdin if line.strip()]
        else:
            if not type:
                raise click.UsageError("TYPE is required unless --stdin is given")
            data = parse_assignments(list(assignments)) or None
            if data_json is not None:
                data = json.loads(sys.stdin.read() if data_json == "-" else data_json)
            events = [node.emit(type, data, subject=subject, scope=scope, validate=validate,
                                source=source or default_source(producer))]
    except (EventError, json.JSONDecodeError) as err:
        raise click.ClickException(str(err)) from err
    except (OSError, sqlite3.Error) as err:      # spool or store not writable
        raise click.ClickException(f"cannot record the event: {err}") from err
    if echo:
        _echo_events(events, "json")


@cli.command(context_settings=CONTEXT, no_args_is_help=True)
@click.option("-t", "--type", "types", multiple=True, shell_complete=completers.complete_type,
              help="Type glob, e.g. 'backup.*' (repeatable).")
@click.option("-o", "--origin", shell_complete=completers.complete_origin,
              help="Only events from this origin node.")
@click.option("--since", help="Only events newer than an age (30m, 2h, 1d) or ISO time.")
@click.option("-f", "--follow", is_flag=True, help="Keep printing new events as they arrive.")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json", show_default=True)
@click.pass_context
def tail(ctx, types, origin, since, follow, fmt):
    """Print stored events (use -t '*' for all)."""
    node = _node(ctx)
    try:
        since_ts = parse_since(since)
    except ValueError as err:
        raise click.BadParameter(str(err), param_hint="--since") from err
    try:
        _echo_events((ev for _, ev in node.follow(list(types), origin, since_ts, forever=follow)), fmt)
    except KeyboardInterrupt:
        pass


@cli.command(context_settings=CONTEXT)
@click.pass_context
def ingest(ctx):
    """Scan the spools for new events and store them."""
    click.echo(f"{_node(ctx).ingest()} new events")


@cli.command(context_settings=CONTEXT)
@click.pass_context
def vv(ctx):
    """Print this node's version vector (stream -> contiguous seq)."""
    for key, seq in sorted(_node(ctx).store.version_vector().items()):
        click.echo(f"{key} {seq}")


@cli.group("state", context_settings=CONTEXT, no_args_is_help=True)
def state_grp():
    """Materialized latest-event state for fast consumers."""


@state_grp.command("get", context_settings=CONTEXT)
@click.argument("types", nargs=-1, shell_complete=completers.complete_state_type)
@click.option("-o", "--origin", shell_complete=completers.complete_state_origin,
              help="Only state from this origin node.")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json", show_default=True)
@click.pass_context
def state_get(ctx, types, origin, fmt):
    """Print latest events matching type globs TYPES (default all)."""
    _echo_events(state.read(ctx.obj.state, list(types), origin), fmt)


@state_grp.command("update", context_settings=CONTEXT)
@click.option("--rebuild", is_flag=True, help="Reconsider all stored events, not only new ones.")
@click.pass_context
def state_update(ctx, rebuild):
    """Ingest the spool and write state files for new events."""
    node = _node(ctx)
    node.ingest()
    click.echo(f"{state.update(node.store, ctx.obj.state, rebuild)} state files written")


_scope_opt = click.option("--scope", type=click.Choice(LINK_SCOPES), default="all", show_default=True,
                          help="Link scope: 'lan' also carries lan-scoped events.")


@cli.command(context_settings=CONTEXT, no_args_is_help=True)
@click.option("--stdio", is_flag=True, help="Speak the protocol on stdin/stdout (for ssh).")
@click.option("--maintain/--no-maintain", default=True, show_default=True,
              help="Also ingest the spool and update state while linked.")
@_scope_opt
@click.pass_context
def link(ctx, stdio, maintain, scope):
    """Serve one replication session (remote end of ssh / cmd links)."""
    if not stdio:
        raise click.UsageError("only --stdio is supported")
    _run_async(daemon.run_stdio(_node(ctx), scope, maintain))


def _noop(*_args) -> None:
    pass


def _run_exclusive(ctx: click.Context, main, report=_noop, screen: bool = False) -> None:
    """Run the async MAIN(node, ready) as this store's one node service.

    MAIN calls READY() once it is up, which is when REPORT hears "started".  If another
    service holds the lock there is nothing to do: REPORT hears "running" and we succeed,
    which is what makes it safe for cron or systemd to start one over and over.  SCREEN (the
    debugging mode) is for a person watching, who is told instead.
    """
    path = lock.lock_path(ctx.obj.db)
    with contextlib.ExitStack() as stack:
        try:
            owner = stack.enter_context(lock.single_instance(path))
        except OSError as err:
            raise click.ClickException(f"cannot open the event store {ctx.obj.db}: {err}") from err
        if not owner:
            pid = lock.running_pid(path)
            if screen:
                raise click.ClickException(f"a node service is already running (pid {pid}); "
                                           "stop it with 'messnet serve -k'")
            report(True, "running", f"already running (pid {pid})" if pid else "already running")
            return
        logged = screen or logsetup.configure(ctx.obj.log, ctx.obj.log_level)
        where = "the screen" if screen else str(ctx.obj.log) if ctx.obj.log_level != "off" else "no log"
        note = "" if logged else "; warning: cannot write the log file"

        def ready() -> None:
            sdnotify.ready(f"serving node {ctx.obj.node}")      # under systemd's Type=notify
            report(True, "started", f"logging to {where}{note}")

        try:
            _run_async(main(_node(ctx), ready))
        except ValueError as err:
            raise click.ClickException(str(err)) from err


def _service_main(addrs, scope):
    """The coroutine function that runs the service for 'serve': everything the config says, or
    just the listeners given with -l."""
    if not addrs:
        return daemon.run

    async def main(node, ready):
        servers = [await serve_tcp(node, a, scope) for a in addrs]
        ready()
        try:
            await daemon.maintain(node)
        finally:
            for s in servers:
                s.close()

    return main


@cli.command(context_settings=CONTEXT)
@click.option("-l", "--listen", "addrs", multiple=True,
              help="HOST:PORT to also accept tcp links on (repeatable); without it, serve what the config says.")
@click.option("-f", "--foreground", is_flag=True, help="Stay in the foreground (for systemd); log as the daemon does.")
@click.option("-d", "--debug", is_flag=True, help="Stay in the foreground and log everything to the screen.")
@click.option("-k", "--kill", "kill_it", is_flag=True, help="Stop the running daemon, if there is one.")
@_scope_opt
@click.pass_context
def serve(ctx, addrs, foreground, debug, kill_it, scope):
    """Run the node service as a daemon: spool and state upkeep, links, peers.

    Starts a background daemon and returns.  Safe to run any number of times (from cron, say):
    if one is already running, nothing more happens.  Only one runs per store.  It logs to
    the file named by the 'log' setting (default ~/.cache/messnet/serve.log) and follows
    changes to the config file.  Without -l it serves what the config says; with -l, just
    those addresses.

    \b
    messnet serve          start the daemon (silent on success unless run from a terminal)
    messnet serve -k       stop it
    messnet serve -d       run in this terminal with debug logging, to see what it does
    messnet serve -f       run in the foreground, logging as the daemon does (systemd uses this)
    """
    path = lock.lock_path(ctx.obj.db)
    if kill_it:
        if foreground or debug or addrs:
            raise click.UsageError("-k/--kill cannot be combined with other options")
        pid = lock.stop(path)
        click.echo(f"messnet: stopped the daemon (pid {pid})" if pid else "messnet: no daemon is running")
        return
    main = _service_main(addrs, scope)
    if debug or foreground:
        if debug:
            logsetup.screen()
        _run_exclusive(ctx, main, screen=debug)
        return
    if pid := lock.running_pid(path):                    # already running: no need to fork
        if sys.stdout.isatty():
            click.echo(f"messnet: the daemon is already running (pid {pid})")
        return
    result = daemonize.start(lambda report: _run_exclusive(ctx, main, report))
    if not result.ok:
        raise click.ClickException(result.message)
    if sys.stdout.isatty():
        click.echo(f"messnet: {result.state} the daemon (pid {result.pid}); {result.message}")


@cli.group(context_settings=CONTEXT, no_args_is_help=True)
def connect():
    """Open a link to a peer and replicate until it closes."""


def _connect(ctx, spec: dict, keep: bool) -> None:
    try:
        check_spec(spec)
    except ValueError as err:
        raise click.UsageError(str(err)) from err
    node = _node(ctx)
    _run_async(keep_link(node, spec) if keep else run_link(node, spec))


_keep_opt = click.option("-k", "--keep", is_flag=True, help="Reconnect forever with backoff.")


@connect.command("tcp", context_settings=CONTEXT, no_args_is_help=True)
@click.argument("addr", shell_complete=completers.complete_endpoint("tcp", "addr"))
@_scope_opt
@_keep_opt
@click.pass_context
def connect_tcp(ctx, addr, scope, keep):
    """Link to a 'messnet serve' at HOST:PORT ADDR."""
    _connect(ctx, {"kind": "tcp", "addr": addr, "scope": scope}, keep)


@connect.command("ssh", context_settings=CONTEXT, no_args_is_help=True)
@click.argument("target", shell_complete=completers.complete_endpoint("ssh", "target"))
@click.option("--command", help="Remote command (default 'messnet link --stdio').")
@_scope_opt
@_keep_opt
@click.pass_context
def connect_ssh(ctx, target, command, scope, keep):
    """Link over ssh to TARGET (an ssh alias or user@host)."""
    _connect(ctx, {"kind": "ssh", "target": target, "command": command, "scope": scope}, keep)


@connect.command("cmd", context_settings=CONTEXT, no_args_is_help=True)
@click.argument("argv", nargs=-1, required=True)
@_scope_opt
@_keep_opt
@click.pass_context
def connect_cmd(ctx, argv, scope, keep):
    """Link over the stdin/stdout of a command, e.g. gonc (use -- before ARGV)."""
    _connect(ctx, {"kind": "cmd", "argv": list(argv), "scope": scope}, keep)


@connect.command("iroh", context_settings=CONTEXT, no_args_is_help=True)
@click.argument("id", shell_complete=completers.complete_endpoint("iroh", "id"))
@click.option("-a", "--addr", "addrs", multiple=True, shell_complete=completers.complete_endpoint("iroh", "addrs"),
              help="Direct HOST:PORT address of the peer (repeatable).")
@click.option("--relay", shell_complete=completers.complete_endpoint("iroh", "relay"),
              help="Relay URL the peer uses.")
@_scope_opt
@_keep_opt
@click.pass_context
def connect_iroh(ctx, id, addrs, relay, scope, keep):
    """Link over iroh to the node with endpoint ID."""
    spec = {"kind": "iroh", "id": id, "addrs": list(addrs), "scope": scope}
    if relay:
        spec["relay"] = relay
    _connect(ctx, spec, keep)


@connect.command("gonc", context_settings=CONTEXT, no_args_is_help=True)
@click.option("--secret", required=True, shell_complete=completers.complete_secret,
              help="Secret file name in the local secrets directory.")
@click.option("--mode", type=click.Choice(["tcp", "p2p"]), default="p2p", show_default=True)
@click.option("--addr", shell_complete=completers.complete_endpoint("gonc", "addr"),
              help="tcp mode: the responder's HOST:PORT.")
@click.option("--lan", is_flag=True, help="p2p mode: LAN broadcast discovery only.")
@click.option("--mqttsrv", shell_complete=completers.complete_endpoint("gonc", "mqttsrv"),
              help="p2p mode: rendezvous MQTT server(s), comma separated.")
@click.option("--stunsrv", shell_complete=completers.complete_endpoint("gonc", "stunsrv"),
              help="p2p mode: STUN server(s), comma separated.")
@_scope_opt
@_keep_opt
@click.pass_context
def connect_gonc(ctx, secret, mode, addr, lan, mqttsrv, stunsrv, scope, keep):
    """Link over gonc to a peer running a matching gonc_serve responder."""
    spec = {"kind": "gonc", "secret": secret, "mode": mode, "scope": scope}
    for key, value in (("addr", addr), ("lan", lan), ("mqttsrv", mqttsrv), ("stunsrv", stunsrv)):
        if value:
            spec[key] = value
    _connect(ctx, spec, keep)


@cli.command("id", context_settings=CONTEXT)
@click.pass_context
def id_cmd(ctx):
    """Print this node's id (public key; also its iroh endpoint id)."""
    from messnet import keys
    click.echo(keys.public_id(keys.load_seed(ctx.obj.key)))


@cli.command(context_settings=CONTEXT)
@click.pass_context
def run(ctx):
    """Run the node service in the foreground: like 'serve --foreground'."""
    _run_exclusive(ctx, daemon.run)


@cli.command("subscribe", context_settings=CONTEXT)
@click.option("-t", "--type", "types", multiple=True, shell_complete=completers.complete_type,
              help="Type glob, e.g. 'backup.*' (repeatable); default all.")
@click.option("-o", "--origin", shell_complete=completers.complete_origin,
              help="Only events from this origin node.")
@click.option("--replay", type=click.IntRange(0), default=0, show_default=True,
              help="First send the last N matching events.")
@click.option("-n", "--count", type=click.IntRange(1), help="Stop after N events.")
@click.option("--connect", "target", shell_complete=completers.complete_publisher,
              help="unix:PATH or HOST:PORT of a node's publisher (default: this node's).")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json", show_default=True)
@click.pass_context
def subscribe_cmd(ctx, types, origin, replay, count, target, fmt):
    """Print every event the node receives, as it arrives (a pure consumer of its publisher).

    Needs 'messnet serve' running.  Unlike 'tail -f' this talks to the daemon, so it sees
    events received over links the moment they arrive, and --connect can name another
    host's publisher (over ssh: ssh HOST messnet subscribe).  With no options it prints all.
    """
    async def main():
        shown = 0
        where = target or subscribe.default_target(ctx.obj)
        async for ev in subscribe.subscribe(where, types, origin, replay):
            _echo_events([ev], fmt)
            sys.stdout.flush()
            shown += 1
            if count and shown >= count:
                return

    try:
        _run_async(main())
    except subscribe.SubscribeError as err:
        raise click.ClickException(str(err)) from err


def _live_source(cfg, target, no_live) -> tuple[str | None, Path | None]:
    """Where a UI gets live events: the node's publisher (TARGET, or the configured one) and its
    'latest' file; neither with NO_LIVE."""
    if no_live:
        return None, None
    try:
        where = target or subscribe.default_target(cfg)
    except subscribe.SubscribeError:
        where = None
    return where, cfg.latest


@cli.command("tui", context_settings=CONTEXT)
@click.option("--connect", "target", shell_complete=completers.complete_publisher,
              help="unix:PATH or HOST:PORT of a node's publisher (default: this node's).")
@click.option("--no-live", is_flag=True, help="Follow the state files only; do not connect to the node.")
@click.pass_context
def tui_cmd(ctx, target, no_live):
    """Watch the network in a terminal: hosts or event types, their events, and the newest event.

    Reads the state files (so it works even if nothing is running) and, for live updates,
    the node's publisher or its 'latest' file.  h / t switch between the host and
    event-type views, Tab changes pane, r refreshes, q quits.
    """
    try:
        from messnet.tui import MessnetTui
    except ImportError as err:
        raise click.ClickException("the terminal UI needs the 'textual' package: install messnet with its 'tui' extra "
                                   "(uv tool install --editable '.[tui]', or pip install 'messnet[tui]')") from err
    cfg = ctx.obj
    where, latest = _live_source(cfg, target, no_live)
    MessnetTui(cfg.state, where, latest, cfg.node).run()


@cli.command("web", context_settings=CONTEXT)
@click.option("--bind", default="127.0.0.1", show_default=True, help="Address to listen on.")
@click.option("--port", type=click.IntRange(1, 65535), default=8765, show_default=True, help="Port to listen on.")
@click.option("--connect", "target", shell_complete=completers.complete_publisher,
              help="unix:PATH or HOST:PORT of a node's publisher (default: this node's).")
@click.option("--no-live", is_flag=True, help="Follow the state files only; do not connect to the node.")
@click.pass_context
def web_cmd(ctx, bind, port, target, no_live):
    """Serve the network to a web browser: hosts, events and the newest event.

    Shows what 'messnet tui' shows, at /hosts and /events, with lists that can be narrowed
    (fuzzy, glob or regex, per column) and ordered.  It has no login: it listens on this
    machine only unless --bind says otherwise, so anyone who can reach the port can read
    your events.
    """
    try:
        from messnet import feed, web
    except ImportError as err:
        raise click.ClickException("the web UI needs the 'flask' package: install messnet with its 'web' extra "
                                   "(uv tool install --editable '.[web]', or pip install 'messnet[web]')") from err
    cfg = ctx.obj
    where, latest = _live_source(cfg, target, no_live)
    updates = feed.LatestFeed(cfg.state, where, latest)
    updates.start()
    click.echo(f"messnet web: http://{bind}:{port}/", err=True)
    web.create_app(cfg.state, cfg.node, updates).run(host=bind, port=port, threaded=True)


@cli.command(context_settings=CONTEXT)
@click.option("--facts", "show_facts", is_flag=True, help="Also print the gathered network facts.")
@click.pass_context
def net(ctx, show_facts):
    """Show the detected network profile."""
    facts = netdetect.gather_facts()
    profile = netdetect.select_profile(peers.load_networks(ctx.obj.etc), facts, ctx.obj.network)
    out = {"profile": profile, "facts": facts} if show_facts else profile
    click.echo(json.dumps(out, indent=2))


@cli.group("peers", context_settings=CONTEXT, no_args_is_help=True)
def peers_grp():
    """The shared peer directory (etc/peers/*.toml)."""


@peers_grp.command("list", context_settings=CONTEXT)
@click.pass_context
def peers_list(ctx):
    """List known peers and the link kinds they advertise."""
    for name, rec in peers.load_peers(ctx.obj.etc).items():
        kinds = ",".join(k for k, v in rec.items() if isinstance(v, list) and v and isinstance(v[0], dict))
        click.echo(f"{name} {rec.get('updated', '-')} {kinds or '-'}")


@peers_grp.command("publish", context_settings=CONTEXT)
@click.pass_context
def peers_publish(ctx):
    """Write this node's peer file: its id and the 'advertise' endpoints."""
    node = _node(ctx)
    click.echo("published" if daemon.publish_self(node) else "unchanged")


@peers_grp.command("plan", context_settings=CONTEXT)
@click.pass_context
def peers_plan(ctx):
    """Show which links the manager would try, per peer, on this network."""
    profile, plan = manager.current_plan(_node(ctx), netdetect.gather_facts())
    click.echo(f"network: {profile['name']} links={','.join(profile['links'])} scope={profile['scope']}")
    for name, specs in plan.items():
        click.echo(f"{name}:" + ("" if specs else " (no usable links)"))
        for spec in specs:
            click.echo(f"  {spec['scope']:3} {link_label(spec)}")


@cli.command(context_settings=CONTEXT)
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="text", show_default=True)
@click.pass_context
def links(ctx, fmt):
    """Show the last reported state of each peer link (from 'run'/'serve')."""
    node = _node(ctx)
    state.update(node.store, ctx.obj.state)
    for ev in state.read(ctx.obj.state, [LINK_EVENT], ctx.obj.node):
        if fmt == "json":
            click.echo(dumps(ev))
            continue
        d = ev.get("data", {})
        extra = f" error={d['error']}" if d.get("error") else ""
        click.echo(f"{ev['subject']:20} {d.get('state', '?'):4} {ev['time']} {d.get('link', '')}{extra}")


@cli.command(context_settings=CONTEXT, no_args_is_help=True)
@click.option("--before", required=True, help="Prune events older than an age (90d) or ISO time.")
@click.option("--spool", "with_spool", is_flag=True,
              help="Also delete this node's spool files whose events are all pruned.")
@click.pass_context
def prune(ctx, before, with_spool):
    """Delete old events from the store (state files are kept)."""
    try:
        cutoff = parse_since(before)
    except ValueError as err:
        raise click.BadParameter(str(err), param_hint="--before") from err
    events, files = _node(ctx).prune(cutoff, with_spool)
    click.echo(f"pruned {events} events, {files} spool files")


@cli.command(context_settings=CONTEXT)
@click.pass_context
def gaps(ctx):
    """List missing seq ranges per stream (normally empty once links catch up)."""
    for key, ranges in sorted(_node(ctx).store.gaps().items()):
        click.echo(f"{key} " + " ".join(f"{lo}" if lo == hi else f"{lo}-{hi}" for lo, hi in ranges))


@cli.command(context_settings=CONTEXT)
@click.option("--yes", is_flag=True, help="Confirm: the current store is moved to *.bak.")
@click.pass_context
def rebuild(ctx, yes):
    """Rebuild the store from the spools (peers resend link-only events later)."""
    if not yes:
        raise click.UsageError("rebuild moves the store aside; pass --yes to confirm")
    click.echo(f"rebuilt store with {_node(ctx).rebuild()} events")


@cli.group("schema", context_settings=CONTEXT, no_args_is_help=True)
def schema_grp():
    """Payload schemas of event types (etc/schemas/<type>.json and built-ins)."""


@schema_grp.command("list", context_settings=CONTEXT)
@click.pass_context
def schema_list(ctx):
    """List the types that have a schema and where each comes from."""
    for type, source in _node(ctx).schemas.types().items():
        click.echo(f"{type} {source}")


@schema_grp.command("show", context_settings=CONTEXT, no_args_is_help=True)
@click.argument("type", shell_complete=completers.complete_schema_type)
@click.pass_context
def schema_show(ctx, type):
    """Print the schema of event TYPE."""
    try:
        schema = _node(ctx).schemas.load(type)
    except SchemaError as err:
        raise click.ClickException(str(err)) from err
    if schema is None:
        raise click.ClickException(f"no schema for {type!r}")
    click.echo(json.dumps(schema, indent=2, ensure_ascii=False))


@schema_grp.command("check", context_settings=CONTEXT, no_args_is_help=True)
@click.argument("files", nargs=-1, type=click.Path(dir_okay=False))
def schema_check(files):
    """Lint schema FILES: valid JSON Schema, file name is the type, description present."""
    bad = 0
    for file in files:
        problems = check_file(file)
        bad += bool(problems)
        for problem in problems:
            click.echo(f"{file}: {problem}")
    if bad:
        raise click.ClickException(f"{bad} of {len(files)} schema files have problems")


@cli.command(context_settings=CONTEXT)
@click.option("-t", "--type", "types", multiple=True, shell_complete=completers.complete_type,
              help="Type glob, e.g. 'backup.*' (repeatable).")
@click.option("-o", "--origin", shell_complete=completers.complete_origin,
              help="Only events from this origin node.")
@click.option("--since", help="Only events newer than an age (30m, 2h, 1d) or ISO time.")
@click.pass_context
def validate(ctx, types, origin, since):
    """Check stored events against their type's schema; exit 1 if any do not conform."""
    node = _node(ctx)
    try:
        since_ts = parse_since(since)
        results = list(node.schemas.audit(ev for _, ev in node.follow(list(types), origin, since_ts)))
    except ValueError as err:       # bad --since or a broken schema file
        raise click.ClickException(str(err)) from err
    bad = 0
    for ev, problems in results:
        if problems:
            bad += 1
            click.echo(f"{ev['origin']}/{ev.get('scope', 'all')}/{ev['seq']} {ev['type']}: " + "; ".join(problems))
    click.echo(f"{len(results)} events checked, {bad} invalid", err=True)
    ctx.exit(1 if bad else 0)


def _install_error(err: install.InstallError) -> click.ClickException:
    return click.ClickException(str(err))


@cli.command("install", context_settings=CONTEXT, no_args_is_help=True)
@click.argument("target", type=click.Choice(install.TARGETS), required=False)
@click.option("--list", "list_", is_flag=True, help="List existing installations and what they contain.")
@click.option("--interval", type=click.IntRange(1, 59), default=install.DEFAULT_INTERVAL, show_default=True,
              help="cron: minutes between checks that the service is running.")
@click.option("--exe", type=click.Path(dir_okay=False), help="The messnet executable to run (default: this one).")
@click.pass_context
def install_cmd(ctx, target, list_, interval, exe):
    """Keep 'messnet serve' running: install TARGET (cron or systemd), or --list what is installed.

    \b
    cron     @reboot and periodic entries in your crontab; work with no login at all.
    systemd  a user service enabled for boot, plus lingering so it starts before any login.

    Global options given before 'install' (-c, --node, --db, ...) are passed on to the service.
    Safe to repeat: only what is missing is done.  Undo with 'uninstall'.
    """
    if list_ == bool(target):
        raise click.UsageError("give a TARGET to install, or --list")
    if list_:
        found = install.describe(ctx.obj.db)
        for name, lines in found.items():
            click.echo(f"{name}: {lines[0]}")
            for line in lines[1:]:
                click.echo(line)
        if not found:
            click.echo("messnet: nothing installed", err=True)
        if ctx.obj.log.exists() and ctx.obj.log_level != "off":
            click.echo(f"log: {ctx.obj.log} ({ctx.obj.log_level})")
        return
    try:
        service = install.Service(install.resolve_exe(exe), install.global_args(**ctx.meta["global_opts"]))
        outcome = install.install(target, service, interval, serving=lock.running_pid(lock.lock_path(ctx.obj.db)))
    except install.InstallError as err:
        raise _install_error(err) from err
    for note in outcome.notes:
        click.echo(f"{target}: {note}")
    for warning in outcome.warnings:
        click.echo(f"warning: {warning}", err=True)


@cli.command("uninstall", context_settings=CONTEXT, no_args_is_help=True)
@click.argument("target", type=click.Choice(install.TARGETS))
def uninstall_cmd(target):
    """Undo 'install TARGET'.  Succeeds, doing nothing, if it is not installed."""
    try:
        outcome = install.uninstall(target)
    except install.InstallError as err:
        raise _install_error(err) from err
    for note in outcome.notes:
        click.echo(f"{target}: {note}")


@cli.command("integrate", context_settings=CONTEXT, no_args_is_help=True)
@click.argument("target", type=click.Choice(list(integrate.TARGETS)))
@click.option("--status", "show_status", is_flag=True, help="Only report whether TARGET is integrated, and how.")
@click.option("--remove", is_flag=True, help="Undo the integration.")
@click.option("--enable", multiple=True, metavar="EVENT", shell_complete=completers.complete_enable,
              help="Also announce EVENT, for this run (repeatable); put it in the config to keep it.")
@click.option("--disable", multiple=True, metavar="EVENT", shell_complete=completers.complete_disable,
              help="Do not announce EVENT, for this run (repeatable); put it in the config to keep it.")
@click.option("--file", "file", type=click.Path(dir_okay=False),
              help="The target's configuration file to edit, instead of its usual one.")
@click.option("--exe", type=click.Path(dir_okay=False), help="The messnet executable to call (default: this one).")
@click.pass_context
def integrate_cmd(ctx, target, show_status, remove, enable, disable, file, exe):
    """Configure TARGET to work with messnet: claude.

    \b
    claude  Claude Code hooks announce session start and end, prompts, stops, notifications
            and permission requests as claude.<hook>.v1 events (subject: PROJECT@SESSION).

    Which events is set in the config file, so that changing it and repeating this command
    brings the target up to date:

    \b
      [integrate.claude]
      enable  = ["PreToolUse", "SubagentStart"]   # beyond the default set
      disable = ["Notification"]                  # out of the default set
      scope   = "all"                             # host, lan or all

    Safe to repeat; it edits only what it put there.  Global options given before
    'integrate' (-c, --node, --db, ...) are passed on to the hooks.
    """
    if show_status and remove:
        raise click.UsageError("--status and --remove cannot be combined")
    conf = ctx.obj.integrate.get(target, {})
    if not isinstance(ctx.obj.integrate, dict) or not isinstance(conf, dict):
        raise click.ClickException(f"the 'integrate.{target}' setting must be a table")
    try:
        service = install.Service(install.resolve_exe(exe), install.global_args(**ctx.meta["global_opts"]))
        req = integrate.Request(service, conf, enable, disable, Path(file) if file else None)
        tgt = integrate.TARGETS[target]
        if show_status:
            status = tgt.status(req)
            click.echo(f"{target}: {status.summary}")
            for line in status.lines:
                click.echo(f"  {line}")
            return
        outcome = (tgt.remove if remove else tgt.apply)(req)
    except install.InstallError as err:
        raise _install_error(err) from err
    for note in outcome.notes:
        click.echo(f"{target}: {note}")


@cli.group("hook", context_settings=CONTEXT, no_args_is_help=True)
def hook_grp():
    """Entry points that other programs call (set up by 'integrate')."""


@hook_grp.command("claude", context_settings=CONTEXT)
@click.pass_context
def hook_claude(ctx):
    """Announce a Claude Code hook: read its JSON from stdin, emit a claude.<hook>.v1 event.

    Called by Claude Code, not by hand, so it takes no arguments.  It never fails the hook:
    a problem is reported on stderr and the exit status stays 0.
    """
    try:
        args = claudehook.event_from_hook(json.load(sys.stdin))
        conf = ctx.obj.integrate.get("claude", {})
        scope = integrate_claude.scope_of(conf if isinstance(conf, dict) else {})
        _node(ctx).emit(scope=scope, source=default_source("claude"), **args)
    except (ValueError, OSError, sqlite3.Error, click.ClickException, install.InstallError) as err:
        click.echo(f"messnet: claude hook not announced: {getattr(err, 'message', err)}", err=True)


cli.add_command(config_grp)
add_completions(cli, "messnet")
