#!/usr/bin/python
# -*- coding: utf-8 -*-

# Copyright: (c) 2026, Melvin Malagowski <mmalagowski@gmail.com>
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

DOCUMENTATION = r'''
---
module: sap_instance_state
short_description: Start or stop one local SAP instance idempotently via sapcontrol
version_added: "1.8.0"
description:
  - Start or stop a single SAP instance through its own sapstartsrv, with the sapcontrol
    C(Start) and C(Stop) functions.
  - Never calls C(StartSystem) or C(StopSystem). The caller orders the instances of a system
    (for example by start priority) and calls this module once per instance, on the host
    that runs it.
  - The instance state is read from C(GetProcessList), which only reports the processes of
    the instance and does not depend on the message server. For Java instances (a C(jstart)
    process), C(J2EEGetProcessList) is also read when starting.
  - Every SOAP call is bounded by I(call_timeout). A call that times out while waiting is
    retried until I(wait_timeout); a hung sapstartsrv cannot block the module forever.
options:
  state:
    description:
      - Target state for the SAP instance.
    required: true
    choices: [ started, stopped ]
    type: str
  sysnr:
    description:
      - SAP instance number (e.g. "01").
    required: true
    type: str
  wait:
    description:
      - Whether to wait for the instance to reach the target state.
    type: bool
    default: true
  wait_timeout:
    description:
      - Timeout in seconds to wait for the target state.
    type: int
    default: 600
  poll_interval:
    description:
      - Interval in seconds between status checks.
    type: int
    default: 5
  post_startup_delay:
    description:
      - Seconds the instance must stay GREEN after a start.
      - If a process regresses during this window, the module fails.
    type: int
    default: 15
  call_timeout:
    description:
      - Timeout in seconds of each SOAP call to sapstartsrv.
    type: int
    default: 60
  soft_timeout:
    description:
      - Soft shutdown timeout in seconds passed to C(Stop) as C(softtimeout).
      - When omitted, C(Stop) is called without it and sapstartsrv applies its default.
    type: int
    required: false
  hostname:
    description:
      - Hostname of the sapstartsrv.
    type: str
    default: localhost
  port:
    description:
      - The port number of the sapstartsrv.
      - If provided, the module will always use HTTP connection instead of local socket.
    required: false
    type: int
  username:
    description:
      - Username (if not using local socket).
    type: str
    required: false
  password:
    description:
      - Password (if not using local socket).
    type: str
    required: false
requirements:
  - suds-community
notes:
  - Supports C(check_mode). In check mode, no action is performed but the
    module reports whether a change would be made based on the current state.
  - Use the local socket (no I(hostname), I(port), I(username) or I(password)) and C(become)
    so the module talks to the sapstartsrv of the host it runs on.
author:
  - Malagowski Melvin (@MelvinM-coder)
'''

EXAMPLES = r'''
- name: Stop SAP instance 00 (local socket)
  community.sap_libs.sap_instance_state:
    sysnr: "00"
    state: stopped
  become: true

- name: Stop SAP instance 00 with a 5 minute soft shutdown
  community.sap_libs.sap_instance_state:
    sysnr: "00"
    state: stopped
    soft_timeout: 300
    wait_timeout: 900
  become: true

- name: Start SAP instance 01 (local socket)
  community.sap_libs.sap_instance_state:
    sysnr: "01"
    state: started
  become: true
'''

RETURN = r'''
changed:
  description: true if Start or Stop was sent to the instance.
  type: bool
  returned: always
msg:
  description: Result message.
  type: str
  returned: always
sysnr:
  description: Instance number the module acted on.
  type: str
  returned: always
  sample: "00"
initial_state:
  description: Overall state of the instance before any action (GREEN, YELLOW, GRAY, RED).
  type: str
  returned: always
  sample: SAPControl-GREEN
state:
  description: Overall state of the instance when the module ends.
  type: str
  returned: always
  sample: SAPControl-GRAY
processes:
  description: Processes of the instance from GetProcessList (and J2EEGetProcessList for Java
    instances while starting) at the end of the module.
  type: list
  elements: dict
  returned: always
  sample: [{"name": "disp+work", "dispstatus": "SAPControl-GRAY", "textstatus": "Stopped", "pid": 1234}]
'''

import time

from ansible.module_utils.basic import AnsibleModule, missing_required_lib
from ..module_utils.sapstartsrv_client import (
    HAS_SUDS_LIBRARY,
    SUDS_LIBRARY_IMPORT_ERROR,
    call_function,
    connection,
    recursive_dict,
)

DISPSTATUS_GREEN = "SAPControl-GREEN"
DISPSTATUS_YELLOW = "SAPControl-YELLOW"
DISPSTATUS_RED = "SAPControl-RED"
DISPSTATUS_GRAY = "SAPControl-GRAY"

