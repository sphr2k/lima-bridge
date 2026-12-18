"""Dependency-free unit and socket tests."""
from contextlib import redirect_stdout
from pathlib import Path
from types import ModuleType, SimpleNamespace
import io
import json
import os
import runpy
import socket
import sys
import threading
import tempfile
import unittest
from unittest.mock import Mock, patch

bridge = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin" / "browser-bridge"))
SecretConfig = bridge["SecretConfig"]


def result(returncode=0, stdout=b""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=b"")


class ValidationTests(unittest.TestCase):
    def test_supported_urls_and_paths(self):
        valid = [
            ("open", "https://github.com/login/device"),
            ("open", "http://127.0.0.1:3333/callback?state=abc"),
            ("open", "/Users/somebody/project"),
            ("open", "file:///Users/somebody/My%20Project"),
            ("reveal", "/Users/somebody/file.txt"),
        ]
        for action, target in valid:
            with self.subTest(action=action, target=target):
                self.assertTrue(bridge["valid_target"](action, target))

    def test_rejected_requests(self):
        invalid = [
            ("open", "javascript:alert(1)"),
            ("open", "https://"),
            ("open", "https://foo:99999"),
            ("open", "https://a.com\nx"),
            ("open", "https://a.com/a b"),
            ("open", "file://remote-host/private"),
            ("open", "file:///Users/somebody/%0Acommand"),
            ("open", "ssh://host"),
            ("reveal", "https://github.com"),
            ("code", "https://github.com"),
            ("code", "--install-extension"),
            ("exec", "/usr/bin/id"),
            ("secret-get", "/etc/passwd"),
            ("open", "a" * 8193),
        ]
        for action, target in invalid:
            with self.subTest(action=action, target=target):
                self.assertFalse(bridge["valid_target"](action, target))

    def test_relative_path_normalization(self):
        self.assertEqual(bridge["normalize_target"]("."), str(Path.cwd()))
        self.assertEqual(bridge["normalize_target"]("https://example.org"), "https://example.org")
        self.assertEqual(bridge["path_from_target"]("file:///Users/a/hello%20world"), "/Users/a/hello world")

    def test_symlink_path_normalization(self):
        # A Lima guest symlinks e.g. ~/projects into the shared host mount;
        # the client must send the resolved host-visible path for every action.
        with tempfile.TemporaryDirectory() as directory:
            real = Path(directory) / "real"
            real.mkdir()
            link = Path(directory) / "link"
            link.symlink_to(real, target_is_directory=True)
            self.assertEqual(bridge["normalize_target"](str(link)), os.path.realpath(real))
            self.assertEqual(bridge["normalize_target"](str(link / "child")), os.path.realpath(real / "child"))

    def test_no_client_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.sock"
            self.assertEqual(bridge["send_request"]("open", "https://example.org", missing), 1)

    def test_invalid_client_target(self):
        self.assertEqual(bridge["send_request"]("open", "javascript:alert(1)"), 2)


class SecretValidationTests(unittest.TestCase):
    def test_service_names(self):
        for value in ["my-app", "team/my-app", "a.b_c-d", "lima/some-secret", "_x", "9"]:
            with self.subTest(value=value):
                self.assertTrue(bridge["valid_secret_service"](value))
        for value in ["", "-x", ".hidden", "../x", "a/../b", "a//b", "a/", "/a", "a b", "a\n", "a\x00", "a" * 257, None, 5]:
            with self.subTest(value=value):
                self.assertFalse(bridge["valid_secret_service"](value))

    def test_accounts(self):
        for value in ["jan", "lima", "user@example.com", "a+b", "a" * 128]:
            with self.subTest(value=value):
                self.assertTrue(bridge["valid_secret_account"](value))
        for value in ["", "-a", "a b", "a/b", "a\n", "a" * 129, None]:
            with self.subTest(value=value):
                self.assertFalse(bridge["valid_secret_account"](value))

    def test_values(self):
        for value in ["x", "pass word", 'q"uo\\te', "pässwörd", "a" * 8192]:
            with self.subTest(value=value[:20]):
                self.assertTrue(bridge["valid_secret_value"](value))
        for value in ["", "a\nb", "a\rb", "a\x00b", "a" * 8193, None, 5]:
            with self.subTest(value=repr(value)[:20]):
                self.assertFalse(bridge["valid_secret_value"](value))

    def test_security_quote(self):
        self.assertEqual(bridge["security_quote"]('s3"cr\\et'), '"s3\\"cr\\\\et"')


