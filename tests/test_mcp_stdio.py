import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import unittest

import numpy as np

from eis_ecm_drt.choices import DRT_PRESETS


class McpStdio(unittest.TestCase):
    def test_handshake_tool_listing_and_analysis(self):
        root = Path(__file__).resolve().parents[1]
        process = subprocess.Popen([sys.executable, '-m', 'eis_ecm_drt.server'],
            cwd=root, env=dict(os.environ, PYTHONUTF8='1'), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        responses = queue.Queue()
        errors = []

        def read_stdout():
            for line in process.stdout:
                try:
                    responses.put(json.loads(line))
                except json.JSONDecodeError:
                    responses.put({'bad_stdout': line})

        def read_stderr():
            errors.extend(process.stderr.readlines())

        threading.Thread(target=read_stdout, daemon=True).start()
        threading.Thread(target=read_stderr, daemon=True).start()

        def send(method, params, identifier=None):
            payload = {'jsonrpc':'2.0', 'method':method, 'params':params}
            if identifier is not None:
                payload['id'] = identifier
            process.stdin.write(json.dumps(payload) + '\n')
            process.stdin.flush()
            if identifier is not None:
                try:
                    response = responses.get(timeout=30)
                except queue.Empty:
                    self.fail('MCP response timed out: ' + ''.join(errors))
                self.assertNotIn('bad_stdout', response)
                self.assertEqual(response.get('id'), identifier)
                self.assertNotIn('error', response)
                return response['result']

        try:
            initialized = send('initialize', {'protocolVersion':'2024-11-05',
                'capabilities':{}, 'clientInfo':{'name':'regression','version':'1'}}, 1)
            self.assertIn('tools', initialized['capabilities'])
            send('notifications/initialized', {})
            listing = send('tools/list', {}, 2)
            self.assertEqual(len(listing['tools']), 10)
            choices = send('tools/call', {'name':'get_analysis_choices','arguments':{}}, 3)
            self.assertFalse(choices.get('isError', False))
            f = np.logspace(4, -2, 25)
            z = .012 + .03/(1+2j*np.pi*f*.02)
            arguments = {'frequency_hz':f.tolist(), 'z_real_ohm':z.real.tolist(),
                         'z_imag_ohm':z.imag.tolist(), 'ecm_model':'R0-RC'}
            blocked = send('tools/call', {'name':'fit_ecm','arguments':arguments}, 4)
            self.assertTrue(blocked['isError'])
            arguments['ecm_model_confirmed_by_user'] = True
            fitted = send('tools/call', {'name':'fit_ecm','arguments':arguments}, 5)
            self.assertFalse(fitted.get('isError', False))
            drt_arguments = {k:v for k,v in arguments.items() if k in
                             ['frequency_hz','z_real_ohm','z_imag_ohm']}
            drt_arguments.update(drt_config=DRT_PRESETS[0]['config'],
                                 drt_config_confirmed_by_user=True)
            calculated = send('tools/call', {'name':'calculate_drt','arguments':drt_arguments}, 6)
            self.assertFalse(calculated.get('isError', False))
            self.assertNotIn('github', json.dumps([choices,fitted,calculated]).lower())
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
            process.stderr.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