STATE_RANK = {
    DISPSTATUS_GRAY: 0,
    DISPSTATUS_YELLOW: 1,
    DISPSTATUS_GREEN: 2,
}

# SAP fault messages meaning the instance is already in the desired state
ALREADY_FAULTS = (
    "already started",
    "already stopped",
)

PROCESS_FIELDS = ("name", "description", "dispstatus", "textstatus", "pid")


def _items(result):
    """Return the item list of a sapcontrol list result as plain dicts."""
    if result is None:
        return []
    data = recursive_dict(result)
    if not isinstance(data, dict):
        return []
    items = data.get("item") or []
    return [dict((key, item.get(key)) for key in PROCESS_FIELDS if key in item) for item in items]


def get_process_list(client):
    """Processes of the instance, from GetProcessList."""
    return _items(call_function(client, "GetProcessList"))


def is_java(processes):
    return any((proc.get("name") or "").lower().startswith("jstart") for proc in processes)


def read_processes(client, with_j2ee):
    """GetProcessList, plus J2EEGetProcessList for a Java instance when asked."""
    processes = get_process_list(client)
    if with_j2ee and is_java(processes):
        processes = processes + _items(call_function(client, "J2EEGetProcessList"))
    return processes


def compute_overall_state(processes):
    """Overall instance state: RED wins, then YELLOW; GREEN or GRAY only when unanimous.

    An instance without processes is stopped (Windows reports a stopped instance this way).
    """
    statuses = set(proc.get("dispstatus") or DISPSTATUS_GRAY for proc in processes)
    if not statuses:
        return DISPSTATUS_GRAY
    if DISPSTATUS_RED in statuses:
        return DISPSTATUS_RED
    if statuses == {DISPSTATUS_GREEN}:
        return DISPSTATUS_GREEN
    if statuses == {DISPSTATUS_GRAY}:
        return DISPSTATUS_GRAY
    return DISPSTATUS_YELLOW


def find_regression(processes, best_seen):
    """Update best_seen with each process' highest state; return the first process that went back.

    A process is identified by its name and description: HANA reports one process per tenant
    under the same name (hdbindexserver for SYSTEMDB and for each tenant), only the description
    tells them apart.
    """
    for proc in processes:
        key = (proc.get("name"), proc.get("description"))
        status = proc.get("dispstatus") or DISPSTATUS_GRAY
        rank = STATE_RANK.get(status, 0)
        best = best_seen.get(key)
        if best is not None and rank < STATE_RANK.get(best, 0):
            label = key[0] if not key[1] else "{0} ({1})".format(key[0], key[1])
            return {"process": label, "from_state": best, "to_state": status}
        if best is None or rank > STATE_RANK.get(best, 0):
            best_seen[key] = status
    return None


def wait_for_state(read, desired_state, timeout, poll_interval, post_startup_delay, clock=time.time):
    """Poll read() until the instance reaches the desired state.

    Returns a dict with: reached (bool), state, processes, regression, last_error.
    A failing read (timeout, sapstartsrv restarting) is retried until the deadline.
    """
    target = DISPSTATUS_GREEN if desired_state == "started" else DISPSTATUS_GRAY
    outcome = dict(reached=False, state=None, processes=[], regression=None, last_error=None)
    best_seen = {}
    deadline = clock() + timeout
    while True:
        try:
            processes = read()
        except Exception as e:  # pylint: disable=broad-except
            outcome["last_error"] = str(e)
        else:
            outcome["last_error"] = None
            outcome["processes"] = processes
            outcome["state"] = compute_overall_state(processes)
            if desired_state == "started":
                if outcome["state"] == DISPSTATUS_RED:
                    return outcome
                outcome["regression"] = find_regression(processes, best_seen)
                if outcome["regression"] is not None:
                    return outcome
            if outcome["state"] == target:
                break
        if clock() >= deadline:
            return outcome
        time.sleep(poll_interval)

    if desired_state == "started" and post_startup_delay > 0:
        stability_deadline = clock() + post_startup_delay
        while clock() < stability_deadline:
            time.sleep(poll_interval)
            try:
                processes = read()
            except Exception as e:  # pylint: disable=broad-except
                outcome["last_error"] = str(e)
                continue
            outcome["last_error"] = None
            outcome["processes"] = processes
            outcome["state"] = compute_overall_state(processes)
            if outcome["state"] != DISPSTATUS_GREEN:
                outcome["regression"] = find_regression(processes, best_seen) or {
                    "process": None, "from_state": DISPSTATUS_GREEN, "to_state": outcome["state"]}
                return outcome
        if outcome["last_error"] is not None:
            # The last read failed: GREEN is not confirmed until the end of the window.
            return outcome

    outcome["reached"] = True
    return outcome


