#!/usr/bin/env python3
import struct

K_NS_BIT = 0x80000000
K_EXPECTS = 1
K_IS_RESP = 2


class MojoMsg:
    def __init__(self, iface_id, ordinal, flags=0, version=None, req_id=0, ids=None, p_size=8):
        self.iface_id = iface_id
        self.ordinal = ordinal
        self.flags = flags
        if version is None:
            if ids is not None:
                version = 2
            elif flags & (K_EXPECTS | K_IS_RESP):
                version = 1
            else:
                version = 0
        self.version = version
        self.req_id = req_id
        self.ids = list(ids) if ids is not None else []
        if self.version == 0:
            self.hsize = 24
            self.P = 24
        elif self.version == 1:
            self.hsize = 32
            self.P = 32
        else:
            self.hsize = 48
            self.P = 48
        self.p_size = p_size
        self.cur = self.P + p_size
        self.b = bytearray(131072)
        self.u32(self.P, p_size)
        self.u32(self.P + 4, 0)

    def align8(self):
        self.cur = (self.cur + 7) & ~7

    def alloc(self, data, size=None):
        self.align8()
        off = self.cur
        n = len(data) if size is None else size
        need = off + n
        if need > len(self.b):
            self.b.extend(b'\x00' * (need - len(self.b) + 65536))
        self.b[off:off + len(data)] = data
        for i in range(len(data), n):
            self.b[off + i] = 0
        self.cur = off + n
        return off

    def u32(self, off, v):
        self.b[off:off + 4] = struct.pack('<I', v & 0xffffffff)

    def i32(self, off, v):
        self.b[off:off + 4] = struct.pack('<i', v)

    def i64(self, off, v):
        self.b[off:off + 8] = struct.pack('<q', v)

    def u64(self, off, v):
        self.b[off:off + 8] = struct.pack('<Q', v & 0xffffffffffffffff)

    def ptr(self, slot_off, target_off):
        self.u64(slot_off, target_off - slot_off)

    def array_u8(self, data):
        data = bytes(data)
        n = len(data)
        raw = struct.pack('<II', 8 + n, n) + data
        pad = (-len(raw)) % 8
        return self.alloc(raw + b'\x00' * pad)

    def array_u16_str(self, s):
        u = s.encode('utf-16-le')
        n = len(s)
        raw = struct.pack('<II', 8 + len(u), n) + u
        pad = (-len(raw)) % 8
        return self.alloc(raw + b'\x00' * pad)

    def string16(self, s):
        soff = self.alloc(struct.pack('<II', 16, 0), 16)
        arr = self.array_u16_str(s)
        self.ptr(soff + 8, arr)
        return soff

    def array_i64(self, vals):
        n = len(vals)
        raw = struct.pack('<II', 8 + 8 * n, n) + b''.join(struct.pack('<q', v) for v in vals)
        pad = (-len(raw)) % 8
        return self.alloc(raw + b'\x00' * pad)

    def array_empty(self):
        return self.alloc(struct.pack('<II', 8, 0), 8)

    def key_number(self, num):
        k = self.alloc(struct.pack('<II', 24, 0), 24)
        self.u32(k + 8, 16)
        self.u32(k + 12, 4)
        self.b[k + 16:k + 24] = struct.pack('<d', float(num))
        return k

    def key_string(self, s):
        k = self.alloc(struct.pack('<II', 24, 0), 24)
        st = self.string16(s)
        self.u32(k + 8, 16)
        self.u32(k + 12, 2)
        self.ptr(k + 16, st)
        return k

    def key_path_null(self):
        return self.alloc(struct.pack('<II', 24, 0) + b'\x00' * 16, 24)

    def idb_value(self, bits, ext_objs=None):
        v = self.alloc(struct.pack('<II', 24, 0), 24)
        bptr = self.array_u8(bits)
        self.ptr(v + 8, bptr)
        if not ext_objs:
            eptr = self.array_empty()
        else:
            raw = bytearray(struct.pack('<II', 8 + 16 * len(ext_objs), len(ext_objs)))
            for e in ext_objs:
                raw += e
            pad = (-len(raw)) % 8
            eptr = self.alloc(bytes(raw) + b'\x00' * pad)
        self.ptr(v + 16, eptr)
        return v

    @staticmethod
    def extobj_nfs_token(handle_idx=0, version=0):
        return struct.pack('<IIII', 16, 1, handle_idx, version)

    def finalize(self):
        if self.version == 2:
            self.align8()
            ids_off = self.cur
            ids = self.ids
            raw = struct.pack('<II', 8 + 4 * len(ids), len(ids))
            for x in ids:
                raw += struct.pack('<I', x)
            pad = (-len(raw)) % 8
            raw += b'\x00' * pad
            self.alloc(raw)
            self.u64(32, self.P - 32)      # header_v2->payload (relative to byte 32)
            self.u64(40, ids_off - 40)     # header_v2->payload_interface_ids (relative to byte 40)
        hdr_num = self.hsize
        self.u32(0, hdr_num)
        self.u32(4, self.version)
        self.u32(8, self.iface_id)
        self.u32(12, self.ordinal)
        self.u32(16, self.flags)
        self.u32(20, 0)
        if self.version >= 1:
            self.u64(24, self.req_id)
        end = (self.cur + 7) & ~7
        # data_end for ValidationContext:
        # for v2 payload_num_bytes = ids_off - P (children all lie in [P+size, ids_off))
        if self.version == 2:
            self.ctx_data_begin = self.P
            self.ctx_data_end = ids_off
        else:
            self.ctx_data_begin = self.P
            self.ctx_data_end = end
        self.msg_bytes = bytes(self.b[:end])
        return self.msg_bytes


