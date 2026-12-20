"""`kandu mcp`: the `kandu` command's tools for an outside system, over MCP's stdio transport (DESIGN §13).

    ssh BRAIN                                   # the caller's key runs only this, forced in authorized_keys
    bin/kandu mcp --caller NAME                 # one JSON-RPC message a line on stdin, one answer a line on stdout
    bin/kandu mcp key-line NAME --key KEY.pub   # the authorized_keys line for that caller, printed, written nowhere

It holds no logic of a tool: each tool's name, description and input schema are read from the command's own parser,
and each call is turned back into the command's arguments and run by `command.run`, so its answer is the command's
JSON. It refuses to start while `mcp.enabled` is false or NAME is not in `mcp.callers`. Each call is logged as
`mcp_called` with the caller's name, the tool and whether it was refused, never with what it sent.
"""
import argparse
import contextlib
import io
import json
import re
import sys
from pathlib import Path

from . import command
from .config import DEFAULT_LOCAL_DIR, ConfigError, load_config
from .version import read as read_version

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")  # newest first; the client's is answered when it is one of these
NOT_ARGUMENTS = ("help", "json", "local", "caller")  # set by the server, never by the caller
STDIN = "stdin"  # the argument that holds what the command reads on stdin
UNKNOWN = "unknown"  # the tool an event names when the call named no tool: what it sent is never written
KANDU = Path(__file__).resolve().parent.parent / "bin" / "kandu"
KEY_TYPES = re.compile(r"(ssh-(ed25519|rsa|dss)|ecdsa-sha2-nistp(256|384|521)|sk-(ssh-ed25519|ecdsa-sha2-nistp256)"
                       r"@openssh\.com)")
INVALID_PARAMS, METHOD_NOT_FOUND, PARSE_ERROR, INVALID_REQUEST = -32602, -32601, -32700, -32600


# The tools, as the command's parser has them.

def _subparsers():
    found = next(a for a in command.parser()._actions if isinstance(a, argparse._SubParsersAction))
    return found.choices


def _said(name):
    return (command.TOOLS.get(name) or command.WRITE_TOOLS[name])[1]


def _arguments(sub):
    """Each argument the caller gives: (name, action), in the parser's order."""
    return [(a.dest, a) for a in sub._actions if a.dest not in NOT_ARGUMENTS]


def _schema(action):
    if isinstance(action, argparse._StoreTrueAction):
        return {"type": "boolean"}
    item = {"type": "integer"} if action.type is int else {"type": "string"}
    if action.choices:
        item["enum"] = list(action.choices)
    if isinstance(action, argparse._AppendAction):
        return {"type": "array", "items": item}
    return item


def served(name, order_review=False):
    """Whether the MCP serves this tool: never a tool only an order's own run calls, the order review's own tools
    only while `mcp.order_review` is on, and the tools that skip review only while it is off, so with it off the MCP
    is as it was."""
    if name in command.RUN_TOOLS:
        return False
    if order_review:
        return name not in command.UNREVIEWED_TOOLS
    return name not in command.REVIEW_TOOLS


def closed(name):
    """The refusal of a tool that skips review, while `mcp.order_review` is on: it names the order tools instead."""
    return (f"{name} is not served while orders are reviewed: the review is the only way an order becomes tasks. "
            "Place it with order_add, follow it with order_status, answer with order_reply, say yes with "
            "order_approve, or take it back with order_withdraw")


def tool_list(order_review=False):
    """Every tool of the `kandu` command the MCP serves, with its description and input schema."""
    tools = []
    for name, sub in _subparsers().items():
        if not served(name, order_review):
            continue
        properties, required = {}, []
        for dest, action in _arguments(sub):
            properties[dest] = {**_schema(action), "description": action.help or dest}
            if action.required or not action.option_strings:
                required.append(dest)
        if name in command.ON_STDIN:
            properties[STDIN] = {"type": "string", "description": command.ON_STDIN[name]}
            required.append(STDIN)
        tools.append({"name": name, "description": _said(name),
                      "inputSchema": {"type": "object", "properties": properties, "required": required,
                                      "additionalProperties": False}})
    return tools


