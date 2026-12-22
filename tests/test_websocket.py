import base64
import socket
import struct
import unittest

from revive.websocket import (
    WS_GUID,
    FrameReader,
    accept_key,
    decode_frame,
    encode_close,
    encode_frame,
    encode_ping,
    encode_pong,
    handshake_response,
    parse_handshake,
)

# RFC 6455 section 1.3 example.
RFC_KEY = "dGhlIHNhbXBsZSBub25jZQ=="
RFC_ACCEPT = "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def good_headers(**overrides):
    headers = {
        "Host": "example.com",
        "Upgrade": "websocket",
        "Connection": "Upgrade",
        "Sec-WebSocket-Key": RFC_KEY,
        "Sec-WebSocket-Version": "13",
    }
    headers.update(overrides)
    return headers


class HandshakeTests(unittest.TestCase):
    def test_guid_constant(self):
        self.assertEqual(WS_GUID, "258EAFA5-E914-47DA-95CA-C5AB0DC85B11")

    def test_rfc_accept_example(self):
        self.assertEqual(accept_key(RFC_KEY), RFC_ACCEPT)

    def test_parse_handshake_good(self):
        self.assertEqual(parse_handshake(good_headers()), RFC_KEY)

    def test_parse_handshake_case_insensitive_keys_and_tokens(self):
        headers = {
            "upgrade": "WebSocket",
            "CONNECTION": "keep-alive, Upgrade",
            "sec-websocket-key": RFC_KEY,
            "SeC-WeBsOcKeT-VeRsIoN": "13",
        }
        self.assertEqual(parse_handshake(headers), RFC_KEY)

    def test_parse_handshake_list_header_values(self):
        headers = good_headers(Connection=["keep-alive", "Upgrade"])
        self.assertEqual(parse_handshake(headers), RFC_KEY)

    def test_parse_handshake_rejects_bad_upgrade(self):
        self.assertIsNone(parse_handshake(good_headers(Upgrade="h2c")))
        headers = good_headers()
        del headers["Upgrade"]
        self.assertIsNone(parse_handshake(headers))

    def test_parse_handshake_rejects_bad_connection(self):
        self.assertIsNone(parse_handshake(good_headers(Connection="keep-alive")))
        headers = good_headers()
        del headers["Connection"]
        self.assertIsNone(parse_handshake(headers))

    def test_parse_handshake_rejects_bad_version(self):
        self.assertIsNone(parse_handshake(good_headers(**{"Sec-WebSocket-Version": "12"})))
        headers = good_headers()
        del headers["Sec-WebSocket-Version"]
        self.assertIsNone(parse_handshake(headers))

    def test_parse_handshake_rejects_bad_key(self):
        # Not base64 at all.
        self.assertIsNone(parse_handshake(good_headers(**{"Sec-WebSocket-Key": "!!!nope!!!"})))
        # Valid base64 but decodes to 5 bytes, not 16.
        short = base64.b64encode(b"short").decode()
        self.assertIsNone(parse_handshake(good_headers(**{"Sec-WebSocket-Key": short})))
        # Valid base64 but decodes to 17 bytes.
        long = base64.b64encode(b"x" * 17).decode()
        self.assertIsNone(parse_handshake(good_headers(**{"Sec-WebSocket-Key": long})))
        headers = good_headers()
        del headers["Sec-WebSocket-Key"]
        self.assertIsNone(parse_handshake(headers))

    def test_parse_handshake_empty(self):
        self.assertIsNone(parse_handshake({}))
        self.assertIsNone(parse_handshake(None))

    def test_handshake_response(self):
        response = handshake_response(RFC_KEY)
        self.assertIsInstance(response, bytes)
        self.assertTrue(response.startswith(b"HTTP/1.1 101 Switching Protocols\r\n"))
        self.assertIn(b"Upgrade: websocket\r\n", response)
        self.assertIn(b"Connection: Upgrade\r\n", response)
        self.assertIn(("Sec-WebSocket-Accept: " + RFC_ACCEPT + "\r\n").encode(), response)
        self.assertTrue(response.endswith(b"\r\n\r\n"))