class SecretConfigTests(unittest.TestCase):
    def test_disabled_without_keychain(self):
        self.assertIsNone(bridge["make_secret_config"](None))
        self.assertIsNone(bridge["make_secret_config"](""))

    def test_dedicated_keychain_needs_no_prefix(self):
        config = bridge["make_secret_config"]("/tmp/lima.keychain-db")
        self.assertEqual(config, SecretConfig(Path("/tmp/lima.keychain-db"), "", False))

    def test_login_and_system_keychains_need_a_prefix(self):
        for path in ["~/Library/Keychains/login.keychain-db", "/Library/Keychains/System.keychain", "/x/LOGIN.keychain"]:
            with self.subTest(path=path):
                with self.assertRaises(RuntimeError):
                    bridge["make_secret_config"](path)
                config = bridge["make_secret_config"](path, "lima/", True)
                self.assertEqual((config.prefix, config.read_only), ("lima/", True))

    def test_invalid_prefix(self):
        for prefix in ["../x", "a b", "-x", "a\n", "x" * 129]:
            with self.subTest(prefix=prefix):
                with self.assertRaises(RuntimeError):
                    bridge["make_secret_config"]("/tmp/k.keychain-db", prefix)


class HostHarness:
    """Helpers to talk to handle_connection and to fake the host socket."""


    def invoke_host(self, message, secrets=None, results=None):
        conn, server = socket.socketpair()
        with patch("subprocess.run", side_effect=results) as run:
            thread = threading.Thread(target=bridge["handle_connection"], args=(server, secrets))
            thread.start()
            with conn:
                conn.settimeout(5)
                conn.sendall((json.dumps(message) + "\n").encode("utf-8"))
                with conn.makefile("rb") as stream:
                    response = stream.readline()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            return response, run

    def fake_host(self, socket_path, reply):
        """Accept one connection on socket_path, answer with reply, return a getter for the requests."""
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(socket_path))
        listener.listen(1)
        received = []

        def accept_once():
            with listener:
                connection, _ = listener.accept()
                with connection:
                    with connection.makefile("rb") as stream:
                        received.append(json.loads(stream.readline()))
                    connection.sendall(reply)

        thread = threading.Thread(target=accept_once)
        thread.start()

        def finish():
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            return received

        return finish


class SocketTests(HostHarness, unittest.TestCase):
    def test_url(self):
        response, run = self.invoke_host({"action": "open", "target": "https://example.org"})
        self.assertEqual(response, b"OK\n")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "https://example.org"])

    def test_finder_directory(self):
        response, run = self.invoke_host({"action": "open", "target": "/Users/person/project"})
        self.assertEqual(response, b"OK\n")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "/Users/person/project"])

    def test_finder_reveal(self):
        response, run = self.invoke_host({"action": "reveal", "target": "file:///Users/person/a%20b.txt"})
        self.assertEqual(response, b"OK\n")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "-R", "/Users/person/a b.txt"])

    def test_vscode_path(self):
        target = "/Users/person/My Project"
        response, run = self.invoke_host({"action": "code", "target": target})
        self.assertEqual(response, b"OK\n")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "-b", "com.microsoft.VSCode", target])

    def test_code_defaults_to_current_directory(self):
        with patch.dict(bridge["main"].__globals__, {"send_request": lambda *args: args}):
            self.assertEqual(bridge["main"](["code"]), ("code", ".", bridge["DEFAULT_CLIENT_SOCKET"]))

    def test_open_defaults_to_current_directory(self):
        with patch.dict(bridge["main"].__globals__, {"send_request": lambda *args: args}):
            self.assertEqual(bridge["main"](["open"]), ("open", ".", bridge["DEFAULT_CLIENT_SOCKET"]))
            self.assertEqual(bridge["main"](["open", "src"]), ("open", "src", bridge["DEFAULT_CLIENT_SOCKET"]))

    def test_invalid_action_never_executes(self):
        response, run = self.invoke_host({"action": "shell", "target": "https://example.org"})
        self.assertTrue(response.startswith(b"ERR"))
        run.assert_not_called()

    def test_bad_protocol_never_executes(self):
        response, run = self.invoke_host({"action": "reveal", "target": "https://example.org"})
        self.assertTrue(response.startswith(b"ERR"))
        run.assert_not_called()

    def test_client_server_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            socket_path = Path(directory) / "bridge.sock"
            received = self.fake_host(socket_path, b"OK\n")
            self.assertEqual(bridge["send_request"]("open", "https://example.org", socket_path), 0)
            self.assertEqual(received(), [{"action": "open", "target": "https://example.org"}])


