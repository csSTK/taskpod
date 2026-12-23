"""`taskpod`: submit, follow and manage Taskpod tasks from the terminal.

It talks to Taskpod's JSON API with a personal API token (My token page, "API tokens"), sent as
`Authorization: Bearer ...`. `taskpod login` stores the URL and token in
~/.config/taskpod/config.json (mode 0600); TASKPOD_URL and TASKPOD_TOKEN override it.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

import httpx

TERMINAL = ("done", "failed", "cancelled")
EXIT_FAILED, EXIT_NEEDS_INPUT, EXIT_USAGE = 1, 3, 2
EXIT_UNREACHABLE = 4  # `wait`, `submit --wait` and `logs -f`: Taskpod stayed unreachable, the task may still run
RETRY_SECONDS = 600  # how long those keep trying, e.g. while Taskpod is upgraded
STREAM_TIMEOUT = 90  # seconds without anything on a live log; the server sends a keep-alive every 15 s
# C0 and C1 control characters except tab and newline: logs and summaries come from the sandbox, and
# escape sequences in them could control the terminal.
CONTROL = {c: "?" for c in (*range(0x20), *range(0x7F, 0xA0)) if c not in (0x09, 0x0A)}
STATUS_TEXT = {"waiting": "waiting", "queued": "queued", "starting": "starting", "running": "running",
               "pushing": "opening PR", "needs_input": "needs your answers", "done": "done", "failed": "failed",
               "cancelled": "cancelled"}


class CliError(Exception):
    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


class Unreachable(CliError):
    """No answer from Taskpod, or a 502, 503 or 504: worth another try."""


class _CleanOutput:
    """A text stream that replaces control characters in everything written to it."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, text: str) -> int:
        return self._stream.write(text.translate(CONTROL))

    def __getattr__(self, name):
        return getattr(self._stream, name)


class Retry:
    """Pauses between tries while Taskpod is unreachable; gives up after RETRY_SECONDS without success."""

    def __init__(self):
        self.ok()

    def ok(self) -> None:
        self.since, self.pause = None, 1.0

    def failed(self, exc: Unreachable) -> None:
        now = time.monotonic()
        if self.since is None:
            self.since = now
            print(f"taskpod: {str(exc).translate(CONTROL)}; trying again", file=sys.stderr)
        elif now - self.since >= RETRY_SECONDS:
            raise CliError(f"{exc}; gave up after {RETRY_SECONDS // 60} minutes", EXIT_UNREACHABLE) from exc
        time.sleep(self.pause)
        self.pause = min(self.pause * 2, 30.0)

    def call(self, fn):
        while True:
            try:
                result = fn()
            except Unreachable as exc:
                self.failed(exc)
            else:
                self.ok()
                return result


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "taskpod" / "config.json"


def load_config() -> dict:
    path = config_path()
    data = json.loads(path.read_text()) if path.exists() else {}
    if os.environ.get("TASKPOD_URL"):
        data["url"] = os.environ["TASKPOD_URL"]
    if os.environ.get("TASKPOD_TOKEN"):
        data["token"] = os.environ["TASKPOD_TOKEN"]
    return data


def save_config(data: dict) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.chmod(path, 0o600)
    return path


