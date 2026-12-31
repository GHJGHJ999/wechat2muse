#!/usr/bin/env python3
"""Media crypto: the buffer-reusing helpers against the original ones.

The AES/PKCS7 helpers were rewritten to cut copies (a 100 MiB file used
to peak at several times its size) and to overlap the md5 pass with the
encryption. Bytes on the wire must not change by one bit, and every
error the old code raised must still be raised, so the ORIGINAL
implementation is kept below verbatim as the oracle and the new helpers
are checked against it on a size matrix that crosses every block,
padding and threading boundary, plus the failure cases.

Also pinned here: the media save no longer trusts a bare os.write (a
short write used to leave a truncated file linked in as the download),
and the descriptor md5 check only hashes the ciphertext when the
plaintext did not match.

Run from the repo root:

    python3 -m unittest discover -s tests -v
"""
import contextlib
import errno
import hashlib
import io
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.setdefault("ILINK_DATA_DIR", tempfile.mkdtemp(prefix="ilink-test-mcrypto-"))
os.environ.setdefault("ILINK_HOOK_STATE_DIR",
                      tempfile.mkdtemp(prefix="ilink-test-mcrypto-state-"))
os.environ.setdefault("ILINK_SEND_ALLOWLIST", "*")  # test harness: allow fixture recipients
import ilink  # noqa: E402
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: E402
from cryptography.hazmat.primitives.padding import PKCS7  # noqa: E402

KEY = bytes(range(16))


def reference_encrypt(data, key):  # the original implementation, verbatim
    padder = PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(padded) + enc.finalize()


def reference_decrypt(ciphertext, key):  # the original implementation, verbatim
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    padded = dec.update(ciphertext) + dec.finalize()
    unpadder = PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def raw_ecb_encrypt(blocks, key):
    """Encrypt already-formed blocks, no padding: builds malformed padding."""
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(blocks) + enc.finalize()


# Every boundary: empty, around one block, around the thread threshold.
SIZES = [0, 1, 15, 16, 17, 31, 32, 33, 255, 256, 257, 4095, 4096, 4097,
         65535, 65536, 65537, (1 << 20) - 17, (1 << 20) - 1, 1 << 20,
         (1 << 20) + 1, (1 << 20) + 15, (1 << 20) + 16, (1 << 20) + 17]


