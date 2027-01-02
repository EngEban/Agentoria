import argparse
import json
import sys

VERSION = "0.1.0"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["version", "self-test", "serve"])
    a = ap.parse_args()
    if a.command == "version":
        print(json.dumps({"service": "agentoria-runner", "version": VERSION}))
        return
    if a.command == "self-test":
        print(json.dumps({"status": "ok", "service": "agentoria-runner", "version": VERSION}))
        return
    print(
        json.dumps({"event": "ready", "service": "agentoria-runner", "version": VERSION}),
        flush=True,
    )
    while True:
        line = sys.stdin.readline(65537)
        if not line:
            break
        if len(line) > 65536:
            print(json.dumps({"event": "error", "error": "line_too_large"}), flush=True)
            break
        cmd = line.strip()
        if cmd == "shutdown":
            break
        elif cmd == "ping":
            print(json.dumps({"event": "pong"}), flush=True)
        elif cmd:
            print(json.dumps({"event": "error", "error": "unknown_command"}), flush=True)
    print(json.dumps({"event": "stopped"}), flush=True)


if __name__ == "__main__":
    main()