class Client:
    def __init__(self, url: str, token: str, transport: httpx.BaseTransport | None = None):
        if not url or not token:
            raise CliError("Not logged in: run `taskpod login --url https://your-taskpod` first.", EXIT_USAGE)
        self.url = url.rstrip("/")
        self.http = httpx.Client(base_url=self.url, transport=transport, timeout=30,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                          "User-Agent": "taskpod-cli"})

    def request(self, method: str, path: str, **kw):
        try:
            resp = self.http.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise self._unreachable(exc) from exc
        self._check(resp)
        try:
            return resp.json() if resp.content else None
        except ValueError as exc:
            raise CliError(f"{self.url} did not answer as Taskpod does. Is the address right?") from exc

    def _unreachable(self, exc: httpx.HTTPError) -> CliError:
        kind = CliError if isinstance(exc, httpx.UnsupportedProtocol) else Unreachable
        return kind(f"Could not reach {self.url}: {type(exc).__name__}")

    def _check(self, resp: httpx.Response) -> None:
        """Raises for every answer but a 2xx. The body must have been read."""
        if resp.is_redirect:
            raise CliError(f"{self.url} redirects to {resp.headers.get('location')} (HTTP {resp.status_code}). "
                           "Log in with Taskpod's own address: taskpod login --url https://...")
        if resp.status_code == 401:
            raise CliError("Taskpod did not accept the token (expired or revoked?). Run `taskpod login` again.")
        if resp.status_code >= 400:
            try:
                body = resp.json()
                message = body.get("message") or body.get("detail") or resp.text
            except ValueError:
                message = resp.text
            kind = Unreachable if resp.status_code in (502, 503, 504) else CliError
            raise kind(f"{message} (HTTP {resp.status_code})")

    def task_id(self, ref: str) -> str:
        """A full task id from an id or a unique prefix of at least 4 characters (e.g. the 8 shown)."""
        ref = ref.strip().lower().lstrip("#")
        if len(ref) == 36:
            return ref
        if len(ref) < 4:
            raise CliError("Give at least the first 4 characters of the task id.", EXIT_USAGE)
        # The server looks among all tasks; one from before `id_prefix` sends its newest ones.
        found = self.request("GET", "/api/tasks", params={"all": 1, "id_prefix": ref})["tasks"]
        matches = [t["id"] for t in found
                   if t["id"].replace("-", "").startswith(ref.replace("-", ""))]
        if not matches:
            raise CliError(f"No task {ref}.")
        if len(matches) > 1:
            raise CliError(f"{ref} matches {len(matches)} tasks; give more of the id.")
        return matches[0]

    def tasks(self, *, everyone: bool, status: str | None, count: int) -> list[dict]:
        """The newest `count` tasks, read page by page."""
        params = {"all": 1} if everyone else {}
        if status:
            params["status"] = status
        tasks: list[dict] = []
        while len(tasks) < count:
            page = self.request("GET", "/api/tasks",
                                params={**params, "limit": min(count - len(tasks), 200), "offset": len(tasks)})
            tasks += page["tasks"]
            # No `total`: a server without pages, which sent all it has to say.
            if not page["tasks"] or len(tasks) >= page.get("total", 0):
                break
        return [t for t in tasks if not status or t["status"] == status][:count]

    def events(self, task_id: str, *, reconnect: bool = False):
        """(event, data) pairs of the task's live log until it ends. With `reconnect`, a dropped
        connection is opened again after the last line received."""
        retry, last_id = Retry(), ""
        while True:
            try:
                for event, data, event_id in self._stream(task_id, last_id):
                    retry.ok()
                    last_id = event_id or last_id
                    yield event, data
                    if event == "end":
                        return
                raise Unreachable("The connection to the log was closed")
            except Unreachable as exc:
                if not reconnect:
                    raise
                retry.failed(exc)

    def _stream(self, task_id: str, last_id: str):
        """(event, data, id) of each event on one connection."""
        try:
            with self.http.stream("GET", f"/api/tasks/{task_id}/events",
                                  timeout=httpx.Timeout(30, read=STREAM_TIMEOUT),
                                  headers={"Last-Event-ID": last_id} if last_id else {}) as resp:
                if not resp.is_success:
                    resp.read()
                    self._check(resp)
                event, data, event_id = "message", [], ""
                for line in resp.iter_lines():
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data.append(line[5:].strip())
                    elif line.startswith("id:"):
                        event_id = line[3:].strip()
                    elif not line:
                        if data:
                            yield event, json.loads("\n".join(data)), event_id
                        event, data, event_id = "message", [], ""
        except httpx.HTTPError as exc:
            raise self._unreachable(exc) from exc


def _status(t: dict) -> str:
    if t.get("display_status") == "dismissed":
        return "dismissed"
    text = STATUS_TEXT.get(t["status"], t["status"])
    if t["status"] == "failed" and t.get("failure_reason"):
        text += f" ({t['failure_reason']})"
    return text


def _short(t: dict) -> str:
    return t["id"][:8]


def _print_task(t: dict, out) -> None:
    print(f"{_short(t)}  {t['title']}", file=out)
    print(f"  {t['repo']}  {t.get('base_branch', '')} -> {t.get('work_branch', '')}", file=out)
    print(f"  status: {_status(t)}  attempt {t.get('attempt', 1)}", file=out)
    if t.get("pr_url"):
        print(f"  pull request: {t['pr_url']}", file=out)
    if t.get("summary"):
        print("  summary: " + t["summary"].strip().replace("\n", "\n    "), file=out)


def _prompt_text(args) -> str:
    if args.message:
        return args.message
    if args.file:
        if args.file == "-":
            return sys.stdin.read()
        try:
            return Path(args.file).read_text()
        except (OSError, UnicodeDecodeError) as exc:
            reason = exc.strerror if isinstance(exc, OSError) else "not a text file"
            raise CliError(f"Could not read {args.file}: {reason}", EXIT_USAGE) from exc
    if not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


# Commands

