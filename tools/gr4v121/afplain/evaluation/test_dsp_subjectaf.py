#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Unicorn ARMv7-A end-to-end verification for GRMod v1.21 CEVA-XM4 DSP subject AF backend.

Runs the actual compiled & linked patched-RTOS.bin produced by tools/gr4v121/afplain/build.ts,
mocking the v1.21 RTOS DspService, OsEventFlag, CacheManager, and CameraPostureService.
"""
import argparse
import json
import math
import struct
import sys
from pathlib import Path

from unicorn import Uc, UC_ARCH_ARM, UC_MODE_ARM, UC_HOOK_CODE, UC_HOOK_MEM_UNMAPPED
from unicorn.arm_const import (
    UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3,
    UC_ARM_REG_SP, UC_ARM_REG_LR, UC_ARM_REG_PC,
    UC_ARM_REG_C1_C0_2, UC_ARM_REG_FPEXC,
)

# Verified GR IV v1.21 RTOS addresses
RTOS_BASE = 0x53000000
V121_CREATE_DSP_SVC = 0x5398eec4
V121_GET_DSP_SVC    = 0x5398ef44
V121_START_DSP      = 0x5398f894
V121_SEND_MSG       = 0x5398fa40
V121_WAIT_MSG       = 0x5398fd5c
V121_STOP_DSP       = 0x539902d0
V121_LOAD_DSP       = 0x539903f4
V121_OS_EF_WAIT     = 0x53903d38
V121_OS_EF_CLEAR    = 0x53903c80
V121_GET_CACHE_MGR  = 0x53918d48
V121_INVAL_DCACHE   = 0x53918d54
V121_FLUSH_DCACHE   = 0x53918dc4

V121_ORIENT_GUARD   = 0x5537b2a0
V121_ORIENT_SVC_PTR = 0x5537b2a8
V121_ORIENT_LIVE_OFF = 0xd8

# DSP shared DRAM layout
DSP_BOOT_ADDR   = 0x52100000
MEAN_WEIGHTS_VA = 0x52960000
HEAD_WEIGHTS_VA = 0x52a057c0
TENSOR_IN_VA    = 0x52b00000
HEATMAP_OUT_VA  = 0x52b09a00
TENSOR_MSG_VA   = 0x52c00000
RESP_BUF_VA     = 0x52c00040
DSP_STATUS_VA   = 0x52c00100
DSP_DESC_VA     = 0x52c00200

# Mock objects in 0x60000000 scratch space
MOCK_FACTORY_PTR = 0x600ff000
MOCK_SVC_PTR     = 0x60100000
MOCK_SLOTS_PTR   = 0x60101000
MOCK_FLUSH_PTR   = 0x60102000
MOCK_CACHE_MGR   = 0x60103000
MOCK_ORIENT_SVC  = 0x60104000
MOCK_RGB_PTR     = 0x60200000
MOCK_WORK_PTR    = 0x60210000
MOCK_OUT_PTR     = 0x60220000
MOCK_HDR_PTR     = 0x60221000

STACK_TOP = 0x7e100000
SENTINEL  = 0x7e000010

LOAD_DSP_FIXES = {
    0x5398f740: 0xe3453210,
    0x53990464: 0xe3453210,
    0x53990540: 0xe345024e,
    0x5399057c: 0xe345024f,
    0x539904a4: 0xe353000f,
    0x53990530: 0xe24b1040,
    0x53990534: 0xe1a00000,
    0x53990574: 0xe24b1040,
    0x53990580: 0xe1a00000,
    0x5434177c: 0x445c3a43,
    0x5434178c: 0x445c3a43,
    0x5434179c: 0x445c3a43,
    0x543cf660: 0x52100000,
    0x543cf6ac: 0x00f00000,
    0x543cf6b0: 0x51200000,
}

SUBJ_OK = 0
SUBJ_BLANK = 4


class DspHarness:
    def __init__(self, rtos_bytes: bytes, manifest: dict, keep_build: dict):
        self.rtos = rtos_bytes
        self.manifest = manifest
        self.module_at = manifest['installed']['module']
        self.model_at = manifest['installed']['model']
        self.model_bytes = manifest['installed']['modelBytes']

        # Resolve subj_run and subj_check offsets from gen.py build.json
        m0 = keep_build['maps'][0]
        origin = m0['origin']
        syms = m0['symbols']
        self.subj_run_va = self.module_at + (syms['subj_run'] - origin)
        self.subj_check_va = self.module_at + (syms['subj_check'] - origin)

        mu = self.mu = Uc(UC_ARCH_ARM, UC_MODE_ARM)
        # Map DSP DRAM (0x52000000 .. 0x53000000)
        mu.mem_map(0x52000000, 0x01000000)
        # Map RTOS
        rtos_size = (len(rtos_bytes) + 0xfffff) & ~0xfffff
        mu.mem_map(RTOS_BASE, rtos_size)
        mu.mem_write(RTOS_BASE, rtos_bytes)
        # Map RAM / BSS (0x55000000 .. 0x56000000)
        mu.mem_map(0x55000000, 0x01000000)
        # Map scratch & stack
        mu.mem_map(0x60000000, 0x01000000)
        mu.mem_map(0x7e000000, 0x00200000)
        mu.mem_write(SENTINEL, struct.pack('<I', 0xe320f000))

        # Enable VFP access in CPACR just in case (our module has 0 VFP insns)
        mu.reg_write(UC_ARM_REG_C1_C0_2, mu.reg_read(UC_ARM_REG_C1_C0_2) | (0xf << 20))
        mu.reg_write(UC_ARM_REG_FPEXC, 0x40000000)

        self.reset_mock_state()

        self.hooks_map = {
            V121_GET_DSP_SVC: self._on_get_dsp_svc,
            V121_CREATE_DSP_SVC: self._on_create_dsp_svc,
            V121_LOAD_DSP: self._on_load_dsp,
            V121_START_DSP: self._on_start_dsp,
            V121_SEND_MSG: self._on_send_msg,
            V121_WAIT_MSG: self._on_wait_msg,
            V121_STOP_DSP: self._on_stop_dsp,
            V121_OS_EF_WAIT: self._on_ef_wait,
            V121_OS_EF_CLEAR: self._on_ef_clear,
            V121_GET_CACHE_MGR: self._on_get_cache_mgr,
            V121_INVAL_DCACHE: self._on_inval_dcache,
            V121_FLUSH_DCACHE: self._on_flush_dcache,
        }
        for addr in self.hooks_map:
            mu.hook_add(UC_HOOK_CODE, self._dispatch_mock, begin=addr, end=addr + 4)

        def on_unmapped(uc, access, addr, size, val, user):
            pc = uc.reg_read(UC_ARM_REG_PC)
            lr = uc.reg_read(UC_ARM_REG_LR)
            print(f'UNMAPPED access={access} addr={addr:#x} size={size} pc={pc:#x} lr={lr:#x}', file=sys.stderr)
            return False

        mu.hook_add(UC_HOOK_MEM_UNMAPPED, on_unmapped)

    def reset_mock_state(self):
        self.svc_created = False
        self.load_dsp_ok = True
        self.simulate_timeout = False
        self.ef_pending = False
        self.reply_ready = False
        self.synthetic_heatmap = None  # bytes of len 0x5400
        self.log = []
        self.captured_tensor = None
        self.captured_msg = None

        # Clear DSP status & buffers
        self.mu.mem_write(DSP_STATUS_VA, bytes(0x100))
        self.mu.mem_write(HEATMAP_OUT_VA, bytes(0x5400))
        self.mu.mem_write(TENSOR_IN_VA, bytes(0x3000))
        self.mu.mem_write(MOCK_FACTORY_PTR, bytes(0x20))
        self.mu.mem_write(MOCK_SLOTS_PTR, bytes(6 * 0x2c))
        self.mu.mem_write(MOCK_SVC_PTR, bytes(0x80))
        self.mu.mem_write(MOCK_FLUSH_PTR, bytes(0x20))
        # Wire svc->slots (+0x54) and svc->flush_desc (+0x58)
        self.w32(MOCK_SVC_PTR + 0x54, MOCK_SLOTS_PTR)
        self.w32(MOCK_SVC_PTR + 0x58, MOCK_FLUSH_PTR)
        if self.svc_created:
            self.w32(MOCK_FACTORY_PTR + 4, MOCK_SVC_PTR)
        # Wire orientation service (default landscape = 0)
        self.set_orientation(0)

    def set_orientation(self, orient: int):
        obj_ptr = MOCK_ORIENT_SVC + 0x1000
        buf_ptr = MOCK_ORIENT_SVC + 0x2000
        self.w32(V121_ORIENT_GUARD, 1)
        self.w32(V121_ORIENT_SVC_PTR, MOCK_ORIENT_SVC)
        self.w32(MOCK_ORIENT_SVC + 0x518, obj_ptr)
        self.w32(obj_ptr, buf_ptr)
        self.mu.mem_write(buf_ptr + V121_ORIENT_LIVE_OFF, bytes([orient & 0xff]))

    def w32(self, a: int, v: int):
        self.mu.mem_write(a, struct.pack('<I', v & 0xffffffff))

    def r32(self, a: int) -> int:
        return struct.unpack('<I', bytes(self.mu.mem_read(a, 4)))[0]

    def _ret(self, uc, val: int):
        uc.reg_write(UC_ARM_REG_R0, val & 0xffffffff)
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def _dispatch_mock(self, uc, addr, size, user):
        fn = self.hooks_map.get(addr)
        if fn:
            fn(uc)

    def _on_get_dsp_svc(self, uc):
        self.log.append(('GetInstance', self.svc_created))
        if self.svc_created:
            self.w32(MOCK_FACTORY_PTR + 4, MOCK_SVC_PTR)
        self._ret(uc, MOCK_FACTORY_PTR)

    def _on_create_dsp_svc(self, uc):
        self.svc_created = True
        self.w32(MOCK_FACTORY_PTR + 4, MOCK_SVC_PTR)
        self.log.append(('CreateDspService',))
        self._ret(uc, MOCK_SVC_PTR)

    def _on_load_dsp(self, uc):
        svc = uc.reg_read(UC_ARM_REG_R0)
        drive = uc.reg_read(UC_ARM_REG_R1)
        self.log.append(('LoadDsp', svc, chr(drive & 0xff)))
        if self.load_dsp_ok:
            self.w32(MOCK_SVC_PTR + 4, self.r32(MOCK_SVC_PTR + 4) | 2)
        self._ret(uc, 1 if self.load_dsp_ok else 0)

    def _on_start_dsp(self, uc):
        svc = uc.reg_read(UC_ARM_REG_R0)
        boot = uc.reg_read(UC_ARM_REG_R1)
        self.log.append(('StartDsp', svc, hex(boot)))
        self.w32(MOCK_SVC_PTR + 4, self.r32(MOCK_SVC_PTR + 4) | 4)
        self._ret(uc, 0)

    def _on_send_msg(self, uc):
        svc = uc.reg_read(UC_ARM_REG_R0)
        seq_ptr = uc.reg_read(UC_ARM_REG_R1)
        msg_id = uc.reg_read(UC_ARM_REG_R2)
        timeout = uc.reg_read(UC_ARM_REG_R3)
        sp = uc.reg_read(UC_ARM_REG_SP)
        msg_ptr = self.r32(sp)
        self.last_seq = 2
        self.mu.mem_write(seq_ptr, struct.pack('<H', self.last_seq))
        self.log.append(('SendMessage', msg_id, timeout, hex(msg_ptr)))
        self.captured_msg = struct.unpack('<10I', bytes(self.mu.mem_read(msg_ptr, 40)))
        self.captured_tensor = bytes(self.mu.mem_read(TENSOR_IN_VA, 0x2a00))
        if not self.simulate_timeout:
            # Stage 1: trigger 0x1f cache flush event flag
            self.ef_pending = True
            self.w32(MOCK_FLUSH_PTR + 4, HEATMAP_OUT_VA)
            self.w32(MOCK_FLUSH_PTR + 8, 0x5400)
        self._ret(uc, 0)

    def _on_ef_wait(self, uc):
        # OsEventFlag::Wait(ef, pattern, out_flgptn, timeout) -> non-zero if set
        out_ptr = uc.reg_read(UC_ARM_REG_R2)
        if self.ef_pending:
            self.w32(out_ptr, 0x10000)
            self._ret(uc, 1)
        else:
            self.w32(out_ptr, 0)
            self._ret(uc, 0)

    def _on_ef_clear(self, uc):
        self.log.append(('OsEventFlag::Clear', hex(uc.reg_read(UC_ARM_REG_R1))))
        self.ef_pending = False
        # After 0x1f cache flush is acknowledged, write heatmap and mark reply slot ready
        if self.synthetic_heatmap is not None:
            self.mu.mem_write(HEATMAP_OUT_VA, self.synthetic_heatmap)
        # slot[0] byte 0 = ready (1), uint16 at +2 = seq
        self.mu.mem_write(MOCK_SLOTS_PTR, struct.pack('<BBH', 1, 0, self.last_seq))
        self.reply_ready = True
        self._ret(uc, 0)

    def _on_wait_msg(self, uc):
        seq = uc.reg_read(UC_ARM_REG_R1)
        timeout = uc.reg_read(UC_ARM_REG_R2)
        self.log.append(('WaitMessage', seq, timeout))
        self.mu.mem_write(MOCK_SLOTS_PTR, bytes(4))
        self._ret(uc, 0)

    def _on_stop_dsp(self, uc):
        self.log.append(('StopDsp', uc.reg_read(UC_ARM_REG_R1)))
        self.w32(MOCK_SVC_PTR + 4, self.r32(MOCK_SVC_PTR + 4) & ~4)
        self._ret(uc, 0)

    def _on_get_cache_mgr(self, uc):
        self._ret(uc, MOCK_CACHE_MGR)

    def _on_inval_dcache(self, uc):
        addr = uc.reg_read(UC_ARM_REG_R1)
        length = uc.reg_read(UC_ARM_REG_R2)
        self.log.append(('InvalidateDCache', hex(addr), hex(length)))
        self._ret(uc, 0)

    def _on_flush_dcache(self, uc):
        addr = uc.reg_read(UC_ARM_REG_R1)
        length = uc.reg_read(UC_ARM_REG_R2)
        self.log.append(('FlushDCache', hex(addr), hex(length)))
        self._ret(uc, 0)

    def call(self, fn_va: int, *args, max_insns: int = 50_000_000) -> int:
        mu = self.mu
        regs = [UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3]
        for r, v in zip(regs, args[:4]):
            mu.reg_write(r, v & 0xffffffff)
        sp = STACK_TOP - 0x40
        extra = list(args[4:])
        sp -= 4 * len(extra)
        for i, v in enumerate(extra):
            mu.mem_write(sp + 4 * i, struct.pack('<I', v & 0xffffffff))
        mu.reg_write(UC_ARM_REG_SP, sp)
        mu.reg_write(UC_ARM_REG_LR, SENTINEL)
        mu.emu_start(fn_va, SENTINEL, count=max_insns)
        return mu.reg_read(UC_ARM_REG_R0)

    def run_subj(self, rgb_96x64: bytes) -> tuple[int, dict]:
        assert len(rgb_96x64) == 96 * 64 * 3
        self.mu.mem_write(MOCK_RGB_PTR, rgb_96x64)
        self.mu.mem_write(MOCK_OUT_PTR, bytes(44))
        rc = self.call(
            self.subj_run_va,
            MOCK_RGB_PTR,
            self.model_at,
            self.model_bytes,
            MOCK_WORK_PTR,
            0x20000,
            MOCK_OUT_PTR,
        )
        raw = bytes(self.mu.mem_read(MOCK_OUT_PTR, 44))
        vals = struct.unpack('<7I3iI', raw)
        res = {
            'grid_w': vals[0], 'grid_h': vals[1], 'best_index': vals[2],
            'x0_q16': vals[3], 'y0_q16': vals[4], 'x1_q16': vals[5], 'y1_q16': vals[6],
            'best_score': vals[7], 'center_score': vals[8], 'second_score': vals[9],
            'luma_variance': vals[10],
        }
        return rc, res


def make_synthetic_heatmap(peaks: list[tuple[int, int, int, int]]) -> bytes:
    """Build a 56x56x3 int16 Q10 heatmap (stride 64, plane size 0x1c00, total 0x5400).
    peaks: list of (ch, col, row, logit_q10). Background ch0 defaults to +2048 (+2.0), ch1/ch2 default to -2048.
    """
    buf = bytearray(0x5400)
    for y in range(56):
        for x in range(56):
            idx = y * 64 + x
            struct.pack_into('<h', buf, 0x0000 + idx * 2, 2048)
            struct.pack_into('<h', buf, 0x1c00 + idx * 2, -2048)
            struct.pack_into('<h', buf, 0x3800 + idx * 2, -2048)
    for ch, cx, cy, peak_val in peaks:
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                x, y = cx + dx, cy + dy
                if 0 <= x < 56 and 0 <= y < 56:
                    dist2 = dx * dx + dy * dy
                    val = peak_val - dist2 * 256
                    idx = y * 64 + x
                    struct.pack_into('<h', buf, ch * 0x1c00 + idx * 2, max(-32768, min(32767, val)))
                    struct.pack_into('<h', buf, 0x0000 + idx * 2, -1024)
    return bytes(buf)


def make_textured_rgb() -> bytes:
    """96x64 RGB image with strong R/G/B spatial variation (high luma variance)."""
    buf = bytearray(96 * 64 * 3)
    for y in range(64):
        for x in range(96):
            r = 220 if x < 48 else 40
            g = 200 if y < 32 else 30
            b = 180 if ((x // 8 + y // 8) % 2 == 0) else 20
            off = (y * 96 + x) * 3
            buf[off] = r
            buf[off + 1] = g
            buf[off + 2] = b
    return bytes(buf)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--build-dir', type=Path, default=Path('/home/syz/dev/gr4-workspace/out/v121-dsp-mvp'))
    ap.add_argument('--keep-dir', type=Path, default=Path('/home/syz/dev/gr4-workspace/out/dsp-gen-keep'))
    args = ap.parse_args()

    rtos_bytes = (args.build_dir / 'patched-RTOS.bin').read_bytes()
    manifest = json.loads((args.build_dir / 'manifest.json').read_text())
    keep_build = json.loads((args.keep_dir / 'build.json').read_text())

    # Test 1: Verify all 5 v1.21 LoadDsp ROM bugfix words in patched-RTOS.bin
    for va, expected in LOAD_DSP_FIXES.items():
        actual = struct.unpack_from('<I', rtos_bytes, va - RTOS_BASE)[0]
        assert actual == expected, f'LoadDsp fix mismatch at {va:#x}: got {actual:#x}, want {expected:#x}'
    print('[PASS] Test 1: All 15 GR IV v1.21 DSP ROM/Pool/String patch words verified in patched-RTOS.bin')

    h = DspHarness(rtos_bytes, manifest, keep_build)

    # Test 2: subj_check passes on embedded model
    rc = h.call(h.subj_check_va, h.model_at, h.model_bytes, MOCK_HDR_PTR)
    assert rc == SUBJ_OK, f'subj_check failed with rc={rc}'
    print('[PASS] Test 2: subj_check() passed on embedded GRMod model header')

    # Test 3: Full DSP lifecycle + 96x64 -> 56x38 RGB Letterbox + Ch1 Head priority over Ch2 Body
    h.reset_mock_state()
    h.synthetic_heatmap = make_synthetic_heatmap([
        (2, 12, 34, 4200),  # Strong Ch2 body on left-lower
        (1, 40, 20, 3800),  # Valid Ch1 head on right-upper (must win!)
    ])
    rgb = make_textured_rgb()
    rc, res = h.run_subj(rgb)
    assert rc == SUBJ_OK, f'Test 3 subj_run failed: rc={rc}'

    # Check lifecycle order
    ops = [entry[0] for entry in h.log]
    assert 'CreateDspService' in ops, f'CreateDspService not called: {ops}'
    assert ('LoadDsp', MOCK_SVC_PTR, 'C') in h.log, f'LoadDsp mismatch: {h.log}'
    assert ('StartDsp', MOCK_SVC_PTR, hex(DSP_BOOT_ADDR)) in h.log
    assert ('SendMessage', 4, 100, hex(TENSOR_MSG_VA)) in h.log
    assert ('OsEventFlag::Clear', '0x10000') in h.log
    assert ('FlushDCache', hex(TENSOR_IN_VA), '0xee00') in h.log
    assert ('InvalidateDCache', hex(HEATMAP_OUT_VA), '0x5400') in h.log
    assert ('WaitMessage', 2, 0) in h.log
    assert ('StopDsp', 100) in h.log

    # Check DspCommandParameter msg[0..9]
    assert h.captured_msg == (
        DSP_DESC_VA, 0, TENSOR_IN_VA, HEAD_WEIGHTS_VA, MEAN_WEIGHTS_VA,
        0x00080808, 0x0c0c0c0a, 0x0c0c0c0c, 0, 0
    ), f'DspCommandParameter mismatch: {[hex(x) for x in h.captured_msg]}'

    # Check 728-byte K3_DESC copied to DSP_DESC_VA
    desc_bytes = bytes(h.mu.mem_read(DSP_DESC_VA, 728))
    assert b'19DeepLearningService' in desc_bytes, 'K3_DESC missing 19DeepLearningService signature'

    # Check Letterbox top 9 & bottom 9 black bars + R/G/B plane ordering in 0x52b00000
    t = h.captured_tensor
    for plane in range(3):
        base = plane * 0x0e00
        for row in list(range(0, 9)) + list(range(47, 56)):
            row_bytes = t[base + row * 64 : base + row * 64 + 56]
            assert all(b == 0 for b in row_bytes), f'Non-zero letterbox bar plane={plane} row={row}'
    # Sample top-left active pixel (row=10, col=5): in rgb x<48 -> R=220, y<32 -> G=200
    r_tl = t[0x0000 + 10 * 64 + 5]
    g_tl = t[0x0e00 + 10 * 64 + 5]
    r_br = t[0x0000 + 42 * 64 + 50]
    g_br = t[0x0e00 + 42 * 64 + 50]
    assert r_tl >= 200 and g_tl >= 180, f'RGB TL mismatch: R={r_tl}, G={g_tl}'
    assert r_br <= 50 and g_br <= 50, f'RGB BR mismatch: R={r_br}, G={g_br}'

    # Check Ch1 head peak at (col=40, row=20) won over Ch2 body at (12, 34)
    cx_norm = (res['x0_q16'] + res['x1_q16']) / (2.0 * 65536.0)
    cy_norm = (res['y0_q16'] + res['y1_q16']) / (2.0 * 65536.0)
    assert 0.65 <= cx_norm <= 0.80, f'Expected Ch1 head X~0.72, got {cx_norm:.3f} (res={res})'
    assert 0.22 <= cy_norm <= 0.38, f'Expected Ch1 head Y~0.30, got {cy_norm:.3f} (res={res})'
    assert res['best_score'] > 0
    print(f'[PASS] Test 3: Full DSP lifecycle, 0x1f flush, RGB letterbox & Ch1 head priority verified (cx={cx_norm:.3f}, cy={cy_norm:.3f}, score={res["best_score"]})')

    # Test 4: Ch2 Body fallback when no Ch1 head is present
    h.mu.mem_write(0x52c00600, b'\x00' * 16)
    h.reset_mock_state()
    h.svc_created = True
    h.synthetic_heatmap = make_synthetic_heatmap([(2, 12, 34, 4200)])
    rc, res = h.run_subj(rgb)
    assert rc == SUBJ_OK, f'Test 4 failed: rc={rc}'
    cx_norm = (res['x0_q16'] + res['x1_q16']) / (2.0 * 65536.0)
    cy_norm = (res['y0_q16'] + res['y1_q16']) / (2.0 * 65536.0)
    assert 0.15 <= cx_norm <= 0.30, f'Expected Ch2 body X~0.22, got {cx_norm:.3f}'
    assert 0.58 <= cy_norm <= 0.74, f'Expected Ch2 body Y~0.67, got {cy_norm:.3f}'
    print(f'[PASS] Test 4: Ch2 body fallback verified (cx={cx_norm:.3f}, cy={cy_norm:.3f}, score={res["best_score"]})')

    # Test 5: 4-way gravity orientation (0, 1, 2, 3) maps DSP peak back to landscape coordinates
    # Place peak at DSP (col=44, row=16) under each orientation and verify distinct inverse-mapped centers
    centers = {}
    for orient in (0, 1, 2, 3):
        h.mu.mem_write(0x52c00600, b'\x00' * 16)
        h.reset_mock_state()
        h.svc_created = True
        h.set_orientation(orient)
        h.synthetic_heatmap = make_synthetic_heatmap([(1, 36, 20, 4000)])
        rc, res = h.run_subj(rgb)
        assert rc == SUBJ_OK, f'Orient {orient} failed: rc={rc}'
        cx = (res['x0_q16'] + res['x1_q16']) / (2.0 * 65536.0)
        cy = (res['y0_q16'] + res['y1_q16']) / (2.0 * 65536.0)
        centers[orient] = (round(cx, 3), round(cy, 3))
    # Verify 180-deg flip is symmetric: cx(2) ~= 1 - cx(0), cy(2) ~= 1 - cy(0)
    assert abs((centers[0][0] + centers[2][0]) - 1.0) < 0.06, f'180-deg X mismatch: {centers}'
    assert abs((centers[0][1] + centers[2][1]) - 1.0) < 0.06, f'180-deg Y mismatch: {centers}'
    # Verify 90-deg and 270-deg are also opposite each other
    assert abs((centers[1][0] + centers[3][0]) - 1.0) < 0.06, f'90/270 X mismatch: {centers}'
    assert abs((centers[1][1] + centers[3][1]) - 1.0) < 0.06, f'90/270 Y mismatch: {centers}'
    print(f'[PASS] Test 5: 4-way gravity orientation verified: {centers}')

    # Test 6: Empty scene (no peak above threshold) returns SUBJ_BLANK
    h.mu.mem_write(0x52c00600, b'\x00' * 16)
    h.reset_mock_state()
    h.svc_created = True
    h.synthetic_heatmap = make_synthetic_heatmap([])
    rc, res = h.run_subj(rgb)
    assert rc == SUBJ_BLANK, f'Expected SUBJ_BLANK on empty scene, got {rc}'
    print('[PASS] Test 6: Empty scene returns SUBJ_BLANK cleanly')

    # Test 7: Graceful fallback on LoadDsp failure & DSP timeout
    h.reset_mock_state()
    h.load_dsp_ok = False
    rc, _ = h.run_subj(rgb)
    assert rc == SUBJ_BLANK, f'Expected SUBJ_BLANK on LoadDsp failure, got {rc}'
    assert not any(e[0] == 'StartDsp' for e in h.log), 'StartDsp should not be called when LoadDsp fails'

    h.reset_mock_state()
    h.svc_created = True
    h.simulate_timeout = True
    rc, _ = h.run_subj(rgb)
    assert rc == SUBJ_BLANK, f'Expected SUBJ_BLANK on DSP timeout, got {rc}'
    assert ('StopDsp', 100) in h.log, 'StopDsp(100) must still be called on timeout'
    print('[PASS] Test 7: Graceful fallback on LoadDsp failure and DSP timeout verified')

    # Test 8: Compact GRDSPDMP v2 (5,884 B, fits JPEG 0x7800 MakerNote) bit-exact roundtrip
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'metadata'))
    import read_dsp_dump as rdd
    h.reset_mock_state()
    h.svc_created = True
    h.set_orientation(0)
    h.synthetic_heatmap = make_synthetic_heatmap([(1, 40, 20, 4000), (2, 12, 34, 4000)])
    rc, res = h.run_subj(rgb)
    assert rc == SUBJ_OK
    blob = bytes(h.mu.mem_read(0x52c10000, rdd.V2_DUMP_BYTES))
    parsed = rdd.parse_dump(blob)
    replayed = rdd.replay_k3_scan(parsed['o1'], parsed['o2'])
    assert parsed['version'] == 2 and len(blob) == 5884
    assert replayed['detected'] is True and replayed['tier'] == 1
    assert replayed['score'] == res['best_score']
    assert replayed['box_q16'] == [res['x0_q16'], res['y0_q16'], res['x1_q16'], res['y1_q16']]
    print(f"[PASS] Test 8: GRDSPDMP v2 ({len(blob)} B) bit-exact C<->Python roundtrip verified (best1_raw={parsed['best1_other_raw']}, best2_raw={parsed['best2_other_raw']})")

    print('\nALL 8 UNICORN END-TO-END TESTS PASSED!')


if __name__ == '__main__':
    main()
