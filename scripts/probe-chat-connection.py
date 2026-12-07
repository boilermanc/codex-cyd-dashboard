"""Read-only CYD connection experiment. No device writes or chat actions.

Connects to the installed desktop's undocumented IPC router. The router may
change in future app versions. Only metadata is printed; message bodies are
never saved. This is NOT the Micro slot-assignment feed.
"""
import argparse
import ctypes
import json
import msvcrt
from pathlib import Path
import sqlite3
import struct
import time
import uuid
import os


class LegacyDesktopListener:
    MAX_FRAME = 64 * 1024 * 1024

    def __init__(self):
        self.pipe = open(r"\\.\pipe\codex-ipc", "r+b", buffering=0)
        self.buffer = bytearray()
        self.client_id = None
        self.following = []
        self.send({"type": "request", "method": "initialize", "version": 0,
                   "requestId": str(uuid.uuid4()),
                   "params": {"clientType": "cyd-readonly-probe"}})

    def send(self, message):
        data = json.dumps(message).encode("utf-8")
        self.pipe.write(struct.pack("<I", len(data)) + data)

    def follow(self, thread_id, following=True):
        if not self.client_id:
            raise RuntimeError("Desktop connection not initialized")
        self.send({"type": "broadcast", "method": "thread-stream-following-changed",
                   "version": 1, "sourceClientId": self.client_id,
                   "params": {"conversationId": thread_id, "hostId": "local",
                              "following": following}})
        if following:
            self.following.append(thread_id)

    def poll(self):
        available = ctypes.c_ulong()
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(self.pipe.fileno()))
        if not ctypes.windll.kernel32.PeekNamedPipe(
                handle, None, 0, None, ctypes.byref(available), None):
            raise ConnectionError("Desktop pipe disconnected")
        if available.value:
            self.buffer.extend(self.pipe.read(min(available.value, 1024 * 1024)))
        messages = []
        while len(self.buffer) >= 4:
            size = struct.unpack_from("<I", self.buffer)[0]
            if not 0 < size <= self.MAX_FRAME:
                raise ValueError("Unexpected desktop frame length")
            if len(self.buffer) < size + 4:
                break
            message = json.loads(self.buffer[4:size + 4])
            del self.buffer[:size + 4]
            if message.get("type") == "client-discovery-request":
                self.send({"type": "client-discovery-response",
                           "requestId": message["requestId"],
                           "response": {"canHandle": False}})
            elif message.get("method") == "initialize":
                if message.get("resultType") != "success":
                    raise ConnectionError("Desktop rejected initialization")
                self.client_id = message["result"]["clientId"]
            else:
                messages.append(message)
        return messages

    def close(self, notify=True):
        try:
            for thread_id in self.following if notify else ():
                self.follow(thread_id, False)
        except (OSError, ConnectionError):
            pass
        finally:
            self.pipe.close()


def desktop_call_context(database):
    """Use a real local chat/turn context; never persist rollout contents."""
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)
    try:
        rows = connection.execute("""SELECT id, rollout_path FROM threads
            WHERE archived=0 AND source IN ('vscode','cli','appServer')
            ORDER BY updated_at DESC LIMIT 24""").fetchall()
    finally:
        connection.close()
    for thread_id, filename in rows:
        try:
            with Path(filename).open('rb') as stream:
                stream.seek(0, 2)
                size = stream.tell()
                stream.seek(max(0, size - 2 * 1024 * 1024))
                if stream.tell():
                    stream.readline()
                lines = stream.read().splitlines()
            for line in reversed(lines):
                row = json.loads(line)
                payload = row.get('payload', {})
                if row.get('type') == 'event_msg' and payload.get('type') == 'task_started':
                    turn_id = payload.get('turn_id')
                    if isinstance(turn_id, str) and turn_id:
                        return thread_id, turn_id
        except (OSError, TypeError, ValueError):
            continue
    raise ConnectionError('No local chat context available for desktop status reads')


def app_status_metadata(thread):
    """Keep only status metadata; unknown status values never imply Idle."""
    status = thread.get('status')
    if isinstance(status, str):
        status = {'type': status}
    if not isinstance(status, dict):
        status = {'type': 'notLoaded'}
    kind = status.get('type')
    if kind in ('waitingOnApproval', 'waitingOnUserInput'):
        status = {'type': 'active', 'activeFlags': [kind]}
    else:
        flags = status.get('activeFlags')
        flags = flags if isinstance(flags, list) else []
        status = {'type': kind, 'activeFlags': [flag for flag in flags
                  if flag in ('waitingOnApproval', 'waitingOnUserInput')]}
    return {'threadRuntimeStatus': status,
            'hasUnreadTurn': thread.get('isUnread') is True or thread.get('hasUnreadTurn') is True}


