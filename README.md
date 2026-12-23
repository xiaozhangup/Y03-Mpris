# Y03-Mpris

让 SDCINNOVATION Y03 三键旋钮小键盘（USB `0816:06a1`）的三颗 RGB 灯跟随 Linux MPRIS 播放器的专辑封面。播放时三色从左向右流动，切歌时用 1.2 秒平滑过渡，暂停和恢复时用 0.8 秒减速或加速。动画帧只更新 RAM。

**硬件要求**　实时灯光依赖 Y03 RGB v1 固件扩展。原厂固件仅凭相同 USB ID 无法确认兼容。项目附带离线补丁生成器，未附带原厂镜像、个人设备备份或自动刷机程序。

## 安装与运行

需要 Linux 桌面会话、Python 3.10 或更高版本、dbus-python 和 Pillow。可以使用发行版提供的 Python 包，或在有 D-Bus 和 GLib 开发依赖的环境中安装 `requirements.txt`。

在使用 systemd-logind 的桌面上，若当前用户没有配置接口的读写权限，可以安装以下规则。它只匹配该型号的 USB 接口 02。安装后重新插入键盘。

```bash
sudo install -m 0644 71-sdcinnovation-y03-rgb-hidraw.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
```

保持原厂灯效关闭。先单独验证左右方向，再启动封面联动。

```bash
python3 y03_rgb.py ff0000 00ff00 0000ff
python3 y03_rgb.py off
python3 mpris_cover_light.py
```

也可以用 `tmux new-session -d -s y03 'python3 -u mpris_cover_light.py'` 后台运行，用 `tmux attach -t y03` 查看当前曲目和取色。手动改色前请先停止联动，避免下一帧覆盖。

## 固件扩展

已验证的设备运行 Y03 v100。使用自己的 32 KiB 原始读回备份执行以下命令，生成器会检查程序区哈希，拒绝不匹配的版本。它不会访问 USB，也不会覆盖已有文件。

```bash
python3 firmware/build_rgb.py Y03-stock-readback.bin Y03-rgb-v1-readback.bin
```

两个文件都包含设备配置和升级状态标记，**请勿公开个人备份或直接整片刷写**。补丁仅修改从 `0x0C80` 和 `0x3200` 开始的两个 128 字节页，保留原厂 Bootloader。其他型号的 `3keysd_v105.bin` 无法替代 Y03 备份。

扩展命令为 `06 20 09 59`，之后依次传入右、中、左三颗灯的 BRG 数据，共 9 个颜色字节。设备返回 `AA 20 09 59` 和原颜色数据。Python 接口接受从左到右的 RGB 值，负责转换顺序。

```python
from keyboardhid import KeyboardHID

with KeyboardHID() as keyboard:
    keyboard.set_ram_rgb((255, 0, 0), (0, 255, 0), (0, 0, 255))
```

## KeyboardHID 工具库

`keyboardhid.py` 只用 Python 标准库，直接访问 Linux `hidraw`。下方的原厂配置写入接口与 RAM 动画接口分开使用。

先读设备状态，不会改配置：

```bash
python3 keyboardhid.py info
python3 keyboardhid.py keys
python3 keyboardhid.py light
python3 keyboardhid.py colors
```

在 Python 里读取配置：

```python
from keyboardhid import KeyboardHID

with KeyboardHID() as keyboard:
    print(keyboard.get_config())
    print(keyboard.get_keys())
```

改键会立刻写入设备。下面把左侧按键（索引 2）设为 `Ctrl+C`，把旋钮方向二（索引 5）设为音量增加：

```python
from keyboardhid import KeyboardHID, KeyBinding

with KeyboardHID() as keyboard:
    keyboard.set_key(2, KeyBinding.keyboard("c", "ctrl"))
    keyboard.set_key(5, KeyBinding.media("volume_up"))
```

保存原厂灯效会写入 Flash，不适合循环更新。

```python
with KeyboardHID() as keyboard:
    keyboard.set_light("breathing", brightness=3, speed=1)
    keyboard.set_light("static", custom_color=True, hue=210, saturation=100, value=80)
```

支持的灯效名称是 `off`、`static`、`breathing`、`spectrum`、`raindrop`，对应网页里的 0、1、2、4、9。

## 跟随 MPRIS 封面

`mpris_cover_light.py` 读取播放器的 `PlaybackStatus` 和 `mpris:artUrl`，从封面中选出主色和两种搭配色。播放时颜色从左向右平滑流动，默认每 2.4 秒循环一次。三颗灯始终亮着，各灯亮度在设定峰值的 35% 到 90% 之间变化。暂停或停止时，流光在 0.8 秒内减速停住，亮度平滑升至 90%。恢复播放时从停下的位置逐渐加速。程序优先跟随最初选中的播放器，避免其他后台播放器抢走灯光。

```bash
python3 mpris_cover_light.py
```

指定 Spotify、亮度和渐变速度：

```bash
python3 mpris_cover_light.py --player spotify --brightness 3 --speed 1
```

播放时每秒最多计算约 30 帧，只在颜色变化时调用 `KeyboardHID.set_ram_rgb()`。通信失败也不会回退到写 Flash 的 `set_light()`。默认每 0.5 秒检查一次播放器，`--interval` 不控制动画帧率。

## 键盘宏

录制一个 `Ctrl+C` 宏并绑到右侧按键：

```python
from keyboardhid import KeyboardHID, KeyBinding, MacroAction

macros = [[] for _ in range(16)]
macros[0] = [
    MacroAction.key("lctrl", pressed=True),
    MacroAction.key("c", pressed=True, delay_ms=20),
    MacroAction.key("c", pressed=False, delay_ms=20),
    MacroAction.key("lctrl", pressed=False),
]

with KeyboardHID() as keyboard:
    keyboard.set_macros(macros)                  # 完整重写 4096 字节宏区
    keyboard.set_key(0, KeyBinding.macro(0))    # 绑定 M0
```