def _argv(name, given):
    """The command's arguments for the call; a wrong one raises ValueError with what is wrong."""
    sub = _subparsers()[name]
    known = dict(_arguments(sub))
    extra = sorted(set(given) - set(known) - ({STDIN} if name in command.ON_STDIN else set()))
    if extra:
        raise ValueError(f"{name} takes no argument {extra[0]}")
    positional, options = [], []
    for dest, action in known.items():
        if dest not in given or given[dest] is None:
            continue
        value = given[dest]
        flag = action.option_strings[-1] if action.option_strings else None
        if isinstance(action, argparse._StoreTrueAction):
            if not isinstance(value, bool):
                raise ValueError(f"{dest} is true or false")
            options += [flag] if value else []
        elif isinstance(action, argparse._AppendAction):
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ValueError(f"{dest} is a list of text")
            for each in value:
                options += [f"{flag}={each}"]
        else:
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                raise ValueError(f"{dest} is {'a whole number' if action.type is int else 'text'}")
            if flag:
                options += [f"{flag}={value}"]
            else:
                positional.append(str(value))
    stdin = given.get(STDIN, "")
    if not isinstance(stdin, str):
        raise ValueError(f"{STDIN} is text")
    return [*options, "--", *positional] if positional else options, stdin


# The calls.