def cmd_login(args, out, transport=None):
    cfg = load_config()
    url = (args.url or cfg.get("url") or "").rstrip("/")
    if not url:
        raise CliError("Give the Taskpod URL: taskpod login --url https://your-taskpod", EXIT_USAGE)
    parts = urlsplit(url)
    if parts.scheme == "http" and parts.hostname not in ("localhost", "::1") \
            and not (parts.hostname or "").startswith("127."):
        print(f"taskpod: warning: {url} is not encrypted: anyone on the network path can read your API token. "
              "Use https:// if Taskpod has it.", file=sys.stderr)
    token = sys.stdin.readline().strip() if args.token_stdin else getpass.getpass(
        f"API token (create one on {url}/token under API tokens): ").strip()
    me = Client(url, token, transport).request("GET", "/api/me")
    path = save_config({"url": url, "token": token})
    print(f"Logged in to {url} as {me.get('display_name') or me['subject']}. Saved to {path}.", file=out)


def cmd_whoami(c: Client, args, out):
    me = c.request("GET", "/api/me")
    print(f"{me.get('display_name') or me['subject']} on {c.url}" + (" (admin)" if me.get("is_admin") else ""),
          file=out)
    if not me.get("has_token"):
        print("No Claude token saved yet: save one on the My token page before submitting tasks.", file=out)


def cmd_repos(c: Client, args, out):
    for r in c.request("GET", "/api/repos")["repos"]:
        print(r, file=out)


def cmd_submit(c: Client, args, out):
    title, prompt, repo, base = args.title, _prompt_text(args).strip(), args.repo, args.base
    if args.template:
        found = [t for t in c.request("GET", "/api/templates")["templates"] if t["name"] == args.template]
        if not found:
            raise CliError(f"No template named {args.template!r} (see `taskpod templates`).")
        tpl = found[0]
        title, prompt = title or tpl["title"], prompt or tpl["prompt"]
        repo, base = repo or tpl["repo"], base or tpl["base_branch"]
    if not repo:
        raise CliError("Name the repository: taskpod submit owner/name ...", EXIT_USAGE)
    if not prompt:
        raise CliError("Give the task text with -m, -f FILE or on stdin.", EXIT_USAGE)
    title = title or prompt.splitlines()[0][:80]
    body = {"title": title, "prompt": prompt, "ticket_key": args.ticket, "base_branch": base, "hold": args.hold}
    if args.also:
        created = c.request("POST", "/api/tasks/batch", json={**body, "repos": [repo, *args.also]})["tasks"]
    else:
        created = [c.request("POST", "/api/tasks", json={**body, "repo": repo})]
    if args.json:
        print(json.dumps(created if args.also else created[0], indent=2), file=out)
    else:
        for t in created:
            print(f"{_short(t)}  {t['repo']}  {_status(t)}  {c.url}/tasks/{t['id']}", file=out)
    if args.wait:
        codes = [_wait(c, t["id"], out, quiet=args.json) for t in created]
        return max(codes)
    return 0


def _wait(c: Client, task_id: str, out, *, quiet=False, interval=5.0) -> int:
    last, retry = None, Retry()
    while True:
        t = retry.call(lambda: c.request("GET", f"/api/tasks/{task_id}"))
        if t["status"] != last and not quiet:
            print(f"{_short(t)}  {_status(t)}" + (f"  {t['pr_url']}" if t.get("pr_url") and t["status"] == "done"
                                                  else ""), file=out)
            last = t["status"]
        if t["status"] in TERMINAL:
            return 0 if t["status"] == "done" else EXIT_FAILED
        if t["status"] == "needs_input":
            if not quiet:
                print(f"  answer its questions: {c.url}/tasks/{task_id}", file=out)
            return EXIT_NEEDS_INPUT
        time.sleep(interval)


def cmd_list(c: Client, args, out):
    tasks = c.tasks(everyone=args.all, status=args.status, count=max(args.limit, 0))
    if args.json:
        print(json.dumps(tasks, indent=2), file=out)
        return 0
    if not tasks:
        print("No tasks.", file=out)
    for t in tasks:
        pr = f"  {t['pr_url']}" if t.get("pr_url") else ""
        print(f"{_short(t)}  {_status(t):<22} {t['repo']:<28} {t['title'][:60]}{pr}", file=out)
    return 0


def cmd_show(c: Client, args, out):
    t = c.request("GET", f"/api/tasks/{c.task_id(args.task)}")
    if args.json:
        print(json.dumps(t, indent=2), file=out)
    else:
        _print_task(t, out)
    return 0


def cmd_logs(c: Client, args, out):
    tid = c.task_id(args.task)
    last = None
    for event, data in c.events(tid, reconnect=args.follow):
        if event == "line":
            print(f"{data['at'][11:19]} [{data['stage']}] {data['line']}", file=out)
        elif event == "status":
            if _status(data) != last:  # sent again after a reconnect
                last = _status(data)
                print(f"-- {last}", file=out)
        elif event == "end":
            break
        if not args.follow and event == "status":
            # Without --follow: print what is there, stop at the first status (sent after the backlog).
            break
    return 0