class SecretHostTests(HostHarness, unittest.TestCase):
    config = SecretConfig(Path("/tmp/x.keychain-db"), "lima/", False)

    def test_get(self):
        response, run = self.invoke_host({"action": "secret-get", "service": "foo", "account": "jan"},
                                         self.config, [result(0, b"hunter2\n")])
        self.assertEqual(response, b'OK "hunter2"\n')
        self.assertEqual(run.call_args.args[0], ["/usr/bin/security", "find-generic-password", "-s", "lima/foo",
                                                 "-a", "jan", "-w", "/tmp/x.keychain-db"])

    def test_get_unicode_and_quotes(self):
        response, _ = self.invoke_host({"action": "secret-get", "service": "foo", "account": "jan"},
                                       self.config, [result(0, 'pässwörd "x"\n'.encode("utf-8"))])
        self.assertEqual(json.loads(response[3:]), 'pässwörd "x"')

    def test_get_not_found(self):
        response, _ = self.invoke_host({"action": "secret-get", "service": "foo", "account": "jan"},
                                       self.config, [result(44)])
        self.assertEqual(response, b"ERR secret not found\n")

    def test_get_locked_keychain(self):
        response, _ = self.invoke_host({"action": "secret-get", "service": "foo", "account": "jan"},
                                       self.config, [result(36)])
        self.assertEqual(response, b"ERR secret lookup failed\n")

    def test_secrets_disabled(self):
        response, run = self.invoke_host({"action": "secret-get", "service": "foo", "account": "jan"})
        self.assertEqual(response, b"ERR secrets not enabled\n")
        run.assert_not_called()

    def test_bad_names_never_execute(self):
        for service, account in [("../x", "jan"), ("-x", "jan"), ("foo", "-a"), ("foo", ""), (5, "jan"), ("a b", "jan")]:
            with self.subTest(service=service, account=account):
                response, run = self.invoke_host({"action": "secret-get", "service": service, "account": account}, self.config)
                self.assertEqual(response, b"ERR invalid secret name\n")
                run.assert_not_called()

    def test_set_uses_stdin_not_argv(self):
        value = 's3"cr\\et #1'
        response, run = self.invoke_host({"action": "secret-set", "service": "foo", "account": "jan", "value": value},
                                         self.config, [result(0), result(0, value.encode() + b"\n")])
        self.assertEqual(response, b"OK\n")
        first = run.call_args_list[0]
        self.assertEqual(first.args[0], ["/usr/bin/security", "-i"])
        self.assertEqual(first.kwargs["input"],
                         b'add-generic-password -U -s "lima/foo" -a "jan" '
                         b'-w "s3\\"cr\\\\et #1" "/tmp/x.keychain-db"\n')
        for call in run.call_args_list:
            self.assertNotIn(value, " ".join(call.args[0]))

    def test_set_fails_when_read_back_differs(self):
        response, _ = self.invoke_host({"action": "secret-set", "service": "foo", "account": "jan", "value": "new"},
                                       self.config, [result(0), result(0, b"old\n")])
        self.assertEqual(response, b"ERR secret store failed\n")

    def test_set_rejects_bad_values(self):
        for value in ["", "a\nb", None, 5]:
            with self.subTest(value=value):
                response, run = self.invoke_host({"action": "secret-set", "service": "foo", "account": "jan", "value": value}, self.config)
                self.assertEqual(response, b"ERR invalid secret value\n")
                run.assert_not_called()

    def test_read_only_blocks_writes(self):
        config = self.config._replace(read_only=True)
        for action in ["secret-set", "secret-delete"]:
            with self.subTest(action=action):
                response, run = self.invoke_host({"action": action, "service": "foo", "account": "jan", "value": "x"}, config)
                self.assertEqual(response, b"ERR secrets are read-only\n")
                run.assert_not_called()

    def test_delete(self):
        response, run = self.invoke_host({"action": "secret-delete", "service": "foo", "account": "jan"},
                                         self.config, [result(0)])
        self.assertEqual(response, b"OK\n")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/security", "delete-generic-password", "-s", "lima/foo",
                                                 "-a", "jan", "/tmp/x.keychain-db"])
        response, _ = self.invoke_host({"action": "secret-delete", "service": "foo", "account": "jan"},
                                       self.config, [result(44)])
        self.assertEqual(response, b"ERR secret not found\n")


