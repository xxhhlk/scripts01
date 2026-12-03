#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Read the battery level of a usmile P20 Pro electric toothbrush over BLE.
读取 usmile P20 Pro 电动牙刷的电量（BLE）。

Unofficial tool. Not affiliated with or endorsed by usmile.
非官方工具，与 usmile 无关联。

Protocol summary / 协议摘要（从官方 App 逆向得到）
--------------------------------------------------
Data channel / 数据通道:
    GATT service 0x1828 / characteristic 0x2ACA (write + notify)
Frame / 帧格式:
    [remaining_chunks(1B)] + protobuf(DataPackage) + [crc(1B)]
    remaining_chunks 为 0 表示最后一包（或唯一一包）。
CRC:
    CRC-16/CCITT (init 0xFFFF, poly 0x1021), low byte appended
    CRC-16/CCITT（初值 0xFFFF，多项式 0x1021），低字节追加在末尾。
Request / 请求:
    DataPackage{command_id=6 GET_DEVICE_INFO,
                get_device_info.info_value[0].info_item=10 BATTERY_PERCENT}
Response / 响应:
    get_device_info.info_value[0].battery_percent (field 11)

Requirements / 依赖
-------------------
    pip install bleak

Usage / 用法
------------
    python usmile_p20pro_battery.py
    python usmile_p20pro_battery.py --address F0:19:01:34:DE:F5
    python usmile_p20pro_battery.py --name-prefix P20

