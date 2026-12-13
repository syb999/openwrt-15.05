#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MT7621 TTL 刷 U-Boot 工具 (GUI)

图形界面，用 TTL 串口把 u-boot 镜像写进 MT7621 板子的 NAND。
适用于原厂固件还在、u-boot 还能进控制台的机器。

安全设计（都是踩过坑总结的）：
  * 每条 u-boot 命令先回显校验，确认串口没吞字符再回车
      —— 曾因为 `nand write 0x84000000 0x280000 ...` 被吞成 `... 0 ...`
         把镜像写到 offset 0、盖掉 SPL，整台板子变砖
  * NAND 必须先擦后写（同一区域写两遍会把 ECC 位 AND 坏）
  * 写完读回校验 uImage 魔数 27 05 19 56，校验不过不提示成功
  * 默认只写 0x20000 起的 u-boot 部分，**不动 0x0 的原厂 SPL**
      —— 自编 SPL 的 DDR 参数和原厂不同，换掉必砖

用法：
  python3 ttl_flash_uboot.py
"""

import os
import queue
import struct
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import serial
from serial.tools import list_ports

BAUD = 115200   # 这块板只有 115200，不给选项

# ---------------------------------------------------------------- xmodem

def crc16(data):
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xffff if crc & 0x8000 else (crc << 1) & 0xffff
    return crc


def xmodem_packet(seq, payload, size):
    pad = payload + b'\x1a' * (size - len(payload))
    hdr = (b'\x01' if size == 128 else b'\x02') + bytes([seq & 0xff, 0xff - (seq & 0xff)])
    return hdr + pad + struct.pack('>H', crc16(pad))


class Flasher:
    """串口 + u-boot 控制台 + xmodem 发送"""

    LOAD_ADDR = 0x84000000

    def __init__(self, port, baud, log):
        self.port = port
        self.baud = baud
        self.log = log            # callable(str)
        self.ser = None
        self.lock = threading.Lock()

    # ---------------- low level
    def open(self):
        self.ser = serial.Serial(self.port, self.baud, timeout=0.05)
        self.ser.reset_input_buffer()

    def close(self):
        try:
            if self.ser:
                self.ser.close()
        except Exception:
            pass
        self.ser = None

    def read_for(self, sec):
        buf = b''
        t0 = time.time()
        while time.time() - t0 < sec:
            try:
                d = self.ser.read(4096)
            except Exception:
                time.sleep(0.1)
                continue
            if d:
                buf += d
        return buf

    def drain(self):
        try:
            self.ser.reset_input_buffer()
        except Exception:
            pass

    def send_line(self, cmd, tries=5):
        """逐字符发命令，回显一致才回车"""
        for _ in range(tries):
            self.ser.write(b'\x15')
            self.ser.flush()
            time.sleep(0.08)
            self.drain()
            for ch in cmd:
                self.ser.write(ch.encode())
                self.ser.flush()
                time.sleep(0.03)
            time.sleep(0.35)
            echo = self.ser.read(4096).decode('utf-8', 'replace')
            lines = [l.strip() for l in echo.replace('\r', '').split('\n') if l.strip()]
            got = lines[-1] if lines else ''
            if got == cmd:
                self.ser.write(b'\r')
                self.ser.flush()
                return True
            self.log("  [重发] 回显不符: %r" % got)
            time.sleep(0.2)
        return False

    def run_cmd(self, cmd, wait=1.0, quiet=False):
        if not quiet:
            self.log("$ " + cmd)
        if not self.send_line(cmd):
            raise RuntimeError("串口命令回显校验失败: " + cmd)
        out = self.read_for(wait)
        if out:
            self.log(out.decode('utf-8', 'replace').replace('\r', ''))
        return out.decode('utf-8', 'replace')

    # ---------------- u-boot
    def at_prompt(self):
        self.drain()
        self.ser.write(b'\r')
        self.ser.flush()
        out = self.read_for(0.8)
        return b'=> ' in out, out

    def wait_for_boot_and_stop(self, timeout=120, stop_key=b'st'):
        """等 u-boot 启动并停住；遇到 boot menu 自动选 0 (console)"""
        self.log("等待 U-Boot 启动（现在给板子上电）...")
        buf = b''
        t0 = time.time()
        sent = False
        menu_sent = False
        while time.time() - t0 < timeout:
            try:
                d = self.ser.read(4096)
            except Exception:
                time.sleep(0.1)
                continue
            if not d:
                continue
            buf += d
            text = d.decode('utf-8', 'replace')
            self.log(text.replace('\r', ''), newline=False)
            if not sent and (b'autoboot' in buf or b'Boot Menu' in buf or b'bootmenu' in buf):
                time.sleep(0.2)
                self.ser.write(stop_key)      # 不跟 \r：多余的 CR 会在 boot menu 里当成回车
                self.ser.flush()
                sent = True
                self.log(">> 已发送打断键 %r" % stop_key.decode())
            if b'Boot Menu' in buf and not menu_sent:
                time.sleep(0.4)
                self.ser.write(b'0')
                self.ser.flush()
                time.sleep(0.2)
                self.ser.write(b'\r')
                self.ser.flush()
                menu_sent = True
                self.log(">> boot menu 里已选择 0 (U-Boot console)")
            if b'=> ' in buf[-40:]:
                self.log(">> 已进入 U-Boot 控制台 =>")
                return True
        return False

    def xmodem_send(self, data, progress=None):
        """假设已经 loadx 就绪（收到 'C'）；1K 块被拒时自动退回 128 字节块"""
        total = len(data)
        off = 0
        seq = 1
        size = 1024
        # 先试 1K：失败两次就换 128
        for attempt in range(2):
            self.ser.write(xmodem_packet(seq, data[:size], size))
            self.ser.flush()
            ack = False
            for _ in range(6):
                r = self.ser.read(1)
                if r == b'\x06':
                    ack = True
                    break
                time.sleep(0.1)
            if ack:
                self.log(">> 1K 块传输")
                off = size
                seq = 2
                break
            if attempt == 1:
                size = 128
                self.log(">> 1K 块被拒，改用 128 字节块")
                self.ser.write(xmodem_packet(1, data[:128], 128))
                self.ser.flush()
                for _ in range(10):
                    if self.ser.read(1) == b'\x06':
                        ack = True
                        break
                    time.sleep(0.1)
                if not ack:
                    raise RuntimeError("128 字节块也被拒，u-boot 没在收数据")
                off = 128
                seq = 2
                break
        t0 = time.time()
        while off < total:
            payload = data[off:off + size]
            self.ser.write(xmodem_packet(seq, payload, size))
            self.ser.flush()
            ok = False
            for _ in range(15):
                r = self.ser.read(1)
                if r == b'\x06':
                    ok = True
                    break
                if r == b'\x18':
                    raise RuntimeError("接收端取消了传输")
                time.sleep(0.1)
            if not ok:
                raise RuntimeError("xmodem 在偏移 %d 处失败" % off)
            off += len(payload)
            seq = (seq + 1) % 256
            if progress:
                progress(off, total, off / 1024.0 / max(time.time() - t0, 0.001))
        for _ in range(6):
            self.ser.write(b'\x04')
            self.ser.flush()
            if self.ser.read(1) == b'\x06':
                break
            time.sleep(0.2)
        return total

    def flash(self, image, offset, max_size, progress=None):
        data = open(image, 'rb').read()
        if len(data) > max_size:
            raise RuntimeError("镜像 %d 字节超过分区大小 %d 字节" % (len(data), max_size))
        if data[:4] != b'\x27\x05\x19\x56':
            raise RuntimeError("不是 uImage（魔数不对，前 4 字节 %s）" % data[:4].hex())

        ok, _ = self.at_prompt()
        if not ok:
            raise RuntimeError("当前不在 U-Boot 控制台（先点『等 U-Boot 并停住』）")

        # 1. arm xmodem
        self.log("$ loadx 0x%08x" % self.LOAD_ADDR)
        if not self.send_line("loadx 0x%08x" % self.LOAD_ADDR):
            raise RuntimeError("loadx 命令发送失败")
        ready = self.read_for(2.0)
        if b'C' not in ready:
            raise RuntimeError("u-boot 没有进入 xmodem 接收状态")
        self.log(">> xmodem 已就绪，开始传 %d 字节" % len(data))
        self.xmodem_send(data, progress)
        tail = self.read_for(1.0).decode('utf-8', 'replace')
        self.log(tail.replace('\r', ''))

        # 2. 校验 RAM
        ram = self.run_cmd("md.b 0x%08x 8" % self.LOAD_ADDR)
        if '27 05 19 56' not in ram.lower():
            raise RuntimeError("RAM 里的镜像头不对，未写入 flash")

        # 3. 擦 + 写 + 读回
        self.run_cmd("nand erase 0x%x 0x%x" % (offset, max_size), wait=8)
        self.run_cmd("nand write 0x%08x 0x%x 0x%x" % (self.LOAD_ADDR, offset, len(data)), wait=12)
        self.run_cmd("nand read 0x80001000 0x%x 0x40" % offset, wait=1.5)
        back = self.run_cmd("md.b 0x80001000 8", wait=1.5)
        if '27 05 19 56' not in back.lower():
            raise RuntimeError("读回校验失败！flash 里的头不是 uImage，别重启，重刷一遍")
        self.log(">> 读回校验通过 ✔")
        return len(data)


# ---------------------------------------------------------------- GUI

class App:
    def __init__(self, root):
        self.root = root
        root.title("MT7621 TTL 刷 U-Boot 工具")
        root.geometry("820x560")

        self.q = queue.Queue()
        self.fl = None
        self.busy = False

        frm = ttk.Frame(root, padding=8)
        frm.pack(fill='both', expand=True)

        row = ttk.Frame(frm)
        row.pack(fill='x')
        ttk.Label(row, text="串口:").pack(side='left')
        self.cb_port = ttk.Combobox(row, width=26, values=self.list_ports())
        self.cb_port.pack(side='left', padx=4)
        if self.cb_port['values']:
            self.cb_port.current(0)
        ttk.Label(row, text="波特率: 115200（固定，此板只支持这一个）").pack(side='left', padx=(10, 2))
        ttk.Button(row, text="刷新", command=self.refresh_ports).pack(side='left', padx=4)
        self.btn_conn = ttk.Button(row, text="连接", command=self.toggle_connect)
        self.btn_conn.pack(side='left', padx=4)

        row2 = ttk.Frame(frm)
        row2.pack(fill='x', pady=(8, 0))
        ttk.Label(row2, text="u-boot 镜像:").pack(side='left')
        self.e_img = ttk.Entry(row2)
        self.e_img.pack(side='left', fill='x', expand=True, padx=4)
        ttk.Button(row2, text="选择...", command=self.pick_image).pack(side='left')

        row3 = ttk.Frame(frm)
        row3.pack(fill='x', pady=(8, 0))
        ttk.Label(row3, text="写入位置:").pack(side='left')
        self.cb_off = ttk.Combobox(row3, width=34, state='readonly', values=[
            "0x20000  只写 u-boot（保留原厂 SPL，安全）",
            "0x0      整段 u-boot+SPL（危险！SPL 不匹配会砖）"])
        self.cb_off.current(0)
        self.cb_off.pack(side='left', padx=4)

        row4 = ttk.Frame(frm)
        row4.pack(fill='x', pady=(10, 0))
        self.btn_stop = ttk.Button(row4, text="① 等 U-Boot 并停住", command=self.do_stop)
        self.btn_stop.pack(side='left')
        self.btn_flash = ttk.Button(row4, text="② 开始刷入", command=self.do_flash)
        self.btn_flash.pack(side='left', padx=8)
        self.btn_reset = ttk.Button(row4, text="③ 复位板子", command=self.do_reset)
        self.btn_reset.pack(side='left')

        self.pb = ttk.Progressbar(frm, mode='determinate', maximum=100)
        self.pb.pack(fill='x', pady=(10, 4))
        self.lbl = ttk.Label(frm, text="就绪")
        self.lbl.pack(anchor='w')

        self.txt = tk.Text(frm, height=18, wrap='none', bg='#101010', fg='#c8ffc8')
        self.txt.pack(fill='both', expand=True, pady=(6, 0))
        sb = ttk.Scrollbar(self.txt, command=self.txt.yview)
        sb.pack(side='right', fill='y')
        self.txt.config(yscrollcommand=sb.set)

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self.pump)

    def on_close(self):
        try:
            if self.fl:
                self.fl.close()
        except Exception:
            pass
        self.root.destroy()

    # ---------- helpers
    @staticmethod
    def list_ports():
        ports = [p.device for p in list_ports.comports()]
        for extra in ('/dev/ttyCH341USB0', '/dev/ttyUSB0', '/dev/ttyACM0'):
            if os.path.exists(extra) and extra not in ports:
                ports.append(extra)
        return ports

    def refresh_ports(self):
        vals = self.list_ports()
        self.cb_port['values'] = vals
        if vals and not self.cb_port.get():
            self.cb_port.current(0)

    def log(self, s, newline=True):
        self.q.put(('log', s + ('\n' if newline else '')))

    def status(self, s):
        self.q.put(('status', s))

    def progress(self, off, total, kbs):
        self.q.put(('prog', (100.0 * off / total, "%d/%d 字节  %.1f KB/s" % (off, total, kbs))))

    def pump(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == 'log':
                    self.txt.insert('end', val)
                    self.txt.see('end')
                elif kind == 'status':
                    self.lbl.config(text=val)
                elif kind == 'prog':
                    pct, txt = val
                    self.pb['value'] = pct
                    self.lbl.config(text=txt)
        except queue.Empty:
            pass
        self.root.after(100, self.pump)

    # ---------- actions
    def toggle_connect(self):
        if self.fl:
            self.fl.close()
            self.fl = None
            self.btn_conn.config(text="连接")
            self.status("已断开")
            return
        try:
            self.fl = Flasher(self.cb_port.get(), BAUD, self.log)
            self.fl.open()
        except Exception as e:
            self.fl = None
            messagebox.showerror("串口打不开", str(e))
            return
        self.btn_conn.config(text="断开")
        self.status("已连接 " + self.cb_port.get())

    def pick_image(self):
        p = filedialog.askopenfilename(title="选择 u-boot 镜像",
                                       filetypes=[("镜像", "*.bin *.img"), ("全部", "*.*")])
        if p:
            self.e_img.delete(0, 'end')
            self.e_img.insert(0, p)
            try:
                sz = os.path.getsize(p)
                with open(p, 'rb') as f:
                    magic = f.read(4).hex()
                self.log("选中: %s   %d 字节 (0x%x)  魔数 %s" %
                         (os.path.basename(p), sz, sz, magic))
                if magic != '27051956':
                    self.log("!! 警告: 文件头不是 uImage 魔数 27 05 19 56")
            except Exception as e:
                self.log("读文件失败: %s" % e)

    def _need_conn(self):
        if not self.fl:
            messagebox.showwarning("未连接", "先点『连接』打开串口")
            return False
        return True

    def do_stop(self):
        if not self._need_conn() or self.busy:
            return
        self.busy = True

        def work():
            try:
                ok, _ = self.fl.at_prompt()
                if ok:
                    self.log(">> 已经在 U-Boot 控制台")
                    self.status("在控制台")
                else:
                    if self.fl.wait_for_boot_and_stop():
                        self.status("已停住，可以刷了")
                    else:
                        self.log("!! 没等到 U-Boot，确认 TTL 接线/波特率/上电")
            finally:
                self.busy = False
        threading.Thread(target=work, daemon=True).start()

    def do_flash(self):
        if not self._need_conn() or self.busy:
            return
        img = self.e_img.get().strip()
        if not img or not os.path.exists(img):
            messagebox.showwarning("没有镜像", "先选一个 u-boot 镜像文件")
            return
        offset = 0x20000 if self.cb_off.current() == 0 else 0x0
        max_size = (0x80000 - 0x20000) if offset else 0x80000

        if offset == 0x0:
            if not messagebox.askyesno("危险操作",
                                       "整段写 0x0-0x80000 会覆盖原厂 SPL。\n"
                                       "自编 SPL 的 DDR 参数和原厂不同时，板子会直接砖"
                                       "（连串口都不出）。\n\n确定继续？"):
                return

        if not messagebox.askyesno("确认刷入",
                                   "镜像: %s\n写入 offset: 0x%x\n分区大小: 0x%x\n\n开始？"
                                   % (os.path.basename(img), offset, max_size)):
            return

        self.busy = True
        self.pb['value'] = 0

        def work():
            try:
                self.status("刷写中...")
                n = self.fl.flash(img, offset, max_size, self.progress)
                self.log(">> 完成：%d 字节已写入 offset 0x%x 并读回校验通过" % (n, offset))
                self.status("完成，可以复位板子")
                self.q.put(('done', True))
            except Exception as e:
                self.log("!! 失败: %s" % e)
                self.status("失败")
                self.q.put(('done', False))
            finally:
                self.busy = False
        threading.Thread(target=work, daemon=True).start()

    def do_reset(self):
        if not self._need_conn() or self.busy:
            return
        if messagebox.askyesno("复位", "发送 reset 重启板子？"):
            try:
                self.fl.run_cmd("reset", wait=0.3)
            except Exception as e:
                self.log("!! %s" % e)


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == '__main__':
    main()