class SecretClientTests(HostHarness, unittest.TestCase):
    def run_main(self, args, reply, stdin=None):
        with tempfile.TemporaryDirectory() as directory:
            socket_path = Path(directory) / "bridge.sock"
            received = self.fake_host(socket_path, reply)
            output = io.StringIO()
            fake_stdin = SimpleNamespace(isatty=lambda: False, buffer=io.BytesIO(stdin or b""))
            with patch.object(sys, "stdin", fake_stdin), redirect_stdout(output):
                code = bridge["main"](args + ["--socket", str(socket_path)])
            return code, output.getvalue(), received()

    def test_get_prints_value(self):
        code, output, received = self.run_main(["secret", "get", "foo", "jan"], b'OK "hunter2"\n')
        self.assertEqual((code, output), (0, "hunter2\n"))
        self.assertEqual(received, [{"action": "secret-get", "service": "foo", "account": "jan"}])

    def test_get_no_newline_and_default_account(self):
        code, output, received = self.run_main(["secret", "get", "-n", "team/foo"], b'OK "a\\nb"\n')
        self.assertEqual((code, output), (0, "a\nb"))
        self.assertEqual(received[0]["account"], bridge["DEFAULT_SECRET_ACCOUNT"])

    def test_get_not_found_exit_code(self):
        code, output, _ = self.run_main(["secret", "get", "foo", "jan"], b"ERR secret not found\n")
        self.assertEqual((code, output), (bridge["EXIT_NOT_FOUND"], ""))

    def test_get_other_error(self):
        code, output, _ = self.run_main(["secret", "get", "foo", "jan"], b"ERR secrets not enabled\n")
        self.assertEqual((code, output), (1, ""))

    def test_set_reads_stdin_and_strips_one_newline(self):
        code, output, received = self.run_main(["secret", "set", "foo", "jan"], b"OK\n", stdin=b"pw\n")
        self.assertEqual((code, output), (0, ""))
        self.assertEqual(received, [{"action": "secret-set", "service": "foo", "account": "jan", "value": "pw"}])

    def test_delete(self):
        code, _, received = self.run_main(["secret", "delete", "foo", "jan"], b"OK\n")
        self.assertEqual(code, 0)
        self.assertEqual(received, [{"action": "secret-delete", "service": "foo", "account": "jan"}])

    def test_invalid_name_never_connects(self):
        self.assertEqual(bridge["secret_request"]("secret-get", "../x", "jan", Path("/nonexistent.sock")), (2, None))
        self.assertEqual(bridge["secret_request"]("secret-get", "foo", "a b", Path("/nonexistent.sock")), (2, None))


