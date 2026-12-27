"""Exercise the catch-all proxy with isolated transports and loopback guests."""

import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import websockets
from fastapi import FastAPI

from machines.backends.errors import ManagedError, managed_error_response
from machines.config import settings
from machines.middleware import RequestIdMiddleware
from machines.routers import proxy


def guest(host="127.0.0.1", port=8000, key="guest-key"):
    return dict(host=host, port=port, api_key=key)


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.log = self.enterContext(patch.object(proxy, "logger"))
        self.enterContext(patch.object(settings, "backend", "virtman"))
        self.enterContext(patch.object(settings, "api_key", "server-key"))
        self.enterContext(patch.object(proxy, "resolve_template_spec", AsyncMock(return_value={"scope": "user"})))
        self.app = FastAPI(openapi_url=None)
        self.app.add_middleware(RequestIdMiddleware)
        self.app.add_exception_handler(ManagedError, managed_error_response)
        self.app.include_router(proxy.router)
        self.backend = self.app.state.backend = SimpleNamespace(
            ensure_terminal=AsyncMock(return_value=guest()),
            get_terminal_info=AsyncMock(return_value=guest()),
            touch_activity=AsyncMock(),
            invalidate_status=Mock(),
        )
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://terminals.test",
            headers={"Authorization": "Bearer server-key", "X-User-Id": "alice",
                     "X-Machine-Template-Id": "guest", "X-Request-Id": "example-id"},
        ))
        self.addAsyncCleanup(proxy.close_proxy_client)

    async def transport(self, handler):
        client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        self.enterContext(patch.object(proxy, "_get_proxy_client", AsyncMock(return_value=client)))

    async def listener(self, handler):
        server = await self.enterAsyncContext(await asyncio.start_server(handler, "127.0.0.1", 0))
        return server.sockets[0].getsockname()[1]

    async def test_guest_records_command_and_drops_connection(self):
        receipts = []

        async def drop(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            receipts.append(await reader.readexactly(7))
            writer.close()
            await writer.wait_closed()

        first, replacement = await self.listener(drop), await self.listener(drop)
        self.backend.ensure_terminal.side_effect = [guest(port=first), guest(port=replacement)]
        response = await self.client.post("/execute?wait=true", content=b"command")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["code"], "execution_outcome_unknown")
        self.assertIn("may have run", response.json()["detail"])
        self.assertEqual(response.json()["request_id"], response.headers["x-request-id"])
        self.assertEqual(receipts, [b"command"])
        self.backend.ensure_terminal.assert_awaited_once()

    async def test_ambiguous_submissions_across_backends(self):
        received = []

        def capture(request):
            received.append(request.content)
            raise fault("private upstream error")

        await self.transport(capture)
        for backend in ("docker", "kubernetes", "kubernetes-operator", "virtman"):
            for method, path, fault, status in (
                ("POST", "/execute", httpx.ReadError, 502),
                ("POST", "/execute", httpx.ReadTimeout, 504),
                ("POST", "/execute", httpx.RemoteProtocolError, 502),
                ("PUT", "/files/write", httpx.WriteTimeout, 504),
                ("DELETE", "/files/list", httpx.WriteError, 502),
                ("GET", "/unknown", httpx.ReadError, 502),
            ):
                with self.subTest(backend=backend, method=method, fault=fault):
                    settings.backend = backend
                    received.clear()
                    response = await self.client.request(method, path, content=b"private command")
                    self.assertEqual(received, [b"private command"])
                    self.assertEqual(response.status_code, status)
                    self.assertEqual(response.json()["code"], "execution_outcome_unknown")
                    self.assertEqual(response.json()["request_id"], "example-id")
                    self.assertNotIn("private", response.text)
        self.assertNotIn("private", str(self.log.mock_calls))
        self.assertNotIn("guest-key", str(self.log.mock_calls))

    async def test_retry_before_submission_and_after_safe_read_failure(self):
        attempts = []

        def retry(request):
            attempts.append((request.url.host, request.headers["authorization"]))
            if len(attempts) == 1:
                raise fault("upstream failure")
            return httpx.Response(200, content=b"ready")

        await self.transport(retry)
        for method, path, fault in (("POST", "/execute", httpx.ConnectError),
                                    ("GET", "/files/cwd", httpx.RemoteProtocolError),
                                    ("GET", "/files/view", httpx.ReadError)):
            with self.subTest(method=method, path=path), patch.object(proxy.asyncio, "sleep", AsyncMock()):
                attempts.clear()
                self.backend.ensure_terminal.side_effect = [guest(), guest("127.0.0.2", key="new-key")]
                response = await self.client.request(method, path)
                self.assertEqual(response.content, b"ready")
                self.assertEqual(attempts, [("127.0.0.1", "Bearer guest-key"), ("127.0.0.2", "Bearer new-key")])
                first, retry = self.backend.ensure_terminal.await_args_list[-2:]
                self.assertEqual(first.kwargs["deadline"], retry.kwargs["deadline"])

    async def test_virtman_discovery_never_resends_a_rejected_credential(self):
        sent = []

        def rejected(request):
            sent.append((request.url.host, request.headers["authorization"]))
            return httpx.Response(status, text="private error")

        await self.transport(rejected)
        with patch.object(proxy, "_SPEC_FETCH_DELAY", 0):
            for status in (401, 403):
                with self.subTest(status=status):
                    sent.clear()
                    response = await self.client.get("/openapi.json")
                    self.assertEqual(response.status_code, 502)
                    self.assertEqual(response.json()["code"], "invalid_response")
                    self.assertNotIn("private error", response.text)
                    self.assertNotIn("guest-key", response.text)
                    self.assertEqual(sent, [("127.0.0.1", "Bearer guest-key")])

    async def test_discovery_retry_stays_available_for_containers(self):
        settings.backend = "docker"
        handler = Mock(side_effect=[httpx.ConnectError("not ready"), httpx.Response(200, json={"paths": {}})])
        await self.transport(handler)
        with patch.object(proxy, "_SPEC_FETCH_DELAY", 0):
            response = await self.client.get("/openapi.json")
        self.assertEqual(response.json(), {"paths": {}})
        self.assertEqual(handler.call_count, 2)
        self.assertNotIn("deadline", self.backend.ensure_terminal.await_args.kwargs)

    async def test_readiness_does_not_provision_and_uploads_are_one_shot(self):
        async def chunks():
            yield b"file"

        failed = Mock(side_effect=httpx.ConnectError("refused"))
        await self.transport(failed)
        with patch.object(settings, "replay_body_limit", 2):
            for content in (chunks(), b"file"):
                response = await self.client.post("/files/write", content=content)
                self.assertEqual(response.json()["code"], "upstream_unreachable")
        response = await self.client.get("/system/info")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(self.backend.ensure_terminal.await_count, 2)
        self.backend.get_terminal_info.assert_awaited_once()
        self.assertEqual(failed.call_count, 3)

    async def test_truncated_stream_closes_without_replay(self):
        class Truncated(httpx.AsyncByteStream):
            closed = False

            async def __aiter__(self):
                yield b"partial"
                raise httpx.ReadError("private upstream message")

            async def aclose(self):
                self.closed = True

        body = Truncated()
        sent = Mock(return_value=httpx.Response(200, stream=body))
        await self.transport(sent)
        with self.assertRaisesRegex(RuntimeError, "execution_outcome_unknown"):
            await self.client.post("/execute", content=b"command")
        self.assertTrue(body.closed)
        sent.assert_called_once()
        self.assertIn("execution_outcome_unknown", str(self.log.warning.call_args))
        self.assertIn("example-id", str(self.log.warning.call_args))
        self.assertNotIn("private", str(self.log.warning.call_args))

    async def test_managed_errors_survive_re_resolution(self):
        self.backend.ensure_terminal.side_effect = [guest(), ManagedError("ownership_conflict")]
        await self.transport(Mock(side_effect=httpx.ConnectError("refused")))
        with patch.object(proxy.asyncio, "sleep", AsyncMock()):
            response = await self.client.post("/execute")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "ownership_conflict")

    async def test_proxy_budget_includes_template_resolution_and_read_only_status(self):
        async def blocked(*args, **kwargs):
            await asyncio.sleep(5)

        with (
            patch.object(settings, "virtman_proxy_timeout_seconds", .1),
            patch.object(proxy, "_request_target", blocked),
        ):
            for path in ("/files/cwd", "/openapi.json"):
                response = await asyncio.wait_for(self.client.get(path), 1)
                self.assertEqual(response.status_code, 504)
                self.assertEqual(response.json()["code"], "deadline_exceeded")
                self.assertIn("readiness", response.json()["detail"])
        with patch.object(settings, "provision_timeout_seconds", .1):
            self.backend.get_terminal_info.side_effect = blocked
            response = await asyncio.wait_for(self.client.get("/system/info"), 1)
            self.assertEqual(response.status_code, 504)
        self.backend.ensure_terminal.assert_not_awaited()

    async def test_no_retry_after_connect_backoff_exhausts_budget(self):
        send = Mock(side_effect=httpx.ConnectError("unavailable"))
        await self.transport(send)
        with patch.object(settings, "virtman_proxy_timeout_seconds", .1):
            response = await asyncio.wait_for(self.client.post("/execute"), .8)
        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.json()["code"], "deadline_exceeded")
        self.assertEqual(response.json()["request_id"], "example-id")
        self.backend.ensure_terminal.assert_awaited_once()
        send.assert_called_once()

    async def test_boot_and_dispatch_share_one_proxy_clock(self):
        async def boot(**kwargs):
            await asyncio.sleep(.15)
            return guest()

        async def headers(request):
            await asyncio.sleep(.15)
            return httpx.Response(200, content=b"ok")

        self.backend.ensure_terminal.side_effect = boot
        await self.transport(headers)
        with patch.object(settings, "virtman_proxy_timeout_seconds", .23):
            response = await self.client.get("/files/cwd")
            self.assertEqual(response.status_code, 504)
            self.assertEqual(response.json()["code"], "deadline_exceeded")
            settings.backend = "docker"
            self.assertEqual((await self.client.get("/files/cwd")).content, b"ok")

    async def test_timeout_during_dispatch_never_replays_ambiguous_command(self):
        sent = []

        async def stalled(request):
            sent.append(request.url.path)
            await asyncio.sleep(5)

        await self.transport(stalled)
        with patch.object(settings, "virtman_proxy_timeout_seconds", .1):
            for method, path, code in (
                ("GET", "/openapi.json", "deadline_exceeded"),
                ("GET", "/files/cwd", "deadline_exceeded"),
                ("POST", "/execute", "execution_outcome_unknown"),
                ("POST", "/api/terminals", "execution_outcome_unknown"),
                ("PUT", "/files/write", "execution_outcome_unknown"),
            ):
                with self.subTest(path=path):
                    sent.clear()
                    req = self.client.request(method, path, content=b"private")
                    response = await asyncio.wait_for(req, 1)
                    self.assertEqual(response.status_code, 504)
                    self.assertEqual(response.json()["code"], code)
                    self.assertNotIn("private", response.text)
                    self.assertEqual(sent, [path])

    async def test_ready_command_and_established_stream_outlive_boot_deadline(self):
        class SlowStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"start"
                await asyncio.sleep(.25)
                yield b"end"

        async def command(request):
            await asyncio.sleep(.12)
            return httpx.Response(200, stream=SlowStream())

        await self.transport(command)
        with (
            patch.object(settings, "provision_timeout_seconds", .06),
            patch.object(settings, "virtman_proxy_timeout_seconds", .25),
        ):
            response = await self.client.post("/execute")
        self.assertEqual(response.content, b"startend")
        self.backend.ensure_terminal.assert_awaited_once()

    async def test_client_disconnect_during_start_prevents_submission(self):
        send = Mock(return_value=httpx.Response(200))
        await self.transport(send)
        for messages in (
            [{"type": "http.disconnect"}],
            [{"type": "http.request", "body": b"command"}, {"type": "http.disconnect"}],
        ):
            request = proxy.Request({
                "type": "http", "method": "POST", "path": "/execute",
                "app": self.app, "headers": [(b"x-machine-template-id", b"guest")],
                "query_string": b"",
            }, receive=AsyncMock(side_effect=messages))
            response = await proxy.proxy("execute", request, None, "alice")
            self.assertEqual(response.status_code, 499)
        send.assert_not_called()

    async def test_ws_deadline_includes_connection_backoff_and_handshake(self):
        async def stalled_connect(*args, **kwargs):
            await asyncio.sleep(5)

        for effect in (stalled_connect, ConnectionRefusedError()):
            ws = SimpleNamespace(app=self.app, headers={}, query_params={},
                                 state=SimpleNamespace(auth={"type": "auth"}), close=AsyncMock())
            with (
                patch.object(settings, "virtman_proxy_timeout_seconds", .1),
                patch.object(proxy.websockets, "connect", AsyncMock(side_effect=effect)) as connect,
            ):
                await asyncio.wait_for(proxy._relay_websocket(ws, "events", "alice", template_id="t"), .8)
            ws.close.assert_awaited_once()
            self.assertEqual(ws.close.await_args.kwargs["code"], 4008)
            connect.assert_awaited_once()

    async def test_ws_deadline_ends_after_authentication(self):
        async def endpoint(socket):
            await socket.recv()
            await asyncio.sleep(.35)
            await socket.send("still connected")

        server = await self.enterAsyncContext(await websockets.serve(endpoint, "127.0.0.1", 0))
        self.backend.ensure_terminal.return_value = guest(port=server.sockets[0].getsockname()[1])
        ws = SimpleNamespace(
            app=self.app, headers={}, query_params={}, state=SimpleNamespace(auth={"type": "auth"}),
            receive=asyncio.Queue().get, send_text=AsyncMock(), close=AsyncMock(),
        )
        with patch.object(settings, "virtman_proxy_timeout_seconds", .2):
            await asyncio.wait_for(proxy._relay_websocket(ws, "events", "alice", template_id="t"), 2)
        ws.send_text.assert_awaited_once_with("still connected")

    async def test_virtman_http_discovery_and_websocket_bypass_environment_proxy(self):
        proxied = []
        requests = []

        async def handler(reader, writer):
            headers = await reader.readuntil(b"\r\n\r\n")
            via_proxy = writer.get_extra_info("sockname")[1] == proxy_port
            (proxied if via_proxy else requests).append(headers)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        proxy_port = await self.listener(handler)
        origin_port = await self.listener(handler)
        env = {}
        for protocol in ("http", "https", "ws", "wss", "all", "no"):
            value = "" if protocol == "no" else f"http://127.0.0.1:{proxy_port}"
            env[protocol + "_proxy"] = env[protocol.upper() + "_PROXY"] = value
        self.enterContext(patch.dict(os.environ, env))
        self.backend.ensure_terminal.return_value = guest(port=origin_port)
        for path in ("/files/cwd", "/openapi.json"):
            self.assertEqual((await self.client.get(path)).json(), {})
        self.assertEqual(len(requests), 2)
        self.assertTrue(all(b"authorization: bearer guest-key" in req.lower() for req in requests))

        auth = []
        messages = []
        frames = asyncio.Queue()
        for frame in (' { "type": "ping" } ', '{"type":"pong"}', 'data', b'\x00'):
            frames.put_nowait({"type": "websocket.receive", "bytes" if isinstance(frame, bytes) else "text": frame})

        async def socket_handler(conn):
            auth.append(json.loads(await conn.recv()))
            for _ in range(4):
                messages.append(await conn.recv())
            await conn.send('{"type": "pong"}')
            await conn.send(b"hello")

        server = await self.enterAsyncContext(await websockets.serve(socket_handler, "127.0.0.1", 0))
        self.backend.ensure_terminal.return_value = guest(port=server.sockets[0].getsockname()[1])
        ws = SimpleNamespace(
            app=self.app, headers={}, query_params={}, state=SimpleNamespace(auth={"type": "auth"}),
            receive=frames.get, send_bytes=AsyncMock(), send_text=AsyncMock(), close=AsyncMock(),
        )
        await asyncio.wait_for(proxy._relay_websocket(ws, "events", "alice", template_id="guest"), 5)
        self.assertEqual([item["token"] for item in auth], ["guest-key"])
        self.assertEqual(messages, [' { "type": "ping" } ', '{"type":"pong"}', 'data', b'\x00'])
        ws.send_text.assert_awaited_once_with('{"type": "pong"}')
        ws.send_bytes.assert_awaited_once_with(b"hello")
        self.assertEqual(self.backend.touch_activity.await_count, 3)
        self.assertEqual(proxied, [])

        # Same origin, different backend. Prove the proxy is active and the
        # direct connection pool isn't shared with environment-aware clients.
        settings.backend = "docker"
        self.backend.ensure_terminal.return_value = guest(port=origin_port, key="docker-key")
        await self.client.get("/files/cwd")
        self.assertEqual(len(proxied), 1)
        self.assertNotIn(b"guest-key", proxied[0])


if __name__ == "__main__":
    unittest.main()