def desktop_unread_threads(database):
    connection = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=.25)
    try:
        return {row[0] for row in connection.execute(
            'SELECT thread_id FROM thread_read_receipts WHERE first_unread_turn IS NOT NULL')}
    except sqlite3.OperationalError:
        # Older desktop schemas may not provide read receipts. Don't guess Done.
        return set()
    finally:
        connection.close()


class AppToolsListener:
    """Bounded, nonblocking reader of the current desktop's local app-tools pipe."""
    MAX_FRAME = 8 * 1024 * 1024

    def __init__(self, database):
        pipes = list(Path(r'\\.\pipe').glob('codex-app-tools-*'))
        if len(pipes) != 1:
            raise ConnectionError('Expected one desktop app-tools endpoint')
        self.context = desktop_call_context(database)
        self.database = database
        self.unread = set()
        self.pipe = open(str(pipes[0]), 'r+b', buffering=0)
        self.buffer = bytearray()
        self.following = []
        self.client_id = None
        self.pending = None
        self.next_refresh = 0
        self.queue = []
        self.cursors = set()
        self.revision = 0

    def follow(self, thread_id, following=True):
        if following and thread_id not in self.following:
            self.following.append(thread_id)
        elif not following and thread_id in self.following:
            self.following.remove(thread_id)

    def _request(self, tool, arguments):
        if tool not in ('list_threads', 'read_thread'):
            raise ValueError('Only desktop status reads are allowed')
        request_id = str(uuid.uuid4())
        message = {'id': request_id, 'jsonrpc': '2.0', 'method': 'tools/call', 'params': {
            'arguments': arguments, 'callerSource': 'codex', 'callId': str(uuid.uuid4()),
            'namespace': 'codex_app', 'threadId': self.context[0], 'turnId': self.context[1],
            'tool': tool, 'hostId': 'local'}}
        data = json.dumps(message).encode('utf-8')
        self.pipe.write(struct.pack('<I', len(data)) + data)
        self.pending = (request_id, tool, time.monotonic())

    def _snapshot(self, thread):
        thread_id = thread.get('id')
        if not isinstance(thread_id, str) or thread.get('hostId') != 'local':
            return None
        metadata = app_status_metadata(thread)
        if 'isUnread' not in thread and 'hasUnreadTurn' not in thread:
            metadata['hasUnreadTurn'] = thread_id in self.unread
        self.revision += 1
        return {'method': 'thread-stream-state-changed', 'sourceClientId': 'cyd-app-tools',
                'params': {'hostId': 'local', 'conversationId': thread_id, 'change': {
                    'type': 'snapshot', 'revision': self.revision,
                    'conversationState': metadata}}}

    def _receive(self, response):
        if not self.pending or response.get('id') != self.pending[0]:
            return []
        tool = self.pending[1]
        self.pending = None
        result = response.get('result')
        result = result if isinstance(result, dict) else {}
        if response.get('error') or result.get('success') is not True:
            raise ConnectionError('Desktop status read failed')
        payload = None
        for item in result.get('contentItems', []):
            if item.get('type') == 'inputText':
                payload = json.loads(item['text'])
                break
        if not isinstance(payload, dict):
            raise ValueError('Invalid desktop status response')
        self.client_id = 'cyd-app-tools'
        snapshots = []
        if tool == 'read_thread':
            thread = payload.get('thread', {})
            snapshot = self._snapshot(thread)
            if snapshot:
                snapshots.append(snapshot)
        else:
            threads = payload.get('threads')
            if not isinstance(threads, list):
                raise ValueError('Invalid desktop thread listing')
            for thread in threads:
                if thread.get('hostId') != 'local':
                    continue
                # Read active flags separately; don't oscillate attention to Working
                # whenever a catalog page reports only the broad "active" status.
                if thread.get('status') not in ('idle', 'notLoaded'):
                    self.queue.append(('read_thread', {'threadId': thread['id'],
                                       'hostId': 'local', 'includeTurns': False}))
                else:
                    snapshot = self._snapshot(thread)
                    if snapshot:
                        snapshots.append(snapshot)
            cursor = payload.get('nextCursor')
            if cursor:
                if not isinstance(cursor, str) or cursor in self.cursors or len(self.cursors) >= 64:
                    raise ValueError('Invalid desktop pagination cursor')
                self.cursors.add(cursor)
                self.queue.append(('list_threads', {'mode': 'history', 'source': 'codex',
                                   'hostId': 'local', 'limit': 50, 'cursor': cursor}))
        return snapshots

    def poll(self):
        available = ctypes.c_ulong()
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(self.pipe.fileno()))
        if not ctypes.windll.kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None):
            raise ConnectionError('Desktop app-tools pipe disconnected')
        if available.value:
            self.buffer.extend(self.pipe.read(min(available.value, 1024 * 1024)))
        messages = []
        while len(self.buffer) >= 4:
            size = struct.unpack_from('<I', self.buffer)[0]
            if not 0 < size <= self.MAX_FRAME:
                raise ValueError('Unexpected desktop frame length')
            if len(self.buffer) < size + 4:
                break
            response = json.loads(self.buffer[4:size + 4])
            del self.buffer[:size + 4]
            messages.extend(self._receive(response))
        now = time.monotonic()
        if self.pending and now - self.pending[2] >= 8:
            raise ConnectionError('Desktop status read timed out')
        if not self.pending:
            if not self.queue and now >= self.next_refresh:
                try:
                    self.unread = desktop_unread_threads(self.database)
                except (sqlite3.Error, OSError):
                    self.unread = set()
                self.cursors.clear()
                self.queue.append(('list_threads', {'mode': 'history', 'source': 'codex',
                                   'hostId': 'local', 'limit': 50}))
                self.next_refresh = now + 4
            if self.queue:
                self._request(*self.queue.pop(0))
        return messages

    def close(self, notify=True):
        self.pipe.close()