class RunTests(HostHarness, unittest.TestCase):
    def run_main(self, args, reply):
        with tempfile.TemporaryDirectory() as directory:
            socket_path = Path(directory) / "bridge.sock"
            received = self.fake_host(socket_path, reply) if reply is not None else (lambda: [])
            with patch("os.execvpe") as execvpe, patch("sys.stderr", io.StringIO()) as stderr:
                code = bridge["main"](["run", "--socket", str(socket_path), *args])
            return code, execvpe, received(), stderr.getvalue()

    def test_exports_fields_and_fetches_each_secret_once(self):
        reply = b'OK ' + json.dumps(json.dumps({"url": "https://x", "port": 443})).encode() + b"\n"
        code, execvpe, received, _ = self.run_main(
            ["-e", "URL=team/app#/url", "-e", "PORT=team/app#/port", "-e", "RAW=team/app", "--", "tool", "--flag"], reply)
        self.assertEqual(code, 0)
        self.assertEqual(received, [{"action": "secret-get", "service": "team/app",
                                     "account": bridge["DEFAULT_SECRET_ACCOUNT"]}])
        program, argv, environment = execvpe.call_args.args
        self.assertEqual((program, argv), ("tool", ["tool", "--flag"]))
        self.assertEqual((environment["URL"], environment["PORT"]), ("https://x", "443"))
        self.assertEqual(json.loads(environment["RAW"]), {"url": "https://x", "port": 443})

    def test_missing_field_does_not_exec(self):
        code, execvpe, _, stderr = self.run_main(["-e", "X=app#/nope", "--", "tool"], b'OK "{\\"a\\":\\"b\\"}"\n')
        self.assertEqual(code, 2)
        self.assertIn("no JSON value at /nope", stderr)
        execvpe.assert_not_called()

    def test_not_found_passes_exit_code(self):
        code, execvpe, _, _ = self.run_main(["-e", "X=app", "--", "tool"], b"ERR secret not found\n")
        self.assertEqual(code, bridge["EXIT_NOT_FOUND"])
        execvpe.assert_not_called()

    def test_invalid_spec_and_missing_command_never_connect(self):
        for args in (["-e", "1X=app", "--", "tool"], ["-e", "X=app#nope", "--", "tool"], ["-e", "X=app#/a~2", "--", "tool"],
                     ["-e", "X=app:field", "--", "tool"], ["-e", "X=app"], ["-e", "X=app", "--"]):
            with self.subTest(args=args):
                code, execvpe, _, _ = self.run_main(args, None)
                self.assertEqual(code, 2)
                execvpe.assert_not_called()


class PointerTests(unittest.TestCase):
    document = {"a": {"b/c": ["x", {"m~n": "deep"}]}, "": "empty key", "n": None}

    def test_rfc6901_resolution(self):
        resolve = bridge["resolve_pointer"]
        cases = {
            "": self.document,
            "/a/b~1c/0": "x",
            "/a/b~1c/1/m~0n": "deep",
            "/": "empty key",
            "/n": None,
        }
        for pointer, expected in cases.items():
            with self.subTest(pointer=pointer):
                self.assertEqual(resolve(self.document, pointer), (True, expected))

    def test_missing_values(self):
        for pointer in ("/missing", "/a/b~1c/2", "/a/b~1c/01", "/a/b~1c/-", "/a/b~1c/0/x"):
            with self.subTest(pointer=pointer):
                self.assertEqual(bridge["resolve_pointer"](self.document, pointer), (False, None))


class VersionTests(HostHarness, unittest.TestCase):
    def test_host_reports_its_version(self):
        response, run = self.invoke_host({"action": "version"})
        self.assertEqual(response, f"OK {bridge['VERSION']}\n".encode())
        run.assert_not_called()

    def check(self, reply):
        with tempfile.TemporaryDirectory() as directory:
            socket_path = Path(directory) / "bridge.sock"
            received = self.fake_host(socket_path, reply)
            out = io.StringIO()
            with redirect_stdout(out), patch("sys.stderr", io.StringIO()):
                code = bridge["check_version"](socket_path)
            self.assertEqual(received(), [{"action": "version"}])
            return code, out.getvalue()

    def test_matching_versions(self):
        code, out = self.check(f"OK {bridge['VERSION']}\n".encode())
        self.assertEqual(code, 0)
        self.assertIn(f"server {bridge['VERSION']}", out)

    def test_mismatching_versions(self):
        code, out = self.check(b"OK 0.0.1\n")
        self.assertEqual(code, 1)
        self.assertIn("server 0.0.1", out)

    def test_server_without_version_support(self):
        code, out = self.check(b"ERR invalid action or target\n")
        self.assertEqual(code, 1)
        self.assertIn("older", out)

    def test_unreachable_host(self):
        with tempfile.TemporaryDirectory() as directory, patch("sys.stderr", io.StringIO()):
            self.assertEqual(bridge["check_version"](Path(directory) / "missing.sock"), 1)