def payload(n):
    """n deterministic bytes, different for every n."""
    return (hashlib.sha256(str(n).encode()).digest() * (n // 32 + 1))[:n]


class EncryptMatrix(unittest.TestCase):
    def test_identical_to_the_original_at_every_boundary(self):
        for n in SIZES:
            data = payload(n)
            want = reference_encrypt(data, KEY)
            got = ilink._aes_ecb_encrypt_buf(data, KEY)
            self.assertIsInstance(got, bytearray, n)
            self.assertEqual(bytes(got), want, f"size {n}")
            self.assertEqual(len(got), (n // 16 + 1) * 16, f"size {n}")

    def test_the_bytes_wrapper_keeps_the_old_contract(self):
        for n in (0, 1, 16, 1000):
            out = ilink._aes_ecb_encrypt(payload(n), KEY)
            self.assertIs(type(out), bytes)
            self.assertEqual(out, reference_encrypt(payload(n), KEY))

    def test_accepts_any_bytes_like_and_never_modifies_it(self):
        data = payload(100)
        want = reference_encrypt(data, KEY)
        for variant in (data, bytearray(data), memoryview(data),
                        memoryview(bytearray(data))):
            before = bytes(variant)
            self.assertEqual(bytes(ilink._aes_ecb_encrypt_buf(variant, KEY)), want)
            self.assertEqual(bytes(variant), before)

    def test_different_keys_give_different_ciphertext(self):
        a = ilink._aes_ecb_encrypt(b"x" * 64, KEY)
        b = ilink._aes_ecb_encrypt(b"x" * 64, bytes(reversed(KEY)))
        self.assertNotEqual(a, b)

    def test_a_short_library_result_is_an_error_not_a_short_upload(self):
        class ShortCipher:
            def __init__(self, *a, **k):
                pass

            def encryptor(self):
                return self

            def update_into(self, data, buf):
                return 0  # claims it wrote nothing

            def finalize(self):
                return b""
        with mock.patch("cryptography.hazmat.primitives.ciphers.Cipher", ShortCipher):
            with self.assertRaises(RuntimeError) as cm:
                ilink._aes_ecb_encrypt_buf(b"x" * 40, KEY)
        self.assertIn("expected 48", str(cm.exception))


class DecryptMatrix(unittest.TestCase):
    def test_round_trip_and_identical_to_the_original(self):
        for n in SIZES:
            data = payload(n)
            ct = reference_encrypt(data, KEY)
            got = ilink._aes_ecb_decrypt_buf(ct, KEY)
            self.assertIsInstance(got, bytearray, n)
            self.assertEqual(bytes(got), data, f"size {n}")
            self.assertEqual(bytes(got), reference_decrypt(ct, KEY), f"size {n}")

    def test_the_bytes_wrapper_keeps_the_old_contract(self):
        ct = reference_encrypt(payload(500), KEY)
        out = ilink._aes_ecb_decrypt(ct, KEY)
        self.assertIs(type(out), bytes)
        self.assertEqual(out, payload(500))

    def test_decrypting_does_not_modify_the_ciphertext(self):
        ct = bytearray(reference_encrypt(payload(300), KEY))
        before = bytes(ct)
        ilink._aes_ecb_decrypt_buf(ct, KEY)
        self.assertEqual(bytes(ct), before)

    def assertSameFailure(self, ct):
        with self.assertRaises(Exception) as want:
            reference_decrypt(ct, KEY)
        with self.assertRaises(Exception) as got:
            ilink._aes_ecb_decrypt_buf(ct, KEY)
        self.assertIs(type(got.exception), type(want.exception))
        self.assertEqual(str(got.exception), str(want.exception))

    def test_ciphertext_that_is_not_whole_blocks_fails_the_same_way(self):
        good = reference_encrypt(payload(40), KEY)
        for cut in (1, 15, 17, 31):
            self.assertSameFailure(good[:cut])
        self.assertSameFailure(good + b"\x00")

    def test_empty_ciphertext_fails_the_same_way(self):
        self.assertSameFailure(b"")

    def test_every_kind_of_bad_padding_fails_the_same_way(self):
        head = b"A" * 16
        for last in (b"A" * 15 + b"\x00",          # pad length 0
                     b"A" * 15 + bytes([17]),       # longer than a block
                     b"A" * 14 + b"\x01\x02",       # inconsistent pad bytes
                     b"A" * 13 + b"\x02\x02\x03",   # one wrong byte inside
                     b"\x10" * 15 + b"\x0f"):       # almost a full pad block
            self.assertSameFailure(raw_ecb_encrypt(head + last, KEY))
        # a single malformed block, no body at all
        self.assertSameFailure(raw_ecb_encrypt(b"A" * 15 + b"\x00", KEY))

    def test_the_two_extreme_valid_paddings(self):
        # one pad byte (15 bytes of body) and a whole block of padding
        # (body empty after the first block) decode to the right length
        one = raw_ecb_encrypt(b"B" * 15 + b"\x01", KEY)
        self.assertEqual(bytes(ilink._aes_ecb_decrypt_buf(one, KEY)), b"B" * 15)
        full = raw_ecb_encrypt(b"C" * 16 + b"\x10" * 16, KEY)
        self.assertEqual(bytes(ilink._aes_ecb_decrypt_buf(full, KEY)), b"C" * 16)
        only = raw_ecb_encrypt(b"\x10" * 16, KEY)
        self.assertEqual(bytes(ilink._aes_ecb_decrypt_buf(only, KEY)), b"")


class EncryptAndMd5(unittest.TestCase):
    def test_matches_the_two_separate_computations_across_the_threshold(self):
        t = ilink._PARALLEL_HASH_MIN_BYTES
        for n in (0, 1, 1000, t - 1, t, t + 1, t + 100):
            data = payload(n)
            ct, md5 = ilink._encrypt_and_md5(data, KEY)
            self.assertEqual(bytes(ct), reference_encrypt(data, KEY), n)
            self.assertEqual(md5, hashlib.md5(data).hexdigest(), n)

    def spy_threads(self):
        started = []
        real = threading.Thread

        def factory(*a, **k):
            th = real(*a, **k)
            started.append(th.name)
            return th
        patcher = mock.patch.object(ilink.threading, "Thread", factory)
        patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def test_small_payloads_do_not_pay_for_a_thread(self):
        # Absolute sizes, not relative to the constant: an image or a
        # short document must never pay thread start-up for nothing.
        started = self.spy_threads()
        ilink._encrypt_and_md5(payload(64 * 1024), KEY)
        ilink._encrypt_and_md5(payload(ilink._PARALLEL_HASH_MIN_BYTES - 1), KEY)
        self.assertEqual(started, [])

    def test_large_payloads_hash_on_a_second_thread(self):
        started = self.spy_threads()
        ilink._encrypt_and_md5(payload(ilink._PARALLEL_HASH_MIN_BYTES), KEY)
        ilink._encrypt_and_md5(payload(4 << 20), KEY)  # absolute: must overlap
        self.assertEqual(started, ["ilink-md5", "ilink-md5"])

    @staticmethod
    def md5_threads():
        return [t for t in threading.enumerate() if t.name == "ilink-md5"]

    def test_an_md5_failure_surfaces_in_the_caller(self):
        big = payload(ilink._PARALLEL_HASH_MIN_BYTES)
        with mock.patch("hashlib.md5", side_effect=MemoryError("md5 boom")):
            with self.assertRaises(MemoryError):
                ilink._encrypt_and_md5(big, KEY)
        self.assertEqual(self.md5_threads(), [])

    def test_an_encryption_failure_still_joins_the_md5_thread(self):
        big = payload(ilink._PARALLEL_HASH_MIN_BYTES)
        real_md5 = hashlib.md5

        def slow_md5(data=b"", **k):  # the thread is still hashing when AES fails
            threading.Event().wait(0.3)
            return real_md5(data, **k)
        with mock.patch.object(ilink, "_aes_ecb_encrypt_buf",
                               side_effect=ValueError("aes boom")), \
                mock.patch("hashlib.md5", slow_md5):
            with self.assertRaises(ValueError):
                ilink._encrypt_and_md5(big, KEY)
            # the call must not return while the thread still holds `big`
            self.assertEqual(self.md5_threads(), [])


class WriteAll(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-writeall-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "out.bin")

    def short_writes(self, step):
        real = os.write

        def write(fd, view):
            return real(fd, bytes(view[:step]))
        return mock.patch.object(ilink.os, "write", write)

    def test_a_short_write_is_completed(self):
        data = payload(1000)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            with self.short_writes(7):
                ilink._write_all(fd, data)
        finally:
            os.close(fd)
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), data)

    def test_bytearray_memoryview_and_empty_input(self):
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            ilink._write_all(fd, bytearray(b"abc"))
            ilink._write_all(fd, memoryview(b"def"))
            ilink._write_all(fd, b"")
        finally:
            os.close(fd)
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"abcdef")

    def test_a_write_that_makes_no_progress_is_an_error_not_a_hang(self):
        calls = []

        def stuck(fd, view):
            calls.append(1)
            if len(calls) > 50:  # bounded: a looping implementation fails, not hangs
                raise AssertionError("_write_all kept retrying a write that returns 0")
            return 0
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            with mock.patch.object(ilink.os, "write", stuck):
                with self.assertRaises(OSError) as cm:
                    ilink._write_all(fd, b"data")
        finally:
            os.close(fd)
        self.assertEqual(cm.exception.errno, errno.EIO)
        self.assertEqual(len(calls), 1)

    def test_an_os_error_propagates(self):
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            def boom(fd, v):
                raise OSError(errno.ENOSPC, "No space left on device")
            with mock.patch.object(ilink.os, "write", boom):
                with self.assertRaises(OSError) as cm:
                    ilink._write_all(fd, b"data")
        finally:
            os.close(fd)
        self.assertEqual(cm.exception.errno, errno.ENOSPC)


FAKE_BINARY = 0x1000000  # a bit no platform's os.open() flag uses


def captured_open_flags(case, action):
    """Run `action` with ilink._O_BINARY replaced by a sentinel bit and
    return, for every os.open() that wrote data, whether the sentinel was
    requested. The sentinel is stripped again before the real open, so
    this works on POSIX where the real flag is 0 (and could otherwise
    never be observed)."""
    seen = []
    real_open = os.open

    def spy(path, flags, *a, **k):
        if flags & os.O_WRONLY and flags & os.O_CREAT and not str(path).endswith(".lock"):
            seen.append(bool(flags & FAKE_BINARY))
        return real_open(path, flags & ~FAKE_BINARY, *a, **k)
    with mock.patch.object(ilink, "_O_BINARY", FAKE_BINARY), \
            mock.patch.object(ilink.os, "open", spy):
        action()
    return seen


class RawDescriptorsAreBinary(unittest.TestCase):
    """Windows opens an os.open() descriptor in text mode: every "\\n" a
    raw os.write() sends becomes "\\r\\n". That silently corrupted
    downloaded media and the login QR image (a PNG starts with
    89 50 4E 47 0D 0A 1A 0A). The byte-exact tests are the guard on
    Windows; the flag tests below make the same fact visible on POSIX."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-binary-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def test_every_raw_descriptor_writer_asks_for_binary_mode(self):
        saved = ilink.BRIDGE
        ilink.BRIDGE = self.dir
        self.addCleanup(setattr, ilink, "BRIDGE", saved)
        data = {"qrcode": "qr-id", "qrcode_img_content":
                "data:image/png;base64," + __import__("base64").b64encode(b"png").decode()}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(captured_open_flags(
                self, lambda: ilink._print_qrcode(data)), [True])
        self.assertEqual(captured_open_flags(
            self, lambda: ilink._append_capped_log(
                os.path.join(self.dir, "log.jsonl"), "x\n", 10)), [True])

    def test_the_qr_image_is_written_byte_for_byte(self):
        png = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4 + b"\n\r\n\n"
        saved = ilink.BRIDGE
        ilink.BRIDGE = self.dir
        self.addCleanup(setattr, ilink, "BRIDGE", saved)
        data = {"qrcode": "qr-id", "qrcode_img_content":
                "data:image/png;base64," + __import__("base64").b64encode(png).decode()}
        with contextlib.redirect_stdout(io.StringIO()):
            ilink._print_qrcode(data)
        with open(os.path.join(self.dir, "qrcode.png"), "rb") as f:
            self.assertEqual(f.read(), png)

    def test_log_lines_keep_a_bare_newline(self):
        path = os.path.join(self.dir, "audit.jsonl")
        for i in range(5):
            ilink._append_capped_log(path, f'{{"n": {i}}}\n', 100)
        with open(path, "rb") as f:  # exact bytes: no "\r" slipped in
            self.assertEqual(f.read(), b"".join(
                f'{{"n": {i}}}\n'.encode() for i in range(5)))

    def test_the_capped_log_still_trims_to_the_newest_lines(self):
        path = os.path.join(self.dir, "audit.jsonl")
        for i in range(12):
            ilink._append_capped_log(path, f"line {i}\n", 5)
        with open(path, "rb") as f:
            self.assertEqual(f.read().decode().split("\n")[:-1],
                             [f"line {i}" for i in range(7, 12)])


AES_KEY_B64 = __import__("base64").b64encode(KEY).decode()


class DownloadSave(unittest.TestCase):
    """download_media_item end to end with the network stubbed out."""

    def setUp(self):
        self.media = tempfile.mkdtemp(prefix="ilink-media-")
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        saved = ilink.MEDIA_DIR
        ilink.MEDIA_DIR = self.media
        self.addCleanup(setattr, ilink, "MEDIA_DIR", saved)
        self.plaintext = payload(5000)
        self.ciphertext = reference_encrypt(self.plaintext, KEY)

    def download(self, **media_extra):
        media = {"aes_key": AES_KEY_B64, "full_url": "https://fake.weixin.qq.com/x.bin"}
        media.update(media_extra)
        item = {"file_item": {"media": media, "file_name": "x.bin"}}
        with mock.patch.object(ilink, "_http_get_range", return_value=(
                200, self.ciphertext, len(self.ciphertext), True)):
            with contextlib.redirect_stderr(io.StringIO()):
                return ilink.download_media_item(item, 4)

    def saved(self, path):
        with open(path, "rb") as f:
            return f.read()

    def test_the_saved_file_is_the_plaintext(self):
        path, code = self.download()
        self.assertIsNone(code)
        self.assertEqual(self.saved(path), self.plaintext)
        self.assertEqual(os.listdir(self.media), [os.path.basename(path)])

    def test_a_short_write_does_not_truncate_the_saved_media(self):
        real = os.write

        def write(fd, view):  # accepts at most 13 bytes per call
            return real(fd, bytes(view[:13]))
        with mock.patch.object(ilink.os, "write", write):
            path, code = self.download()
        self.assertIsNone(code)
        self.assertEqual(self.saved(path), self.plaintext)

    def test_a_failing_write_leaves_no_file_and_raises(self):
        def boom(fd, view):
            raise OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(ilink.os, "write", boom):
            with self.assertRaises(OSError):
                self.download()
        self.assertEqual(os.listdir(self.media), [])  # no tmp, no final file

    def test_the_half_written_tmp_is_closed_before_it_is_removed(self):
        """Windows cannot unlink an open file, so the order matters there;
        on POSIX the order is observable only like this."""
        events = []
        real_close, real_unlink = os.close, os.unlink

        def close(fd):
            events.append("close")
            return real_close(fd)

        def unlink(path, *a, **k):
            events.append("unlink")
            return real_unlink(path, *a, **k)

        def boom(fd, view):
            raise OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(ilink.os, "write", boom), \
                mock.patch.object(ilink.os, "close", close), \
                mock.patch.object(ilink.os, "unlink", unlink):
            with self.assertRaises(OSError):
                self.download()
        self.assertEqual(events, ["close", "unlink"])

    def test_the_tmp_file_is_opened_in_binary_mode(self):
        self.assertEqual(captured_open_flags(self, self.download), [True])

    def md5_calls(self, **media_extra):
        real = hashlib.md5
        calls = []

        def spy(data=b"", **k):
            calls.append(len(data))
            return real(data, **k)
        with mock.patch("hashlib.md5", spy):
            path, code = self.download(**media_extra)
        return calls, path, code

    def test_a_plaintext_md5_costs_one_pass(self):
        calls, path, code = self.md5_calls(md5=hashlib.md5(self.plaintext).hexdigest())
        self.assertIsNone(code)
        self.assertEqual(calls, [len(self.plaintext)])

    def test_a_ciphertext_md5_is_still_accepted(self):
        calls, path, code = self.md5_calls(md5=hashlib.md5(self.ciphertext).hexdigest())
        self.assertIsNone(code)
        self.assertEqual(calls, [len(self.plaintext), len(self.ciphertext)])
        self.assertEqual(self.saved(path), self.plaintext)

    def test_an_md5_that_matches_neither_is_rejected_and_nothing_is_saved(self):
        calls, path, code = self.md5_calls(md5="0" * 32)
        self.assertEqual(code, "md5_mismatch")
        self.assertIsNone(path)
        self.assertEqual(os.listdir(self.media), [])

    def test_a_uppercase_descriptor_md5_is_accepted(self):
        calls, path, code = self.md5_calls(
            md5=hashlib.md5(self.plaintext).hexdigest().upper())
        self.assertIsNone(code)


if __name__ == "__main__":
    unittest.main()