class EncodeDecodeTests(unittest.TestCase):
    def test_rfc_unmasked_hello(self):
        # RFC 6455 5.7: single-frame unmasked text "Hello".
        self.assertEqual(encode_frame("Hello"), bytes.fromhex("810548656c6c6f"))
        frame = decode_frame(bytes.fromhex("810548656c6c6f"))
        self.assertEqual(frame["payload"], b"Hello")
        self.assertTrue(frame["fin"])
        self.assertEqual(frame["opcode"], 1)
        self.assertFalse(frame["masked"])
        self.assertEqual(frame["consumed"], 7)

    def test_rfc_masked_hello(self):
        # RFC 6455 5.7: masked "Hello", masking key 37 fa 21 3d.
        wire = bytes.fromhex("818537fa213d7f9f4d5158")
        self.assertEqual(encode_frame("Hello", mask_key=bytes.fromhex("37fa213d")), wire)
        frame = decode_frame(wire)
        self.assertEqual(frame["payload"], b"Hello")
        self.assertTrue(frame["masked"])
        self.assertEqual(frame["consumed"], len(wire))

    def test_roundtrip_sizes(self):
        for size in (0, 1, 2, 125, 126, 127, 1000, 65535, 65536, 70000):
            payload = bytes(i % 251 for i in range(size))
            for mask_key in (None, b"\x01\x02\x03\x04"):
                with self.subTest(size=size, masked=mask_key is not None):
                    wire = encode_frame(payload, opcode=2, mask_key=mask_key)
                    frame = decode_frame(wire)
                    self.assertEqual(frame["payload"], payload)
                    self.assertEqual(frame["opcode"], 2)
                    self.assertTrue(frame["fin"])
                    self.assertEqual(frame["masked"], mask_key is not None)
                    self.assertEqual(frame["consumed"], len(wire))

    def test_length_encoding_forms(self):
        small = encode_frame(b"x" * 125)
        self.assertEqual(small[1] & 0x7F, 125)
        medium = encode_frame(b"x" * 126)
        self.assertEqual(medium[1] & 0x7F, 126)
        self.assertEqual(struct.unpack_from("!H", medium, 2)[0], 126)
        large = encode_frame(b"x" * 65536)
        self.assertEqual(large[1] & 0x7F, 127)
        self.assertEqual(struct.unpack_from("!Q", large, 2)[0], 65536)

    def test_str_payload_utf8(self):
        frame = decode_frame(encode_frame("héllo"))
        self.assertEqual(frame["payload"], "héllo".encode("utf-8"))

    def test_fin_false_fragment_header(self):
        wire = encode_frame(b"Hel", opcode=1, fin=False)
        self.assertEqual(wire[0], 0x01)
        frame = decode_frame(wire)
        self.assertFalse(frame["fin"])
        self.assertEqual(frame["payload"], b"Hel")

    def test_decode_trailing_bytes_consumed(self):
        wire = encode_frame("one") + encode_frame("two")
        first = decode_frame(wire)
        self.assertEqual(first["payload"], b"one")
        second = decode_frame(wire[first["consumed"]:])
        self.assertEqual(second["payload"], b"two")

    def test_incomplete_returns_none(self):
        self.assertIsNone(decode_frame(b""))
        self.assertIsNone(decode_frame(b"\x81"))
        # Header promises 5 payload bytes, only 2 present.
        self.assertIsNone(decode_frame(b"\x81\x05He"))
        # 126 form with partial extended length.
        self.assertIsNone(decode_frame(b"\x81\x7e\x00"))
        # 127 form with partial extended length.
        self.assertIsNone(decode_frame(b"\x81\x7f\x00\x00\x00"))
        # Masked frame with partial masking key.
        self.assertIsNone(decode_frame(b"\x81\x85\x37\xfa"))
        # Masked frame, full header, partial payload.
        self.assertIsNone(decode_frame(bytes.fromhex("818537fa213d7f9f")))
        # Medium frame truncated mid-payload.
        wire = encode_frame(b"x" * 300, opcode=2)
        self.assertIsNone(decode_frame(wire[:100]))

    def test_encode_rejects_bad_mask_key(self):
        with self.assertRaises(ValueError):
            encode_frame(b"hi", mask_key=b"\x01\x02\x03")
        with self.assertRaises(ValueError):
            encode_frame(b"hi", mask_key=b"\x01\x02\x03\x04\x05")

    def test_encode_rejects_reserved_opcode(self):
        for opcode in (3, 7, 11, 15):
            with self.assertRaises(ValueError):
                encode_frame(b"hi", opcode=opcode)

    def test_encode_rejects_bad_control_frames(self):
        with self.assertRaises(ValueError):
            encode_frame(b"x" * 126, opcode=9)
        with self.assertRaises(ValueError):
            encode_frame(b"hi", opcode=9, fin=False)


