#!/usr/bin/env python

# Copyright (c) 2026 The Project Contributors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# For a detailed list of copyright holders and contribution history,
# please refer to the CONTRIBUTORS.md file in the project root.

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

import sys
from unittest.mock import patch, MagicMock
from ansible_collections.community.sap_libs.tests.unit.plugins.modules.utils import AnsibleExitJson, AnsibleFailJson, ModuleTestCase, set_module_args

sys.modules['suds.client'] = MagicMock()
sys.modules['suds.sudsobject'] = MagicMock()
sys.modules['suds'] = MagicMock()

from ansible_collections.community.sap_libs.plugins.modules import sap_instance_state

GREEN = "SAPControl-GREEN"
YELLOW = "SAPControl-YELLOW"
GRAY = "SAPControl-GRAY"
RED = "SAPControl-RED"


def processes(*states, names=("msg_server", "enq_server", "disp+work")):
    return {"item": [{"name": name, "dispstatus": state, "textstatus": state, "pid": 100 + i}
                     for i, (name, state) in enumerate(zip(names, states))]}


class FakeService(object):
    """sapcontrol service: each function returns the next scripted answer.

    An answer that is an Exception instance is raised instead of returned. The last
    answer of a function is repeated once its script is exhausted.
    """

    def __init__(self, script):
        self.script = dict((name, list(answers)) for name, answers in script.items())
        self.calls = []

    def __getattr__(self, function):
        def call(*args, **kwargs):
            self.calls.append((function, kwargs))
            answers = self.script.get(function)
            if not answers:
                return None
            answer = answers.pop(0) if len(answers) > 1 else answers[0]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return call


class FakeClient(object):
    def __init__(self, script):
        self.service = FakeService(script)