class EnsureKeychainTests(unittest.TestCase):
    def test_reads_password_from_login_keychain_without_putting_it_in_argv(self):
        with patch("subprocess.run", return_value=result(stdout=b"secret-password\n")) as run:
            self.assertEqual(bridge["read_login_keychain_password"](), b"secret-password")
        argv = run.call_args.args[0]
        self.assertEqual(argv, [
            bridge["SECURITY"], "find-generic-password",
            "-s", "lima-bridge/keychain-password",
            "-a", bridge["KEYCHAIN_PASSWORD_ACCOUNT"],
            "-w", str(bridge["LOGIN_KEYCHAIN"]),
        ])
        self.assertNotIn(b"secret-password", repr(argv).encode())
        self.assertEqual(run.call_args.kwargs["timeout"], bridge["KEYCHAIN_TIMEOUT"])

    def test_missing_login_keychain_item_is_fatal(self):
        with patch("subprocess.run", return_value=result(returncode=44)):
            with self.assertRaisesRegex(RuntimeError, "is missing"):
                bridge["read_login_keychain_password"]()

    def test_locked_login_keychain_is_fatal(self):
        with patch("subprocess.run", return_value=result(returncode=36)):
            with self.assertRaisesRegex(RuntimeError, "may be locked"):
                bridge["read_login_keychain_password"]()

    def test_invalid_password_values_are_rejected(self):
        for value in (b"\n", b"pass\n\n", b"pass\x00word"):
            with self.subTest(value=value), patch("subprocess.run", return_value=result(stdout=value)):
                with self.assertRaisesRegex(RuntimeError, "invalid password value"):
                    bridge["read_login_keychain_password"]()

    def test_existing_keychain_uses_login_password(self):
        with tempfile.TemporaryDirectory() as directory:
            keychain = Path(directory) / "lima.keychain-db"
            keychain.touch()
            calls = []
            def fake_unlock(path, password):
                calls.append((path, password))
                return 0
            with patch("subprocess.run", return_value=result(stdout=b"secret-password\n")) as run, \
                    patch.dict(bridge["ensure_keychain"].__globals__, {"unlock_keychain": fake_unlock}), redirect_stdout(io.StringIO()):
                bridge["ensure_keychain"](SecretConfig(keychain, "", False))
            self.assertEqual(calls, [(keychain, b"secret-password")])
            self.assertEqual(run.call_count, 1)

    def test_missing_keychain_is_not_created(self):
        with tempfile.TemporaryDirectory() as directory:
            keychain = Path(directory) / "lima.keychain-db"
            with patch("subprocess.run") as run:
                with self.assertRaisesRegex(RuntimeError, "does not exist"):
                    bridge["ensure_keychain"](SecretConfig(keychain, "", False))
            run.assert_not_called()
            self.assertFalse(keychain.exists())

    def test_missing_unlock_item_never_falls_back_to_empty_password(self):
        with tempfile.TemporaryDirectory() as directory:
            keychain = Path(directory) / "lima.keychain-db"
            keychain.touch()
            unlock = Mock()
            with patch("subprocess.run", return_value=result(returncode=44)), \
                    patch.dict(bridge["ensure_keychain"].__globals__, {"unlock_keychain": unlock}):
                with self.assertRaises(RuntimeError):
                    bridge["ensure_keychain"](SecretConfig(keychain, "", False))
            unlock.assert_not_called()

    def test_unlock_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            keychain = Path(directory) / "lima.keychain-db"
            keychain.touch()
            with patch("subprocess.run", return_value=result(stdout=b"secret-password\n")), \
                    patch.dict(bridge["ensure_keychain"].__globals__, {"unlock_keychain": lambda path, password: -25293}):
                with self.assertRaisesRegex(RuntimeError, "OSStatus -25293"):
                    bridge["ensure_keychain"](SecretConfig(keychain, "", False))


class NativeKeychainAPITests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "requires the macOS Security.framework")
    def test_file_keychain_api_is_available(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "does-not-exist.keychain-db"
            status = bridge["unlock_keychain"](missing, b"not-a-real-password")
            self.assertNotEqual(status, 0)


class RestartTests(unittest.TestCase):
    def restart(self, platform, returncode=0):
        completed = SimpleNamespace(returncode=returncode, stderr=b"boom")
        with patch("sys.platform", platform), patch("subprocess.run", return_value=completed) as run, \
                redirect_stdout(io.StringIO()), patch("sys.stderr", io.StringIO()):
            code = bridge["restart_service"]()
        return code, run

    def test_kickstarts_the_launchd_agent(self):
        code, run = self.restart("darwin")
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.args[0],
                         ["/bin/launchctl", "kickstart", "-k", f"gui/{os.getuid()}/dev.mise.browser-bridge"])

    def test_agent_not_loaded_is_not_an_error(self):
        self.assertEqual(self.restart("darwin", 113)[0], 0)

    def test_other_failures_are_reported(self):
        self.assertEqual(self.restart("darwin", 5)[0], 1)

    def test_nothing_to_do_off_macos(self):
        code, run = self.restart("linux")
        self.assertEqual(code, 0)
        run.assert_not_called()


