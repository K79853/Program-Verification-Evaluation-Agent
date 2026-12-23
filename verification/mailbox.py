"""Bounded, duplex block transport. Serial carries only startup and doorbells."""
import mmap
import os
import struct
import threading

SIZE = 256 * 1024


class Mailbox:
    def __init__(self, disk, line, *, guest):
        self.disk = disk
        self.line = line
        self.tx, self.rx = (SIZE, 0) if guest else (0, SIZE)
        self.lock = threading.Lock()
        self.ack = threading.Event()
        self.ack.set()
        self.incoming = mmap.mmap(-1, SIZE)
        self.outgoing = mmap.mmap(-1, SIZE)

    def send(self, key, data=b''):
        with self.lock:
            while True:
                if not self.ack.wait(30):
                    raise TimeoutError('Linux guest did not acknowledge data')
                self.ack.clear()
                chunk, data = data[:SIZE-8], data[SIZE-8:]
                frame = struct.pack('!II', key | (1 << 31 if data else 0), len(chunk)) + chunk
                amount = (len(frame) + 4095) & ~4095
                self.outgoing[:len(frame)] = frame
                if os.pwrite(self.disk, memoryview(self.outgoing)[:amount], self.tx) != amount:
                    raise OSError('Short write to guest disk')
                os.write(self.line, b'D')
                if not data:
                    break

    def read(self):
        frame = bytearray()
        while True:
            flag = os.read(self.line, 1)
            if flag == b'A':
                self.ack.set()
                continue
            if flag != b'D':
                raise EOFError()
            if os.preadv(self.disk, [self.incoming], self.rx) != SIZE:
                raise OSError('Short read from guest disk')
            key, size = struct.unpack_from('!II', self.incoming)
            if size > SIZE-8 or len(frame) + size > 128 << 20:
                raise ValueError('Invalid Linux guest frame')
            frame.extend(self.incoming[8:size+8])
            os.write(self.line, b'A')
            if key < 1 << 31:
                return key, bytes(frame)
