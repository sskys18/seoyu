#!/opt/homebrew/bin/python3
"""Forward Herdr pane lifecycle events to the OCI coding-sessions webhook."""
import datetime
import json
import os
import selectors
import socket
import subprocess
import time
import uuid

SOCKET_PATH = os.environ.get("HERDR_SOCKET_PATH", os.path.expanduser("~/.config/herdr/herdr.sock"))
SSH_KEY = os.path.expanduser("~/.ssh/gajaeway_sessions_events_push")
with open(os.environ["SEOYU_PROFILE"]) as _profile_file:
    SSH_TARGET = json.load(_profile_file)["oci_ssh_target"]
HEARTBEAT_INTERVAL = 300
GLOBAL_SUBSCRIPTIONS = [
    {"type": "pane.created"},
    {"type": "pane.closed"},
    {"type": "pane.exited"},
]


class HerdrError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def log(message):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    print(f"{now} {message}", flush=True)


def read_line(sock, buffer=b""):
    while b"\n" not in buffer:
        chunk = sock.recv(65536)
        if not chunk:
            raise ConnectionError("Herdr socket closed")
        buffer += chunk
    line, _, buffer = buffer.partition(b"\n")
    return json.loads(line), buffer


def request(sock, method, params):
    request_id = str(uuid.uuid4())
    message = {"id": request_id, "method": method, "params": params}
    sock.sendall((json.dumps(message, separators=(",", ":")) + "\n").encode())
    response, buffer = read_line(sock)
    if response.get("id") != request_id:
        raise ConnectionError("unexpected Herdr response")
    if "error" in response:
        error = response["error"]
        raise HerdrError(error.get("code", "request_failed"), error.get("message", "request failed"))
    return response.get("result", {}), buffer


def snapshot():
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(SOCKET_PATH)
        result, _ = request(sock, "session.snapshot", {})
    return result["snapshot"]["panes"]


def subscribe(subscriptions, pane_id=None):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(10)
        sock.connect(SOCKET_PATH)
        result, buffer = request(sock, "events.subscribe", {"subscriptions": subscriptions})
        if result.get("type") != "subscription_started":
            raise ConnectionError("Herdr did not start event subscription")
        sock.setblocking(False)
        return {"sock": sock, "buffer": buffer, "pane": pane_id}
    except Exception:
        sock.close()
        raise