class KeyringTests(unittest.TestCase):
    def namespace(self):
        class KeyringBackend:
            pass

        class KeyringError(Exception):
            pass

        class PasswordSetError(KeyringError):
            pass

        class PasswordDeleteError(KeyringError):
            pass

        modules = {"keyring": ModuleType("keyring"), "keyring.backend": ModuleType("keyring.backend"),
                   "keyring.errors": ModuleType("keyring.errors")}
        modules["keyring.backend"].KeyringBackend = KeyringBackend
        modules["keyring.errors"].KeyringError = KeyringError
        modules["keyring.errors"].PasswordSetError = PasswordSetError
        modules["keyring.errors"].PasswordDeleteError = PasswordDeleteError
        namespace = {"__name__": "browser_bridge_keyring"}
        with patch.dict(sys.modules, modules):
            exec(compile(bridge["KEYRING_BACKEND_SOURCE"], "browser_bridge_keyring.py", "exec"), namespace)
        return namespace

    def test_backend_maps_to_cli(self):
        namespace = self.namespace()
        calls = []

        def fake_run(args, data=None):
            calls.append((args, data))
            return replies.pop(0)

        namespace["_run"] = fake_run
        backend = namespace["BridgeKeyring"]()
        replies = [result(0, b"pw"), result(3), result(0), result(3), result(0)]
        self.assertEqual(backend.get_password("svc", "user"), "pw")
        self.assertIsNone(backend.get_password("svc", "user"))
        backend.set_password("svc", "user", "päss")
        with self.assertRaises(namespace["PasswordDeleteError"]):
            backend.delete_password("svc", "user")
        backend.delete_password("svc", "user")
        self.assertEqual(calls[0], (["get", "--no-newline", "svc", "user"], None))
        self.assertEqual(calls[2], (["set", "svc", "user"], "päss".encode("utf-8")))

    def test_backend_reports_failures(self):
        namespace = self.namespace()
        namespace["_run"] = lambda args, data=None: SimpleNamespace(returncode=1, stdout=b"", stderr=b"boom\n")
        backend = namespace["BridgeKeyring"]()
        with self.assertRaises(namespace["KeyringError"]):
            backend.get_password("svc", "user")
        with self.assertRaises(namespace["PasswordSetError"]):
            backend.set_password("svc", "user", "x")

    def test_backend_command_lookup(self):
        namespace = self.namespace()
        with patch.dict(os.environ, {"BROWSER_BRIDGE_BIN": "/opt/bb"}):
            self.assertEqual(namespace["_command"](), ["/opt/bb"])
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BROWSER_BRIDGE_BIN", None)
            with patch("shutil.which", return_value=None):
                self.assertEqual(namespace["_command"](), ["mise", "exec", "--", "browser-bridge"])

    def test_install_writes_backend_and_config(self):
        with tempfile.TemporaryDirectory() as home:
            directory = Path(home) / "share" / "browser-bridge"
            config = Path(home) / "config" / "python_keyring" / "keyringrc.cfg"
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(Path(home) / "config")}):
                self.assertEqual(bridge["install_keyring"](directory), 0)
                self.assertEqual((directory / "browser_bridge_keyring.py").read_text(), bridge["KEYRING_BACKEND_SOURCE"])
                text = config.read_text()
                self.assertIn("default-keyring=browser_bridge_keyring.BridgeKeyring", text)
                self.assertIn(f"keyring-path={directory}", text)
                self.assertEqual(bridge["install_keyring"](directory), 0)  # idempotent
                config.write_text("[backend]\ndefault-keyring=other.Thing\n")
                self.assertEqual(bridge["install_keyring"](directory), 1)  # never clobbers foreign config
                self.assertIn("other.Thing", config.read_text())
                self.assertEqual(bridge["install_keyring"](directory, force=True), 0)
                self.assertIn("browser_bridge_keyring", config.read_text())


if __name__ == "__main__":
    unittest.main()
