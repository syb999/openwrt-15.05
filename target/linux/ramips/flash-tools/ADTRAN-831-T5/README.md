# ADTRAN 831-t5 刷 U-Boot 工具包

用 TTL 串口把 u-boot 写进 MT7621 NAND，图形界面，不需要编程器、不需要热风枪。

## 文件

| 文件 | 大小 | 说明 |
|---|---|---|
| `ttl_flash_uboot.py` | 18654 | GUI 工具（Python3 + tkinter + pyserial） |
| `u-boot-lzma-831t5.bin` | 141438 (0x2287E) | **本机编的 u-boot**，写 offset `0x20000`（保留原厂 SPL） |
| `u-boot-full-831t5.bin` | 271914 (0x4262A) | 原厂 SPL(0x20000) + 上面的 u-boot，写 offset `0x0` |

md5：

```
31ee1167b0e51e07a7c1d95d5db0ec2e  u-boot-lzma-831t5.bin
9c041bd8ced431f3e0483b7612e522f9  u-boot-full-831t5.bin
fd09cfe6d6c864a8caf73e1a2b565830  ttl_flash_uboot.py
```

## 这块板的 u-boot 是什么

自编 MTK U-Boot 2018.09（源码 `DragonBluep/uboot-mt7621`），参数：

```
reset 键 GPIO 6（原厂 DT 写的 10 是错的）
状态灯 GPIO 3（白灯）
CPU 880MHz / DDR3-256MiB @1200MT/s / 115200
mtdparts = 512k(u-boot),512k(u-boot-env),1m(factory),256k(res1),256k(mfginfo),-(firmware)
kernel offset = 0x280000
```

* failsafe web UI 里带 **DHCP 服务端**（电脑自动拿 192.168.1.100）
* **ICMP 回显**（ping 192.168.1.1 通）

按住 reset 上电：1~6 秒内松手 → Web 刷机模式（192.168.1.1）；超过 6 秒 → TFTP 下载模式；按一下就放 → 正常启动。

## 用法

```
python3 ttl_flash_uboot.py        # 需要 python3-tk、python3-serial
```

1. `串口` 选 `/dev/ttyCH341USB0`（波特率固定 115200，这块板只有这一个），点 **连接**
2. `u-boot 镜像` 选 `u-boot-lzma-831t5.bin`；`写入位置` 保持默认 `0x20000`
3. 点 **① 等 U-Boot 并停住**，然后给板子上电 —— 脚本自动发打断键、遇到 boot menu 自动按 `0` 进控制台
4. 点 **② 开始刷入** → 传镜像 → 校验 RAM 头 → `nand erase` → `nand write` → **读回校验 `27 05 19 56`**
5. 点 **③ 复位板子**

## 安全设计（都是踩坑换来的）

* **每条 u-boot 命令先回显校验再回车**。实测串口会吞字符，`nand write 0x84000000 0x280000 0xAA0000`
  曾被吞成 `... 0 ...`，镜像写到 offset 0 盖掉 SPL，板子直接砖（连串口都不出）。
* **NAND 先擦后写**，同一区域写两遍会把 ECC 位 AND 坏，读回报 `Unrecoverable ECC error`。
* **写完读回校验** uImage 魔数，不通过不报成功。
* 默认**只写 0x20000**，绝不动 `0x0-0x20000` 的原厂 SPL：
  自编 SPL 的 DDR 参数和原厂不同，实测会卡在 DDR 初始化（串口无输出）→ 砖。
  要写 `0x0` 必须用 `u-boot-full-831t5.bin`，工具会弹危险确认。

## 出不来 u-boot 时的救法

1. 先确认真的是 TTL 没输出而不是波特率：这块板只有 115200
2. u-boot 还在、只是没停住 → 用工具 ① 按钮，注意上电时序
3. 真砖（BROM 起不来）只能 JTAG 或拆 NAND 用编程器写回 `/home/oem/831t5-backup/` 里的原厂 dump
   （`mtd0.bin` → 0x0，`mtd1.bin` → 0x80000，`mtd2.bin` → 0x100000，`nflash.bin` → 0x280000）