class ProtocolErrorTests(unittest.TestCase):
    def test_reserved_bits_rejected(self):
        for rsv in (0x40, 0x20, 0x10):
            with self.assertRaises(ValueError):
                decode_frame(bytes([0x81 | rsv, 0x00]))

    def test_reserved_opcode_rejected(self):
        for opcode in (3, 7, 11, 15):
            with self.assertRaises(ValueError):
                decode_frame(bytes([0x80 | opcode, 0x00]))

    def test_fragmented_control_rejected(self):
        with self.assertRaises(ValueError):
            decode_frame(bytes([0x09, 0x00]))  # ping, FIN clear

    def test_oversized_control_rejected(self):
        with self.assertRaises(ValueError):
            decode_frame(bytes([0x89, 126]) + struct.pack("!H", 126) + b"x" * 126)

    def test_non_minimal_length_rejected(self):
        # 126 form used for a 5-byte payload.
        with self.assertRaises(ValueError):
            decode_frame(b"\x81\x7e\x00\x05Hello")
        # 127 form used for a 126-byte payload.
        with self.assertRaises(ValueError):
            decode_frame(b"\x82\x7f" + struct.pack("!Q", 126) + b"x" * 126)

    def test_64bit_length_msb_rejected(self):
        with self.assertRaises(ValueError):
            decode_frame(b"\x82\x7f" + struct.pack("!Q", 1 << 63))


class ControlHelperTests(unittest.TestCase):
    def test_ping_pong(self):
        frame = decode_frame(encode_ping(b"abc"))
        self.assertEqual((frame["opcode"], frame["payload"]), (9, b"abc"))
        frame = decode_frame(encode_pong())
        self.assertEqual((frame["opcode"], frame["payload"]), (10, b""))

    def test_close_with_code_and_reason(self):
        frame = decode_frame(encode_close(1001, "going away"))
        self.assertEqual(frame["opcode"], 8)
        self.assertEqual(struct.unpack_from("!H", frame["payload"])[0], 1001)
        self.assertEqual(frame["payload"][2:], b"going away")

    def test_close_empty(self):
        frame = decode_frame(encode_close(None))
        self.assertEqual(frame["payload"], b"")

    def test_close_rejects_wire_invalid_codes(self):
        for code in (999, 1005, 1006, 1015, 2000, 5000):
            with self.assertRaises(ValueError):
                encode_close(code)

    def test_close_reason_too_long(self):
        with self.assertRaises(ValueError):
            encode_close(1000, "x" * 200)