The brush must be powered on, nearby, and Bluetooth must be enabled.
牙刷需开机、在附近，且蓝牙已打开。
P20 Pro units advertise a BLE name like ``P20P-XXXX``, so the default
scan prefix is ``P20P``.
P20 Pro 的 BLE 名称形如 ``P20P-XXXX``，因此默认扫描前缀为 ``P20P``。
"""

import argparse
import asyncio
import ctypes
import gc
import os
import sys
import time
from datetime import datetime

DEFAULT_NAME_PREFIX = "P20P"
DATA_CHAR = "00002aca-0000-1000-8000-00805f9b34fb"
MAX_ATTEMPTS = 3
RETRY_DELAY = 1.5
CONNECT_SETTLE = 2.0

MESSAGES = {
    "en": {
        "missing_bleak": "bleak is required: pip install bleak",
        "start": "Start",
        "finished": "Finished in {seconds:.1f}s",
        "retrying": "Retrying ({attempt}/{total}) after error: {error}",
        "scanning": "Scanning for devices starting with {prefix}...",
        "found": "Found: {name} ({address})",
        "connected": "Connected: {address}",
        "reading": "Reading battery...",
        "battery": "Battery: {battery}%",
        "error": "Error",
        "err_no_device": (
            "no device whose name starts with {prefix!r} was found; "
            "use --address to specify the MAC address"
        ),
        "err_timeout": "no reply from device (is the brush powered on?)",
        "err_crc": "CRC check failed",
        "err_no_battery": "battery level not found in response",
        "hint": "Make sure the toothbrush is on, nearby, and Bluetooth is enabled.",
        "help_description": "Read battery level of a usmile P20 Pro toothbrush over BLE.",
        "help_address": "device MAC address (skips scanning), e.g. F0:19:01:34:DE:F5",
        "help_prefix": "BLE name prefix used when scanning (default: {default})",
        "help_scan_timeout": "scan timeout in seconds (default: {default})",
        "help_reply_timeout": "time to wait for the device reply in seconds (default: {default})",
    },
    "zh": {
        "missing_bleak": "需要 bleak：pip install bleak",
        "start": "开始",
        "finished": "结束，用时 {seconds:.1f}s",
        "retrying": "重试（{attempt}/{total}），错误: {error}",
        "scanning": "正在扫描名称以 {prefix} 开头的设备...",
        "found": "发现设备: {name} ({address})",
        "connected": "已连接: {address}",
        "reading": "正在读取电量...",
        "battery": "电量: {battery}%",
        "error": "错误",
        "err_no_device": "未找到名称以 {prefix!r} 开头的设备；可用 --address 指定 MAC 地址",
        "err_timeout": "设备未回复（牙刷是否已开机？）",
        "err_crc": "CRC 校验失败",
        "err_no_battery": "响应中没有找到电量字段",
        "hint": "请确认牙刷已开机、在附近，且蓝牙已打开。",
        "help_description": "通过 BLE 读取 usmile P20 Pro 电动牙刷电量。",
        "help_address": "设备 MAC 地址（指定后跳过扫描），如 F0:19:01:34:DE:F5",
        "help_prefix": "扫描时使用的 BLE 名称前缀（默认: {default}）",
        "help_scan_timeout": "扫描超时秒数（默认: {default}）",
        "help_reply_timeout": "等待设备回复的秒数（默认: {default}）",
    },
}


def detect_language() -> str:
    """Detect UI language: 'zh' for Chinese, otherwise 'en' / 自动识别中文环境。"""
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(var)
        if value:
            return "zh" if value.lower().startswith("zh") else "en"
    if sys.platform == "win32":
        try:
            # LCID 低 10 位为语言 ID，0x04 表示中文 / primary language id 0x04 is Chinese
            lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            if lcid & 0x3FF == 0x04:
                return "zh"
        except Exception:
            pass
    return "en"


LANG = detect_language()


def tr(key: str, **kwargs) -> str:
    """Translate a runtime message / 运行时文案翻译。"""
    text = MESSAGES.get(LANG, MESSAGES["en"]).get(key) or MESSAGES["en"][key]
    return text.format(**kwargs) if kwargs else text


try:
    from bleak import BleakClient, BleakScanner
except ImportError:
    print(tr("missing_bleak"), file=sys.stderr)
    raise SystemExit(2)


def crc16_low(data: bytes) -> int:
    """CRC-16/CCITT (init 0xFFFF, poly 0x1021), low byte / 取低字节。"""
    crc = 0xFFFF
    for byte in data:
        crc = ((crc >> 8) | (crc << 8)) & 0xFFFF
        crc ^= byte
        crc ^= (crc & 0xFF) >> 4
        crc ^= (crc << 12) & 0xFFFF
        crc ^= (crc & 0xFF) << 5
        crc &= 0xFFFF
    return crc & 0xFF


def read_varint(data: bytes, offset: int) -> tuple[int, int]:
    """Read a protobuf varint / 读取 protobuf varint。"""
    value = 0
    shift = 0
    while True:
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7


def build_battery_query() -> bytes:
    # DataPackage{command_id=6 GET_DEVICE_INFO,
    #             get_device_info{info_value[{info_item=10 BATTERY_PERCENT}]}}
    # 构造查询帧：命令 6（获取设备信息）+ 电量项 10
    payload = bytes.fromhex("08 06 3a 04 12 02 08 0a")
    return bytes([0x00]) + payload + bytes([crc16_low(payload)])


def parse_battery(payload: bytes) -> int | None:
    """Extract battery_percent (field 11) from a DataPackage / 从回包中提取电量。"""
    offset = 0
    while offset < len(payload):
        key, offset = read_varint(payload, offset)
        field, wire_type = key >> 3, key & 7
        if wire_type == 0:
            _, offset = read_varint(payload, offset)
            continue
        if wire_type != 2:
            return None
        length, offset = read_varint(payload, offset)
        value = payload[offset:offset + length]
        offset += length
        if field != 7:  # get_device_info
            continue
        nested = 0
        while nested < len(value):
            key2, nested = read_varint(value, nested)
            field2, wire2 = key2 >> 3, key2 & 7
            if wire2 == 0:
                _, nested = read_varint(value, nested)
                continue
            if wire2 != 2:
                return None
            length2, nested = read_varint(value, nested)
            item = value[nested:nested + length2]
            nested += length2
            info_item = None
            battery = None
            pos = 0
            while pos < len(item):
                key3, pos = read_varint(item, pos)
                field3, wire3 = key3 >> 3, key3 & 7
                if wire3 == 0:
                    value3, pos = read_varint(item, pos)
                    if field3 == 1:
                        info_item = value3
                    elif field3 == 11:
                        battery = value3
                elif wire3 == 2:
                    length3, pos = read_varint(item, pos)
                    pos += length3
                else:
                    break
            if info_item == 10 and battery is not None:
                return battery
    return None


async def read_battery(address: str, reply_timeout: float) -> int:
    """Connect, send the query and wait for the reply / 连接、发送查询并等待回包。"""
    done = asyncio.Event()
    buffer = bytearray()
    result: dict = {}

    def on_notify(_sender, data: bytes) -> None:
        chunk = bytes(data)
        if not chunk:
            return
        # 首字节为剩余分片数，0 表示最后一包 / first byte: remaining chunks, 0 = last
        remaining = chunk[0]
        buffer.extend(chunk[1:])
        if remaining != 0:
            return
        frame = bytes(buffer)
        buffer.clear()
        if len(frame) < 2:
            return
        payload, crc = frame[:-1], frame[-1]
        if crc16_low(payload) != crc:
            result["error"] = tr("err_crc")
        else:
            result["battery"] = parse_battery(payload)
        done.set()

    async with BleakClient(address, timeout=20) as client:
        print(tr("connected", address=address), flush=True)
        # 连接后稍等再订阅，Windows/固件需要时间准备好 GATT 操作，否则偶发 Operation aborted
        # Wait briefly before subscribing; Windows/firmware may abort GATT ops if too early.
        await asyncio.sleep(CONNECT_SETTLE)
        await client.start_notify(DATA_CHAR, on_notify)
        await asyncio.sleep(0.5)
        print(tr("reading"), flush=True)
        # 写请求用 write-without-response / use write-without-response
        await client.write_gatt_char(DATA_CHAR, build_battery_query(), response=False)
        try:
            await asyncio.wait_for(done.wait(), timeout=reply_timeout)
        except asyncio.TimeoutError:
            raise TimeoutError(tr("err_timeout"))

    if "error" in result:
        raise RuntimeError(result["error"])
    battery = result.get("battery")
    if battery is None:
        raise RuntimeError(tr("err_no_battery"))
    return battery


async def resolve_address(args: argparse.Namespace) -> str:
    """Return the target address, scanning by name if needed / 需要时按名称扫描。"""
    if args.address:
        return args.address

    prefix = args.name_prefix.upper()
    print(tr("scanning", prefix=args.name_prefix), flush=True)
    discovered = await BleakScanner.discover(timeout=args.scan_timeout, return_adv=True)
    matches = [
        device
        for device, adv in discovered.values()
        if (device.name or adv.local_name or "").upper().startswith(prefix)
    ]
    if not matches:
        raise LookupError(tr("err_no_device", prefix=args.name_prefix))
    device = matches[0]
    print(tr("found", name=device.name or device.address, address=device.address), flush=True)
    address = device.address
    # 释放扫描对象，避免 WinRT 在后续 GATT 操作期间回收导致 Operation aborted
    # Release scan objects so WinRT does not finalize them during GATT operations.
    del matches, device, discovered
    gc.collect()
    await asyncio.sleep(0.5)
    return address


async def run(args: argparse.Namespace) -> int:
    # 扫描与连接必须在同一个事件循环内，否则 WinRT 会报 Operation aborted
    # Scanning and connecting must share one event loop, otherwise WinRT aborts.
    address = await resolve_address(args)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return await read_battery(address, args.reply_timeout)
        except (TimeoutError, RuntimeError):
            raise
        except Exception as exc:  # WinRT/BLE 栈瞬时错误，重试 / transient stack error
            if attempt == MAX_ATTEMPTS:
                raise
            print(
                tr("retrying", attempt=attempt, total=MAX_ATTEMPTS, error=exc),
                flush=True,
            )
            await asyncio.sleep(RETRY_DELAY)
    raise RuntimeError("unreachable")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=tr("help_description"))
    parser.add_argument("--address", help=tr("help_address"))
    parser.add_argument(
        "--name-prefix",
        default=DEFAULT_NAME_PREFIX,
        help=tr("help_prefix", default=DEFAULT_NAME_PREFIX),
    )
    parser.add_argument(
        "--scan-timeout",
        type=float,
        default=10.0,
        help=tr("help_scan_timeout", default="10"),
    )
    parser.add_argument(
        "--reply-timeout",
        type=float,
        default=15.0,
        help=tr("help_reply_timeout", default="15"),
    )
    return parser.parse_args(argv)


def timestamp() -> str:
    """Local timestamp / 本地时间戳。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    started = time.monotonic()
    print(f"[{timestamp()}] {tr('start')}", flush=True)
    try:
        battery = asyncio.run(run(args))
    except (TimeoutError, LookupError, RuntimeError) as exc:
        print(f"{tr('error')}: {exc}", file=sys.stderr)
        print(
            f"[{timestamp()}] {tr('finished', seconds=time.monotonic() - started)}",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # BLE stack / OS level failures / 系统蓝牙异常
        print(f"{tr('error')}: {exc}", file=sys.stderr)
        print(tr("hint"), file=sys.stderr)
        print(
            f"[{timestamp()}] {tr('finished', seconds=time.monotonic() - started)}",
            file=sys.stderr,
        )
        return 1
    print(tr("battery", battery=battery))
    print(f"[{timestamp()}] {tr('finished', seconds=time.monotonic() - started)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