def DesktopListener(database=None):
    try:
        return LegacyDesktopListener()
    except FileNotFoundError:
        home = Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex')))
        return AppToolsListener(database or home / 'state_5.sqlite')


def recent_local_chats(database, limit=6):
    """Local candidates only; deliberately excludes internal review/subagent chats."""
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute("""
            SELECT t.id, COALESCE(NULLIF(t.name, ''), t.title) AS title,
                   t.cwd, p.name AS project, t.project_id, t.updated_at
            FROM threads t LEFT JOIN projects p ON p.id = t.project_id
            WHERE t.archived = 0 AND t.source IN ('vscode', 'cli', 'appServer')
              AND (t.thread_source IS NULL OR t.thread_source IN
                   ('user', 'agent_created_thread', 'chatgpt_handoff', 'voice_chat'))
            ORDER BY t.updated_at DESC, t.id DESC LIMIT ?
        """, (limit,)).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def metadata(state):
    history = state.get("turnHistory") or {}
    canonical = history.get("history") or {}
    turns = state.get("turns") or canonical.get("turns") or []
    latest = turns[-1] if isinstance(turns, list) and turns else {}
    return {
        "title": state.get("title"), "cwd": state.get("cwd"),
        "runtimeStatus": state.get("threadRuntimeStatus"),
        "unread": state.get("hasUnreadTurn"),
        "requestMethods": [r.get("method") for r in state.get("requests", [])],
        "latestTurnStatus": latest.get("status"),
        "historyFields": list(canonical),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path,
                        default=Path.home() / ".codex" / "state_5.sqlite")
    parser.add_argument("--seconds", type=int, default=12)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 60:
        parser.error("--seconds must be 1..60")
    chats = recent_local_chats(args.database)
    print(json.dumps({"source": "local candidates, not Micro assignments", "chats": chats}))
    listener = DesktopListener()
    subscribed = False
    received = set()
    patches = 0
    try:
        deadline = time.monotonic() + args.seconds
        while time.monotonic() < deadline:
            for message in listener.poll():
                if message.get("method") != "thread-stream-state-changed":
                    continue
                params = message.get("params", {})
                if params.get("hostId") != "local":
                    continue
                change = params.get("change", {})
                if change.get("type") == "snapshot":
                    received.add(params["conversationId"])
                    print(json.dumps({"threadId": params["conversationId"],
                                      "snapshot": metadata(change["conversationState"])}))
                elif change.get("type") == "patches":
                    patches += 1
            if listener.client_id and not subscribed:
                for chat in chats:
                    listener.follow(chat["id"])
                subscribed = True
            time.sleep(.02)
    finally:
        listener.close()
    print(json.dumps({"connected": bool(listener.client_id),
                      "snapshots": len(received), "patchEvents": patches,
                      "withoutLiveSnapshot": [c["id"] for c in chats if c["id"] not in received]}))


if __name__ == "__main__":
    main()