class Server:
    """Answers MCP's JSON-RPC messages, one at a time, by running the `kandu` command for each tool call."""

    def __init__(self, caller, local_dir=DEFAULT_LOCAL_DIR, store=None, install_for=command.Install,
                 order_review=False):
        self.caller, self.local_dir = caller, str(local_dir)
        self.install_for = install_for
        self.store = store or install_for(local_dir).store  # the event log the tools themselves write to
        self.order_review = order_review
        self.tools = {tool["name"]: tool for tool in tool_list(order_review)}

    def call(self, name, given):
        """Runs one tool as the command does. Returns (answer, None), or (None, Kandu's one-line reason)."""
        argv, stdin = _argv(name, given)
        out, err = io.StringIO(), io.StringIO()
        given_argv = ["--local", self.local_dir, "--caller", self.caller, name, "--json", *argv]
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                code = command.run(given_argv, install_for=self.install_for, out=out, err=err,
                                   stdin=io.StringIO(stdin))
        except SystemExit:  # the parser refused the arguments, and said why on stderr
            code = 2
        except Exception as e:  # a tool's own fault ends this call, never the server
            return None, f"the tool failed unexpectedly ({type(e).__name__}); the server goes on"
        if code == 0:
            return json.loads(out.getvalue()), None
        lines = [line for line in err.getvalue().splitlines() if line.strip()]
        reason = lines[-1] if lines else "the tool failed"
        return None, re.sub(r"^kandu(?: \w+)?: (?:error: )?", "", reason)

    def _log(self, tool, outcome):
        self.store.record("mcp_called", tool=tool, caller=self.caller, outcome=outcome)

    def _call_tool(self, params):
        name, given = params.get("name"), params.get("arguments") or {}
        if self.order_review and name in command.UNREVIEWED_TOOLS:
            self._log(name, "refused")
            return {"content": [{"type": "text", "text": closed(name)}], "isError": True}
        if name not in self.tools:
            self._log(UNKNOWN, "refused")
            raise RpcError(INVALID_PARAMS, "no such tool; tools/list gives them")
        if not isinstance(given, dict):
            self._log(name, "refused")
            raise RpcError(INVALID_PARAMS, "arguments is an object")
        try:
            answer, reason = self.call(name, given)
        except ValueError as e:
            answer, reason = None, str(e)
        self._log(name, "ok" if reason is None else "refused")
        if reason is not None:
            return {"content": [{"type": "text", "text": reason}], "isError": True}
        return {"content": [{"type": "text", "text": json.dumps(answer, ensure_ascii=False)}],
                "structuredContent": answer, "isError": False}

    def answer(self, message):
        """The reply to one message, or None for a notification."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return _error(message.get("id") if isinstance(message, dict) else None, INVALID_REQUEST,
                          "not a JSON-RPC 2.0 request")
        ident, method, params = message.get("id"), message["method"], message.get("params") or {}
        if "id" not in message:
            return None  # a notification, such as notifications/initialized, needs no answer
        try:
            if method == "initialize":
                asked = params.get("protocolVersion") if isinstance(params, dict) else None
                result = {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "kandu", "version": read_version() or "unknown"},
                          "instructions": "Kandu's tools: read its projects, tasks, orders and changes, place an "
                                          "order and give the user's yeses. A tool that needs a yes proposes "
                                          "first, with a fingerprint; each tool that changes something takes a key."}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": list(self.tools.values())}
            elif method == "tools/call":
                if not isinstance(params, dict):
                    raise RpcError(INVALID_PARAMS, "params is an object")
                result = self._call_tool(params)
            else:
                raise RpcError(METHOD_NOT_FOUND, f"no method {method[:64]}")
        except RpcError as e:
            return _error(ident, e.code, e.message)
        return {"jsonrpc": "2.0", "id": ident, "result": result}

    def serve(self, stdin, stdout):
        """Reads one message a line until stdin ends, and writes each answer on its own line."""
        for line in stdin:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                reply = _error(None, PARSE_ERROR, "not JSON")
            else:
                try:
                    reply = self.answer(message)
                except Exception as e:  # one bad message never ends the server
                    ident = message.get("id") if isinstance(message, dict) else None
                    reply = _error(ident, -32603, f"the server failed on this message ({type(e).__name__})")
            if reply is not None:
                stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
                stdout.flush()


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _error(ident, code, message):
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


# The start, and the key line.

def refusal(config, caller):
    """Why `kandu mcp --caller NAME` does not start, or None when it may."""
    if not config.settings.mcp.enabled:
        return "the MCP is off: set mcp.enabled to true in kandu.yaml, or in the dashboard's settings, to serve it"
    if caller not in config.settings.mcp.callers:
        return f"{caller} is not a caller: add it to mcp.callers in kandu.yaml"
    return None


def key_line(caller, public_key, kandu=KANDU):
    """The authorized_keys line that lets this key run only `kandu mcp --caller NAME`, with `restrict`."""
    if not command.CALLER.fullmatch(caller):
        raise ValueError("a caller is a name of letters, digits, '.', '_' and '-'")
    if "PRIVATE KEY" in public_key:
        raise ValueError("this is a private key: give the public one, the .pub file")
    lines = [line.strip() for line in public_key.splitlines() if line.strip()]
    parts = lines[0].split() if len(lines) == 1 else []
    if len(parts) < 2 or not KEY_TYPES.fullmatch(parts[0]) or not re.fullmatch(r"[A-Za-z0-9+/]+=*", parts[1]):
        raise ValueError("not one OpenSSH public key, such as the one line of an id_ed25519.pub file")
    return f'restrict,command="{kandu} mcp --caller {caller}" {parts[0]} {parts[1]} kandu-mcp-{caller}'


def parser():
    made = argparse.ArgumentParser(prog="kandu mcp", description="Serve the kandu tools over MCP's stdio transport, "
                                                                 "for one caller; or print a caller's key line.")
    made.add_argument("--local", default=DEFAULT_LOCAL_DIR, help=argparse.SUPPRESS)
    made.add_argument("--caller", help="the caller this connection is, as mcp.callers names it")
    steps = made.add_subparsers(dest="step", metavar="key-line")
    line = steps.add_parser("key-line", help="print the authorized_keys line for a caller's public key")
    line.add_argument("name", help="the caller's name, as mcp.callers names it")
    line.add_argument("--key", required=True, help="the caller's public key file, such as id_ed25519.pub")
    return made


def run(argv, stdin=None, stdout=None, err=None, store=None, install_for=command.Install):
    stdin, stdout, err = stdin or sys.stdin, stdout or sys.stdout, err or sys.stderr
    args = parser().parse_args(argv)
    if args.step == "key-line":
        try:
            print(key_line(args.name, Path(args.key).expanduser().read_text(encoding="utf-8")), file=stdout)
        except (OSError, UnicodeDecodeError) as e:
            print(f"kandu mcp: cannot read {args.key}: {getattr(e, 'strerror', None) or e}", file=err)
            return 1
        except ValueError as e:
            print(f"kandu mcp: {e}", file=err)
            return 1
        return 0
    if args.caller is None or not command.CALLER.fullmatch(args.caller):
        print("kandu mcp: --caller NAME is needed: a name of letters, digits, '.', '_' and '-'", file=err)
        return 1
    try:
        config = load_config(args.local)
    except ConfigError as e:
        print(f"kandu mcp: {len(e.problems)} problem(s) in config; run: python -m kandu.config", file=err)
        return 1
    why = refusal(config, args.caller)
    if why:
        print(f"kandu mcp: {why}", file=err)
        return 1
    Server(args.caller, args.local, store=store, install_for=install_for,
           order_review=config.settings.mcp.order_review).serve(stdin, stdout)
    return 0