class FrameReaderTests(unittest.TestCase):
    def test_single_message(self):
        reader = FrameReader()
        events = reader.feed(encode_frame("hello"))
        self.assertEqual(events, [{"type": "message", "opcode": 1, "payload": b"hello"}])

    def test_multiple_frames_one_feed(self):
        reader = FrameReader()
        events = reader.feed(encode_frame("one") + encode_ping(b"p") + encode_frame(b"\x01\x02", opcode=2))
        self.assertEqual([e["type"] for e in events], ["message", "ping", "message"])
        self.assertEqual(events[2]["opcode"], 2)
        self.assertEqual(events[2]["payload"], b"\x01\x02")

    def test_partial_frame_buffered_across_feeds(self):
        reader = FrameReader()
        wire = encode_frame("hello world", mask_key=b"\x0a\x0b\x0c\x0d")
        events = []
        for i in range(len(wire)):
            events.extend(reader.feed(wire[i:i + 1]))
        self.assertEqual(events, [{"type": "message", "opcode": 1, "payload": b"hello world"}])

    def test_fragmentation_reassembly_with_interleaved_ping(self):
        reader = FrameReader()
        self.assertEqual(reader.feed(encode_frame(b"Hel", opcode=1, fin=False)), [])
        events = reader.feed(encode_ping(b"hb"))
        self.assertEqual(events, [{"type": "ping", "opcode": 9, "payload": b"hb"}])
        self.assertEqual(reader.feed(encode_frame(b"lo ", opcode=0, fin=False)), [])
        events = reader.feed(encode_frame(b"world", opcode=0, fin=True))
        self.assertEqual(events, [{"type": "message", "opcode": 1, "payload": b"Hello world"}])

    def test_binary_fragmentation_keeps_opcode(self):
        reader = FrameReader()
        reader.feed(encode_frame(b"\x01\x02", opcode=2, fin=False))
        events = reader.feed(encode_frame(b"\x03", opcode=0, fin=True))
        self.assertEqual(events, [{"type": "message", "opcode": 2, "payload": b"\x01\x02\x03"}])

    def test_pong_event(self):
        events = FrameReader().feed(encode_pong(b"hb"))
        self.assertEqual(events, [{"type": "pong", "opcode": 10, "payload": b"hb"}])

    def test_close_event_code_and_reason(self):
        events = FrameReader().feed(encode_close(1000, "bye"))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "close")
        self.assertEqual(events[0]["opcode"], 8)
        self.assertEqual(events[0]["code"], 1000)
        self.assertEqual(events[0]["reason"], "bye")

    def test_close_event_empty(self):
        events = FrameReader().feed(encode_close(None))
        self.assertIsNone(events[0]["code"])
        self.assertEqual(events[0]["reason"], "")

    def test_continuation_without_message_is_error(self):
        with self.assertRaises(ValueError):
            FrameReader().feed(encode_frame(b"orphan", opcode=0))

    def test_new_data_frame_during_fragment_is_error(self):
        reader = FrameReader()
        reader.feed(encode_frame(b"Hel", opcode=1, fin=False))
        with self.assertRaises(ValueError):
            reader.feed(encode_frame(b"interrupt", opcode=1))

    def test_one_byte_close_is_error(self):
        with self.assertRaises(ValueError):
            FrameReader().feed(encode_frame(b"\x03", opcode=8))

    def test_protocol_error_propagates(self):
        with self.assertRaises(ValueError):
            FrameReader().feed(bytes([0xC1, 0x00]))  # RSV1 set

    def test_masked_client_frames(self):
        reader = FrameReader()
        events = reader.feed(encode_frame("from client", mask_key=b"\x11\x22\x33\x44"))
        self.assertEqual(events[0]["payload"], b"from client")


class SocketpairSmokeTests(unittest.TestCase):
    def test_frames_over_socketpair(self):
        client, server = socket.socketpair()
        try:
            # Client sends a masked text frame plus a ping; server reads
            # them through FrameReader and replies unmasked.
            client.sendall(encode_frame("ping me", mask_key=b"\x01\x02\x03\x04"))
            client.sendall(encode_frame(b"hb", opcode=9, mask_key=b"\x05\x06\x07\x08"))
            reader = FrameReader()
            events = []
            while len(events) < 2:
                chunk = server.recv(4096)
                self.assertTrue(chunk)
                events.extend(reader.feed(chunk))
            self.assertEqual(events[0]["payload"], b"ping me")
            self.assertEqual(events[1]["type"], "ping")

            server.sendall(encode_pong(events[1]["payload"]))
            server.sendall(encode_frame("pong sent"))
            client_reader = FrameReader()
            replies = []
            while len(replies) < 2:
                chunk = client.recv(4096)
                self.assertTrue(chunk)
                replies.extend(client_reader.feed(chunk))
            self.assertEqual(replies[0]["type"], "pong")
            self.assertEqual(replies[0]["payload"], b"hb")
            self.assertEqual(replies[1]["payload"], b"pong sent")
        finally:
            client.close()
            server.close()


if __name__ == "__main__":
    unittest.main()