def main():
    module = AnsibleModule(
        argument_spec=dict(
            state=dict(type='str', required=True, choices=['started', 'stopped']),
            sysnr=dict(type='str', required=True),
            port=dict(type='int', required=False),
            hostname=dict(type='str', default='localhost'),
            username=dict(type='str', required=False),
            password=dict(type='str', no_log=True, required=False),
            wait=dict(type='bool', default=True),
            wait_timeout=dict(type='int', default=600),
            poll_interval=dict(type='int', default=5),
            post_startup_delay=dict(type='int', default=15),
            call_timeout=dict(type='int', default=60),
            soft_timeout=dict(type='int', required=False),
        ),
        supports_check_mode=True,
    )

    if not HAS_SUDS_LIBRARY:
        module.fail_json(
            msg=missing_required_lib('suds'),
            exception=SUDS_LIBRARY_IMPORT_ERROR)

    params = module.params
    desired_state = params['state']
    sysnr = str(params['sysnr']).zfill(2)
    port = params['port']
    hostname = params['hostname']
    username = params['username']
    password = params['password']
    call_timeout = params['call_timeout']

    is_socket = (
        hostname == 'localhost'
        and username is None
        and password is None
        and port is None
    )
    if port is None and not is_socket:
        port = "5{0}13".format(sysnr)

    result = dict(changed=False, msg='', sysnr=sysnr, initial_state=None, state=None, processes=[])

    try:
        client = connection("sapcontrol", hostname, port, username, password,
                            sysnr=sysnr, is_socket=is_socket, timeout=call_timeout)
        processes = get_process_list(client)
    except Exception as e:  # pylint: disable=broad-except
        result['msg'] = "Failed to read the process list of SAP instance {0}: {1}".format(sysnr, str(e))
        module.fail_json(**result)

    current_state = compute_overall_state(processes)
    result.update(initial_state=current_state, state=current_state, processes=processes)

    if desired_state == 'started' and current_state == DISPSTATUS_GREEN:
        result['msg'] = "SAP instance {0} is already GREEN (started).".format(sysnr)
        module.exit_json(**result)
    if desired_state == 'stopped' and current_state == DISPSTATUS_GRAY:
        result['msg'] = "SAP instance {0} is already GRAY (stopped).".format(sysnr)
        module.exit_json(**result)

    target_state = DISPSTATUS_GREEN if desired_state == 'started' else DISPSTATUS_GRAY
    action = 'Start' if desired_state == 'started' else 'Stop'

    if module.check_mode:
        result['changed'] = True
        result['msg'] = "Would {0} SAP instance {1} (current state: {2}).".format(
            action.lower(), sysnr, current_state)
        result['diff'] = dict(
            before="state: {0}\n".format(current_state),
            after="state: {0}\n".format(target_state),
        )
        module.exit_json(**result)

    parameters = None
    if action == 'Stop' and params['soft_timeout'] is not None:
        parameters = dict(softtimeout=params['soft_timeout'])
    try:
        call_function(client, action, parameters)
        result['changed'] = True
    except Exception as e:  # pylint: disable=broad-except
        if not any(fault in str(e).lower() for fault in ALREADY_FAULTS):
            result['msg'] = "Failed to call {0} on SAP instance {1}: {2}".format(action, sysnr, str(e))
            module.fail_json(**result)

    if not params['wait']:
        result['msg'] = "{0} sent to SAP instance {1}.".format(action, sysnr)
        module.exit_json(**result)

    outcome = wait_for_state(
        lambda: read_processes(client, with_j2ee=desired_state == 'started'),
        desired_state,
        params['wait_timeout'],
        params['poll_interval'],
        params['post_startup_delay'],
    )
    result['state'] = outcome['state']
    result['processes'] = outcome['processes']

    if outcome['reached']:
        result['msg'] = "SAP instance {0} successfully {1}.".format(sysnr, desired_state)
        module.exit_json(**result)

    if outcome['regression'] is not None:
        regression = outcome['regression']
        result['msg'] = "SAP instance {0}: process {1} went from {2} to {3} while starting.".format(
            sysnr, regression['process'], regression['from_state'], regression['to_state'])
    elif outcome['state'] == DISPSTATUS_RED:
        result['msg'] = "SAP instance {0} reached RED state after {1}.".format(sysnr, action)
    else:
        not_ready = [proc.get('name') for proc in outcome['processes']
                     if (proc.get('dispstatus') or DISPSTATUS_GRAY) != target_state]
        result['msg'] = "Timeout ({0}s) waiting for SAP instance {1} to reach '{2}'; state {3}; processes not {2}: {4}.".format(
            params['wait_timeout'], sysnr, desired_state, outcome['state'] or 'unknown', ', '.join(not_ready) or 'none')
        if outcome['last_error']:
            result['msg'] += " Last error: {0}".format(outcome['last_error'])
    module.fail_json(**result)


if __name__ == '__main__':
    main()
