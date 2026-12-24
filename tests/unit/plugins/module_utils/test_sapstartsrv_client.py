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

import os
import socket
import tempfile
import threading
import time
import urllib.request
from unittest import TestCase

from ansible_collections.community.sap_libs.plugins.module_utils.sapstartsrv_client import (
    LocalSocketHandler,
    LocalSocketHttpConnection,
)


class SilentUnixServer(object):
    """A Unix socket that accepts connections and never answers, like a hung sapstartsrv."""

    def __init__(self):
        self.directory = tempfile.mkdtemp()
        self.path = os.path.join(self.directory, ".sapstream50013")
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen(5)
        self.clients = []
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self):
        while True:
            try:
                conn, _addr = self.server.accept()
            except OSError:
                return
            self.clients.append(conn)

    def close(self):
        for conn in self.clients:
            conn.close()
        self.server.close()
        os.unlink(self.path)
        os.rmdir(self.directory)


class TestLocalSocketTimeout(TestCase):

    def setUp(self):
        self.server = SilentUnixServer()
        self.addCleanup(self.server.close)

    def test_without_timeout_the_socket_stays_blocking(self):
        conn = LocalSocketHttpConnection("localhost", socketpath=self.server.path)
        conn.connect()
        self.addCleanup(conn.close)
        self.assertIsNone(conn.sock.gettimeout())

    def test_handler_timeout_bounds_a_request_to_a_hung_sapstartsrv(self):
        opener = urllib.request.build_opener(LocalSocketHandler(socketpath=self.server.path, socket_timeout=0.3))
        start = time.monotonic()
        with self.assertRaises((socket.timeout, OSError)):
            opener.open("http://localhost/sapcontrol?wsdl")
        self.assertLess(time.monotonic() - start, 5)