## Y03 的按键索引

网页布局文件声明了 19 个键位槽，界面实际显示 6 个：

| 索引 | 网页布局中的位置和默认功能 |
| ---: | --- |
| 0 | 右侧按键，WIN+D |
| 1 | 中间按键，Ctrl+V |
| 2 | 左侧按键，Ctrl+C |
| 3 | 旋钮按下，静音 |
| 4 | 旋钮方向一，音量- |
| 5 | 旋钮方向二，音量+ |
| 6–18 | 保留槽位，网页不显示 |

`get_keys()` 默认读取全部 19 个槽位。`set_key()` 只改指定索引，不会覆盖其他槽位。

常用修饰键可以直接写 `ctrl`、`shift`、`alt`、`win`；右侧修饰键写 `rctrl`、`rshift`、`ralt`、`rwin`。普通键支持字母、数字、`F1`–`F24`、方向键和常用编辑键，也可以直接传 USB HID usage 数字。

## 网页协议分析

分析来源：

- [网站首页](https://sdinovation-tech.com.cn/)
- [网页主程序](https://sdinovation-tech.com.cn/_next/static/chunks/app/page-97b0240d05e841bb.js)
- [Y03 布局文件](https://sdinovation-tech.com.cn/_next/static/chunks/190.ae0bfcc6f5f22449.js)

本次分析对应的 SHA256：主程序 `0a08dfa6c7ab3de3f0072b73ebb5a87c63c22353e65ae7b1d08bf12c9ea03c02`，Y03 布局 `5e37b5c2080554793007714f4b0ad5b1e12d21f10a91cf7a2d22adf2bd19d8cb`。网站更新后可以先核对哈希，再判断协议是否仍一致。

网页用 WebHID 打开 `usagePage=0xFF00`、`usage=0x02` 的接口，并调用：

```javascript
device.sendReport(0, payload64)
```

Y03 的 HID report descriptor 声明了一个 64 字节 Input 和一个 64 字节 Output，没有 Report ID。Linux `hidraw` 写无编号报告时仍要求第一个字节放 `0`，所以 Python 实际写入 65 字节：

```text
00 | 命令组 | 子命令与参数                    | 补零到 65 字节
00 | 06     | 05                              | 00 ...
```

设备返回 64 字节，不带前置 Report ID。普通响应以 `AA` 开头；`AA FA` 是异步灯光通知，库会把它放进事件队列并继续等待命令响应，可用 `pop_event()` 取出。

本机 `/dev/hidraw5` 的描述符是：

```text
06 00 ff 09 02 a1 01 19 00 2a ff 00 15 00 26 ff
00 75 08 95 40 81 00 19 00 2a ff 00 91 00 c0
```

同一个 USB 设备还会生成两个键盘接口。库按 VID/PID、接口号 2 和完整 report descriptor 三重匹配，避免把 `/dev/hidraw3` 或 `/dev/hidraw4` 当成配置接口。设备节点变化时不需要改代码；也可以手工指定：

```python
KeyboardHID("/dev/hidraw5")
```

已整理的 `0x06` 命令：

| 功能 | 子命令 | 参数/响应 |
| --- | ---: | --- |
| 读取设备配置 | `05` | 响应数据从 byte 5 开始 |
| 读取键位 | `08` | 每键 4 字节；响应子命令 `07`，数据从 byte 8 开始 |
| 写单个键位 | `10` | 偏移是 `index * 4`，随后是类型和三个值 |
| 读取/写入键色 | `13` / `14` | 每键 RGB 3 字节 |
| 读取/写入宏区 | `0C` / `0D` | 宏区 4096 字节，分块传输 |
| 读取/写入灯光 | `0A` / `0B` | 11 字节灯光配置 |
| 重置宏/恢复出厂 | `0F 04` / `0F FF` | 库要求显式传 `confirm=True` |

宏区固定为 4096 字节。前 64 字节是指针区，网页使用其中前 16 个指针，对应 M0–M15；后面每条动作占 4 字节：`delayLo delayHi flags code`。`get_macros()` / `set_macros()` 已处理指针、结束标记和边界检查。`set_macro_data()` 是原始接口，只接受完整 4096 字节，避免短写留下旧动作。

`set_macros()` 会替换全部 16 个宏槽；没有传入或内容为空的槽会被清掉。要只改一个宏，先 `get_macros()`，修改返回列表中的目标槽，再把完整列表传回去。

网页主程序还包含 URL 配置和固件升级命令，但它服务很多型号。实测 Y03 对 URL 读取命令不回应；固件包格式又与 MCU 型号绑定，所以这个库没有包装这两组命令。需要研究时可直接调用 `exchange(command, data)`，不要在未知固件上试升级命令。

网页和 Python 程序不要同时连接设备，否则两边可能读走对方的响应。

写命令不会自动重试。若写入后超时，设备可能已经执行了命令，只是确认包没有被程序读到；库会关闭当前文件描述符并抛出异常，调用方应先重新读取状态，不能直接重发。

实机验证包括读取配置、两层键位和灯光状态，以及使用 RGB v1 连续发送 240 帧。发送前后的 32 KiB 读回镜像逐字节一致。

## 验证

离线协议测试：

```bash
python3 -m unittest -v
```

测试覆盖帧封装、真机只读响应解析、异步通知、超时失步处理、按键编码和宏编解码，不会访问硬件。
