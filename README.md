# 树莓派语音面板

用树莓派触屏把语音和照片送到 Mac 的应用草稿区。录音和中文识别在树莓派本地完成。按下传输后，文字或照片通过 SSH 回到 Mac，可粘贴到已打开的应用。支持把照片存为 JPG。

## 环境

- 树莓派 5，装有 Raspberry Pi OS Bookworm 桌面系统，使用 X11 或带 XWayland 的桌面会话。启动器默认使用 `DISPLAY=:0`。已用 800 × 480 触屏、USB 麦克风和 OV5647 摄像头验证。
- 树莓派安装 `python3-tk`、`python3-pil`、`alsa-utils`。拍照取景需要 `rpicam-vid`，可先用 `rpicam-vid --list-cameras` 确认摄像头。
- 参照 [whisper.cpp](https://github.com/ggml-org/whisper.cpp) 在树莓派上编译项目，保存在远端用户的 `~/whisper.cpp`。面板需要 `build/bin/whisper-cli` 和 `models/ggml-base.bin`，中文需用多语种 `base`，不要用 `base.en`。
- Mac 安装 Python 3 和 OpenSSH，能通过 SSH 密钥登录树莓派。首次请核对树莓派的 SSH 主机指纹。本工具保留严格的主机密钥校验。
- 自动粘贴需要 macOS 给运行桥接的宿主程序（例如终端）授予辅助功能权限。Mac 与树莓派之间需要一条可用的 SSH 路径。若树莓派的 SSH 服务禁用了反向端口转发，需先启用对应功能。

## 启动

在 Mac 的终端运行，替换为自己的 SSH 目标：

```sh
git clone https://github.com/83900/pi-voice-panel.git
cd pi-voice-panel
ssh pi@raspberrypi.local hostname
./start.command pi@raspberrypi.local
```

启动器会把 Pi 客户端安装到远端的 `~/.local/share/pi-voice-panel/`，启动 Mac 桥接和反向隧道，并打开触屏面板。保持终端运行。若树莓派重启，仍在运行的 Mac 启动器会在检测到隧道异常退出后重试。Mac 端退出后，重新运行同一启动命令。

要加树莓派桌面图标，可把仓库里的 `pi-voice-panel.desktop.in` 复制到树莓派，然后在树莓派终端、该模板所在目录运行：

```sh
desktop=$(xdg-user-dir DESKTOP)
sed "s|@PANEL_PATH@|$HOME/.local/share/pi-voice-panel/pi_panel.py|" \
  pi-voice-panel.desktop.in > "$desktop/树莓派语音面板.desktop"
chmod +x "$desktop/树莓派语音面板.desktop"
```

用树莓派系统默认麦克风。若从树莓派终端手动启动面板，可用 `arecord -L` 查设备名，再用 `PI_VOICE_AUDIO_DEVICE=设备名 python3 ~/.local/share/pi-voice-panel/pi_panel.py` 指定录音设备。

## 触屏操作

- 在文字或照片页选择传输对象时，点菜单外任意位置即可收起。这次点击不会触发下方按钮。
- 「计时器」默认倒计时 30 分钟，可切到 40 分钟或从零开始正计时。支持暂停、继续、重置。返回首页仍会计时，左下角会显示时间和进度。点计时条可回到计时器，关闭面板会结束计时。运行或暂停期间先重置再换模式。
- 「每日清单」按树莓派本地日期显示。点整行勾选或撤销，每页四项。清单和进度存在树莓派的 `~/.local/share/pi-voice-panel/plans.sqlite3` 中，离线可用。

在 Mac 上通过 SSH 给今天追加任务，可让有 SSH 权限的 Codex 运行以下命令。替换 SSH 目标和计划内容，每行一项，最长 54 个字。相同日期和内容的任务不会重复添加，也不会重置完成状态。

```sh
ssh pi@raspberrypi.local 'python3 ~/.local/share/pi-voice-panel/pi_panel.py --add-plan' <<'PLAN'
整理实验笔记
午后散步 20 分钟
PLAN
```

给指定日期写计划时，在 `--add-plan` 后加上 `YYYY-MM-DD` 格式的日期。面板打开时清单会自动刷新，跨日后显示新一天的计划。写入计划不依赖 Mac 桥接。

## 中英文混合转写

按住录音或重录，等界面显示「正在听 · 请说话」后开口。面板只在按住时启动录音，无法补回麦克风就绪前说的字。

预览使用多语种 Base。可将 [Whisper Small Q5_1](https://huggingface.co/ggerganov/whisper.cpp/blob/main/ggml-small-q5_1.bin) 放在树莓派的 `~/whisper.cpp/models/ggml-small-q5_1.bin`，松手后自动用它生成最终稿，未安装时沿用 Base。初始提示包含常用技术名词。实时预览与最终稿可能不同，发送前请核对。

如果 Mac 使用 iCloud 优化储存，建议将启动文件保存在本地目录，避免启动时等待下载。终端显示「SSH 隧道已连接」后请保持窗口打开。

## 数据怎么走

```text
Mac 主动发起 SSH → 树莓派
树莓派 127.0.0.1:47631 → SSH 反向转发 → Mac 127.0.0.1:47630
```

- `start.py` 在 Mac 启动绑定回环地址的 HTTP 服务，分发每次启动生成的随机令牌，并创建 `ssh -R` 转发。
- `pi_panel.py` 用 Tkinter 做触屏 UI，用 ALSA `arecord` 和本机 Whisper 处理音频，用 `rpicam-vid` 在本机获取 MJPEG 帧，用 Pillow 缩放右侧实时预览。点击拍照后继续取景，3 秒后保存下一帧作为 JPEG。
- `mac_bridge.py` 的 `GET /health` 返回连接和目标应用，`POST /paste` 接收 JSON 草稿，`POST /image` 接收 JPEG。请求带会话 Bearer 令牌。两边的监听端口均为回环地址。
- 目标应用按 macOS bundle ID 识别。发送到当前对话时，先在目标应用留下聊天光标。桥接会检查前台应用和可见的焦点信息，通过系统剪贴板粘贴。新建 Codex 文本草稿使用 [官方深层链接](https://learn.chatgpt.com/docs/reference/commands#chats)。应用若不接受剪贴板图片，可选 Mac 下载文件夹。
- 原始语音留在树莓派上，录音使用临时文件。图片在点传输后才经过隧道。粘贴和打开草稿不会替用户按回车。项目不调用模型 API。

## 已验证的边界

实机验证了本地中文识别、触屏预览、反向 SSH 链路、摄像头拍摄和当前 Codex 文本草稿。各应用的图片附件行为因应用而异。macOS 的目标选择仅列出当前已安装且在桥接支持列表中的应用。