class TestSapInstanceState(ModuleTestCase):

    def setUp(self):
        super(TestSapInstanceState, self).setUp()
        self.module = sap_instance_state
        for patcher in (
            patch.object(self.module, 'HAS_SUDS_LIBRARY', True),
            patch.object(self.module, 'recursive_dict', side_effect=lambda value: value),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_module(self, args, script):
        client = FakeClient(script)
        with patch.object(self.module, 'connection', return_value=client) as mock_connection:
            with set_module_args(dict(args)):
                try:
                    self.module.main()
                except (AnsibleExitJson, AnsibleFailJson) as e:
                    return e, client.service.calls, mock_connection
        self.fail("module did not exit")

    def functions(self, calls):
        return [function for function, _kwargs in calls]

    def test_stop_uses_local_stop_and_process_list_only(self):
        """The Celine case: never StopSystem nor the system-wide view, only the local instance."""
        exit_exc, calls, _conn = self.run_module(
            {"sysnr": "0", "state": "stopped"},
            {"GetProcessList": [processes(GREEN, GREEN, GREEN), processes(GRAY, GRAY, YELLOW),
                                processes(GRAY, GRAY, GRAY)]},
        )
        self.assertIsInstance(exit_exc, AnsibleExitJson)
        result = exit_exc.args[0]
        self.assertTrue(result['changed'])
        self.assertEqual(result['sysnr'], "00")
        self.assertEqual(result['initial_state'], GREEN)
        self.assertEqual(result['state'], GRAY)
        self.assertIn("Stop", self.functions(calls))
        self.assertNotIn("StopSystem", self.functions(calls))
        self.assertNotIn("GetSystemInstanceList", self.functions(calls))

    def test_stop_on_stopped_instance_does_nothing(self):
        exit_exc, calls, _conn = self.run_module(
            {"sysnr": "00", "state": "stopped"},
            {"GetProcessList": [processes(GRAY, GRAY, GRAY)]},
        )
        self.assertIsInstance(exit_exc, AnsibleExitJson)
        self.assertFalse(exit_exc.args[0]['changed'])
        self.assertEqual(self.functions(calls), ["GetProcessList"])

    def test_instance_without_processes_counts_as_stopped(self):
        exit_exc, calls, _conn = self.run_module(
            {"sysnr": "00", "state": "stopped"},
            {"GetProcessList": [None]},
        )
        self.assertIsInstance(exit_exc, AnsibleExitJson)
        self.assertFalse(exit_exc.args[0]['changed'])

    def test_check_mode_does_not_stop(self):
        exit_exc, calls, _conn = self.run_module(
            {"sysnr": "00", "state": "stopped", "_ansible_check_mode": True},
            {"GetProcessList": [processes(GREEN, GREEN, GREEN)]},
        )
        self.assertIsInstance(exit_exc, AnsibleExitJson)
        self.assertTrue(exit_exc.args[0]['changed'])
        self.assertNotIn("Stop", self.functions(calls))

    def test_soft_timeout_is_passed_to_stop_only_when_set(self):
        _exit, calls, _conn = self.run_module(
            {"sysnr": "00", "state": "stopped", "soft_timeout": 300},
            {"GetProcessList": [processes(GREEN, GREEN, GREEN), processes(GRAY, GRAY, GRAY)]},
        )
        self.assertIn(("Stop", {"softtimeout": 300}), calls)

        _exit, calls, _conn = self.run_module(
            {"sysnr": "00", "state": "stopped"},
            {"GetProcessList": [processes(GREEN, GREEN, GREEN), processes(GRAY, GRAY, GRAY)]},
        )
        self.assertIn(("Stop", {}), calls)

    def test_call_timeout_reaches_the_connection(self):
        _exit, _calls, mock_connection = self.run_module(
            {"sysnr": "00", "state": "stopped", "call_timeout": 15},
            {"GetProcessList": [processes(GRAY, GRAY, GRAY)]},
        )
        self.assertEqual(mock_connection.call_args.kwargs['timeout'], 15)
        self.assertTrue(mock_connection.call_args.kwargs['is_socket'])

    def test_stop_timeout_names_the_processes_still_running(self):
        exit_exc, _calls, _conn = self.run_module(
            {"sysnr": "00", "state": "stopped", "wait_timeout": 0},
            {"GetProcessList": [processes(GREEN, GREEN, GREEN), processes(GRAY, GRAY, GREEN)]},
        )
        self.assertIsInstance(exit_exc, AnsibleFailJson)
        msg = exit_exc.args[0]['msg']
        self.assertIn("Timeout (0s)", msg)
        self.assertIn("disp+work", msg)
        self.assertNotIn("msg_server", msg)

    def test_read_errors_while_waiting_are_retried(self):
        """A GetProcessList that times out while sapstartsrv is busy must not end the wait."""
        exit_exc, calls, _conn = self.run_module(
            {"sysnr": "00", "state": "stopped"},
            {"GetProcessList": [processes(GREEN, GREEN, GREEN), Exception("timed out"),
                                processes(GRAY, GRAY, GRAY)]},
        )
        self.assertIsInstance(exit_exc, AnsibleExitJson)
        self.assertEqual(exit_exc.args[0]['state'], GRAY)

    def test_timeout_reports_the_last_read_error(self):
        exit_exc, _calls, _conn = self.run_module(
            {"sysnr": "00", "state": "stopped", "wait_timeout": 0},
            {"GetProcessList": [processes(GREEN, GREEN, GREEN), Exception("timed out")]},
        )
        self.assertIsInstance(exit_exc, AnsibleFailJson)
        self.assertIn("Last error: timed out", exit_exc.args[0]['msg'])

    def test_already_stopped_fault_is_not_an_error(self):
        exit_exc, _calls, _conn = self.run_module(
            {"sysnr": "00", "state": "stopped"},
            {"GetProcessList": [processes(YELLOW, GRAY, GRAY), processes(GRAY, GRAY, GRAY)],
             "Stop": [Exception("Server raised fault: 'Instance already stopped'")]},
        )
        self.assertIsInstance(exit_exc, AnsibleExitJson)
        self.assertFalse(exit_exc.args[0]['changed'])

    def test_stop_fault_fails(self):
        exit_exc, _calls, _conn = self.run_module(
            {"sysnr": "00", "state": "stopped"},
            {"GetProcessList": [processes(GREEN, GREEN, GREEN)],
             "Stop": [Exception("Permission denied")]},
        )
        self.assertIsInstance(exit_exc, AnsibleFailJson)
        self.assertIn("Failed to call Stop", exit_exc.args[0]['msg'])

    def test_unreachable_instance_fails_before_acting(self):
        exit_exc, calls, _conn = self.run_module(
            {"sysnr": "00", "state": "stopped"},
            {"GetProcessList": [Exception("SAP control Unix socket not found")]},
        )
        self.assertIsInstance(exit_exc, AnsibleFailJson)
        self.assertNotIn("Stop", self.functions(calls))

    def test_start_waits_for_java_server_processes(self):
        """GREEN jstart alone is not enough: J2EEGetProcessList must be GREEN too."""
        java = ("jstart", "igswd_mt")
        exit_exc, calls, _conn = self.run_module(
            {"sysnr": "01", "state": "started", "post_startup_delay": 0},
            {"GetProcessList": [processes(GRAY, GRAY, names=java), processes(GREEN, GREEN, names=java)],
             "J2EEGetProcessList": [processes(YELLOW, names=("server0",)), processes(GREEN, names=("server0",))]},
        )
        self.assertIsInstance(exit_exc, AnsibleExitJson)
        self.assertEqual(self.functions(calls).count("J2EEGetProcessList"), 2)
        self.assertIn("Start", self.functions(calls))
        self.assertNotIn("StartSystem", self.functions(calls))

    def test_start_fails_on_regression(self):
        exit_exc, _calls, _conn = self.run_module(
            {"sysnr": "00", "state": "started"},
            {"GetProcessList": [processes(GRAY, GRAY, GRAY), processes(GREEN, YELLOW, GRAY),
                                processes(GREEN, GRAY, GRAY)]},
        )
        self.assertIsInstance(exit_exc, AnsibleFailJson)
        self.assertIn("enq_server went from SAPControl-YELLOW to SAPControl-GRAY", exit_exc.args[0]['msg'])

    def test_start_fails_on_red(self):
        exit_exc, _calls, _conn = self.run_module(
            {"sysnr": "00", "state": "started"},
            {"GetProcessList": [processes(GRAY, GRAY, GRAY), processes(GREEN, GREEN, RED)]},
        )
        self.assertIsInstance(exit_exc, AnsibleFailJson)
        self.assertIn("RED", exit_exc.args[0]['msg'])

    def test_start_hana_tenants_sharing_a_process_name_is_not_a_regression(self):
        """HANA lists hdbindexserver once per tenant: one GREEN and one YELLOW is progress, not a regression."""
        def hana(system_db, tenant):
            return {"item": [
                {"name": "hdbindexserver", "description": "HDB Indexserver-XDH", "dispstatus": system_db, "pid": 1},
                {"name": "hdbindexserver", "description": "HDB Indexserver-XDL", "dispstatus": tenant, "pid": 2},
            ]}
        exit_exc, _calls, _conn = self.run_module(
            {"sysnr": "00", "state": "started", "post_startup_delay": 0},
            {"GetProcessList": [hana(GRAY, GRAY), hana(GREEN, YELLOW), hana(GREEN, GREEN)]},
        )
        self.assertIsInstance(exit_exc, AnsibleExitJson)
        self.assertEqual(exit_exc.args[0]['state'], GREEN)


class TestWaitForState(ModuleTestCase):
    """wait_for_state with a controlled clock (the module uses time.time)."""

    def setUp(self):
        super(TestWaitForState, self).setUp()
        self.now = [0.0]
        sleep_patcher = patch.object(sap_instance_state.time, 'sleep', side_effect=self.advance)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    def advance(self, seconds):
        self.now[0] += seconds

    def clock(self):
        return self.now[0]

    def test_green_must_hold_for_the_whole_stability_window(self):
        reads = iter([[{"name": "p", "dispstatus": GREEN}]] * 3 + [[{"name": "p", "dispstatus": YELLOW}]])
        outcome = sap_instance_state.wait_for_state(
            lambda: next(reads), "started", timeout=60, poll_interval=5, post_startup_delay=15, clock=self.clock)
        self.assertFalse(outcome["reached"])
        self.assertEqual(outcome["regression"]["to_state"], YELLOW)

    def test_failed_read_at_the_end_of_the_stability_window_is_not_success(self):
        answers = [[{"name": "p", "dispstatus": GREEN}], Exception("timed out")]

        def read():
            answer = answers.pop(0) if len(answers) > 1 else answers[0]
            if isinstance(answer, Exception):
                raise answer
            return answer

        outcome = sap_instance_state.wait_for_state(
            read, "started", timeout=60, poll_interval=5, post_startup_delay=10, clock=self.clock)
        self.assertFalse(outcome["reached"])
        self.assertEqual(outcome["last_error"], "timed out")

    def test_stop_gives_up_at_the_deadline(self):
        outcome = sap_instance_state.wait_for_state(
            lambda: [{"name": "p", "dispstatus": GREEN}], "stopped", timeout=30, poll_interval=5,
            post_startup_delay=0, clock=self.clock)
        self.assertFalse(outcome["reached"])
        self.assertEqual(self.now[0], 30)
