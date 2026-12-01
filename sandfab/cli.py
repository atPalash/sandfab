"""Thin HTTP client over the local sandfab API.

`python -m sandfab.cli run <name> [--confirm] | list | resume <name>`.

The CLI never executes a pipeline itself; it drives the same engine through the
HTTP API the UI uses (assumption A-2), so a blocked concurrent run or an
unconfirmed re-run surfaces the identical message. Exit 0 on success, non-zero
on any 4xx/5xx, printing the API's message.
"""

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = "http://127.0.0.1:8000"


def _request(method: str, path: str) -> tuple[int, dict]:
    url = BASE_URL + path
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, _parse(body)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        return exc.code, _parse(body)
    except urllib.error.URLError as exc:
        print(f"error: cannot reach sandfab at {BASE_URL}: {exc.reason}", file=sys.stderr)
        raise SystemExit(2)


def _parse(body: str) -> dict:
    try:
        data = json.loads(body)
    except ValueError:
        return {"message": body}
    return data if isinstance(data, dict) else {"message": body}


def _message(data: dict) -> str:
    for key in ("error", "warning", "message"):
        if key in data:
            return str(data[key])
    return json.dumps(data)


def _finish(status: int, data: dict) -> int:
    if 200 <= status < 300:
        return 0
    print(_message(data), file=sys.stderr)
    return 1


def cmd_run(name: str, confirm: bool) -> int:
    query = urllib.parse.urlencode({"confirm": "true" if confirm else "false"})
    status, data = _request("POST", f"/api/pipelines/{name}/run?{query}")
    if 200 <= status < 300:
        print(f"started run of '{name}' ({data.get('status', '?')})")
    return _finish(status, data)


def cmd_resume(name: str) -> int:
    status, data = _request("POST", f"/api/pipelines/{name}/resume")
    if 200 <= status < 300:
        print(f"resumed run of '{name}' ({data.get('status', '?')})")
    return _finish(status, data)


def cmd_list() -> int:
    status, data = _request("GET", "/api/pipelines")
    if 200 <= status < 300:
        pipelines = data.get("pipelines", [])
        if not pipelines:
            print("no pipelines registered")
        for item in pipelines:
            print(f"{item['name']}\t{item['status']}")
    return _finish(status, data)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sandfab.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="start (or re-run) a pipeline")
    run_p.add_argument("name")
    run_p.add_argument(
        "--confirm", action="store_true", help="confirm clearing a finished run"
    )

    sub.add_parser("list", help="list registered pipelines and run status")

    resume_p = sub.add_parser("resume", help="resume a timed-out run")
    resume_p.add_argument("name")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        return cmd_run(args.name, args.confirm)
    if args.command == "resume":
        return cmd_resume(args.name)
    if args.command == "list":
        return cmd_list()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
