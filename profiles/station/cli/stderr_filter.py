"""Filter exact benign reconnect diagnostics; retain raw stderr in the caller.

Only complete, bounded, recognized records starting at a line boundary disappear.
Unknown errors, incomplete records, ANSI output and binary data are forwarded.
Native WebChannel blocks require the observed stack and validated wire frames;
an ABORTED label alone is never sufficient. This is presentation, not health proof.
"""
from __future__ import annotations

import json
import re


class StderrFilter:
    MAX_CANDIDATE = 8192
    MAX_READ_LINE = 256
    MAX_HEADER_LINE = 256
    MAX_FRAME = 4096
    MAX_FRAMES = 32
    _PREFIX = b"dddd/dd/dd dd:dd:dd Read loop (req "
    _CANCELED = b"): err=context canceled"
    _GOAWAY_START = b"): err=http2: server sent GOAWAY and closed the connection; LastStreamID="
    _GOAWAY_END = b', ErrCode=NO_ERROR, debug="server_shutting_down"'
    _WARNING = b"WARNING: Logging before InitGoogle() is written to STDERR\n"
    _NATIVE_START = b"E0000 00:00:"
    _NATIVE_HEADER = re.compile(
        rb"E0000 00:00:[0-9]{1,18}\.[0-9]{6} +[0-9]{1,12} debugger\.h:23\] "
        rb"ABORTED: The channel is closed, and channel requests have been cancelled\n"
    )
    _NATIVE_TAIL = b" debugger.h:23] ABORTED: The channel is closed, and channel requests have been cancelled\n"
    _TRACE = b"=== Source Location Trace: === "
    _BASE = b"net/webchannel/client/internal/v8/webchannel_base.cc:303\n"
    _BASES = (_BASE, b"net/webchannel/client/internal/v8/webchannel_base.cc:304\n")
    _CALLBACK = b", Error in httprequest callback\n"
    _REQUEST = (
        b"net/webchannel/client/internal/v8/channel_request.cc:481\n"
        b"net/webchannel/client/internal/v8/channel_request.cc:401\n"
        b", ResponseText: "
    )
    _STATUS_RPC = "/exa.language_server_pb.LanguageServerService/GetStatus"

    def __init__(self) -> None:
        self.suppressed_count = 0
        self._candidate = bytearray()
        self._passthrough = False
        self._payload_remaining = 0

    @property
    def buffered_bytes(self) -> int:
        return len(self._candidate)

    @staticmethod
    def _literal(value: bytes, expected: bytes) -> str:
        if expected.startswith(value):
            return "match" if value == expected else "prefix"
        return "other"

    @classmethod
    def _read_status(cls, value: bytes) -> str:
        if len(value) > cls.MAX_READ_LINE:
            return "other"
        for index, byte in enumerate(value[:len(cls._PREFIX)]):
            expected = cls._PREFIX[index]
            if expected == ord("d") and index < 19:
                if not ord("0") <= byte <= ord("9"):
                    return "other"
            elif byte != expected:
                return "other"
        if len(value) <= len(cls._PREFIX):
            return "prefix"
        index = len(cls._PREFIX)
        first = index
        while index < len(value) and 48 <= value[index] <= 57:
            index += 1
        if index == first:
            return "other"
        if index == len(value):
            return "prefix"
        tail = value[index:]
        cancel = cls._literal(tail, cls._CANCELED + b"\n")
        if cancel != "other":
            return cancel
        if cls._GOAWAY_START.startswith(tail):
            return "prefix"
        if not tail.startswith(cls._GOAWAY_START):
            return "other"
        stream = tail[len(cls._GOAWAY_START):]
        end = 0
        while end < len(stream) and 48 <= stream[end] <= 57:
            end += 1
        if end == 0:
            return "other"
        if end == len(stream):
            return "prefix"
        return cls._literal(stream[end:], cls._GOAWAY_END + b"\n")

    @staticmethod
    def _no_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    @classmethod
    def _frame_kind(cls, raw: bytes) -> tuple[int, str] | None:
        try:
            packet = json.loads(raw, object_pairs_hook=cls._no_duplicate_keys)
        except (ValueError, UnicodeError, RecursionError):
            return None
        if not isinstance(packet, list) or len(packet) != 1:
            return None
        item = packet[0]
        if not isinstance(item, list) or len(item) != 2 or type(item[0]) is not int or item[0] < 0:
            return None
        sequence, content = item
        if content in (["noop"], ["close"]):
            return sequence, content[0]
        if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict) or set(content[0]) != {"proxyRequest"}:
            return None
        request = content[0]["proxyRequest"]
        if not isinstance(request, dict) or set(request) != {"requestId", "rpcPath", "headers", "payloadText"}:
            return None
        if not isinstance(request["requestId"], str) or not re.fullmatch(r"[0-9]{1,12}", request["requestId"]):
            return None
        if (request["rpcPath"] != cls._STATUS_RPC
                or request["headers"] != {"content-type": "application/json"}
                or request["payloadText"] != "{}"):
            return None
        return sequence, "status"

    @classmethod
    def _frames_status(cls, value: bytes) -> str:
        return cls._frames_probe(value)[0]

    @classmethod
    def _frames_probe(cls, value: bytes) -> tuple[str, int]:
        """Return status plus bytes missing from a declared-length JSON body."""
        cursor, previous, count = 0, -1, 0
        while count < cls.MAX_FRAMES:
            start = cursor
            while cursor < len(value) and 48 <= value[cursor] <= 57:
                cursor += 1
            if cursor == len(value):
                return ("prefix" if cursor - start <= 4 else "other"), 0
            if cursor == start or cursor - start > 4 or value[cursor] != 10:
                return "other", 0
            size = int(value[start:cursor])
            if not 1 <= size <= cls.MAX_FRAME:
                return "other", 0
            cursor += 1
            raw = value[cursor:cursor+size]
            if raw and raw[0] != ord("["):
                return "other", 0
            if len(raw) < size:
                return "prefix", size-len(raw)
            decoded = cls._frame_kind(raw)
            if decoded is None:
                return "other", 0
            sequence, kind = decoded
            if sequence <= previous or (count == 0 and kind != "noop"):
                return "other", 0
            previous = sequence
            cursor += size
            count += 1
            if kind == "close":
                return cls._literal(value[cursor:], b"\n"), 0
        return "other", 0

    @classmethod
    def _native_header_status(cls, value: bytes) -> str:
        """Recognize header prefixes without waiting on unknown error newlines."""
        if cls._NATIVE_START.startswith(value):
            return "prefix"
        if not value.startswith(cls._NATIVE_START):
            return "other"
        index = len(cls._NATIVE_START)
        # Epoch seconds, six fractional digits, spacing and native thread ID.
        for kind, minimum, maximum in (("digit",1,18),("dot",1,1),("digit",6,6),("space",1,16),("digit",1,12)):
            begin = index
            while index < len(value):
                byte = value[index]
                matches = 48 <= byte <= 57 if kind == "digit" else byte == (46 if kind == "dot" else 32)
                if not matches or index-begin == maximum:
                    break
                index += 1
            count = index-begin
            if index == len(value):
                return "prefix"
            if count < minimum:
                return "other"
        return cls._literal(value[index:], cls._NATIVE_TAIL)

    @classmethod
    def _native_status(cls, value: bytes, remaining: list[int] | None = None) -> str:
        if cls._NATIVE_START.startswith(value):
            return "prefix"
        if not value.startswith(cls._NATIVE_START):
            return "other"
        end = value.find(b"\n")
        if end < 0:
            return cls._native_header_status(value) if len(value) <= cls.MAX_HEADER_LINE else "other"
        if end > cls.MAX_HEADER_LINE or not cls._NATIVE_HEADER.fullmatch(value[:end+1]):
            return "other"
        remainder = value[end+1:]
        for marker in (cls._TRACE+b"\n", cls._TRACE.rstrip()+b"\n"):
            if marker.startswith(remainder):
                return "prefix"
            if remainder.startswith(marker):
                remainder = remainder[len(marker):]
                break
        else:
            return "other"
        for marker in cls._BASES:
            if marker.startswith(remainder):
                return "prefix"
            if remainder.startswith(marker):
                remainder = remainder[len(marker):]
                break
        else:
            return "other"
        callback = cls._literal(remainder, cls._CALLBACK)
        if callback != "other":
            return callback
        if cls._REQUEST.startswith(remainder):
            return "prefix"
        if not remainder.startswith(cls._REQUEST):
            return "other"
        status, missing = cls._frames_probe(remainder[len(cls._REQUEST):])
        if remaining is not None:
            remaining.append(missing)
        return status

    def _status(self, value: bytearray) -> str:
        cls = type(self)
        original = bytes(value)
        # CRT may translate each native LF into CRLF, including framed JSON.
        normalized = original.replace(b"\r\n", b"\n")
        pending_cr = normalized.endswith(b"\r")
        if pending_cr:
            normalized = normalized[:-1]
        if any(byte < 32 and byte != 10 for byte in normalized):
            return "other"
        missing: list[int] = []
        statuses = (cls._read_status(normalized), cls._native_status(normalized, missing), cls._literal(normalized, cls._WARNING))
        status = "match" if "match" in statuses else "prefix" if "prefix" in statuses else "other"
        self._payload_remaining = missing[0] if missing and status == "prefix" else 0
        return "prefix" if pending_cr and status == "match" else status

    def feed(self, data: bytes) -> bytes:
        output = bytearray()
        for byte in data:
            if self._passthrough:
                output.append(byte)
                if byte == 10:
                    self._passthrough = False
                continue
            self._candidate.append(byte)
            if len(self._candidate) > self.MAX_CANDIDATE:
                status = "other"
            else:
                if self._payload_remaining and byte != 13:
                    self._payload_remaining -= 1
                    # Skip re-parsing only inside a length-delimited JSON body.
                    # Validate its final byte, and flush control/prompt escapes.
                    if self._payload_remaining and (byte >= 32 or byte == 10):
                        continue
                status = self._status(self._candidate)
            if status == "match":
                self.suppressed_count += 1
                self._candidate.clear()
                self._payload_remaining = 0
            elif status == "other":
                output.extend(self._candidate)
                self._candidate.clear()
                self._payload_remaining = 0
                self._passthrough = byte != 10
        return bytes(output)

    def finish(self) -> bytes:
        """An incomplete block is never suppressed; repeated finish is harmless."""
        result = bytes(self._candidate)
        self._candidate.clear()
        self._passthrough = False
        self._payload_remaining = 0
        return result


PureStreamingFilter = StderrFilter