def send_event(pane_id, status, previous):
    event = {
        "pane": pane_id,
        "status": status,
        "prev": previous,
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }
    try:
        result = subprocess.run(
            [
                "/usr/bin/ssh",
                "-i", SSH_KEY,
                "-o", "IdentitiesOnly=yes",
                "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=15",
                "-T", SSH_TARGET,
            ],
            input=(json.dumps(event, separators=(",", ":")) + "\n").encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
        if result.returncode:
            log(f"OCI forward failed (ssh exit {result.returncode})")
    except (OSError, subprocess.TimeoutExpired) as error:
        log(f"OCI forward failed ({type(error).__name__})")


def send_heartbeat():
    try:
        result = subprocess.run(
            ["/usr/bin/ssh", "-i", SSH_KEY, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
             "-o", "ConnectTimeout=15", "-T", SSH_TARGET],
            input=b'{"kind":"heartbeat"}\n',
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
        if result.returncode:
            log(f"OCI heartbeat failed (ssh exit {result.returncode})")
    except (OSError, subprocess.TimeoutExpired) as error:
        log(f"OCI heartbeat failed ({type(error).__name__})")


def stream_event(stream, frame, selector, streams, pane_streams, statuses):
    if "id" in frame:
        return
    event_name = frame.get("event")
    data = frame.get("data")
    if not isinstance(event_name, str) or not isinstance(data, dict):
        raise ConnectionError("invalid Herdr event frame")

    if event_name == "pane.agent_status_changed":
        pane_id = data["pane_id"]
        status = data["agent_status"]
        previous = statuses.get(pane_id)
        statuses[pane_id] = status
        send_event(pane_id, status, previous)
    elif event_name == "pane_created":
        if data.get("type") != event_name:
            raise ConnectionError("invalid Herdr pane-created event")
        pane = data["pane"]
        pane_id = pane["pane_id"]
        if pane_id not in pane_streams:
            statuses[pane_id] = pane.get("agent_status")
            try:
                add_pane(pane_id, selector, streams, pane_streams)
            except HerdrError as error:
                if error.code != "pane_not_found":
                    raise
                previous = statuses.pop(pane_id, None)
                send_event(pane_id, "GONE", previous)
    elif event_name in ("pane_closed", "pane_exited"):
        if data.get("type") != event_name:
            raise ConnectionError("invalid Herdr pane-exit event")
        pane_id = data["pane_id"]
        previous = statuses.pop(pane_id, None)
        pane_stream = pane_streams.pop(pane_id, None)
        if pane_stream:
            remove_stream(pane_stream, selector, streams)
        send_event(pane_id, "GONE" if event_name == "pane_closed" else "error", previous)


def remove_stream(stream, selector, streams):
    sock = stream["sock"]
    try:
        selector.unregister(sock)
    except KeyError:
        pass
    streams.pop(sock, None)
    sock.close()


def add_pane(pane_id, selector, streams, pane_streams):
    if pane_id in pane_streams:
        return
    stream = subscribe([{"type": "pane.agent_status_changed", "pane_id": pane_id}], pane_id)
    streams[stream["sock"]] = stream
    pane_streams[pane_id] = stream
    selector.register(stream["sock"], selectors.EVENT_READ, stream)


def process_buffer(stream, selector, streams, pane_streams, statuses):
    buffer = stream["buffer"]
    while b"\n" in buffer:
        line, _, buffer = buffer.partition(b"\n")
        if line:
            stream_event(stream, json.loads(line), selector, streams, pane_streams, statuses)
    stream["buffer"] = buffer


def run_connection(on_connected):
    selector = selectors.DefaultSelector()
    streams = {}
    pane_streams = {}
    statuses = {}
    try:
        global_stream = subscribe(GLOBAL_SUBSCRIPTIONS)
        streams[global_stream["sock"]] = global_stream
        selector.register(global_stream["sock"], selectors.EVENT_READ, global_stream)

        for pane in snapshot():
            pane_id = pane["pane_id"]
            statuses[pane_id] = pane.get("agent_status")
            try:
                add_pane(pane_id, selector, streams, pane_streams)
            except HerdrError as error:
                if error.code != "pane_not_found":
                    raise
                previous = statuses.pop(pane_id, None)
                send_event(pane_id, "GONE", previous)

        log(f"Herdr event stream subscribed to {len(pane_streams)} panes")
        on_connected()
        send_heartbeat()
        next_heartbeat = time.monotonic() + HEARTBEAT_INTERVAL
        while True:
            for stream in list(streams.values()):
                process_buffer(stream, selector, streams, pane_streams, statuses)
            timeout = max(0, next_heartbeat - time.monotonic())
            for key, _ in selector.select(timeout):
                stream = key.data
                chunk = stream["sock"].recv(65536)
                if not chunk:
                    raise ConnectionError("Herdr event stream closed")
                stream["buffer"] += chunk
                process_buffer(stream, selector, streams, pane_streams, statuses)
            if time.monotonic() >= next_heartbeat:
                send_heartbeat()
                next_heartbeat = time.monotonic() + HEARTBEAT_INTERVAL
    finally:
        for stream in list(streams.values()):
            remove_stream(stream, selector, streams)
        selector.close()


def main():
    delay = 1

    def reset_backoff():
        nonlocal delay
        delay = 1

    while True:
        try:
            run_connection(reset_backoff)
        except KeyboardInterrupt:
            return
        except (ConnectionError, HerdrError, OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as error:
            log(f"Herdr event stream unavailable ({type(error).__name__}); reconnect in {delay}s")
            time.sleep(delay)
            delay = min(delay * 2, 30)


if __name__ == "__main__":
    main()