def cmd_simple(c: Client, args, out):
    tid = c.task_id(args.task)
    body = {"instructions": args.message or ""} if args.command == "revise" else None
    path = {"cancel": "cancel", "start": "start", "rerun": "rerun", "revise": "revise",
            "dismiss": "dismiss"}[args.command]
    t = c.request("POST", f"/api/tasks/{tid}/{path}", json=body)
    print(f"{_short(t)}  {_status(t)}", file=out)
    return 0


def cmd_open(c: Client, args, out):
    url = f"{c.url}/tasks/{c.task_id(args.task)}"
    print(url, file=out)
    if not args.print_only:
        webbrowser.open(url)
    return 0


def cmd_templates(c: Client, args, out):
    for t in c.request("GET", "/api/templates")["templates"]:
        shared = " (shared)" if t["shared"] else ""
        print(f"{t['name']}{shared}: {t['title']}" + (f"  [{t['repo']}]" if t["repo"] else ""), file=out)
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="taskpod", description="Submit, follow and manage Taskpod tasks.")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("login", help="store the Taskpod URL and an API token")
    s.add_argument("--url", help="Taskpod's address, e.g. https://taskpod.example.com")
    s.add_argument("--token-stdin", action="store_true", help="read the token from stdin instead of a prompt")
    sub.add_parser("whoami", help="who the stored token belongs to")
    sub.add_parser("repos", help="repositories you can submit tasks for")
    sub.add_parser("templates", help="your and shared task templates")

    s = sub.add_parser("submit", help="submit a task")
    s.add_argument("repo", nargs="?", help="owner/name (optional with --template that names one)")
    s.add_argument("-t", "--title")
    s.add_argument("-m", "--message", help="the task text")
    s.add_argument("-f", "--file", help="read the task text from a file (- for stdin)")
    s.add_argument("-b", "--base", help="base branch (default: the repository's main)")
    s.add_argument("-k", "--ticket", help="ticket key, e.g. SHOP-142")
    s.add_argument("--also", nargs="+", metavar="REPO", help="also run in these repositories (a batch)")
    s.add_argument("--template", help="start from a template; options given here win")
    s.add_argument("--hold", action="store_true", help="save for later instead of queueing")
    s.add_argument("-w", "--wait", action="store_true", 
                   help="wait until done; exit 1 if it failed, 3 if it asks, 4 if Taskpod stayed unreachable")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("list", help="your tasks, newest first")
    s.add_argument("--all", action="store_true", help="everyone's (admins)")
    s.add_argument("--status", choices=sorted(STATUS_TEXT))
    s.add_argument("-n", "--limit", type=int, default=20)
    s.add_argument("--json", action="store_true")

    for name, text in (("show", "a task's details"), ("wait", "wait until a task is done")):
        s = sub.add_parser(name, help=text)
        s.add_argument("task", help="task id or its first characters")
        if name == "show":
            s.add_argument("--json", action="store_true")
    s = sub.add_parser("logs", help="a task's log")
    s.add_argument("task")
    s.add_argument("-f", "--follow", action="store_true", help="keep following until the task ends")
    for name, text in (("cancel", "cancel a task"), ("start", "start a waiting task"),
                       ("dismiss", "drop a failed task"), ("rerun", "run a failed task again"),
                       ("revise", "revise a done task from its PR review")):
        s = sub.add_parser(name, help=text)
        s.add_argument("task")
        if name == "revise":
            s.add_argument("-m", "--message", help="extra instructions")
    s = sub.add_parser("open", help="open a task in the browser")
    s.add_argument("task")
    s.add_argument("--print-only", action="store_true", help="only print the URL")
    return p


def main(argv: list[str] | None = None, *, transport: httpx.BaseTransport | None = None, out=None) -> int:
    out = _CleanOutput(out or sys.stdout)
    args = parser().parse_args(argv)
    try:
        if args.command == "login":
            cmd_login(args, out, transport)
            return 0
        cfg = load_config()
        c = Client(cfg.get("url", ""), cfg.get("token", ""), transport)
        handlers = {"whoami": cmd_whoami, "repos": cmd_repos, "templates": cmd_templates, "submit": cmd_submit,
                    "list": cmd_list, "show": cmd_show, "logs": cmd_logs, "open": cmd_open,
                    "cancel": cmd_simple, "start": cmd_simple, "rerun": cmd_simple, "revise": cmd_simple,
                    "dismiss": cmd_simple,
                    "wait": lambda c, a, o: _wait(c, Retry().call(lambda: c.task_id(a.task)), o)}
        code = handlers[args.command](c, args, out)
        return code or 0
    except CliError as exc:
        print(f"taskpod: {str(exc).translate(CONTROL)}", file=sys.stderr)
        return exc.code
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