def make_open(name, version, transaction_id, id_cb, id_dbc, id_vc_tx, req_id=0):
    m = MojoMsg(0, 2, flags=0, version=2, req_id=req_id, ids=[id_cb, id_dbc, id_vc_tx], p_size=56)
    m.u32(m.P + 8, 0)    # assoc idx 0 -> id_cb
    m.u32(m.P + 12, 0)
    m.u32(m.P + 16, 1)   # assoc idx 1 -> id_dbc
    m.u32(m.P + 20, 0)
    st = m.string16(name)
    m.ptr(m.P + 24, st)
    m.i64(m.P + 32, version)
    m.u32(m.P + 40, 2)   # assoc idx 2 -> id_vc_tx
    m.u32(m.P + 44, 0)
    m.i64(m.P + 48, transaction_id)
    return m


def make_create_object_store(iface_id, object_store_id, name, auto_increment=0):
    m = MojoMsg(iface_id, 0, flags=0, p_size=40)
    m.i64(m.P + 8, object_store_id)
    st = m.string16(name)
    m.ptr(m.P + 16, st)
    kp = m.key_path_null()
    m.ptr(m.P + 24, kp)
    m.u32(m.P + 32, 1 if auto_increment else 0)
    return m


def make_create_transaction(iface_id_db, tx_id_new, transaction_id, object_store_ids, mode=1, durability=0):
    m = MojoMsg(iface_id_db, 1, flags=0, version=2, ids=[tx_id_new], p_size=40)
    m.u32(m.P + 8, 0)       # assoc idx 0
    m.i32(m.P + 12, mode)
    m.i64(m.P + 16, transaction_id)
    arr = m.array_i64(object_store_ids)
    m.ptr(m.P + 24, arr)
    m.i32(m.P + 32, durability)
    m.u32(m.P + 36, 0)
    return m


def make_put(iface_id_tx, object_store_id, bits, key_num, mode=0, with_nfs_token=False, req_id=1):
    m = MojoMsg(iface_id_tx, 2, flags=K_EXPECTS, version=1, req_id=req_id, p_size=48)
    m.i64(m.P + 8, object_store_id)
    ext = [MojoMsg.extobj_nfs_token(0, 0)] if with_nfs_token else []
    v = m.idb_value(bits, ext)
    m.ptr(m.P + 16, v)
    k = m.key_number(key_num)
    m.ptr(m.P + 24, k)
    m.i32(m.P + 32, mode)
    m.u32(m.P + 36, 0)
    idx = m.array_empty()
    m.ptr(m.P + 40, idx)
    return m


def make_commit(iface_id_tx, num_errors_handled=0):
    m = MojoMsg(iface_id_tx, 4, flags=0, version=0, p_size=16)
    m.i64(m.P + 8, num_errors_handled)
    return m


def make_get_internal_id_resp(req_iface_id, req_request_id, high, low):
    m = MojoMsg(req_iface_id, 0, flags=K_IS_RESP, version=1, req_id=req_request_id, p_size=16)
    u = m.alloc(struct.pack('<IIQQ', 24, 0, high & 0xffffffffffffffff, low & 0xffffffffffffffff), 24)
    m.ptr(m.P + 8, u)
    return m


def make_get_sandboxed_fs(req_id=1):
    return MojoMsg(0, 0, flags=K_EXPECTS, version=1, req_id=req_id, p_size=8)


def make_transfer_token():
    m = MojoMsg(0, 7, flags=0, version=0, p_size=16)
    m.u32(m.P + 8, 0)
    m.u32(m.P + 12, 0)
    return m
