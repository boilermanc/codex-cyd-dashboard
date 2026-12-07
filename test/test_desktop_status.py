import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import struct
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('probe', Path(__file__).resolve().parents[1] / 'scripts/probe-chat-connection.py')
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class DesktopStatusTests(unittest.TestCase):
    def listener(self, tool='list_threads'):
        listener = probe.AppToolsListener.__new__(probe.AppToolsListener)
        listener.pending = ('request', tool, 0)
        listener.client_id = None
        listener.queue = []
        listener.cursors = set()
        listener.revision = 0
        listener.unread = set()
        return listener

    def response(self, payload):
        return {'id': 'request', 'result': {'success': True, 'contentItems': [
            {'type': 'inputText', 'text': json.dumps(payload)}]}}

    def test_legacy_preferred_and_only_missing_pipe_uses_fallback(self):
        with mock.patch.object(probe, 'LegacyDesktopListener', return_value='legacy'), \
             mock.patch.object(probe, 'AppToolsListener') as fallback:
            self.assertEqual(probe.DesktopListener(), 'legacy')
            fallback.assert_not_called()
        with mock.patch.object(probe, 'LegacyDesktopListener', side_effect=FileNotFoundError), \
             mock.patch.object(probe, 'AppToolsListener', return_value='current') as fallback:
            self.assertEqual(probe.DesktopListener(Path('state.sqlite')), 'current')
            fallback.assert_called_once_with(Path('state.sqlite'))
        with mock.patch.object(probe, 'LegacyDesktopListener', side_effect=PermissionError), \
             mock.patch.object(probe, 'AppToolsListener') as fallback:
            with self.assertRaises(PermissionError):
                probe.DesktopListener()
            fallback.assert_not_called()

    def test_active_catalog_reads_metadata_only_and_filters_remote(self):
        listener = self.listener()
        messages = listener._receive(self.response({'threads': [
            {'id': 'active', 'hostId': 'local', 'status': 'active'},
            {'id': 'idle', 'hostId': 'local', 'status': 'idle'},
            {'id': 'cloud', 'hostId': 'remote', 'status': 'active'}], 'nextCursor': 'older'}))
        self.assertEqual([m['params']['conversationId'] for m in messages], ['idle'])
        self.assertEqual(listener.queue[0], ('read_thread', {
            'threadId': 'active', 'hostId': 'local', 'includeTurns': False}))
        self.assertEqual(listener.queue[1][1]['cursor'], 'older')
        self.assertEqual(listener.client_id, 'cyd-app-tools')

    def test_attention_flags_preserved_and_chat_contents_discarded(self):
        listener = self.listener('read_thread')
        messages = listener._receive(self.response({'thread': {
            'id': 'attention', 'hostId': 'local',
            'status': {'type': 'active', 'activeFlags': ['waitingOnApproval', 'unrelated']},
            'title': 'private title', 'preview': 'private preview'}, 'turns': ['private history']}))
        metadata = messages[0]['params']['change']['conversationState']
        self.assertEqual(metadata['threadRuntimeStatus'], {
            'type': 'active', 'activeFlags': ['waitingOnApproval']})
        self.assertNotIn('private', json.dumps(messages))

    def test_unknown_and_unloaded_do_not_become_idle(self):
        for status in ('notLoaded', 'newStatus', None):
            metadata = probe.app_status_metadata({'status': status})
            self.assertNotEqual(metadata['threadRuntimeStatus']['type'], 'idle')
        self.assertEqual(probe.app_status_metadata({'status': {'type': 'active', 'activeFlags': None}})
                         ['threadRuntimeStatus']['activeFlags'], [])
        self.assertEqual(probe.app_status_metadata({'status': 'waitingOnUserInput'})
                         ['threadRuntimeStatus']['activeFlags'], ['waitingOnUserInput'])

    def test_rpc_failure_malformed_payload_and_cursor_loop_fail_closed(self):
        for response in ({'id': 'request', 'error': {'code': -1}},
                         self.response({'threads': None})):
            with self.assertRaises((ConnectionError, ValueError)):
                self.listener()._receive(response)
        listener = self.listener()
        listener.cursors.add('repeat')
        with self.assertRaises(ValueError):
            listener._receive(self.response({'threads': [], 'nextCursor': 'repeat'}))
        self.assertEqual(self.listener()._receive({'id': 'unrelated'}), [])

    def test_mutating_rpc_is_never_sent(self):
        listener = self.listener()
        listener.pipe = mock.Mock()
        with self.assertRaises(ValueError):
            listener._request('send_message_to_thread', {})
        listener.pipe.write.assert_not_called()

    def test_unread_receipts_restore_done_without_guessing(self):
        listener = self.listener()
        listener.unread.add('unread')
        for thread_id, expected in (('unread', True), ('read', False)):
            message = listener._snapshot({'id': thread_id, 'hostId': 'local', 'status': 'idle'})
            self.assertEqual(message['params']['change']['conversationState']['hasUnreadTurn'], expected)
        message = listener._snapshot({'id': 'unread', 'hostId': 'local', 'status': 'idle', 'isUnread': False})
        self.assertFalse(message['params']['change']['conversationState']['hasUnreadTurn'])

    def test_timeout_disconnect_and_oversized_frame_fail_closed(self):
        listener = self.listener()
        listener.pipe = mock.Mock()
        listener.buffer = bytearray()
        with mock.patch.object(probe.msvcrt, 'get_osfhandle', return_value=1), \
             mock.patch.object(probe.ctypes.windll.kernel32, 'PeekNamedPipe', return_value=1), \
             mock.patch.object(probe.time, 'monotonic', return_value=9):
            with self.assertRaises(ConnectionError):
                listener.poll()
            listener.buffer = bytearray(struct.pack('<I', listener.MAX_FRAME + 1))
            with self.assertRaises(ValueError):
                listener.poll()
        with mock.patch.object(probe.msvcrt, 'get_osfhandle', return_value=1), \
             mock.patch.object(probe.ctypes.windll.kernel32, 'PeekNamedPipe', return_value=0):
            with self.assertRaises(ConnectionError):
                listener.poll()

    def test_context_uses_real_turn_without_retaining_rollout_contents(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            rollout = root / 'rollout.jsonl'
            rollout.write_text(json.dumps({'type': 'event_msg', 'payload': {
                'type': 'task_started', 'turn_id': 'real-turn'}}) + '\n' +
                json.dumps({'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': 'private'}}))
            database = root / 'state.sqlite'
            with sqlite3.connect(database) as connection:
                connection.execute('create table threads (id, rollout_path, archived, source, updated_at)')
                connection.execute('insert into threads values (?,?,0,?,1)', ('real-chat', str(rollout), 'appServer'))
            connection.close()
            self.assertEqual(probe.desktop_call_context(database), ('real-chat', 'real-turn'))
            self.assertEqual(probe.desktop_unread_threads(database), set())
            with sqlite3.connect(database) as connection:
                connection.execute('create table thread_read_receipts (thread_id, first_unread_turn)')
                connection.executemany('insert into thread_read_receipts values (?,?)', [('unread','turn'), ('read',None)])
            connection.close()
            self.assertEqual(probe.desktop_unread_threads(database), {'unread'})


if __name__ == '__main__':
    unittest.main()
