# Y03-Mpris

让 SDCINNOVATION Y03 三键旋钮小键盘（USB `0816:06a1`）的三颗 RGB 灯跟随 Linux MPRIS 播放器的专辑封面。播放时三色从左向右流动，切歌时用 1.2 秒平滑过渡，暂停和恢复时用 0.8 秒减速或加速。动画帧只更新 RAM。

**首次使用原厂键盘，请先看 [备份、打补丁与刷入](#firmware)**。实时灯光需要 Y03 RGB v1 扩展。仓库提供 Linux 备份、补丁、刷入和恢复工具。固件由你自己键盘的备份生成，仓库不分发个人镜像。

## 安装与运行

需要 Linux 和 Python 3.10 或更高版本。固件工具和直接改色只用 Python 标准库。运行 MPRIS 联动另需桌面会话、dbus-python 和 Pillow，可用发行版的 Python 包或在有 D-Bus 和 GLib 开发依赖的环境中安装 `requirements.txt`。以下命令均在仓库根目录运行。

```bash
git clone https://github.com/xiaozhangup/Y03-Mpris.git
cd Y03-Mpris
```

在使用 systemd-logind 的桌面上，若当前用户没有配置接口的读写权限，可以安装以下规则。它只匹配该型号的 USB 接口 02。安装后重新插入键盘。

```bash
sudo install -m 0644 71-sdcinnovation-y03-rgb-hidraw.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
```

<a id="firmware"></a>

## 备份、打补丁与刷入

**仅适用于已验证的 Y03 v100 版本。** 只连接一台目标键盘，关闭网页驱动和灯光程序，保持供电稳定。若使用本仓库的 tmux 启动方式，先进入 `tmux attach -t y03`，按 Ctrl+C 停止联动。刷写中不要拔线、挂起电脑或打断进程。固件不兼容或写入中断可能使键盘停留在升级模式，无法保证都能通过 USB 恢复。

### 1. 检查设备与权限

```bash
python3 y03_firmware.py info
```

正常模式应为 `0816:06a1`、接口 02，打印 `firmware 100`。这一步只读版本。**版本号相同仍需通过后续程序区和 Bootloader 校验。** 已装 RGB v1 的键盘也会报告 100。

升级时键盘会重新枚举成 `5566:0009 ZXW Boot`。使用 systemd-logind 的桌面用户请在操作前安装下列临时规则，供当前本地会话访问该升级接口。日常改色只用前面的普通规则。

```bash
sudo install -d /run/udev/rules.d
sudo install -m 0644 firmware/71-y03-boot-temporary.rules /run/udev/rules.d/
sudo udevadm control --reload-rules
```

### 2. 备份自己的原厂固件

把备份存到仓库外，保留一份离线副本。镜像可能包含个人按键、宏和其他配置，**不要上传或发给别人**。

```bash
mkdir -p -m 700 ../y03-backup
python3 y03_firmware.py backup ../y03-backup/stock.bin --confirm
```

工具在同一 USB 端口跟踪键盘，连续读取两遍 32 KiB，逐字节一致后才新建文件并打印 SHA-256。备份不会覆盖已有文件。请确认日志显示「原厂 v100」和「已返回正常模式」。如果显示 RGB v1，得到的是已修改镜像，请找回最初的原厂备份。

备份不重写应用程序，但进入和退出升级模式会更新 Flash 启动标志。标记也包含在读回镜像中。**不要将整个 32 KiB 镜像直接刷回设备。**

### 3. 离线生成并验证补丁

```bash
python3 firmware/build_rgb.py ../y03-backup/stock.bin ../y03-backup/rgb-v1.bin
python3 y03_firmware.py verify ../y03-backup/stock.bin ../y03-backup/rgb-v1.bin
```

以上两条命令均不访问 USB。生成器检查原厂程序区和 Bootloader 的 SHA-256，拒绝覆盖输出文件。校验命令重新生成补丁并逐字节核对，预期只列出 `0x3200` 和 `0x0C80` 两页。如果不匹配，请停止。不要修改校验值、套用别人的镜像或改用其他型号的 `3keysd_v105.bin`。

### 4. 刷入 RGB v1

```bash
python3 y03_firmware.py flash ../y03-backup/stock.bin ../y03-backup/rgb-v1.bin --confirm
```

工具再次验证本地文件并双读设备，先写入扩展代码页 `0x3200`，再更新命令分发页 `0x0C80`。每页 128 字节，每次写入后都检查设备返回的校验和，并读回整个镜像进行比对。已匹配的页会跳过。工具保留当前配置、键位、宏和 Bootloader，不提供任意地址写入功能。

看到「RGB v1」和「已返回正常模式」后再继续。实际设备若开启了原厂灯效，请先通过原厂设置关闭，以免它覆盖 RAM 颜色。关闭原厂灯效属于一次配置写入。

### 5. 清理升级权限，检查灯光

```bash
sudo rm -f /run/udev/rules.d/71-y03-boot-temporary.rules
sudo udevadm control --reload-rules
python3 y03_rgb.py ff0000 00ff00 0000ff
python3 y03_rgb.py off
```

第一条改色命令应该使左、中、右分别亮红、绿、蓝，第二条关灯。两条命令都只改 RAM。完成后可以直接启动 [封面联动](#跟随-mpris-封面)。

### 恢复原厂程序

先停止联动，按第 1 步重新安装临时升级规则。使用最初备份的 `stock.bin`，无需重新生成补丁。

```bash
python3 y03_firmware.py restore ../y03-backup/stock.bin --confirm
```

恢复按相反顺序写入，先还原分发页，再还原扩展页。只恢复两个程序页，保留备份以后修改过的按键与宏。确认「原厂 v100」和「已返回正常模式」，然后执行第 5 步的两条权限清理命令。恢复后 RAM RGB 命令不再可用。

### 如果操作中断

先用 `lsusb` 查看当前状态。正常模式运行 `info` 即可。若只有 `5566:0009`，请确认它是刚才的 Y03，移除其他同类设备，保持临时规则有效。若刚补装规则，先运行 `sudo udevadm trigger --action=change --subsystem-match=hidraw --settle` 再尝试连接。

- **仅进入了升级模式，未开始写入**。可执行 `python3 y03_firmware.py exit --confirm`。工具只在读回的是已识别的完整原厂或 RGB v1 程序时退出。
- **只有第一页写完且校验成功**。如设备仍在升级模式，执行 `python3 y03_firmware.py restore ../y03-backup/stock.bin --bootloader --confirm`，或在原来的 `flash` 命令后加 `--bootloader` 继续。工具只接受原厂、RGB v1 和已知的中间状态。
- **写入中断、返回校验错误或固件无法识别**。保持供电，保存日志和原始备份。不要反复重试、强制退出或刷写其他型号的镜像。工具无法保证修复写入了一半的页面。

## 直接控制与后台运行

```bash
python3 y03_rgb.py ff0000 00ff00 0000ff
python3 y03_rgb.py off
python3 mpris_cover_light.py
```

也可以用 `tmux new-session -d -s y03 'python3 -u mpris_cover_light.py'` 后台运行，用 `tmux attach -t y03` 查看当前曲目和取色。手动改色前请先停止联动，避免下一帧覆盖。

## RAM RGB 协议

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

网页主程序还包含 URL 配置和固件升级命令，服务于多个型号。实测 Y03 对 URL 读取命令不回应。固件操作由独立的 `y03_firmware.py` 处理，不要在未知固件上试升级命令。

网页和 Python 程序不要同时连接设备，否则两边可能读走对方的响应。

写命令不会自动重试。若写入后超时，设备可能已经执行了命令，只是确认包没有被程序读到；库会关闭当前文件描述符并抛出异常，调用方应先重新读取状态，不能直接重发。

实机验证包括读取配置、两层键位和灯光状态，以及使用 RGB v1 连续发送 240 帧。发送前后的 32 KiB 读回镜像逐字节一致。

## 验证

离线协议测试：

```bash
python3 -m unittest -v
```

测试覆盖帧封装、真机只读响应解析、异步通知、超时失步处理、按键编码和宏编解码，不会访问硬件。
